from decimal import Decimal
from datetime import timedelta
import hashlib
from django.db import transaction
from django.core.cache import cache
from django.db.models import Count, Max, Q, Sum
from django.utils import timezone
from rest_framework.views import APIView
from rest_framework.response import Response
from rest_framework import status, permissions
from drf_spectacular.utils import extend_schema, OpenApiResponse

from .models import Mission, MissionUserState
from .serializers import (
    MissionSerializer,
    ClaimMissionSerializer,
    MissionListResponseSerializer,
    ClaimMissionResponseSerializer,
)
from .utils import compute_mission_progress, _get_period_bounds
from products.models import Transaction, Investment
from accounts.models import User
from accounts.utils import update_user_rank
from deposits.models import Deposit
from withdrawal.models import Withdrawal


MISSIONS_LIST_CACHE_TTL = 120  # detik; key fingerprint bikin cache "rilis" sendiri saat data berubah
# ponytail: TTL cuma jaring pengaman untuk perubahan yang tidak terlihat fingerprint
# (edit row lama via update() / batas periode time-limited di tengah hari).
# Upgrade path: Redis + invalidasi event-driven.


def _missions_list_cache_key(user):
    today = timezone.now().date()
    missions = list(
        Mission.objects.filter(is_active=True).order_by('id').values_list(
            'id', 'is_repeatable', 'type', 'requirement', 'reward', 'reward_balance_type',
            'referral_levels', 'is_time_limited', 'time_period_days', 'updated_at',
        )
    )
    states = list(
        MissionUserState.objects.filter(user=user).order_by('mission_id').values_list(
            'mission_id', 'claimed_count', 'last_claimed_at', 'period_start', 'updated_at',
        )
    )
    level_sig = []
    ids = []
    current = [user.pk]
    for _ in range(3):
        members = list(
            User.objects.filter(referral_by_id__in=current).order_by('id').values_list('id', 'date_joined')
        )
        current = [m[0] for m in members]
        ids.extend(current)
        level_sig.append(members)
        if not current:
            break

    own_tx = list(
        Transaction.objects.filter(user=user, type__in=['INVESTMENTS', 'INTEREST'])
        .values('type', 'status').annotate(c=Count('id'), s=Sum('amount'), mi=Max('id'))
        .order_by('type', 'status')
    )
    own_dep = Deposit.objects.filter(user=user, status='COMPLETED').aggregate(
        c=Count('id'), s=Sum('amount'), mi=Max('id'), mu=Max('updated_at'))
    own_wd = Withdrawal.objects.filter(user=user, status='COMPLETED').aggregate(
        c=Count('id'), mi=Max('id'), mu=Max('updated_at'))
    if ids:
        team_inv = list(
            Investment.objects.filter(user_id__in=ids)
            .values('status').annotate(c=Count('id'), mi=Max('id'), mu=Max('updated_at'))
            .order_by('status')
        )
        team_inv_active = Investment.objects.filter(
            user_id__in=ids, status='ACTIVE', product__qualify_as_active_investment=True,
        ).aggregate(c=Count('id'), mi=Max('id'), mu=Max('updated_at'))
        team_dep = Deposit.objects.filter(user_id__in=ids, status='COMPLETED').aggregate(
            c=Count('id'), s=Sum('amount'), mi=Max('id'), mu=Max('updated_at'))
        team_int = Transaction.objects.filter(user_id__in=ids, type='INTEREST').aggregate(
            c=Count('id'), mi=Max('id'))
    else:
        team_inv = team_inv_active = team_dep = team_int = None

    raw = '|'.join((
        str(user.pk), str(today), str(missions), str(states), str(level_sig),
        str(own_tx), str(own_dep), str(own_wd),
        str(team_inv), str(team_inv_active), str(team_dep), str(team_int),
    ))
    return f'missions_list:{user.pk}:{hashlib.md5(raw.encode()).hexdigest()}'


class MissionListView(APIView):
    permission_classes = [permissions.IsAuthenticated]

    @extend_schema(
        tags=["User API"],
        description="List active missions with user-specific progress and claimability",
        responses={200: OpenApiResponse(response=MissionListResponseSerializer)},
    )
    def get(self, request):
        cache_key = _missions_list_cache_key(request.user)
        cached = cache.get(cache_key)
        if cached is not None:
            return Response(cached)
        missions = Mission.objects.filter(is_active=True)
        states = MissionUserState.objects.filter(user=request.user, mission__in=missions)
        state_map = {s.mission_id: s for s in states}
        groups = {}
        mission_by_id = {m.id: m for m in missions}
        
        # First pass: check and reset periods if needed
        for mission in missions:
            if mission.is_time_limited and mission.time_period_days:
                state = state_map.get(mission.id)
                if state:
                    # Use _get_period_bounds to check if period is expired
                    current_start, current_end = _get_period_bounds(mission, state, request.user)
                    if current_start != state.period_start:
                        # New period started, reset claimed count
                        state.claimed_count = 0
                        state.period_start = current_start
                        state.save()
                        state_map[mission.id] = state
        
        for m in missions:
            lvls = [lvl for lvl in (m.referral_levels or []) if lvl in [1, 2, 3]]
            key = (m.type, tuple(lvls) if lvls else ('default',))
            groups.setdefault(key, []).append(m.id)
        progress_map = {}
        deposit_totals_map = {}
        for key, ids in groups.items():
            try:
                sample = mission_by_id.get(ids[0])
                if sample:
                    state = state_map.get(sample.id)
                    val = compute_mission_progress(sample, request.user, state)
                else:
                    val = 0
            except Exception:
                val = 0
            for mid in ids:
                progress_map[mid] = val
            try:
                if sample and sample.type == 'deposit':
                    lvls = [lvl for lvl in (sample.referral_levels or []) if lvl in [1, 2, 3]] or [1]
                    # Compute decimal sum for downline deposits
                    downline_ids = []
                    current_level = [request.user]
                    for lvl in range(1, max(lvls or [0]) + 1):
                        if not current_level:
                            break
                        # Bulk fetch next level users to avoid N+1
                        next_level = list(User.objects.filter(referral_by__in=current_level))
                        if lvl in lvls:
                            downline_ids.extend([d.id for d in next_level])
                        current_level = next_level
                    agg2 = Deposit.objects.filter(user_id__in=downline_ids, status='COMPLETED').aggregate(total=Sum('amount'))
                    dec_total = agg2.get('total') or 0
                    for mid in ids:
                        deposit_totals_map[mid] = dec_total
            except Exception:
                for mid in ids:
                    deposit_totals_map[mid] = 0
        dep_total = None
        try:
            agg = Deposit.objects.filter(user_id=request.user.id, status='COMPLETED').aggregate(total=Sum('amount'))
            dep_total = agg.get('total') or 0
        except Exception:
            dep_total = 0
        ser = MissionSerializer(
            missions,
            many=True,
            context={
                'request': request,
                'state_map': state_map,
                'progress_map': progress_map,
                'deposit_self_total': dep_total,
                'deposit_totals_map': deposit_totals_map,
            }
        )
        payload = {'count': len(ser.data), 'results': ser.data}
        # State period bisa saja baru di-reset di atas; hitung ulang key sebelum simpan.
        cache_key = _missions_list_cache_key(request.user)
        cache.set(cache_key, payload, MISSIONS_LIST_CACHE_TTL)
        return Response(payload)


class ClaimMissionView(APIView):
    permission_classes = [permissions.IsAuthenticated]
    throttle_scope = 'missions_claim'

    @extend_schema(
        tags=["User API"],
        description="Claim mission reward for the authenticated user",
        request=ClaimMissionSerializer,
        responses={
            200: OpenApiResponse(response=ClaimMissionResponseSerializer),
            400: OpenApiResponse(description='Requirements not met or already claimed'),
            404: OpenApiResponse(description='Mission not found or inactive'),
        },
    )
    @transaction.atomic
    def post(self, request):
        serializer = ClaimMissionSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)

        mission_id = serializer.validated_data['mission_id']
        times = serializer.validated_data.get('times', 1)

        mission = Mission.objects.filter(id=mission_id, is_active=True).first()
        if not mission:
            return Response({'error': 'Mission not found or inactive'}, status=status.HTTP_404_NOT_FOUND)

        user = request.user
        state, _ = MissionUserState.objects.get_or_create(user=user, mission=mission)
        
        # Check and reset period if needed
        if mission.is_time_limited and mission.time_period_days:
            current_start, current_end = _get_period_bounds(mission, state, user)
            if current_start != state.period_start:
                # New period started, reset claimed count
                state.claimed_count = 0
                state.period_start = current_start
                state.save()
        
        progress = compute_mission_progress(mission, user, state)
        claimed = state.claimed_count
        available = (progress // mission.requirement) - claimed

        if available <= 0:
            return Response({'error': 'Requirements not met or already claimed'}, status=status.HTTP_400_BAD_REQUEST)

        if not mission.is_repeatable:
            # Only allow 1 claim for non-repeatable missions
            times = 1
            if claimed >= 1:
                return Response({'error': 'Mission already claimed'}, status=status.HTTP_400_BAD_REQUEST)
        else:
            # Clamp times to available
            times = min(times, available)

        reward_total = Decimal(str(mission.reward)) * times
        balance_field = 'balance' if mission.reward_balance_type == 'balance' else 'balance_deposit'

        with transaction.atomic():
            # Credit user
            current_balance = getattr(user, balance_field)
            setattr(user, balance_field, current_balance + reward_total)
            user.save()

            # Create transaction record
            trx = Transaction.objects.create(
                user=user,
                product=None,
                type='MISSIONS',
                amount=reward_total,
                description=f'Mission reward: {mission.description} (x{times})',
                status='COMPLETED',
                wallet_type=balance_field.upper(),
                trx_id=f'MSN-{timezone.now().strftime("%Y%m%d%H%M%S")}-{user.id}-{mission.id}'
            )

            # Update state
            state.claimed_count = claimed + times
            state.last_claimed_at = timezone.now()
            state.save()

        # Setelah update claimed_count dan transaksi reward, evaluasi rank user
        try:
            update_user_rank(user)
        except Exception:
            # Jangan gagalkan klaim misi hanya karena gagal evaluasi rank
            pass
        return Response({
            'message': 'Mission claimed successfully',
            'mission_id': mission.id,
            'times_claimed': times,
            'reward_amount': str(reward_total),
            'wallet_type': balance_field,
            'transaction_id': trx.trx_id,
            'new_balance': str(getattr(user, balance_field)),
        }, status=status.HTTP_200_OK)
