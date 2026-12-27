import hashlib
import hmac
import json
from decimal import Decimal
from unittest.mock import patch

from django.contrib.auth import get_user_model
from django.test import TestCase, SimpleTestCase, override_settings
from rest_framework import status
from rest_framework.test import APIClient

from banks.models import Bank, UserBank
from deposits.integrations.erbaopay import (
    build_headers,
    build_signature,
    verify_callback_signature,
)
from deposits.models import Deposit, GatewaySettings
from products.models import Transaction
from withdrawal.models import ErbaopayWithdrawal, Withdrawal, WithdrawalSettings

SECRET = "test-erbaopay-secret"
PAYOUT_SECRET = "test-erbaopay-payout-secret"


def _signed_headers(path, raw_body, secret=SECRET, ts="1760000000000", nonce="abcdef0123456789"):
    sign = build_signature(secret, ts, nonce, "POST", path, raw_body)
    return {"HTTP_X_CLIENT_TIME": ts, "HTTP_X_CLIENT_NONCE": nonce, "HTTP_X_CLIENT_SIGN": sign}


class ErbaopaySignatureTest(SimpleTestCase):
    def test_headers_follow_documented_formula(self):
        body = '{"amount":50000,"reference":"DER1"}'
        headers = build_headers("ak_test", "MCH-001", SECRET, "POST", "/gateway/v2/payin",
                                body, timestamp="1762931200000", nonce="0000000000000001")
        self.assertEqual(headers["X-Client-Key"], "ak_test")
        self.assertEqual(headers["X-Client-Merchant"], "MCH-001")
        self.assertEqual(headers["X-Client-Time"], "1762931200000")
        self.assertEqual(headers["X-Client-Nonce"], "0000000000000001")
        message = ".".join([
            "1762931200000", "0000000000000001", "POST", "/gateway/v2/payin",
            hashlib.sha256(body.encode("utf-8")).hexdigest(),
        ])
        expected = hmac.new(SECRET.encode("utf-8"), message.encode("utf-8"), hashlib.sha512).hexdigest()
        self.assertEqual(headers["X-Client-Sign"], expected)
        self.assertEqual(len(headers["X-Client-Sign"]), 128)

    def test_verify_callback_signature(self):
        self.assertTrue(verify_callback_signature(
            SECRET, "1760000000000", "nonce1", "POST", "/cb", "{}",
            build_signature(SECRET, "1760000000000", "nonce1", "POST", "/cb", "{}"),
        ))
        self.assertFalse(verify_callback_signature(
            "wrong", "1760000000000", "nonce1", "POST", "/cb", "{}",
            build_signature(SECRET, "1760000000000", "nonce1", "POST", "/cb", "{}"),
        ))
        self.assertFalse(verify_callback_signature("", "1760000000000", "nonce1", "POST", "/cb", "{}", "abc"))


@override_settings(BYPASS_DOMAIN_IP_SECURITY=True)
class ErbaopayDepositTest(TestCase):
    def setUp(self):
        self.client = APIClient()
        User = get_user_model()
        self.user = User.objects.create(
            username="erbaouser", phone="08123450311", email="erbao@example.com",
            full_name="Erbao User", balance=0,
        )
        self.client.force_authenticate(user=self.user)
        self.gs = GatewaySettings.objects.create(
            default_wallet_type="BALANCE",
            app_domain="app.test",
            erbaopay_enabled=True,
            erbaopay_api_key="ak_test",
            erbaopay_merchant_code="MCH-001",
            erbaopay_secret_key=SECRET,
        )

    def test_initiate_builds_payload_and_records_deposit(self):
        fake = {"success": True, "code": "0000", "message": "ok", "data": {
            "ref_id": "EO1", "status": "pending", "amount": 50000, "method": "QRIS",
            "payload": "000201...", "payload_type": "QR_CODE", "url": "https://pay.test/eo1",
        }}
        with patch("deposits.views.erbaopay_post_json", return_value=(fake, 200)) as mocked:
            resp = self.client.post("/api/deposits/erbaopay/initiate/",
                                    {"amount": 50000, "method": "qris"}, format="json")
        self.assertEqual(resp.status_code, status.HTTP_200_OK)
        args = mocked.call_args.args
        self.assertEqual(args[1], "MCH-001")  # merchant_code
        self.assertEqual(args[3], "/gateway/v2/payin")
        payload = args[4]
        self.assertEqual(payload["amount"], 50000)
        self.assertIsInstance(payload["amount"], int)
        self.assertEqual(payload["method"], "QRIS")
        self.assertEqual(payload["customer_phone"], "08123450311")
        self.assertEqual(payload["webhook_url"], "https://app.test/api/deposits/erbaopay/callback/")
        dep = Deposit.objects.get(order_num=resp.data["order_num"])
        self.assertEqual(payload["reference"], dep.order_num)
        self.assertEqual(dep.gateway, "ERBAOPAY")
        self.assertEqual(dep.payment_url, "https://pay.test/eo1")
        self.assertEqual(resp.data["ref_id"], "EO1")
        self.assertEqual(resp.data["url"], "https://pay.test/eo1")

    def test_initiate_marks_failed_when_provider_errors(self):
        fake = {"success": False, "code": "E-4001", "message": "Amount out of range"}
        with patch("deposits.views.erbaopay_post_json", return_value=(fake, 400)):
            resp = self.client.post("/api/deposits/erbaopay/initiate/", {"amount": 5000}, format="json")
        self.assertEqual(resp.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertEqual(resp.data["code"], "E-4001")
        dep = Deposit.objects.latest("id")
        self.assertEqual(dep.status, "FAILED")

    def test_callback_credits_balance_only_with_valid_signature(self):
        trx = Transaction.objects.create(
            user=self.user, type="DEPOSIT", amount=Decimal("50000"), currency_code="IDR",
            status="PENDING", wallet_type="BALANCE", trx_id="DER261226TEST0001",
        )
        dep = Deposit.objects.create(
            user=self.user, gateway="ERBAOPAY", order_num="DER261226TEST0001",
            amount=Decimal("50000"), amount_currency_code="IDR", wallet_type="BALANCE",
            status="PENDING", transaction=trx,
        )
        path = "/api/deposits/erbaopay/callback/"
        body = json.dumps({"event": "payment", "timestamp": "1760000000000", "data": {
            "ref_id": "EO1", "reference": dep.order_num, "status_code": "00",
            "amount": 50000, "status": "paid",
        }}, separators=(",", ":"))

        resp = self.client.post(path, data=body, content_type="application/json",
                                **_signed_headers(path, body, secret="wrong"))
        self.assertEqual(resp.status_code, 200)
        dep.refresh_from_db()
        self.assertEqual(dep.status, "PENDING")
        self.assertFalse(dep.callback_payload["_sign_valid"])

        resp = self.client.post(path, data=body, content_type="application/json",
                                **_signed_headers(path, body))
        self.assertEqual(resp.status_code, 200)
        trx.refresh_from_db()
        dep.refresh_from_db()
        self.user.refresh_from_db()
        self.assertEqual(trx.status, "COMPLETED")
        self.assertEqual(dep.status, "COMPLETED")
        self.assertEqual(self.user.balance, Decimal("50000"))


@override_settings(BYPASS_DOMAIN_IP_SECURITY=True)
class ErbaopayPayoutTest(TestCase):
    def setUp(self):
        self.client = APIClient()
        User = get_user_model()
        self.user = User.objects.create(username="erbaopayout", phone="08123450312", email="erbaopayout@example.com", balance=0)
        self.admin = User.objects.create(username="erbaoadmin", phone="08123450313", email="erbaoadmin@example.com", is_staff=True)
        self.client.force_authenticate(user=self.admin)
        WithdrawalSettings.objects.create(
            is_active=True, app_domain="app.test",
            erbaopay_payout_enabled=True,
            erbaopay_payout_api_key="ak_test",
            erbaopay_payout_merchant_code="MCH-001",
            erbaopay_payout_secret_key=PAYOUT_SECRET,
        )

    def _withdrawal(self, bank_code):
        bank = Bank.objects.create(
            code=bank_code, name=bank_code, min_withdrawal=0, max_withdrawal=0,
            withdrawal_fee=0, withdrawal_fee_fixed=0,
        )
        user_bank = UserBank.objects.create(
            user=self.user, bank=bank, account_name="Erbao User",
            account_number="1234567890", is_default=True,
        )
        trx = Transaction.objects.create(
            user=self.user, type="WITHDRAW", amount=Decimal("50000"), currency_code="IDR",
            status="PENDING", wallet_type="BALANCE", trx_id=f"WD-EO-{bank_code}",
        )
        return Withdrawal.objects.create(
            user=self.user, bank_account=user_bank, amount=Decimal("50000"),
            fee=0, net_amount=Decimal("50000"), status="PENDING", transaction=trx,
        )

    def test_unsupported_bank_rejected(self):
        wd = self._withdrawal("999")
        resp = self.client.post(f"/api/withdrawals/erbaopay/initiate/{wd.pk}/", {}, format="json")
        self.assertEqual(resp.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertIn("belum didukung", resp.data["detail"])

    def test_initiate_sends_payload_and_sets_processing(self):
        wd = self._withdrawal("014")
        fake = {"success": True, "code": "0000", "message": "ok", "data": {"ref_id": "PO1", "status": "processing"}}
        with patch("withdrawal.views.erbaopay_post_json", return_value=(fake, 200)) as mocked:
            resp = self.client.post(f"/api/withdrawals/erbaopay/initiate/{wd.pk}/",
                                    {"amount": 50000}, format="json")
        self.assertEqual(resp.status_code, status.HTTP_200_OK)
        args = mocked.call_args.args
        self.assertEqual(args[3], "/gateway/v2/payout")
        payload = args[4]
        self.assertEqual(payload["amount"], 50000)
        self.assertEqual(payload["bank_code"], "014")
        self.assertEqual(payload["account_no"], "1234567890")
        self.assertEqual(payload["holder_name"], "Erbao User")
        self.assertEqual(payload["reference"], wd.transaction.trx_id)
        self.assertEqual(payload["webhook_url"], "https://app.test/api/withdrawals/erbaopay/callback/")
        wd.refresh_from_db()
        self.assertEqual(wd.status, "PROCESSING")
        self.assertIn("Erbaopay ref_id: PO1", wd.note)
        trace = ErbaopayWithdrawal.objects.get(withdrawal=wd)
        self.assertEqual(trace.request_params["bank_code"], "014")

    def test_callback_marks_withdrawal_completed_or_rejected(self):
        wd = self._withdrawal("014")
        path = "/api/withdrawals/erbaopay/callback/"
        body = json.dumps({"event": "disbursement", "timestamp": "1760000000000", "data": {
            "ref_id": "PO1", "reference": wd.transaction.trx_id, "status_code": "00",
            "amount": 50000, "status": "success",
        }}, separators=(",", ":"))
        resp = self.client.post(path, data=body, content_type="application/json",
                                **_signed_headers(path, body, secret=PAYOUT_SECRET))
        self.assertEqual(resp.status_code, 200)
        wd.refresh_from_db()
        self.assertEqual(wd.status, "COMPLETED")

        wd2 = self._withdrawal("002")
        body2 = json.dumps({"event": "disbursement", "timestamp": "1760000000000", "data": {
            "ref_id": "PO2", "reference": wd2.transaction.trx_id, "status_code": "01",
            "amount": 50000, "status": "failed", "failure_reason": "rekening tidak valid",
        }}, separators=(",", ":"))
        resp = self.client.post(path, data=body2, content_type="application/json",
                                **_signed_headers(path, body2, secret=PAYOUT_SECRET))
        self.assertEqual(resp.status_code, 200)
        wd2.refresh_from_db()
        self.assertEqual(wd2.status, "REJECTED")
