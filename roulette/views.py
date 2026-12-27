from rest_framework.views import APIView
from rest_framework.response import Response
from rest_framework import status, permissions
from django.core.cache import cache
from django.db.models import Count, Max, Sum
from drf_spectacular.utils import extend_schema, OpenApiResponse
import hashlib

from .models import RoulettePrize, RouletteTicketWallet, RouletteTicketLedger, RouletteSpin, RouletteRedemption
from .serializers import (
    RouletteStatusResponseSerializer,
    RouletteSpinResponseSerializer,
    RoulettePrizeSerializer,
    RouletteEarnMethodsResponseSerializer,
    RoulettePointsResponseSerializer,
    RouletteRedeemPrizeSerializer,
    RouletteRedeemCatalogResponseSerializer,
    RouletteRedeemRequestSerializer,
    RouletteRedeemResponseSerializer,
)
from .services import get_settings, get_points_summary, spin, redeem_prize


USER_TAG = "User API"

ROULETTE_STATUS_CACHE_TTL = 120  # detik; key fingerprint bikin cache "rilis" sendiri saat data berubah
# ponytail: TTL cuma jaring pengaman untuk perubahan yang tidak terlihat fingerprint
# (edit gambar hadiah tanpa simpan row). Upgrade path: Redis + invalidasi sinyal.


def _roulette_settings_sig(settings_obj):
    if not settings_obj:
        return None
    return (
        settings_obj.pk, settings_obj.is_active, settings_obj.ticket_cost,
        settings_obj.grant_tickets_from_level1_purchase, settings_obj.tickets_per_level1_purchase,
        settings_obj.grant_tickets_from_self_deposit, settings_obj.tickets_per_completed_deposit,
        settings_obj.min_deposit_amount_for_tickets, settings_obj.deposit_ticket_multiple_amount,
        settings_obj.updated_at,
    )


def _roulette_status_cache_key(user):
    settings_obj = get_settings()
    settings_sig = _roulette_settings_sig(settings_obj)
    prizes_fp = RoulettePrize.objects.filter(is_active=True).aggregate(
        c=Count('id'), mi=Max('id'), mu=Max('updated_at'), w=Sum('weight'))
    wallet_sig = RouletteTicketWallet.objects.filter(user=user).values_list('balance', 'updated_at').first()
    raw = '|'.join((
        str(user.pk), str(getattr(user, 'phone', '')),
        str(settings_sig), str(prizes_fp), str(wallet_sig),
    ))
    return f'roulette_status:{user.pk}:{hashlib.md5(raw.encode()).hexdigest()}'


class RouletteStatusView(APIView):
    permission_classes = [permissions.IsAuthenticated]

    @extend_schema(
        tags=[USER_TAG],
        summary="Roulette status",
        responses={200: OpenApiResponse(response=RouletteStatusResponseSerializer)},
    )
    def get(self, request):
        cache_key = _roulette_status_cache_key(request.user)
        cached = cache.get(cache_key)
        if cached is not None:
            return Response(cached)

        settings_obj = get_settings()
        is_active = bool(settings_obj and settings_obj.is_active)
        ticket_cost = int(getattr(settings_obj, "ticket_cost", 1) or 1)

        wallet = RouletteTicketWallet.objects.filter(user=request.user).first()
        tickets = int(getattr(wallet, "balance", 0) or 0)

        prizes_qs = RoulettePrize.objects.filter(is_active=True).order_by("sort_order", "id")
        prizes = list(prizes_qs)
        total_weight = sum(int(p.weight or 0) for p in prizes if int(p.weight or 0) > 0)
        ser_prizes = RoulettePrizeSerializer(prizes, many=True, context={"total_weight": total_weight})

        payload = {
            "is_active": is_active,
            "ticket_cost": ticket_cost,
            "tickets": tickets,
            "prizes": ser_prizes.data,
        }
        cache.set(cache_key, payload, ROULETTE_STATUS_CACHE_TTL)
        return Response(payload)


class RoulettePointsView(APIView):
    """Informasi total poin/tiket roulette user: saldo, akumulasi masuk/keluar, dan breakdown sumbernya."""

    permission_classes = [permissions.IsAuthenticated]

    @extend_schema(
        tags=[USER_TAG],
        summary="Roulette points summary",
        responses={200: OpenApiResponse(response=RoulettePointsResponseSerializer)},
    )
    def get(self, request):
        cache_key = _roulette_points_cache_key(request.user)
        cached = cache.get(cache_key)
        if cached is not None:
            return Response(cached)
        payload = get_points_summary(request.user)
        cache.set(cache_key, payload, ROULETTE_STATUS_CACHE_TTL)
        return Response(payload)


def _roulette_points_cache_key(user):
    wallet_sig = RouletteTicketWallet.objects.filter(user=user).values_list('balance', 'updated_at').first()
    ledger = RouletteTicketLedger.objects.filter(user=user).aggregate(c=Count('id'), mi=Max('id'), s=Sum('delta'))
    spins = RouletteSpin.objects.filter(user=user).aggregate(c=Count('id'), mi=Max('id'))
    redeems = RouletteRedemption.objects.filter(user=user).aggregate(c=Count('id'), mi=Max('id'))
    raw = '|'.join((
        str(user.pk), str(wallet_sig), str(ledger), str(spins), str(redeems),
        str(_roulette_settings_sig(get_settings())),
    ))
    return f'roulette_points:{user.pk}:{hashlib.md5(raw.encode()).hexdigest()}'


class RouletteSpinView(APIView):
    permission_classes = [permissions.IsAuthenticated]

    @extend_schema(
        tags=[USER_TAG],
        summary="Spin roulette",
        request=None,
        responses={
            200: OpenApiResponse(response=RouletteSpinResponseSerializer),
            400: OpenApiResponse(description="Cannot spin"),
        },
    )
    def post(self, request):
        try:
            res = spin(request.user)
        except Exception as e:
            return Response({"error": str(e)}, status=status.HTTP_400_BAD_REQUEST)

        prize = res.get("prize")
        return Response(
            {
                "message": "Spin berhasil",
                "tickets_before": res.get("tickets_before"),
                "tickets_after": res.get("tickets_after"),
                "prize_id": prize.id if prize else None,
                "prize_name": prize.name if prize else None,
                "prize_type": res.get("prize_type"),
                "prize_amount": res.get("prize_amount"),
                "transaction_id": res.get("transaction_id"),
            }
        )


class RouletteEarnMethodsView(APIView):
    permission_classes = [permissions.IsAuthenticated]

    @extend_schema(
        tags=[USER_TAG],
        summary="Roulette earn methods",
        responses={200: OpenApiResponse(response=RouletteEarnMethodsResponseSerializer)},
    )
    def get(self, request):
        settings_obj = get_settings()
        cache_key = f'roulette_earn_methods:{hashlib.md5(str(_roulette_settings_sig(settings_obj)).encode()).hexdigest()}'
        cached = cache.get(cache_key)
        if cached is not None:
            return Response(cached)
        is_active = bool(settings_obj and settings_obj.is_active)
        payload = {
            "is_active": is_active,
                "grant_tickets_from_level1_purchase": bool(
                    getattr(settings_obj, "grant_tickets_from_level1_purchase", True)
                )
                if settings_obj
                else False,
                "tickets_per_level1_purchase": int(
                    getattr(settings_obj, "tickets_per_level1_purchase", 0) or 0
                )
                if settings_obj
                else 0,
                "grant_tickets_from_self_deposit": bool(
                    getattr(settings_obj, "grant_tickets_from_self_deposit", False)
                )
                if settings_obj
                else False,
                "tickets_per_completed_deposit": int(
                    getattr(settings_obj, "tickets_per_completed_deposit", 0) or 0
                )
                if settings_obj
                else 0,
                "min_deposit_amount_for_tickets": str(
                    getattr(settings_obj, "min_deposit_amount_for_tickets", 0) or 0
                )
                if settings_obj
                else "0",
                "deposit_ticket_multiple_amount": str(
                    getattr(settings_obj, "deposit_ticket_multiple_amount", 0) or 0
                )
                if settings_obj
                else "0",
                "ticket_cost": int(getattr(settings_obj, "ticket_cost", 1) or 1)
                if settings_obj
                else 1,
        }
        cache.set(cache_key, payload, ROULETTE_STATUS_CACHE_TTL)
        return Response(payload)


class RouletteRedeemView(APIView):
    """Tukar poin/tiket roulette langsung ke hadiah (tanpa spin)."""

    permission_classes = [permissions.IsAuthenticated]

    @extend_schema(
        tags=[USER_TAG],
        summary="Redeem prize catalog",
        description=(
            "Daftar hadiah yang bisa ditukar pakai poin/tiket roulette — hanya hadiah aktif "
            "dengan points_cost > 0. Endpoint ini KHUSUS redeem, terpisah dari katalog spin "
            "roulette di /api/roulette/status/."
        ),
        responses={200: OpenApiResponse(response=RouletteRedeemCatalogResponseSerializer)},
    )
    def get(self, request):
        settings_obj = get_settings()
        prizes_fp = RoulettePrize.objects.filter(is_active=True, points_cost__gt=0).aggregate(
            c=Count('id'), mi=Max('id'), mu=Max('updated_at'), pc=Sum('points_cost'))
        wallet_sig = RouletteTicketWallet.objects.filter(user=request.user).values_list('balance', 'updated_at').first()
        raw = '|'.join((
            str(request.user.pk), str(_roulette_settings_sig(settings_obj)), str(prizes_fp), str(wallet_sig),
        ))
        cache_key = f'roulette_redeem_catalog:{request.user.pk}:{hashlib.md5(raw.encode()).hexdigest()}'
        cached = cache.get(cache_key)
        if cached is not None:
            return Response(cached)
        is_active = bool(settings_obj and settings_obj.is_active)

        wallet = RouletteTicketWallet.objects.filter(user=request.user).first()
        tickets = int(getattr(wallet, "balance", 0) or 0)

        prizes = list(
            RoulettePrize.objects.filter(is_active=True, points_cost__gt=0).order_by("points_cost", "sort_order", "id")
        )
        ser_prizes = RouletteRedeemPrizeSerializer(prizes, many=True)

        payload = {
            "is_active": is_active,
            "tickets": tickets,
            "prizes": ser_prizes.data,
        }
        cache.set(cache_key, payload, ROULETTE_STATUS_CACHE_TTL)
        return Response(payload)

    @extend_schema(
        tags=[USER_TAG],
        summary="Redeem roulette prize with points",
        description=(
            "Tukar poin/tiket roulette langsung ke hadiah pilihan dari katalog (tanpa spin). "
            "Hadiah harus punya points_cost > 0 (diatur admin). Hadiah berupa saldo "
            "(BALANCE/BALANCE_DEPOSIT) langsung dikreditkan; hadiah fisik (barang) tercatat "
            "di admin untuk diproses."
        ),
        request=RouletteRedeemRequestSerializer,
        responses={
            200: OpenApiResponse(response=RouletteRedeemResponseSerializer),
            400: OpenApiResponse(description="Cannot redeem (poin kurang, hadiah tidak bisa ditukar, roulette nonaktif)"),
            404: OpenApiResponse(description="Hadiah tidak ditemukan"),
        },
    )
    def post(self, request):
        serializer = RouletteRedeemRequestSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)

        prize = RoulettePrize.objects.filter(id=serializer.validated_data["prize_id"]).first()
        if not prize:
            return Response({"error": "Hadiah tidak ditemukan."}, status=status.HTTP_404_NOT_FOUND)

        try:
            res = redeem_prize(request.user, prize)
        except Exception as e:
            return Response({"error": str(e)}, status=status.HTTP_400_BAD_REQUEST)

        prize_obj = res.get("prize")
        return Response(
            {
                "message": "Hadiah berhasil ditukar",
                "tickets_before": res.get("tickets_before"),
                "tickets_after": res.get("tickets_after"),
                "prize_id": prize_obj.id if prize_obj else None,
                "prize_name": prize_obj.name if prize_obj else None,
                "prize_type": res.get("prize_type"),
                "prize_amount": res.get("prize_amount"),
                "points_spent": res.get("points_spent"),
                "transaction_id": res.get("transaction_id"),
                "redemption_id": res.get("redemption_id"),
            }
        )
