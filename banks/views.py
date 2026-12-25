from rest_framework.views import APIView
from rest_framework.response import Response
from rest_framework import status, permissions
from django.core.cache import cache
from django.db.models import Count, Max, Q, Sum
from drf_spectacular.utils import extend_schema, OpenApiResponse, OpenApiParameter
import hashlib

from .models import Bank, UserBank
from .serializers import BankSerializer, UserBankSerializer, UserBankListSerializer


BANKS_CACHE_TTL = 120  # detik; key fingerprint bikin cache "rilis" sendiri saat data berubah
# ponytail: TTL cuma jaring pengaman untuk perubahan yang tidak terlihat fingerprint
# (edit row via update()). Upgrade path: Redis + invalidasi sinyal.


def _banks_fingerprint():
    return Bank.objects.aggregate(
        c=Count('id'), mi=Max('id'), mu=Max('updated_at'),
        active=Count('id', filter=Q(is_active=True)),
        fee=Sum('withdrawal_fee'), fee_fixed=Sum('withdrawal_fee_fixed'),
    )


def _user_banks_fingerprint(user):
    return list(
        UserBank.objects.filter(user=user).order_by('id')
        .values_list('id', 'bank_id', 'account_name', 'account_number', 'phone', 'is_default', 'updated_at')
    )


class BanksListView(APIView):
    permission_classes = [permissions.AllowAny]
    throttle_scope = 'banks_list'

    @extend_schema(
        tags=["User API"],
        description="List bank aktif untuk keperluan withdraw",
        parameters=[
            OpenApiParameter(
                name="currency_code",
                type=str,
                required=False,
                description="Filter kategori currency bank (IDR/USD/EUR/SGD/MYR)",
            ),
            OpenApiParameter(
                name="category",
                type=str,
                required=False,
                description="Filter kategori bank/e-wallet (BANK/EWALLET)",
            )
        ],
        responses={200: OpenApiResponse(response=BankSerializer(many=True))},
    )
    def get(self, request):
        currency_code = (request.query_params.get("currency_code") or "").strip().upper()
        category = (request.query_params.get("category") or "").strip().upper()
        raw = '|'.join((currency_code, category, str(_banks_fingerprint())))
        cache_key = f'banks_list:{hashlib.md5(raw.encode()).hexdigest()}'
        cached = cache.get(cache_key)
        if cached is not None:
            return Response(cached)
        banks = Bank.objects.filter(is_active=True)
        if currency_code:
            banks = banks.filter(currency_code=currency_code)
        if category:
            banks = banks.filter(category=category)
        banks = banks.order_by('name')
        ser = BankSerializer(banks, many=True)
        payload = ser.data
        cache.set(cache_key, payload, BANKS_CACHE_TTL)
        return Response(payload)


class UserBankView(APIView):
    permission_classes = [permissions.IsAuthenticated]
    throttle_scope = 'banks_user'

    @extend_schema(
        tags=["User API"],
        description="List semua bank milik user saat ini",
        responses={200: OpenApiResponse(response=UserBankListSerializer(many=True))},
    )
    def get(self, request):
        raw = '|'.join((
            str(request.user.pk), str(_user_banks_fingerprint(request.user)), str(_banks_fingerprint()),
        ))
        cache_key = f'user_banks:{request.user.pk}:{hashlib.md5(raw.encode()).hexdigest()}'
        cached = cache.get(cache_key)
        if cached is not None:
            return Response(cached)
        user_banks = UserBank.objects.filter(user=request.user).select_related('bank').order_by('-is_default', 'created_at')
        ser = UserBankListSerializer(user_banks, many=True)
        payload = ser.data
        cache.set(cache_key, payload, BANKS_CACHE_TTL)
        return Response(payload)

    @extend_schema(
        tags=["User API"],
        description="Tambah bank milik user (dengan limit yang bisa dikonfigurasi)",
        request=UserBankSerializer,
        responses={
            201: OpenApiResponse(response=UserBankSerializer),
            400: OpenApiResponse(description="Validation errors")
        },
    )
    def post(self, request):
        ser = UserBankSerializer(data=request.data, context={'request': request})
        ser.is_valid(raise_exception=True)
        obj = ser.save()
        return Response(UserBankSerializer(obj).data, status=status.HTTP_201_CREATED)

    @extend_schema(
        tags=["User API"],
        description="Edit bank milik user berdasarkan ID",
        request=UserBankSerializer,
        responses={
            200: OpenApiResponse(response=UserBankSerializer),
            404: OpenApiResponse(description="Bank not found")
        },
    )
    def put(self, request):
        bank_id = request.data.get('id')
        if not bank_id:
            return Response({"detail": "ID bank diperlukan untuk update."}, status=status.HTTP_400_BAD_REQUEST)
        
        try:
            ub = UserBank.objects.get(id=bank_id, user=request.user)
        except UserBank.DoesNotExist:
            return Response({"detail": "Bank tidak ditemukan."}, status=status.HTTP_404_NOT_FOUND)
        
        ser = UserBankSerializer(ub, data=request.data, partial=True, context={'request': request})
        ser.is_valid(raise_exception=True)
        obj = ser.save()
        return Response(UserBankSerializer(obj).data)


class UserBankDetailView(APIView):
    """View untuk operasi pada bank spesifik"""
    permission_classes = [permissions.IsAuthenticated]
    throttle_scope = 'banks_user'

    @extend_schema(
        tags=["User API"],
        description="Hapus bank milik user",
        responses={
            204: OpenApiResponse(description="Bank berhasil dihapus"),
            404: OpenApiResponse(description="Bank not found"),
            400: OpenApiResponse(description="Cannot delete default bank")
        },
    )
    def delete(self, request, pk):
        try:
            ub = UserBank.objects.get(id=pk, user=request.user)
        except UserBank.DoesNotExist:
            return Response({"detail": "Bank tidak ditemukan."}, status=status.HTTP_404_NOT_FOUND)
        
        # Tidak boleh hapus bank default jika masih ada bank lain
        if ub.is_default and UserBank.objects.filter(user=request.user).count() > 1:
            return Response(
                {"detail": "Tidak bisa hapus bank default. Set bank lain sebagai default terlebih dahulu."}, 
                status=status.HTTP_400_BAD_REQUEST
            )
        
        ub.delete()
        return Response(status=status.HTTP_204_NO_CONTENT)

    @extend_schema(
        tags=["User API"],
        description="Set bank sebagai default",
        responses={
            200: OpenApiResponse(response=UserBankSerializer),
            404: OpenApiResponse(description="Bank not found")
        },
    )
    def patch(self, request, pk):
        try:
            ub = UserBank.objects.get(id=pk, user=request.user)
        except UserBank.DoesNotExist:
            return Response({"detail": "Bank tidak ditemukan."}, status=status.HTTP_404_NOT_FOUND)
        
        # Unset default lainnya
        UserBank.objects.filter(user=request.user, is_default=True).update(is_default=False)
        
        # Set sebagai default
        ub.is_default = True
        ub.save()
        
        return Response(UserBankSerializer(ub).data)
