from datetime import datetime, timedelta, timezone as dt_timezone
from decimal import Decimal
from unittest.mock import patch

from django.core.management import call_command
from django.contrib.auth import get_user_model
from django.test import TestCase, override_settings
from django.utils import timezone
from rest_framework.test import APIClient

from .crypto_prices import get_chart, get_chart_series
from .models import CoinPriceSnapshot, Investment, Product, Transaction


@override_settings(BYPASS_DOMAIN_IP_SECURITY=True)
class InvestmentPrincipalReturnTest(TestCase):
    def setUp(self):
        User = get_user_model()
        self.user = User.objects.create_user(
            username="prod-user",
            phone="81110000002",
            email="prod@example.com",
            password="pass123",
        )
        self.client = APIClient()
        self.client.force_authenticate(self.user)

        self.product = Product.objects.create(
            name="Produk Return Principal",
            description="Test product",
            price=Decimal("100.00"),
            status=1,
            purchase_limit=1,
            stock=100,
            stock_enabled=False,
            max_purchase_count=3,
            profit_type="fixed",
            profit_rate=Decimal("10.00"),
            profit_method="manual",
            duration=3,
            balance_source="balance",
            claim_reset_mode="after_purchase",
            return_principal_on_completion=True,
        )

        self.purchase_transaction = Transaction.objects.create(
            user=self.user,
            product=self.product,
            trx_id="PO-TEST-001",
            type="INVESTMENTS",
            amount=Decimal("100.00"),
            description="Purchase test product",
            status="COMPLETED",
            wallet_type="BALANCE",
        )

    def _create_investment(self, claims_count, status="COMPLETED"):
        created_at = timezone.now() - timedelta(days=5)
        investment = Investment.objects.create(
            user=self.user,
            product=self.product,
            transaction=self.purchase_transaction,
            quantity=1,
            total_amount=Decimal("100.00"),
            profit_type="fixed",
            profit_rate=Decimal("10.00"),
            profit_method="manual",
            claim_reset_mode="after_purchase",
            duration_days=3,
            remaining_days=0,
            expires_at=created_at + timedelta(days=3),
            claims_count=claims_count,
            claims_remaining=max(0, 3 - claims_count),
            total_claimed_profit=Decimal(str(claims_count * 10)),
            total_claimed_amount=Decimal(str(claims_count * 10)),
            status=status,
        )
        Investment.objects.filter(id=investment.id).update(created_at=created_at)
        investment.refresh_from_db()
        return investment

    def test_update_remaining_days_keeps_investment_active_until_all_profit_cycles_claimed(self):
        investment = self._create_investment(claims_count=2, status="COMPLETED")

        investment.update_remaining_days()
        investment.refresh_from_db()

        self.assertEqual(investment.claims_remaining, 1)
        self.assertEqual(investment.remaining_days, 1)
        self.assertEqual(investment.status, "ACTIVE")
        self.assertFalse(investment.can_return_principal())
        self.assertEqual(investment.get_principal_return_block_reason(), "Semua siklus profit belum selesai diklaim")

    def test_claim_principal_requires_all_profit_cycles_to_be_completed(self):
        investment = self._create_investment(claims_count=2, status="COMPLETED")

        blocked = self.client.post(
            "/api/investments/claim-principal/",
            {"investment_id": investment.id},
            format="json",
        )
        self.assertEqual(blocked.status_code, 400)
        self.assertEqual(blocked.data["error"], "Semua siklus profit belum selesai diklaim")

        investment.claims_count = 3
        investment.claims_remaining = 0
        investment.total_claimed_profit = Decimal("30.00")
        investment.total_claimed_amount = Decimal("30.00")
        investment.status = "COMPLETED"
        investment.save(update_fields=["claims_count", "claims_remaining", "total_claimed_profit", "total_claimed_amount", "status"])

        success = self.client.post(
            "/api/investments/claim-principal/",
            {"investment_id": investment.id},
            format="json",
        )
        self.assertEqual(success.status_code, 200)
        self.assertEqual(success.data["message"], "Modal berhasil dikembalikan")
        self.assertEqual(success.data["returned_amount"], "100.00")

        investment.refresh_from_db()
        self.user.refresh_from_db()
        self.assertTrue(investment.principal_returned)
        self.assertEqual(self.user.balance, Decimal("100.00"))
        ret_trx = Transaction.objects.filter(
            user=self.user,
            type="RETURN",
            related_transaction=self.purchase_transaction,
        ).order_by("-created_at").first()
        self.assertIsNotNone(ret_trx)
        self.assertEqual(ret_trx.amount, Decimal("100.00"))
        self.assertEqual(ret_trx.wallet_type, "BALANCE")

    def test_claim_principal_always_returns_to_main_balance(self):
        self.purchase_transaction.wallet_type = "BALANCE_DEPOSIT"
        self.purchase_transaction.save(update_fields=["wallet_type"])
        self.user.balance = Decimal("10.00")
        self.user.balance_deposit = Decimal("50.00")
        self.user.save(update_fields=["balance", "balance_deposit"])

        investment = self._create_investment(claims_count=3, status="COMPLETED")

        success = self.client.post(
            "/api/investments/claim-principal/",
            {"investment_id": investment.id},
            format="json",
        )

        self.assertEqual(success.status_code, 200)
        self.assertEqual(success.data["wallet_type"], "BALANCE")

        self.user.refresh_from_db()
        self.assertEqual(self.user.balance, Decimal("110.00"))
        self.assertEqual(self.user.balance_deposit, Decimal("50.00"))

        ret_trx = Transaction.objects.filter(
            user=self.user,
            type="RETURN",
            related_transaction=self.purchase_transaction,
        ).order_by("-created_at").first()
        self.assertIsNotNone(ret_trx)
        self.assertEqual(ret_trx.wallet_type, "BALANCE")
        self.assertEqual(ret_trx.amount, Decimal("100.00"))

    def test_claim_principal_cannot_be_claimed_twice(self):
        investment = self._create_investment(claims_count=3, status="COMPLETED")

        first = self.client.post(
            "/api/investments/claim-principal/",
            {"investment_id": investment.id},
            format="json",
        )
        second = self.client.post(
            "/api/investments/claim-principal/",
            {"investment_id": investment.id},
            format="json",
        )

        self.assertEqual(first.status_code, 200)
        self.assertEqual(second.status_code, 400)
        self.assertEqual(second.data["error"], "Modal sudah pernah dikembalikan")
        self.assertEqual(
            Transaction.objects.filter(
                user=self.user,
                type="RETURN",
                related_transaction=self.purchase_transaction,
            ).count(),
            1,
        )

    def test_claim_principal_rejects_duplicate_return_when_flag_not_synced(self):
        investment = self._create_investment(claims_count=3, status="COMPLETED")
        Transaction.objects.create(
            user=self.user,
            product=self.product,
            trx_id="INVRET-EXISTING-001",
            type="RETURN",
            amount=Decimal("100.00"),
            description="Existing principal return",
            status="COMPLETED",
            wallet_type="BALANCE",
            related_transaction=self.purchase_transaction,
        )

        response = self.client.post(
            "/api/investments/claim-principal/",
            {"investment_id": investment.id},
            format="json",
        )

        self.assertEqual(response.status_code, 400)
        self.assertEqual(response.data["error"], "Modal sudah pernah dikembalikan")
        investment.refresh_from_db()
        self.assertTrue(investment.principal_returned)
        self.assertEqual(
            Transaction.objects.filter(
                user=self.user,
                type="RETURN",
                related_transaction=self.purchase_transaction,
            ).count(),
            1,
        )


@override_settings(BYPASS_DOMAIN_IP_SECURITY=True)
class HoldInvestmentMaturityProcessingTest(TestCase):
    def setUp(self):
        User = get_user_model()
        self.user = User.objects.create_user(
            username="hold-product-user",
            phone="81110000005",
            email="hold-product@example.com",
            password="pass123",
        )
        self.user.balance = Decimal("0.00")
        self.user.balance_hold = Decimal("0.00")
        self.user.save(update_fields=["balance", "balance_hold"])

        self.product = Product.objects.create(
            name="Produk Hold Manual Release",
            description="Test hold maturity flow",
            price=Decimal("100.00"),
            status=1,
            purchase_limit=1,
            stock=100,
            stock_enabled=False,
            max_purchase_count=3,
            profit_type="fixed",
            profit_rate=Decimal("10.00"),
            profit_method="hold",
            duration=1,
            balance_source="balance",
            claim_reset_mode="after_purchase",
            return_principal_on_completion=True,
        )

        self.purchase_transaction = Transaction.objects.create(
            user=self.user,
            product=self.product,
            trx_id="PO-HOLD-001",
            type="INVESTMENTS",
            amount=Decimal("100.00"),
            description="Purchase hold product",
            status="COMPLETED",
            wallet_type="BALANCE",
        )

    def test_hold_completion_does_not_auto_transfer_hold_balance_or_return_principal(self):
        investment = Investment.objects.create(
            user=self.user,
            product=self.product,
            transaction=self.purchase_transaction,
            quantity=1,
            total_amount=Decimal("100.00"),
            profit_type="fixed",
            profit_rate=Decimal("10.00"),
            profit_method="hold",
            claim_reset_mode="after_purchase",
            duration_days=1,
            remaining_days=1,
            expires_at=timezone.now() + timedelta(days=1),
            status="ACTIVE",
            next_claim_time=timezone.now() - timedelta(minutes=1),
        )

        call_command("process_automatic_profits", quiet=True)

        investment.refresh_from_db()
        self.user.refresh_from_db()

        self.assertEqual(investment.status, "COMPLETED")
        self.assertEqual(investment.claims_count, 1)
        self.assertFalse(investment.principal_returned)
        self.assertEqual(self.user.balance, Decimal("0.00"))
        self.assertEqual(self.user.balance_hold, Decimal("10.00"))
        self.assertFalse(Transaction.objects.filter(user=self.user, type="TRANSFER").exists())
        self.assertFalse(Transaction.objects.filter(user=self.user, type="RETURN").exists())


@override_settings(BYPASS_DOMAIN_IP_SECURITY=True)
class ProductPurchaseWithdrawPinTest(TestCase):
    def setUp(self):
        User = get_user_model()
        self.user = User.objects.create_user(
            username="purchase-user",
            phone="81110000004",
            email="purchase@example.com",
            password="123456",
        )
        self.user.balance = Decimal("1000.00")
        self.user.save(update_fields=["balance"])
        self.user.set_withdraw_pin("123456")

        self.client = APIClient()
        self.client.force_authenticate(self.user)

        self.product = Product.objects.create(
            name="Produk Wajib PIN",
            description="Test purchase with withdraw pin",
            price=Decimal("100.00"),
            status=1,
            purchase_limit=5,
            stock=100,
            stock_enabled=False,
            max_purchase_count=5,
            profit_type="fixed",
            profit_rate=Decimal("10.00"),
            profit_method="manual",
            duration=3,
            balance_source="balance",
            claim_reset_mode="after_purchase",
            require_withdraw_pin_on_purchase=True,
        )

    def test_purchase_requires_withdraw_pin_when_product_setting_enabled(self):
        response = self.client.post(
            "/api/products/purchase/",
            {"product_id": self.product.id, "quantity": 1},
            format="json",
        )

        self.assertEqual(response.status_code, 400)
        self.assertEqual(
            response.data["withdraw_pin"][0],
            "Withdraw PIN wajib diisi untuk melakukan pembelian.",
        )

    def test_purchase_succeeds_with_valid_withdraw_pin_when_product_setting_enabled(self):
        response = self.client.post(
            "/api/products/purchase/",
            {"product_id": self.product.id, "quantity": 1, "withdraw_pin": "123456"},
            format="json",
        )

        self.assertEqual(response.status_code, 201)
        self.assertEqual(Investment.objects.filter(user=self.user, product=self.product).count(), 1)


@override_settings(BYPASS_DOMAIN_IP_SECURITY=True)
class ProductListCacheTest(TestCase):
    """List produk di-cache; cache rilis otomatis begitu data produk berubah."""

    def setUp(self):
        User = get_user_model()
        self.user = User.objects.create_user(
            username="list-cache-user",
            phone="8111888666",
            email="listcache@example.com",
            password="pass123",
        )
        self.client = APIClient()
        self.client.force_authenticate(self.user)
        self.product = Product.objects.create(
            name="Produk Cache",
            description="Test product list cache",
            price=Decimal("100.00"),
            status=1,
            purchase_limit=5,
            stock=50,
            stock_enabled=False,
            max_purchase_count=5,
            profit_type="fixed",
            profit_rate=Decimal("10.00"),
            profit_method="manual",
            duration=3,
            balance_source="balance",
            claim_reset_mode="after_purchase",
        )

    def test_list_cache_hit_dan_rilis_saat_produk_berubah(self):
        with patch("products.views.ProductListSerializer.get_image", return_value="img.png") as mocked_img:
            first = self.client.get("/api/products/")
            self.assertEqual(first.status_code, 200)
            self.assertEqual(first.data["count"], 1)
            calls_after_first = mocked_img.call_count
            self.assertGreater(calls_after_first, 0)

            # Request kedua tanpa perubahan data: disajikan dari cache (tidak serialize ulang)
            second = self.client.get("/api/products/")
            self.assertEqual(second.data, first.data)
            self.assertEqual(mocked_img.call_count, calls_after_first)

            # Data produk berubah -> cache rilis, respons baru
            self.product.price = Decimal("250.00")
            self.product.save(update_fields=["price"])
            third = self.client.get("/api/products/")
            self.assertEqual(third.data["results"][0]["price"], "250.00")
            self.assertGreater(mocked_img.call_count, calls_after_first)


@override_settings(BYPASS_DOMAIN_IP_SECURITY=True)
class TransactionsListCacheTest(TestCase):
    """List transaksi di-cache per user; cache rilis otomatis begitu data berubah."""

    def setUp(self):
        User = get_user_model()
        self.user = User.objects.create_user(
            username="trx-cache-user",
            phone="8111888555",
            email="trxcache@example.com",
            password="pass123",
        )
        self.client = APIClient()
        self.client.force_authenticate(self.user)
        self.product = Product.objects.create(
            name="Produk Trx Cache",
            description="Test transactions list cache",
            price=Decimal("100.00"),
            status=1,
            purchase_limit=5,
            stock=50,
            stock_enabled=False,
            max_purchase_count=5,
            profit_type="fixed",
            profit_rate=Decimal("10.00"),
            profit_method="manual",
            duration=3,
            balance_source="balance",
            claim_reset_mode="after_purchase",
        )
        self.trx = self._create_trx("TRX-CACHE-001", status="PENDING")

    def _create_trx(self, trx_id, status="COMPLETED", trx_type="BONUS"):
        return Transaction.objects.create(
            user=self.user,
            product=self.product,
            trx_id=trx_id,
            type=trx_type,
            amount=Decimal("10.00"),
            description="Test transaction",
            status=status,
            wallet_type="BALANCE",
        )

    def test_list_cache_hit_dan_rilis_saat_data_berubah(self):
        with patch("products.views.TransactionSerializer.get_transaction_id", return_value=None) as mocked_tid:
            first = self.client.get("/api/transactions/")
            self.assertEqual(first.status_code, 200)
            self.assertEqual(first.data["count"], 1)
            calls_after_first = mocked_tid.call_count
            self.assertGreater(calls_after_first, 0)

            # Request kedua tanpa perubahan data: disajikan dari cache (tidak serialize ulang)
            second = self.client.get("/api/transactions/")
            self.assertEqual(second.data, first.data)
            self.assertEqual(mocked_tid.call_count, calls_after_first)

            # Transaksi baru -> cache rilis
            self._create_trx("TRX-CACHE-002")
            third = self.client.get("/api/transactions/")
            self.assertEqual(third.data["count"], 2)
            self.assertGreater(mocked_tid.call_count, calls_after_first)

            # Transisi status via save(update_fields) -> cache rilis juga
            self.trx.status = "COMPLETED"
            self.trx.save(update_fields=["status"])
            fourth = self.client.get("/api/transactions/")
            statuses = {row["trx_id"]: row["status"] for row in fourth.data["results"]}
            self.assertEqual(statuses["TRX-CACHE-001"], "COMPLETED")


class CoinChartFallbackTest(TestCase):
    """Grafik coin harus tetap tampil dari snapshot saat CoinGecko rate limit."""

    def test_429_pakai_harga_tersimpan(self):
        day = timezone.now().date() - timedelta(days=1)
        CoinPriceSnapshot.objects.create(coin="BTC", day=day, price_usd=Decimal("101.5"))
        # paksa stale supaya get_chart mencoba upstream
        CoinPriceSnapshot.objects.update(updated_at=timezone.now() - timedelta(hours=2))

        with patch("products.crypto_prices.requests.get") as mocked:
            mocked.return_value.status_code = 429
            rows, source = get_chart("BTC", 7)

        self.assertEqual(source, "cache")
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["price_usd"], Decimal("101.5"))

    def test_data_masih_fresh_tidak_tembak_upstream(self):
        CoinPriceSnapshot.objects.create(coin="BTC", day=timezone.now().date(), price_usd=Decimal("100"))

        with patch("products.crypto_prices.requests.get") as mocked:
            rows, source = get_chart("BTC", 7)

        mocked.assert_not_called()
        self.assertEqual(source, "cache")
        self.assertEqual(len(rows), 1)

    def test_coin_tanpa_mapping(self):
        self.assertIsNone(get_chart("TIDAKADA", 7))

    def test_yahoo_dipakai_untuk_produk_saham(self):
        ts = int(timezone.now().timestamp())
        fake = {"chart": {"result": [{
            "timestamp": [ts - 86400, ts],
            "indicators": {"quote": [{"close": [100.0, 101.5]}]},
        }]}}
        with patch("products.crypto_prices.requests.get") as mocked:
            mocked.return_value.status_code = 200
            mocked.return_value.json.return_value = fake
            rows, source = get_chart("POG", 7)

        self.assertIn("0857.HK", mocked.call_args.args[0])
        self.assertEqual(source, "yahoo")
        self.assertEqual(len(rows), 2)
        self.assertEqual(rows[-1]["price_usd"], Decimal("101.5"))

    def test_yahoo_429_pakai_snapshot_tersimpan(self):
        day = timezone.now().date() - timedelta(days=1)
        CoinPriceSnapshot.objects.create(coin="GC=F", day=day, price_usd=Decimal("2400.50"))
        CoinPriceSnapshot.objects.update(updated_at=timezone.now() - timedelta(hours=2))

        with patch("products.crypto_prices.requests.get") as mocked:
            mocked.return_value.status_code = 429
            rows, source = get_chart("GC1!", 7)

        self.assertEqual(source, "cache")
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["price_usd"], Decimal("2400.50"))

    @override_settings(BYPASS_DOMAIN_IP_SECURITY=True)
    def test_endpoint_chart_produk_saham_200(self):
        product = Product.objects.create(
            name="XOM", description="Exxon", price=Decimal("1200000.00"), status=1,
            purchase_limit=1, stock=10, stock_enabled=True, max_purchase_count=1,
            profit_type="fixed", profit_rate=Decimal("1.00"), profit_method="manual",
            duration=1, balance_source="balance", claim_reset_mode="after_purchase",
        )
        ts = int(timezone.now().timestamp())
        fake = {"chart": {"result": [{
            "timestamp": [ts - 86400, ts],
            "indicators": {"quote": [{"close": [110.0, 112.25]}]},
        }]}}
        user = get_user_model().objects.create_user(
            username="chart-user", phone="81110000999", email="chart@example.com", password="pass123",
        )
        client = APIClient()
        client.force_authenticate(user)
        with patch("products.crypto_prices.requests.get") as mocked:
            mocked.return_value.status_code = 200
            mocked.return_value.json.return_value = fake
            resp = client.get(f"/api/products/{product.id}/chart/?days=7")
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(resp.data["source"], "yahoo")
        self.assertEqual(resp.data["range"], "7d")
        self.assertEqual(resp.data["interval"], "1h")
        self.assertEqual(len(resp.data["series"]), 2)
        self.assertIn("datetime", resp.data["series"][0])

    def _chart_fixture(self, name="XOM"):
        product = Product.objects.create(
            name=name, description="Chart test", price=Decimal("1200000.00"), status=1,
            purchase_limit=1, stock=10, stock_enabled=True, max_purchase_count=1,
            profit_type="fixed", profit_rate=Decimal("1.00"), profit_method="manual",
            duration=1, balance_source="balance", claim_reset_mode="after_purchase",
        )
        user = get_user_model().objects.create_user(
            username=f"chart-{name.lower()}", phone="81110000888",
            email="chart2@example.com", password="pass123",
        )
        client = APIClient()
        client.force_authenticate(user)
        return product, client

    @override_settings(BYPASS_DOMAIN_IP_SECURITY=True)
    def test_endpoint_range_1d_interval_1m_dan_cache(self):
        product, client = self._chart_fixture()
        ts = int(timezone.now().timestamp())
        fake = {"chart": {"result": [{
            "timestamp": [ts - 120, ts - 60, ts],
            "indicators": {"quote": [{"close": [100.0, 100.5, 101.0]}]},
        }]}}
        with patch("products.crypto_prices.requests.get") as mocked:
            mocked.return_value.status_code = 200
            mocked.return_value.json.return_value = fake
            resp = client.get(f"/api/products/{product.id}/chart/?range=1d&interval=1m")
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(resp.data["range"], "1d")
        self.assertEqual(resp.data["interval"], "1m")
        self.assertEqual(len(resp.data["series"]), 3)
        self.assertEqual(mocked.call_args.kwargs["params"], {"range": "1d", "interval": "1m"})
        first = resp.data["series"][0]
        self.assertRegex(first["datetime"], r"^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}Z$")
        self.assertIsInstance(first["timestamp"], int)
        self.assertEqual(first["day"], first["datetime"][:10])

        with patch("products.crypto_prices.requests.get") as mocked2:
            resp2 = client.get(f"/api/products/{product.id}/chart/?range=1d&interval=1m")
        mocked2.assert_not_called()
        self.assertEqual(resp2.data["source"], "cache")
        self.assertEqual(len(resp2.data["series"]), 3)

    def test_interval_1y_agregasi_tahunan(self):
        dates = [
            (datetime(2024, 11, 29, 16, 0, tzinfo=dt_timezone.utc), 10.0),
            (datetime(2025, 12, 31, 16, 0, tzinfo=dt_timezone.utc), 20.0),
            (datetime(2026, 1, 30, 16, 0, tzinfo=dt_timezone.utc), 25.0),
            (datetime(2026, 12, 24, 16, 0, tzinfo=dt_timezone.utc), 30.0),
        ]
        fake = {"chart": {"result": [{
            "timestamp": [int(dt.timestamp()) for dt, _ in dates],
            "indicators": {"quote": [{"close": [p for _, p in dates]}]},
        }]}}
        with patch("products.crypto_prices.requests.get") as mocked:
            mocked.return_value.status_code = 200
            mocked.return_value.json.return_value = fake
            rows, source, interval = get_chart_series("XOM", "max", "1y")
        self.assertEqual(mocked.call_args.kwargs["params"], {"range": "max", "interval": "1mo"})
        self.assertEqual(interval, "1y")
        self.assertEqual(source, "yahoo")
        self.assertEqual([r["price_usd"] for r in rows], [Decimal("10"), Decimal("20"), Decimal("30")])
        self.assertEqual([r["day"].year for r in rows], [2024, 2025, 2026])

    @override_settings(BYPASS_DOMAIN_IP_SECURITY=True)
    def test_interval_1m_range_1y_ditolak(self):
        product, client = self._chart_fixture("XOM")
        resp = client.get(f"/api/products/{product.id}/chart/?range=1y&interval=1m")
        self.assertEqual(resp.status_code, 400)
        self.assertIn("maksimal 7", resp.data["detail"])

