"""API views for enrolling a user's TOTP authenticator."""
from django.utils import timezone
from django.utils.decorators import method_decorator
from django.views.decorators.csrf import csrf_exempt
from rest_framework import status
from rest_framework.permissions import IsAuthenticated
from rest_framework.response import Response
from rest_framework.views import APIView

from .totp import (
    ISSUER,
    build_otpauth_uri,
    build_qr_data_uri,
    format_secret,
    generate_totp_secret,
    verify_totp,
)

AUTHENTICATOR_METHOD = 'totp'


def _authenticator_status(user):
    method = user.two_factor_method or (AUTHENTICATOR_METHOD if user.two_factor_enabled else '')
    return {
        'enabled': bool(user.two_factor_enabled),
        'method': method,
        'bound_at': user.two_factor_bound_at.isoformat() if user.two_factor_bound_at else None,
    }


@method_decorator(csrf_exempt, name='dispatch')
class AuthenticatorStatusView(APIView):
    permission_classes = (IsAuthenticated,)

    def get(self, request):
        return Response(_authenticator_status(request.user), status=status.HTTP_200_OK)


@method_decorator(csrf_exempt, name='dispatch')
class AuthenticatorSetupView(APIView):
    permission_classes = (IsAuthenticated,)

    def post(self, request):
        user = request.user
        if user.two_factor_enabled:
            return Response(
                {'detail': 'Authenticator sudah terhubung dengan akun ini.'},
                status=status.HTTP_400_BAD_REQUEST,
            )

        secret = generate_totp_secret()
        user.totp_pending_secret = secret
        user.save(update_fields=['totp_pending_secret'])

        account = user.email or user.phone or user.username or str(user.pk)
        otpauth_uri = build_otpauth_uri(secret, account, issuer=ISSUER)
        try:
            qr_data_uri = build_qr_data_uri(otpauth_uri)
        except Exception:
            qr_data_uri = ''

        return Response(
            {
                'secret': secret,
                'secret_formatted': format_secret(secret),
                'otpauth_uri': otpauth_uri,
                'qr_data_uri': qr_data_uri,
                'issuer': ISSUER,
                'account': account,
            },
            status=status.HTTP_200_OK,
        )


@method_decorator(csrf_exempt, name='dispatch')
class AuthenticatorVerifyView(APIView):
    permission_classes = (IsAuthenticated,)

    def post(self, request):
        user = request.user
        if user.two_factor_enabled:
            return Response(
                {'detail': 'Authenticator sudah terhubung dengan akun ini.'},
                status=status.HTTP_400_BAD_REQUEST,
            )

        pending_secret = (user.totp_pending_secret or '').strip()
        if not pending_secret:
            return Response(
                {'detail': 'Sesi pemasangan sudah berakhir. Muat ulang halaman lalu coba lagi.'},
                status=status.HTTP_400_BAD_REQUEST,
            )

        code = str(request.data.get('code') or '').strip()
        if not verify_totp(pending_secret, code):
            return Response(
                {'detail': 'Kode authenticator tidak valid atau sudah kedaluwarsa.'},
                status=status.HTTP_400_BAD_REQUEST,
            )

        now = timezone.now()
        user.totp_secret = pending_secret
        user.totp_pending_secret = ''
        user.two_factor_enabled = True
        user.two_factor_method = AUTHENTICATOR_METHOD
        user.two_factor_bound_at = now
        user.save(
            update_fields=[
                'totp_secret',
                'totp_pending_secret',
                'two_factor_enabled',
                'two_factor_method',
                'two_factor_bound_at',
            ]
        )

        payload = _authenticator_status(user)
        payload['detail'] = 'Authenticator berhasil dihubungkan.'
        return Response(payload, status=status.HTTP_200_OK)
