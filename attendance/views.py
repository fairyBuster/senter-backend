from rest_framework import viewsets, status
from rest_framework.response import Response
from rest_framework.permissions import IsAuthenticated, IsAdminUser
from rest_framework.decorators import action
from drf_spectacular.utils import extend_schema, OpenApiResponse, OpenApiParameter, inline_serializer
from rest_framework import serializers
from django.db import transaction, connection, IntegrityError
from django.db.models import Count, Max, Q, Sum
from django.core.cache import cache
from django.utils import timezone
from decimal import Decimal
import hashlib
import random
from .models import AttendanceSettings, AttendanceLog
from .models import AttendanceBonusClaim
from products.models import Transaction
import uuid
from .serializers import AttendanceSettingsSerializer, AttendanceLogSerializer
from zoneinfo import ZoneInfo
from datetime import date
from calendar import monthrange


USER_TAG = "User API"
ADMIN_TAG = "Admin API"
DAILY_ATTENDANCE_PROGRAM_DAYS = 7

ATTENDANCE_CACHE_TTL = 120  # detik; key fingerprint bikin cache "rilis" sendiri saat data berubah
# ponytail: TTL cuma jaring pengaman untuk perubahan yang tidak terlihat fingerprint
# (edit row via update()). Upgrade path: Redis + invalidasi sinyal.


def _attendance_settings_fingerprint():
    return AttendanceSettings.objects.aggregate(
        c=Count('id'), mi=Max('id'), mu=Max('updated_at'),
        active=Count('id', filter=Q(is_active=True)),
    )


def _attendance_user_fingerprint(user):
    return AttendanceLog.objects.filter(user=user).aggregate(
        c=Count('id'), mi=Max('id'), md=Max('date'), s=Sum('amount'),
    )


def _now_in_zone(tz):
    now = timezone.now()
    if timezone.is_aware(now):
        return timezone.localtime(now, tz)
    return now


def _sync_table_id_sequence(table_name: str):
    allowed = {"attendance_logs", "attendance_bonus_claims"}
    if table_name not in allowed:
        return

    with connection.cursor() as cursor:
        cursor.execute("SELECT to_regclass(%s)", [f"public.{table_name}"])
        table_ref = cursor.fetchone()[0] or None
        if not table_ref:
            cursor.execute("SELECT to_regclass(%s)", [table_name])
            table_ref = cursor.fetchone()[0] or None
        if not table_ref:
            return

        cursor.execute("SELECT pg_get_serial_sequence(%s, 'id')", [str(table_ref)])
        seq = cursor.fetchone()[0] or None
        if not seq:
            cursor.execute("SELECT pg_get_identity_sequence(%s, 'id')", [str(table_ref)])
            seq = cursor.fetchone()[0] or None
        if not seq:
            return

        cursor.execute(
            f"""
            SELECT setval(
                %s,
                COALESCE(MAX(id), 1),
                MAX(id) IS NOT NULL
            )
            FROM {table_ref}
            """,
            [seq],
        )


def _get_daily_program_days(settings_obj=None):
    return DAILY_ATTENDANCE_PROGRAM_DAYS


def _get_daily_program_state(user, today):
    logs_qs = AttendanceLog.objects.filter(user=user)
    first_log = logs_qs.order_by('date', 'created_at').first()
    last_log = logs_qs.order_by('-date', '-created_at').first()
    total_days = _get_daily_program_days()
    has_claimed_today = bool(logs_qs.filter(date=today).exists())
    total_claim_count = int(logs_qs.count())

    if not first_log:
        return {
            'program_started': False,
            'program_completed': False,
            'program_start_date': None,
            'program_end_date': None,
            'current_day': 1,
            'claim_day': 1,
            'last_claimed_day': 0,
            'has_claimed_today': has_claimed_today,
            'total_claim_count': total_claim_count,
            'program_claim_count': 0,
        }

    program_start_date = first_log.date
    program_end_date = program_start_date + timezone.timedelta(days=total_days - 1)
    program_logs_qs = logs_qs.filter(date__gte=program_start_date, date__lte=program_end_date)
    program_claim_count = int(program_logs_qs.count())
    elapsed_days = (today - program_start_date).days + 1
    current_day = min(max(elapsed_days, 1), total_days)
    last_claimed_day = 0
    if program_claim_count > 0:
        last_program_log = program_logs_qs.order_by('-date', '-created_at').first()
        if last_program_log:
            last_claimed_day = min(
                max((last_program_log.date - program_start_date).days + 1, 0),
                total_days,
            )
    program_completed = program_claim_count >= total_days or today > program_end_date
    claim_day = None if program_completed or has_claimed_today else current_day

    return {
        'program_started': True,
        'program_completed': program_completed,
        'program_start_date': program_start_date,
        'program_end_date': program_end_date,
        'current_day': current_day,
        'claim_day': claim_day,
        'last_claimed_day': last_claimed_day,
        'has_claimed_today': has_claimed_today,
        'total_claim_count': total_claim_count,
        'program_claim_count': program_claim_count,
    }


def _iter_dates(start_date, end_date):
    if not start_date or not end_date:
        return
    cur = start_date
    while cur <= end_date:
        yield cur
        cur = cur + timezone.timedelta(days=1)


def _consecutive_streak(user, today):
    """Current streak beruntun: hitung mundur dari hari ini, atau kemarin bila belum absen hari ini.
    Bolong 1 hari+ dan belum absen lagi -> 0; setelah absen lagi -> 1. Lintas bulan tetap dihitung."""
    attended = set(AttendanceLog.objects.filter(user=user).values_list('date', flat=True))
    if today in attended:
        cursor = today
    elif (today - timezone.timedelta(days=1)) in attended:
        cursor = today - timezone.timedelta(days=1)
    else:
        return 0
    count = 0
    while cursor in attended:
        count += 1
        cursor = cursor - timezone.timedelta(days=1)
    return count


class AttendanceSettingsViewSet(viewsets.ModelViewSet):
    queryset = AttendanceSettings.objects.all()
    serializer_class = AttendanceSettingsSerializer

    def get_permissions(self):
        if self.action in ['create', 'update', 'partial_update', 'destroy']:
            return [IsAdminUser()]
        return [IsAuthenticated()]

    @extend_schema(
        tags=[ADMIN_TAG],
        responses={
            200: OpenApiResponse(response=AttendanceSettingsSerializer(many=True), description='List attendance settings'),
        },
        description='List all attendance settings (admin-only for write operations)'
    )
    def list(self, request, *args, **kwargs):
        return super().list(request, *args, **kwargs)

    @extend_schema(
        tags=[USER_TAG],
        responses={
            200: OpenApiResponse(response=AttendanceSettingsSerializer, description='Get active attendance settings'),
            404: OpenApiResponse(description='No active settings found'),
        },
        description='Retrieve the currently active attendance settings'
    )
    def retrieve(self, request, *args, **kwargs):
        return super().retrieve(request, *args, **kwargs)

    @extend_schema(
        tags=[USER_TAG],
        responses={
            200: OpenApiResponse(response=AttendanceSettingsSerializer, description='Active attendance settings'),
            404: OpenApiResponse(description='No active settings found'),
        },
        description='Get the first active attendance settings'
    )
    @action(detail=False, methods=['get'], url_path='active')
    def get_active(self, request):
        settings_fp = _attendance_settings_fingerprint()
        cache_key = f'attendance_active:{hashlib.md5(str(settings_fp).encode()).hexdigest()}'
        cached = cache.get(cache_key)
        if cached is not None:
            return Response(cached)
        settings = AttendanceSettings.objects.filter(is_active=True).order_by('-created_at').first()
        if not settings:
            return Response({'detail': 'No active settings found'}, status=status.HTTP_404_NOT_FOUND)
        payload = AttendanceSettingsSerializer(settings).data
        cache.set(cache_key, payload, ATTENDANCE_CACHE_TTL)
        return Response(payload)


class AttendanceLogViewSet(viewsets.ReadOnlyModelViewSet):
    serializer_class = AttendanceLogSerializer
    permission_classes = [IsAuthenticated]
    throttle_scope = 'attendance_claim'

    def get_queryset(self):
        # Users can only see their own logs; admin can see all
        qs = AttendanceLog.objects.select_related('user').all()
        if not self.request.user.is_staff:
            qs = qs.filter(user=self.request.user)
        return qs

    def list(self, request, *args, **kwargs):
        """List log absen (di-cache per user; rilis otomatis saat data berubah)"""
        cache_key = None
        if not request.user.is_staff:
            fp = _attendance_user_fingerprint(request.user)
            raw = '|'.join((
                str(request.user.pk), str(getattr(request.user, 'phone', '')),
                str(request.query_params.get('page') or ''), str(fp),
            ))
            cache_key = f'attendance_logs:{request.user.pk}:{hashlib.md5(raw.encode()).hexdigest()}'
            cached = cache.get(cache_key)
            if cached is not None:
                return Response(cached)
        response = super().list(request, *args, **kwargs)
        if cache_key is not None:
            cache.set(cache_key, response.data, ATTENDANCE_CACHE_TTL)
        return response

    @extend_schema(
        tags=[USER_TAG],
        responses={
            200: OpenApiResponse(
                response=inline_serializer(
                    name='AttendanceStreakResponse',
                    fields={
                        'streak': serializers.IntegerField(),
                        'last_claim_date': serializers.DateField(allow_null=True),
                        'has_claimed_today': serializers.BooleanField(),
                        'can_claim_today': serializers.BooleanField(),
                        'next_claim_date': serializers.DateField(allow_null=True),
                        'cycle_days': serializers.IntegerField(allow_null=True),
                        'cycle_day': serializers.IntegerField(allow_null=True),
                        'program_completed': serializers.BooleanField(),
                        'program_start_date': serializers.DateField(allow_null=True),
                        'program_end_date': serializers.DateField(allow_null=True),
                        'program_claim_count': serializers.IntegerField(),
                        'program_claim_dates': serializers.ListField(child=serializers.DateField()),
                        'missed_claim_count': serializers.IntegerField(),
                        'missed_claim_dates': serializers.ListField(child=serializers.DateField()),
                        'total_claimed_amount': serializers.DecimalField(max_digits=15, decimal_places=2),
                        'total_claim_count': serializers.IntegerField(),
                    },
                ),
                description='Current attendance streak for authenticated user'
            )
        },
        description='Get current attendance streak for authenticated user.'
    )
    @action(detail=False, methods=['get'], url_path='streak')
    def streak(self, request):
        user = request.user
        local_zone = ZoneInfo('Asia/Jakarta')
        now_local = _now_in_zone(local_zone)
        today = now_local.date()
        yesterday = today - timezone.timedelta(days=1)

        log_fp = _attendance_user_fingerprint(user)
        settings_fp = _attendance_settings_fingerprint()
        raw = '|'.join((str(user.pk), str(today), str(log_fp), str(settings_fp)))
        cache_key = f'attendance_streak:{user.pk}:{hashlib.md5(raw.encode()).hexdigest()}'
        cached = cache.get(cache_key)
        if cached is not None:
            return Response(cached)

        last_log = AttendanceLog.objects.filter(user=user).order_by('-date', '-created_at').first()
        last_claim_date = last_log.date if last_log else None

        has_claimed_today = bool(last_log and last_log.date == today)
        can_claim_today = not AttendanceLog.objects.filter(user=user, date=today).exists()
        aggregate_data = AttendanceLog.objects.filter(user=user).aggregate(
            total_claimed_amount=Sum('amount'),
            total_claim_count=Count('id'),
        )

        streak_val = 0
        if last_log:
            if last_log.date in (today, yesterday):
                streak_val = int(last_log.streak_count or 0)

        settings_obj = AttendanceSettings.objects.filter(is_active=True).order_by('-created_at').first()
        cycle_days = None
        cycle_day = None
        program_completed = False
        program_start_date = None
        program_end_date = None
        program_claim_count = 0
        program_claim_dates = []
        missed_claim_dates = []
        missed_claim_count = 0
        next_claim_date = today + timezone.timedelta(days=1)
        if settings_obj and settings_obj.reward_type == 'daily':
            daily_state = _get_daily_program_state(user, today)
            cycle_days = _get_daily_program_days(settings_obj)
            cycle_day = daily_state['current_day']
            streak_val = daily_state['last_claimed_day']
            has_claimed_today = daily_state['has_claimed_today']
            can_claim_today = not has_claimed_today and not daily_state['program_completed']
            program_completed = daily_state['program_completed']
            program_start_date = daily_state['program_start_date']
            program_end_date = daily_state['program_end_date']
            program_claim_count = daily_state['program_claim_count']
            next_claim_date = None if program_completed else today + timezone.timedelta(days=1)
            if program_start_date and program_end_date:
                program_logs_qs = AttendanceLog.objects.filter(
                    user=user,
                    date__gte=program_start_date,
                    date__lte=program_end_date,
                )
                program_claim_dates = list(program_logs_qs.order_by('date', 'created_at').values_list('date', flat=True))
                range_end = program_end_date if today > program_end_date else (today - timezone.timedelta(days=1))
                if range_end >= program_start_date:
                    claimed_before_range_end = set(
                        program_logs_qs.filter(date__lte=range_end).values_list('date', flat=True)
                    )
                    missed_claim_dates = [
                        d for d in _iter_dates(program_start_date, range_end) if d not in claimed_before_range_end
                    ]
                    missed_claim_count = len(missed_claim_dates)

        payload = {
            'streak': streak_val,
            'last_claim_date': last_claim_date,
            'has_claimed_today': has_claimed_today,
            'can_claim_today': can_claim_today,
            'next_claim_date': next_claim_date,
            'cycle_days': cycle_days,
            'cycle_day': cycle_day,
            'program_completed': program_completed,
            'program_start_date': program_start_date,
            'program_end_date': program_end_date,
            'program_claim_count': program_claim_count,
            'program_claim_dates': program_claim_dates,
            'missed_claim_count': missed_claim_count,
            'missed_claim_dates': missed_claim_dates,
            'total_claimed_amount': aggregate_data.get('total_claimed_amount') or Decimal('0.00'),
            'total_claim_count': int(aggregate_data.get('total_claim_count') or 0),
        }
        cache.set(cache_key, payload, ATTENDANCE_CACHE_TTL)
        return Response(payload)

    @extend_schema(
        tags=[USER_TAG],
        parameters=[
            OpenApiParameter(name='year', type=int, description='Tahun (default: tahun saat ini WIB)', required=False),
            OpenApiParameter(name='month', type=int, description='Bulan 1-12 (default: bulan saat ini WIB)', required=False),
        ],
        responses={
            200: OpenApiResponse(
                response=inline_serializer(
                    name='AttendanceCalendarResponse',
                    fields={
                        'year': serializers.IntegerField(),
                        'month': serializers.IntegerField(),
                        'today': serializers.DateField(),
                        'attended_dates': serializers.ListField(child=serializers.DateField()),
                        'missed_dates': serializers.ListField(child=serializers.DateField()),
                        'attended_count': serializers.IntegerField(),
                        'missed_count': serializers.IntegerField(),
                        'streak': serializers.IntegerField(),
                        'has_claimed_today': serializers.BooleanField(),
                        'can_claim_today': serializers.BooleanField(),
                    },
                ),
                description='Kalender riwayat absen bulanan'
            ),
            400: OpenApiResponse(description='Fitur kalender tidak aktif / parameter tidak valid'),
        },
        description=(
            'Kalender riwayat absen user per bulan (mengikuti tanggal server WIB). '
            'attended_dates = tanggal hijau (sudah absen), missed_dates = tanggal merah (terlewat: sebelum hari ini dan tidak absen), '
            'tanggal setelah hari ini tidak dikirim (belum tersedia). Riwayat tidak pernah ter-reset. '
            'Parameter year & month hanya untuk melihat bulan lain, tidak mengubah data absen. '
            'Fitur ini bisa di on/off dari admin lewat field calendar_enabled di Attendance Settings.'
        )
    )
    @action(detail=False, methods=['get'], url_path='calendar')
    def calendar(self, request):
        user = request.user
        local_zone = ZoneInfo('Asia/Jakarta')
        today = _now_in_zone(local_zone).date()

        settings_obj = AttendanceSettings.objects.filter(is_active=True).order_by('-created_at').first()
        if not settings_obj or not settings_obj.calendar_enabled:
            return Response({'error': 'Fitur kalender absen tidak aktif.'}, status=status.HTTP_400_BAD_REQUEST)

        raw_year = request.query_params.get('year')
        raw_month = request.query_params.get('month')
        try:
            year = int(raw_year) if raw_year not in (None, '') else today.year
            month = int(raw_month) if raw_month not in (None, '') else today.month
        except (TypeError, ValueError):
            return Response({'error': 'Parameter year/month tidak valid.'}, status=status.HTTP_400_BAD_REQUEST)
        if month < 1 or month > 12 or year < 2000 or year > 2100:
            return Response({'error': 'Parameter year/month tidak valid.'}, status=status.HTTP_400_BAD_REQUEST)

        log_fp = _attendance_user_fingerprint(user)
        settings_fp = _attendance_settings_fingerprint()
        raw = '|'.join((str(user.pk), str(today), str(year), str(month), str(log_fp), str(settings_fp)))
        cache_key = f'attendance_calendar:{user.pk}:{hashlib.md5(raw.encode()).hexdigest()}'
        cached = cache.get(cache_key)
        if cached is not None:
            return Response(cached)

        month_start = date(year, month, 1)
        month_end = date(year, month, monthrange(year, month)[1])

        logs_in_month = AttendanceLog.objects.filter(
            user=user, date__gte=month_start, date__lte=month_end
        )
        attended_dates = sorted(logs_in_month.values_list('date', flat=True))

        # Tanggal merah (terlewat): sebelum hari ini & tidak absen.
        # Dimulai dari absen pertama user agar hari sebelum user mulai tidak ikut merah.
        range_start = month_start
        first_log = AttendanceLog.objects.filter(user=user).order_by('date').first()
        if first_log and first_log.date > range_start:
            range_start = first_log.date
        range_end = today - timezone.timedelta(days=1)
        if range_end > month_end:
            range_end = month_end
        missed_dates = []
        if range_start <= range_end:
            attended_set = set(attended_dates)
            missed_dates = [d for d in _iter_dates(range_start, range_end) if d not in attended_set]

        has_claimed_today = AttendanceLog.objects.filter(user=user, date=today).exists()
        can_claim_today = not has_claimed_today
        if settings_obj.reward_type == 'daily':
            daily_state = _get_daily_program_state(user, today)
            can_claim_today = (not has_claimed_today) and (not daily_state['program_completed'])

        payload = {
            'year': year,
            'month': month,
            'today': today,
            'attended_dates': attended_dates,
            'missed_dates': missed_dates,
            'attended_count': len(attended_dates),
            'missed_count': len(missed_dates),
            'streak': _consecutive_streak(user, today),
            'has_claimed_today': has_claimed_today,
            'can_claim_today': can_claim_today,
        }
        cache.set(cache_key, payload, ATTENDANCE_CACHE_TTL)
        return Response(payload)

    @extend_schema(
        tags=[USER_TAG],
        responses={
            200: OpenApiResponse(
                response=AttendanceLogSerializer,
                description='Klaim absensi harian berhasil'
            ),
            400: OpenApiResponse(description='Sudah klaim hari ini atau konfigurasi tidak tersedia')
        },
        description='Klaim absensi harian. Hanya bisa sekali per hari per user.'
    )
    @action(detail=False, methods=['post'], url_path='claim')
    def claim(self, request):
        user = request.user
        # Gunakan tanggal lokal Asia/Jakarta agar batas hari mengikuti waktu Indonesia
        local_zone = ZoneInfo('Asia/Jakarta')
        now_local = _now_in_zone(local_zone)
        today = now_local.date()

        # Cek sudah klaim hari ini
        if AttendanceLog.objects.filter(user=user, date=today).exists():
            return Response({'error': 'Anda sudah klaim absensi hari ini.'}, status=status.HTTP_400_BAD_REQUEST)

        # Ambil setting aktif
        settings = AttendanceSettings.objects.filter(is_active=True).order_by('-created_at').first()
        if not settings:
            return Response({'error': 'Konfigurasi attendance tidak tersedia.'}, status=status.HTTP_400_BAD_REQUEST)

        # Tentukan reward dasar berdasarkan reward_type
        rt = settings.reward_type
        cycle_days_for_bonus = None
        cycle_day_for_bonus = None
        if rt == 'daily':
            daily_state = _get_daily_program_state(user, today)
            if daily_state['program_completed']:
                return Response(
                    {'error': 'Program absensi 7 hari sudah selesai. Klaim tidak bisa dilakukan lagi.'},
                    status=status.HTTP_400_BAD_REQUEST
                )
            streak = int(daily_state['claim_day'] or 1)
        else:
            # Untuk mode non-daily, streak tetap mengikuti klaim beruntun harian seperti sebelumnya.
            last_log = AttendanceLog.objects.filter(user=user).order_by('-date').first()
            yesterday = today - timezone.timedelta(days=1)
            if last_log and last_log.date == yesterday:
                streak = last_log.streak_count + 1
            else:
                streak = 1

        if rt == 'fixed':
            base_amount = Decimal(settings.fixed_amount or 0)
        elif rt == 'random':
            min_amt = Decimal(settings.min_amount or 0)
            max_amt = Decimal(settings.max_amount or 0)
            if max_amt < min_amt:
                max_amt = min_amt
            rand_float = random.uniform(float(min_amt), float(max_amt))
            base_amount = Decimal(str(rand_float)).quantize(Decimal('0.01'))
        elif rt == 'rank':
            # Gunakan user.rank sebagai key '1'..'6'
            rank_key = str(user.rank or '').strip()
            amount_from_rank = None
            if rank_key:
                try:
                    amount_from_rank = Decimal(str(settings.rank_rewards.get(rank_key, 0)))
                except Exception:
                    amount_from_rank = Decimal('0')
            # Fallback jika rank tidak tersedia atau tidak terkonfigurasi
            base_amount = amount_from_rank if amount_from_rank and amount_from_rank > 0 else Decimal(settings.fixed_amount or 0)
        elif rt == 'daily':
            cycle_days = _get_daily_program_days(settings)
            cycle_day = streak
            cycle_days_for_bonus = cycle_days
            cycle_day_for_bonus = cycle_day
            cycle_key = str(cycle_day)
            
            try:
                base_amount = Decimal(str(settings.daily_rewards.get(cycle_key, 0)))
            except Exception:
                base_amount = Decimal('0')
                
            # Fallback if 0
            if base_amount <= 0:
                base_amount = Decimal(settings.fixed_amount or 0)
        else:
            # Default fallback bila reward_type tidak dikenali
            base_amount = Decimal(settings.fixed_amount or 0)

        # Bonus streak
        bonus = Decimal('0')
        if settings.consecutive_bonus_enabled:
            if rt == 'daily':
                if cycle_days_for_bonus and cycle_day_for_bonus and cycle_day_for_bonus == cycle_days_for_bonus:
                    if settings.bonus_7_days:
                        if not settings.bonus_claim_separate_enabled:
                            bonus += Decimal(settings.bonus_7_days)
            else:
                if streak == 7 and settings.bonus_7_days:
                    if not settings.bonus_claim_separate_enabled:
                        bonus += Decimal(settings.bonus_7_days)
                if streak == 30 and settings.bonus_30_days:
                    if not settings.bonus_claim_separate_enabled:
                        bonus += Decimal(settings.bonus_30_days)

        total_amount = (base_amount + bonus).quantize(Decimal('0.01'))

        # Tentukan sumber saldo sesuai konfigurasi
        balance_field = 'balance' if settings.balance_source == 'balance' else 'balance_deposit'
        wallet_type = 'BALANCE' if balance_field == 'balance' else 'BALANCE_DEPOSIT'

        with transaction.atomic():
            # Tambahkan reward ke sumber saldo yang dipilih
            current_balance = getattr(user, balance_field)
            setattr(user, balance_field, current_balance + total_amount)
            user.save()

            # Simpan log
            try:
                with transaction.atomic():
                    log = AttendanceLog.objects.create(
                        user=user,
                        date=today,
                        streak_count=streak,
                        amount=total_amount,
                    )
            except IntegrityError as e:
                if "attendance_logs_pkey" in str(e):
                    _sync_table_id_sequence("attendance_logs")
                    log = AttendanceLog.objects.create(
                        user=user,
                        date=today,
                        streak_count=streak,
                        amount=total_amount,
                    )
                else:
                    raise

            # Catat transaksi kredit ke tabel transactions
            trx_id = f'ATT-{timezone.now().strftime("%Y%m%d%H%M%S")}-{uuid.uuid4().hex[:6].upper()}'
            attendance_tx = Transaction.objects.create(
                user=user,
                product=None,
                type='ATTENDANCE',
                amount=total_amount,
                description='Daily attendance claim',
                status='COMPLETED',
                wallet_type=wallet_type,
                trx_id=trx_id
            )

        return Response({
            'message': 'Klaim absensi berhasil',
            'claimed_amount': str(total_amount),
            'streak': streak,
            'balance_type': settings.balance_source,
            'balance_after': str(getattr(user, balance_field)),
            'next_claim_date': (
                None
                if rt == 'daily' and cycle_days_for_bonus and streak >= cycle_days_for_bonus
                else str(today + timezone.timedelta(days=1))
            ),
            'log': AttendanceLogSerializer(log).data,
            'transaction_id': attendance_tx.trx_id
        })

    @extend_schema(
        tags=[USER_TAG],
        responses={
            200: OpenApiResponse(
                response=inline_serializer(
                    name='AttendanceClaimBonusResponse',
                    fields={
                        'message': serializers.CharField(),
                        'bonus_type': serializers.CharField(),
                        'claimed_amount': serializers.CharField(),
                        'streak': serializers.IntegerField(),
                        'cycle_days': serializers.IntegerField(allow_null=True),
                        'cycle_index': serializers.IntegerField(allow_null=True),
                        'balance_type': serializers.CharField(),
                        'balance_after': serializers.CharField(),
                        'transaction_id': serializers.CharField(),
                    },
                ),
                description='Attendance bonus claimed successfully'
            ),
            400: OpenApiResponse(description='Bonus tidak bisa diklaim / sudah diklaim / belum memenuhi syarat'),
        },
        description='Klaim bonus beruntun secara terpisah (harus sudah claim attendance hari ini).'
    )
    @action(detail=False, methods=['post'], url_path='claim-bonus')
    def claim_bonus(self, request):
        user = request.user
        local_zone = ZoneInfo('Asia/Jakarta')
        now_local = _now_in_zone(local_zone)
        today = now_local.date()

        settings_obj = AttendanceSettings.objects.filter(is_active=True).order_by('-created_at').first()
        if not settings_obj:
            return Response({'error': 'Konfigurasi attendance tidak tersedia.'}, status=status.HTTP_400_BAD_REQUEST)
        if not settings_obj.consecutive_bonus_enabled:
            return Response({'error': 'Bonus beruntun tidak aktif.'}, status=status.HTTP_400_BAD_REQUEST)
        if not settings_obj.bonus_claim_separate_enabled:
            return Response({'error': 'Mode klaim bonus terpisah tidak aktif.'}, status=status.HTTP_400_BAD_REQUEST)

        last_log = AttendanceLog.objects.filter(user=user).order_by('-date', '-created_at').first()
        if not last_log or last_log.date != today:
            return Response({'error': 'Bonus hanya bisa diklaim setelah klaim attendance hari ini.'}, status=status.HTTP_400_BAD_REQUEST)

        streak = int(last_log.streak_count or 0)
        if streak <= 0:
            return Response({'error': 'Streak tidak valid.'}, status=status.HTTP_400_BAD_REQUEST)

        bonus_type = None
        amount = Decimal('0')
        cycle_days = None
        cycle_index = None

        if settings_obj.reward_type == 'daily':
            cycle_days = _get_daily_program_days(settings_obj)
            if streak != cycle_days:
                return Response({'error': f'Bonus hanya bisa diklaim saat mencapai hari terakhir siklus (Day {cycle_days}).'}, status=status.HTTP_400_BAD_REQUEST)
            cycle_index = 1
            bonus_type = 'cycle'
            amount = Decimal(settings_obj.bonus_7_days or 0)
            if amount <= 0:
                return Response({'error': 'Bonus siklus belum diset atau bernilai 0.'}, status=status.HTTP_400_BAD_REQUEST)
            if AttendanceBonusClaim.objects.filter(user=user, bonus_type='cycle', cycle_index=cycle_index).exists():
                return Response({'error': 'Bonus siklus untuk periode ini sudah diklaim.'}, status=status.HTTP_400_BAD_REQUEST)
        else:
            if streak == 7:
                bonus_type = 'streak_7'
                amount = Decimal(settings_obj.bonus_7_days or 0)
                if amount <= 0:
                    return Response({'error': 'Bonus 7 hari belum diset atau bernilai 0.'}, status=status.HTTP_400_BAD_REQUEST)
            elif streak == 30:
                bonus_type = 'streak_30'
                amount = Decimal(settings_obj.bonus_30_days or 0)
                if amount <= 0:
                    return Response({'error': 'Bonus 30 hari belum diset atau bernilai 0.'}, status=status.HTTP_400_BAD_REQUEST)
            else:
                return Response({'error': 'Belum mencapai milestone bonus (7/30 hari).'}, status=status.HTTP_400_BAD_REQUEST)

            if AttendanceBonusClaim.objects.filter(user=user, bonus_type=bonus_type).exists():
                return Response({'error': 'Bonus milestone ini sudah diklaim.'}, status=status.HTTP_400_BAD_REQUEST)

        balance_field = 'balance' if settings_obj.balance_source == 'balance' else 'balance_deposit'
        wallet_type = 'BALANCE' if balance_field == 'balance' else 'BALANCE_DEPOSIT'

        with transaction.atomic():
            from django.contrib.auth import get_user_model
            User = get_user_model()
            user_locked = User.objects.select_for_update().get(id=user.id)
            current_balance = getattr(user_locked, balance_field)
            setattr(user_locked, balance_field, current_balance + amount)
            user_locked.save(update_fields=[balance_field])

            try:
                with transaction.atomic():
                    AttendanceBonusClaim.objects.create(
                        user=user_locked,
                        bonus_type=bonus_type,
                        claimed_for_streak=streak,
                        cycle_index=cycle_index,
                        amount=amount
                    )
            except IntegrityError as e:
                if "attendance_bonus_claims_pkey" in str(e):
                    _sync_table_id_sequence("attendance_bonus_claims")
                    AttendanceBonusClaim.objects.create(
                        user=user_locked,
                        bonus_type=bonus_type,
                        claimed_for_streak=streak,
                        cycle_index=cycle_index,
                        amount=amount
                    )
                else:
                    raise

            trx_id = f'ATB-{timezone.now().strftime("%Y%m%d%H%M%S")}-{uuid.uuid4().hex[:6].upper()}'
            tx = Transaction.objects.create(
                user=user_locked,
                product=None,
                type='ATTENDANCE',
                amount=amount,
                description='Attendance bonus claim',
                status='COMPLETED',
                wallet_type=wallet_type,
                trx_id=trx_id
            )

        return Response({
            'message': 'Klaim bonus berhasil',
            'bonus_type': bonus_type,
            'claimed_amount': str(amount.quantize(Decimal('0.01'))),
            'streak': streak,
            'cycle_days': cycle_days,
            'cycle_index': cycle_index,
            'balance_type': settings_obj.balance_source,
            'balance_after': str(getattr(user_locked, balance_field)),
            'transaction_id': tx.trx_id
        })
