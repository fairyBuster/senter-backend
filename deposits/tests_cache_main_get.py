from decimal import Decimal
from unittest.mock import patch

from django.contrib.auth import get_user_model
from django.core.cache import cache
from django.test import TestCase, override_settings
from rest_framework.test import APIClient

from products.models import Transaction
from products.serializers import TransactionSerializer
from withdrawal.models import Withdrawal
from withdrawal.serializers import WithdrawalSerializer


@override_settings(BYPASS_DOMAIN_IP_SECURITY=True)
class MainGetTransactionsCacheTest(TestCase):
    """Endpoint GET transaksi utama di-cache per user; cache rilis saat data berubah."""

    def setUp(self):
        cache.clear()
        User = get_user_model()
        self.user = User.objects.create_user(
            username="main-get-cache-user",
            phone="8111000001",
            email="maingetcache@example.com",
            password="pass123",
        )
        self.client = APIClient()
        self.client.force_authenticate(self.user)

    def _trx(self, trx_id, trx_type):
        return Transaction.objects.create(
            user=self.user,
            trx_id=trx_id,
            type=trx_type,
            amount=Decimal("10.00"),
            description="Test cache",
            status="PENDING",
            wallet_type="BALANCE",
        )

    def test_deposit_transactions_cache_hit_dan_rilis(self):
        trx = self._trx("DEP-CACHE-001", "DEPOSIT")
        with patch.object(TransactionSerializer, "get_bank_account_name", return_value=None) as mocked:
            first = self.client.get("/api/deposits/transactions/")
            self.assertEqual(first.status_code, 200)
            self.assertEqual(first.data["count"], 1)
            calls = mocked.call_count
            self.assertGreater(calls, 0)

            # Request kedua tanpa perubahan: disajikan dari cache (tidak serialize ulang)
            second = self.client.get("/api/deposits/transactions/")
            self.assertEqual(second.data, first.data)
            self.assertEqual(mocked.call_count, calls)

            # Transisi status -> cache rilis
            trx.status = "COMPLETED"
            trx.save(update_fields=["status"])
            third = self.client.get("/api/deposits/transactions/")
            self.assertEqual(third.data["results"][0]["status"], "COMPLETED")
            self.assertGreater(mocked.call_count, calls)

    def test_withdrawal_transactions_cache_hit_dan_rilis(self):
        trx = self._trx("WD-CACHE-001", "WITHDRAW")
        with patch.object(TransactionSerializer, "get_bank_account_name", return_value=None) as mocked:
            first = self.client.get("/api/withdrawals/transactions/")
            self.assertEqual(first.status_code, 200)
            self.assertEqual(first.data["count"], 1)
            calls = mocked.call_count
            self.assertGreater(calls, 0)

            second = self.client.get("/api/withdrawals/transactions/")
            self.assertEqual(second.data, first.data)
            self.assertEqual(mocked.call_count, calls)

            trx.status = "COMPLETED"
            trx.save(update_fields=["status"])
            third = self.client.get("/api/withdrawals/transactions/")
            self.assertEqual(third.data["results"][0]["status"], "COMPLETED")
            self.assertGreater(mocked.call_count, calls)

    def test_withdrawal_list_cache_hit_dan_rilis(self):
        Withdrawal.objects.create(
            user=self.user,
            amount=Decimal("10.00"),
            fee=Decimal("0.00"),
            net_amount=Decimal("10.00"),
            status="PENDING",
        )
        original = WithdrawalSerializer.to_representation
        calls = []

        def wrapped(ser, obj):
            calls.append(obj.pk)
            return original(ser, obj)

        with patch.object(WithdrawalSerializer, "to_representation", wrapped):
            first = self.client.get("/api/withdrawals/")
            self.assertEqual(first.status_code, 200)
            self.assertEqual(len(first.data["results"]), 1)
            calls_after_first = len(calls)
            self.assertGreater(calls_after_first, 0)

            second = self.client.get("/api/withdrawals/")
            self.assertEqual(second.data, first.data)
            self.assertEqual(len(calls), calls_after_first)

            Withdrawal.objects.create(
                user=self.user,
                amount=Decimal("5.00"),
                fee=Decimal("0.00"),
                net_amount=Decimal("5.00"),
                status="PENDING",
            )
            third = self.client.get("/api/withdrawals/")
            self.assertEqual(len(third.data["results"]), 2)
            self.assertGreater(len(calls), calls_after_first)
