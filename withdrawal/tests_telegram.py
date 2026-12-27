import json
from decimal import Decimal
from unittest.mock import MagicMock, patch

from django.contrib.auth import get_user_model
from django.test import Client, TestCase, override_settings
from rest_framework.test import APIRequestFactory

from banks.models import Bank, UserBank
from products.models import Transaction

from .models import TelegramWithdrawalState, Withdrawal, WithdrawalSettings
from .serializers import WithdrawalSerializer
from . import telegram_bot


class ImmediateThread:
    """Pengganti threading.Thread untuk test (langsung jalankan target)."""

    def __init__(self, target=None, args=(), kwargs=None, **extra):
        self.target = target
        self.args = args
        self.kwargs = kwargs or {}

    def start(self):
        self.target(*self.args, **self.kwargs)


@override_settings(BYPASS_DOMAIN_IP_SECURITY=True)
class TelegramWithdrawalTest(TestCase):
    SECRET = "whsec-test"
    TOKEN = "123:ABC"

    def setUp(self):
        self.client = Client()
        User = get_user_model()
        self.user = User.objects.create(
            username="tguser", phone="081234567890", email="tguser@example.com",
            balance=Decimal("0"),
        )
        self.settings = WithdrawalSettings.objects.create(
            is_active=True, app_domain="app.test",
            erbaopay_payout_enabled=True,
            erbaopay_payout_api_key="ak_test",
            erbaopay_payout_merchant_code="MCH-001",
            erbaopay_payout_secret_key="payout-secret",
            telegram_enabled=True,
            telegram_bot_token=self.TOKEN,
            telegram_admin_chat_ids="999",
            telegram_webhook_secret=self.SECRET,
        )
        bank = Bank.objects.create(
            code="014", name="BCA", min_withdrawal=0, max_withdrawal=0,
            withdrawal_fee=0, withdrawal_fee_fixed=0,
        )
        self.user_bank = UserBank.objects.create(
            user=self.user, bank=bank, account_name="Budi",
            account_number="1234567890", is_default=True,
        )
        self._seq = 0

    def _withdraw(self, amount=Decimal("50000"), net=None):
        self._seq += 1
        trx = Transaction.objects.create(
            user=self.user, type="WITHDRAW", amount=amount, currency_code="IDR",
            status="PENDING", wallet_type="BALANCE", trx_id=f"WD-TG-{self._seq}",
        )
        return Withdrawal.objects.create(
            user=self.user, bank_account=self.user_bank, amount=amount,
            fee=Decimal("0"), net_amount=net if net is not None else amount,
            status="PENDING", transaction=trx,
        )

    def _post_update(self, update, secret=None):
        return self.client.post(
            f"/api/withdrawals/telegram/webhook/{secret if secret is not None else self.SECRET}/",
            data=json.dumps(update), content_type="application/json",
        )

    def _callback_update(self, data, chat_id=999, user_id=999, message_id=10):
        return {
            "update_id": 1,
            "callback_query": {
                "id": "cb1",
                "from": {"id": user_id},
                "data": data,
                "message": {"message_id": message_id, "chat": {"id": chat_id}},
            },
        }

    def _message_update(self, text, chat_id=999, user_id=999):
        return {
            "update_id": 2,
            "message": {
                "message_id": 11,
                "from": {"id": user_id},
                "chat": {"id": chat_id},
                "text": text,
            },
        }

    @staticmethod
    def _calls(mocked, method):
        return [c.args for c in mocked.call_args_list if c.args[1] == method]

    @staticmethod
    def _ok_payout(ref_id="EO-1"):
        return (
            {"success": True, "code": "0000", "message": "ok",
             "data": {"ref_id": ref_id, "status": "processing"}},
            200,
        )

    def test_notify_new_withdrawal_sends_keyboard_to_all_chats(self):
        self.settings.telegram_admin_chat_ids = "999\n888"
        self.settings.save()
        wd = self._withdraw()
        with patch("withdrawal.telegram_bot._telegram_api") as tg:
            telegram_bot.notify_new_withdrawal(wd)
        sends = self._calls(tg, "sendMessage")
        self.assertEqual(len(sends), 2)
        self.assertEqual({call[2]["chat_id"] for call in sends}, {"999", "888"})
        payload = sends[0][2]
        self.assertIn(f"Withdrawal Baru #{wd.pk}", payload["text"])
        buttons = [
            btn["callback_data"]
            for row in payload["reply_markup"]["inline_keyboard"]
            for btn in row
        ]
        self.assertIn(f"wd:approve:{wd.pk}", buttons)
        self.assertIn(f"wd:reject:{wd.pk}", buttons)
        self.assertIn(f"wd:edit_amount:{wd.pk}", buttons)
        self.assertIn(f"wd:edit_bank:{wd.pk}", buttons)

    def test_queue_notification_runs_worker_and_respects_disabled(self):
        wd = self._withdraw()
        with patch("withdrawal.telegram_bot.threading.Thread", ImmediateThread), \
                patch("withdrawal.telegram_bot.close_old_connections"), \
                patch("withdrawal.telegram_bot._telegram_api") as tg:
            self.assertTrue(telegram_bot.queue_new_withdrawal_notification(wd.pk))
        self.assertTrue(self._calls(tg, "sendMessage"))

        self.settings.telegram_enabled = False
        self.settings.save()
        with patch("withdrawal.telegram_bot._telegram_api") as tg:
            self.assertFalse(telegram_bot.queue_new_withdrawal_notification(wd.pk))
        tg.assert_not_called()

    def test_serializer_create_queues_telegram_notification(self):
        request = APIRequestFactory().post("/")
        request.user = self.user
        self.user.balance = Decimal("100000")
        self.user.save(update_fields=["balance"])
        serializer = WithdrawalSerializer(context={"request": request})
        with patch("withdrawal.telegram_bot.queue_new_withdrawal_notification") as mocked:
            wd = serializer.create({
                "amount": Decimal("50000"),
                "_settings_obj": self.settings,
                "_user_bank": self.user_bank,
                "_service": None,
            })
        mocked.assert_called_once_with(wd.pk)

    def test_webhook_rejects_wrong_secret(self):
        wd = self._withdraw()
        with patch("withdrawal.telegram_bot._telegram_api") as tg:
            resp = self._post_update(
                self._callback_update(f"wd:approve:{wd.pk}"), secret="salah"
            )
        self.assertEqual(resp.status_code, 403)
        tg.assert_not_called()
        wd.refresh_from_db()
        self.assertEqual(wd.status, "PENDING")

    def test_unauthorized_callback_ignored(self):
        wd = self._withdraw()
        with patch("withdrawal.telegram_bot._telegram_api") as tg, \
                patch("withdrawal.views.erbaopay_post_json") as erb:
            resp = self._post_update(
                self._callback_update(f"wd:approve:{wd.pk}", chat_id=111, user_id=111)
            )
        self.assertEqual(resp.status_code, 200)
        erb.assert_not_called()
        answers = self._calls(tg, "answerCallbackQuery")
        self.assertTrue(answers)
        self.assertIn("Tidak diizinkan", answers[0][2]["text"])
        wd.refresh_from_db()
        self.assertEqual(wd.status, "PENDING")

    def test_approve_calls_erbaopay_and_updates_status(self):
        wd = self._withdraw()
        with patch("withdrawal.telegram_bot._telegram_api") as tg, \
                patch("withdrawal.views.erbaopay_post_json", return_value=self._ok_payout()) as erb:
            resp = self._post_update(self._callback_update(f"wd:approve:{wd.pk}"))
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(resp.json(), {"ok": True})
        self.assertEqual(erb.call_count, 1)
        payload = erb.call_args.args[4]
        self.assertEqual(payload["amount"], 50000)
        self.assertEqual(payload["bank_code"], "014")
        self.assertEqual(payload["account_no"], "1234567890")
        self.assertEqual(payload["holder_name"], "Budi")
        self.assertEqual(payload["reference"], wd.transaction.trx_id)
        self.assertEqual(payload["webhook_url"], "https://app.test/api/withdrawals/erbaopay/callback/")
        wd.refresh_from_db()
        self.assertEqual(wd.status, "PROCESSING")
        self.assertIn("Erbaopay ref_id: EO-1", wd.note)
        edits = self._calls(tg, "editMessageText")
        self.assertTrue(edits)
        self.assertIn("Ref: EO-1", edits[-1][2]["text"])
        self.assertEqual(edits[-1][2]["reply_markup"], {"inline_keyboard": []})
        answers = self._calls(tg, "answerCallbackQuery")
        self.assertIn("ACC diproses", answers[-1][2]["text"])

    def test_approve_twice_does_not_double_payout(self):
        wd = self._withdraw()
        with patch("withdrawal.telegram_bot._telegram_api") as tg, \
                patch("withdrawal.views.erbaopay_post_json", return_value=self._ok_payout()) as erb:
            self._post_update(self._callback_update(f"wd:approve:{wd.pk}"))
            self._post_update(self._callback_update(f"wd:approve:{wd.pk}"))
        self.assertEqual(erb.call_count, 1)
        answers = self._calls(tg, "answerCallbackQuery")
        self.assertTrue(answers[-1][2].get("show_alert"))
        self.assertIn("PROCESSING", answers[-1][2]["text"])

    def test_approve_erbaopay_failure_keeps_pending_and_keyboard(self):
        wd = self._withdraw()
        fake = ({"success": False, "code": "E-1", "message": "saldo kurang"}, 400)
        with patch("withdrawal.telegram_bot._telegram_api") as tg, \
                patch("withdrawal.views.erbaopay_post_json", return_value=fake):
            self._post_update(self._callback_update(f"wd:approve:{wd.pk}"))
        wd.refresh_from_db()
        self.assertEqual(wd.status, "PENDING")
        edits = self._calls(tg, "editMessageText")
        self.assertIn("Gagal ACC via Erbaopay: saldo kurang", edits[-1][2]["text"])
        self.assertIn("inline_keyboard", edits[-1][2]["reply_markup"])
        answers = self._calls(tg, "answerCallbackQuery")
        self.assertTrue(answers[-1][2].get("show_alert"))
        self.assertIn("Gagal: saldo kurang", answers[-1][2]["text"])

    def test_reject_confirm_then_refund(self):
        wd = self._withdraw()
        with patch("withdrawal.telegram_bot._telegram_api") as tg:
            self._post_update(self._callback_update(f"wd:reject:{wd.pk}"))
            wd.refresh_from_db()
            self.assertEqual(wd.status, "PENDING")
            edits = self._calls(tg, "editMessageText")
            confirm_buttons = [
                btn["callback_data"]
                for row in edits[-1][2]["reply_markup"]["inline_keyboard"]
                for btn in row
            ]
            self.assertIn(f"wd:reject_yes:{wd.pk}", confirm_buttons)

            self._post_update(self._callback_update(f"wd:reject_yes:{wd.pk}"))
        wd.refresh_from_db()
        self.user.refresh_from_db()
        wd.transaction.refresh_from_db()
        self.assertEqual(wd.status, "REJECTED")
        self.assertEqual(wd.transaction.status, "REJECTED")
        self.assertEqual(self.user.balance, Decimal("50000"))
        self.assertTrue(Transaction.objects.filter(user=self.user, type="REJECT").exists())
        edits = self._calls(tg, "editMessageText")
        self.assertIn("Ditolak", edits[-1][2]["text"])
        self.assertEqual(edits[-1][2]["reply_markup"], {"inline_keyboard": []})
        answers = self._calls(tg, "answerCallbackQuery")
        self.assertIn("direfund", answers[-1][2]["text"])

    def test_edit_amount_then_approve_uses_new_amount(self):
        wd = self._withdraw(amount=Decimal("100000"), net=Decimal("100000"))
        with patch("withdrawal.telegram_bot._telegram_api") as tg, \
                patch("withdrawal.views.erbaopay_post_json", return_value=self._ok_payout("EO-2")) as erb:
            self._post_update(self._callback_update(f"wd:edit_amount:{wd.pk}", message_id=77))
            state = TelegramWithdrawalState.objects.get(chat_id="999")
            self.assertEqual(state.action, "edit_amount")
            self.assertEqual(state.withdrawal_id, wd.pk)
            self.assertEqual(state.message_id, 77)
            prompt = self._calls(tg, "sendMessage")[-1][2]
            self.assertTrue(prompt["reply_markup"]["force_reply"])

            self._post_update(self._message_update("75.000"))
            wd.refresh_from_db()
            self.assertEqual(wd.net_amount, Decimal("75000.00"))
            self.assertEqual(wd.fee, Decimal("25000.00"))
            self.assertEqual(wd.amount, Decimal("100000.00"))
            self.assertIn("Telegram edit amount", wd.note)
            self.assertFalse(TelegramWithdrawalState.objects.filter(chat_id="999").exists())
            edits = self._calls(tg, "editMessageText")
            self.assertEqual(edits[-1][2]["message_id"], 77)
            self.assertIn("Payout: Rp 75.000", edits[-1][2]["text"])

            self._post_update(self._callback_update(f"wd:approve:{wd.pk}", message_id=77))
        payload = erb.call_args.args[4]
        self.assertEqual(payload["amount"], 75000)
        wd.refresh_from_db()
        self.assertEqual(wd.status, "PROCESSING")

    def test_edit_amount_invalid_keeps_state_then_cancel(self):
        wd = self._withdraw(amount=Decimal("100000"), net=Decimal("100000"))
        with patch("withdrawal.telegram_bot._telegram_api") as tg:
            self._post_update(self._callback_update(f"wd:edit_amount:{wd.pk}", message_id=78))
            self._post_update(self._message_update("200000"))
            wd.refresh_from_db()
            self.assertEqual(wd.net_amount, Decimal("100000.00"))
            self.assertTrue(TelegramWithdrawalState.objects.filter(chat_id="999").exists())
            self.assertIn("tidak boleh melebihi", self._calls(tg, "sendMessage")[-1][2]["text"])

            self._post_update(self._message_update("/cancel"))
            self.assertFalse(TelegramWithdrawalState.objects.filter(chat_id="999").exists())
            self.assertIn("Edit dibatalkan", self._calls(tg, "sendMessage")[-1][2]["text"])

    def test_edit_bank_then_approve_uses_override(self):
        wd = self._withdraw()
        with patch("withdrawal.telegram_bot._telegram_api") as tg, \
                patch("withdrawal.views.erbaopay_post_json", return_value=self._ok_payout("EO-3")) as erb:
            self._post_update(self._callback_update(f"wd:edit_bank:{wd.pk}", message_id=55))
            self._post_update(self._message_update("999|12345|X"))
            self.assertTrue(TelegramWithdrawalState.objects.filter(chat_id="999").exists())
            self.assertIn("tidak didukung", self._calls(tg, "sendMessage")[-1][2]["text"])

            self._post_update(self._message_update("002|9876543210|Siti Aminah"))
            wd.refresh_from_db()
            self.assertEqual(wd.payout_bank_code, "002")
            self.assertEqual(wd.payout_account_number, "9876543210")
            self.assertEqual(wd.payout_account_name, "Siti Aminah")
            self.assertIn("Telegram edit bank", wd.note)
            self.user_bank.refresh_from_db()
            self.assertEqual(self.user_bank.bank.code, "014")
            self.assertEqual(self.user_bank.account_number, "1234567890")
            self.assertFalse(TelegramWithdrawalState.objects.filter(chat_id="999").exists())

            self._post_update(self._callback_update(f"wd:approve:{wd.pk}", message_id=55))
        payload = erb.call_args.args[4]
        self.assertEqual(payload["bank_code"], "002")
        self.assertEqual(payload["account_no"], "9876543210")
        self.assertEqual(payload["holder_name"], "Siti Aminah")
        wd.refresh_from_db()
        self.assertEqual(wd.status, "PROCESSING")

    def test_webhook_disabled_returns_ok_without_calls(self):
        self.settings.telegram_enabled = False
        self.settings.save()
        wd = self._withdraw()
        with patch("withdrawal.telegram_bot._telegram_api") as tg:
            resp = self._post_update(self._callback_update(f"wd:approve:{wd.pk}"))
        self.assertEqual(resp.status_code, 200)
        tg.assert_not_called()
        wd.refresh_from_db()
        self.assertEqual(wd.status, "PENDING")
