"""Approval withdrawal lewat bot Telegram (ACC/Tolak/Edit amount/Edit bank).

Notifikasi withdrawal baru dikirim ke chat ID admin dengan inline keyboard.
Tombol ACC memakai payout Erbaopay (initiate_erbaopay_payout). Edit amount/bank
disimpan sebagai override di Withdrawal tanpa mengubah data bank milik user.
"""
import hmac
import json
import logging
import re
import threading
from decimal import Decimal, InvalidOperation

import requests
from django.db import close_old_connections, transaction as db_transaction
from django.http import JsonResponse
from django.utils import timezone
from django.views.decorators.csrf import csrf_exempt
from django.views.decorators.http import require_POST

from .integrations.erbaopay import ERBAOPAY_BANK_CODES, erbaopay_bank_code
from .models import TelegramWithdrawalState, Withdrawal, WithdrawalSettings
from .views import (
    ERBAOPAY_PAYOUT_MAX_AMOUNT,
    ERBAOPAY_PAYOUT_MIN_AMOUNT,
    initiate_erbaopay_payout,
)

logger = logging.getLogger(__name__)

TELEGRAM_API_BASE = "https://api.telegram.org"
_REMOVE_KEYBOARD = {"inline_keyboard": []}
HELP_TEXT = (
    "Bot approval withdrawal.\n"
    "Setiap withdrawal baru dikirim dengan tombol:\n"
    "ACC via Erbaopay, Tolak, Edit Amount, Edit Bank.\n"
    "Ketik /cancel untuk membatalkan input yang sedang berjalan."
)


def _latest_settings():
    return WithdrawalSettings.objects.order_by("-updated_at").first()


def _parse_chat_ids(raw):
    return [cid for cid in re.split(r"[\s,;]+", raw or "") if cid]


def get_telegram_config(gs=None):
    gs = gs or _latest_settings()
    if not gs or not getattr(gs, "telegram_enabled", False):
        return None
    token = (gs.telegram_bot_token or "").strip()
    chat_ids = _parse_chat_ids(gs.telegram_admin_chat_ids)
    if not token or not chat_ids:
        return None
    return {
        "gs": gs,
        "token": token,
        "chat_ids": chat_ids,
        "secret": (gs.telegram_webhook_secret or "").strip(),
    }


def _telegram_api(token, method, payload):
    """Panggil Bot API. Return dict response (kosong bila gagal)."""
    url = f"{TELEGRAM_API_BASE}/bot{token}/{method}"
    try:
        resp = requests.post(url, json=payload, timeout=10)
        try:
            data = resp.json()
        except ValueError:
            data = {}
        if not resp.ok or (isinstance(data, dict) and data.get("ok") is False):
            logger.warning("Telegram API %s gagal: status=%s body=%s", method, resp.status_code, data)
        return data if isinstance(data, dict) else {}
    except requests.RequestException as exc:
        logger.warning("Telegram API %s error: %s", method, exc)
        return {}


def _send_message(token, chat_id, text, reply_markup=None):
    payload = {"chat_id": chat_id, "text": text}
    if reply_markup:
        payload["reply_markup"] = reply_markup
    return _telegram_api(token, "sendMessage", payload)


def _edit_message(token, chat_id, message_id, text, reply_markup=None):
    if not message_id:
        return {}
    payload = {"chat_id": chat_id, "message_id": message_id, "text": text}
    if reply_markup is not None:
        payload["reply_markup"] = reply_markup
    return _telegram_api(token, "editMessageText", payload)


def _answer_callback(token, callback_id, text="", show_alert=False):
    payload = {"callback_query_id": callback_id}
    if text:
        payload["text"] = str(text)[:200]
        payload["show_alert"] = show_alert
    return _telegram_api(token, "answerCallbackQuery", payload)


def _format_money(value):
    try:
        amount = Decimal(str(value or 0))
    except (InvalidOperation, ValueError, TypeError):
        amount = Decimal("0")
    return "Rp " + f"{amount:,.0f}".replace(",", ".")


def _bank_label(code):
    if not code:
        return "-"
    name = ERBAOPAY_BANK_CODES.get(code)
    return f"{name} ({code})" if name else code


def _format_withdrawal_message(wd, header="Withdrawal"):
    dest = wd.effective_payout_destination()
    user = getattr(wd, "user", None)
    user_label = (
        (getattr(user, "phone", "") or getattr(user, "username", "") or str(getattr(user, "pk", "-")))
        if user else "-"
    )
    lines = [
        f"{header} #{wd.pk}",
        f"Status: {wd.status}",
        f"User: {user_label}",
        f"Request: {_format_money(wd.amount)}",
        f"Fee: {_format_money(wd.fee)}",
        f"Payout: {_format_money(wd.net_amount or wd.amount)}",
        f"Bank: {_bank_label(dest['bank_code'])}",
        f"No. rekening: {dest['account_number'] or '-'}",
        f"Atas nama: {dest['account_name'] or '-'}",
    ]
    service = getattr(wd, "withdrawal_service", None)
    if service:
        lines.append(f"Jasa: {service.name}")
    if wd.note:
        lines.append(f"Catatan: {str(wd.note)[:400]}")
    return "\n".join(lines)


def _pending_keyboard(wd_id):
    return {
        "inline_keyboard": [
            [
                {"text": "ACC via Erbaopay", "callback_data": f"wd:approve:{wd_id}"},
                {"text": "Tolak", "callback_data": f"wd:reject:{wd_id}"},
            ],
            [
                {"text": "Edit Amount", "callback_data": f"wd:edit_amount:{wd_id}"},
                {"text": "Edit Bank", "callback_data": f"wd:edit_bank:{wd_id}"},
            ],
        ]
    }


def _reject_confirm_keyboard(wd_id):
    return {
        "inline_keyboard": [
            [
                {"text": "Ya, Tolak & Refund", "callback_data": f"wd:reject_yes:{wd_id}"},
                {"text": "Batal", "callback_data": f"wd:cancel:{wd_id}"},
            ]
        ]
    }


def notify_new_withdrawal(wd):
    cfg = get_telegram_config()
    if not cfg:
        return []
    text = _format_withdrawal_message(wd, header="Withdrawal Baru")
    keyboard = _pending_keyboard(wd.pk)
    results = []
    for chat_id in cfg["chat_ids"]:
        results.append(
            _telegram_api(cfg["token"], "sendMessage", {
                "chat_id": chat_id,
                "text": text,
                "reply_markup": keyboard,
            })
        )
    return results


def _notify_worker(withdrawal_id):
    close_old_connections()
    try:
        wd = Withdrawal.objects.select_related(
            "user", "bank_account__bank", "withdrawal_service", "transaction"
        ).get(pk=withdrawal_id)
        notify_new_withdrawal(wd)
    except Exception:
        logger.exception("Gagal kirim notifikasi Telegram withdrawal #%s", withdrawal_id)
    finally:
        close_old_connections()


def queue_new_withdrawal_notification(withdrawal_id):
    """Kirim notifikasi di background hanya bila Telegram aktif & terkonfigurasi."""
    cfg = get_telegram_config()
    if not cfg:
        return False
    # ponytail: satu daemon thread per notifikasi (best-effort, tanpa retry/queue).
    # Upgrade path: Celery/RQ worker kalau volume withdrawal tinggi.
    threading.Thread(
        target=_notify_worker,
        args=(withdrawal_id,),
        daemon=True,
        name=f"tg-withdrawal-{withdrawal_id}",
    ).start()
    return True


def _load_for_display(wd_id):
    return (
        Withdrawal.objects.select_related(
            "user", "bank_account__bank", "withdrawal_service", "transaction"
        )
        .filter(pk=wd_id)
        .first()
    )


def _lock_withdrawal(wd_id):
    # of=("self",): kunci hanya baris withdrawal; select_related FK nullable
    # (bank_account/transaction/withdrawal_service) bikin outer join yang ditolak Postgres untuk FOR UPDATE.
    return (
        Withdrawal.objects.select_for_update(of=("self",))
        .select_related("user", "bank_account__bank", "withdrawal_service", "transaction")
        .filter(pk=wd_id)
        .first()
    )


def _is_authorized(cfg, chat_id, user_id):
    allowed = set(cfg["chat_ids"])
    if chat_id is not None and str(chat_id) in allowed:
        return True
    return user_id is not None and str(user_id) in allowed


def _edit_amount_prompt(wd):
    current = wd.net_amount or wd.amount
    return (
        f"Edit nominal payout Withdrawal #{wd.pk}.\n"
        f"Request: {_format_money(wd.amount)}\n"
        f"Payout saat ini: {_format_money(current)}\n"
        f"Kirim nominal baru (min {_format_money(ERBAOPAY_PAYOUT_MIN_AMOUNT)}, "
        f"maks {_format_money(ERBAOPAY_PAYOUT_MAX_AMOUNT)}, tidak boleh melebihi request).\n"
        "Ketik /cancel untuk batal."
    )


def _edit_bank_prompt(wd):
    dest = wd.effective_payout_destination()
    return (
        f"Edit bank tujuan Withdrawal #{wd.pk}.\n"
        f"Saat ini: {dest['bank_code'] or '-'} | {dest['account_number'] or '-'} | {dest['account_name'] or '-'}\n"
        "Kirim format: kode_bank|nomor_rekening|nama_pemilik\n"
        "Contoh: 014|1234567890|Budi Santoso\n"
        "Kode umum: 014 BCA, 002 BRI, 009 BNI, 008 Mandiri, 022 CIMB Niaga, 013 Permata, 4510 BSI, "
        "10001 OVO, 10002 DANA, 10003 GoPay, 10008 ShopeePay.\n"
        "Ketik /cancel untuk batal."
    )


def _parse_rupiah(text):
    cleaned = re.sub(r"(?i)\b(?:rp|idr)\b\.?", "", text or "")
    cleaned = cleaned.replace(" ", "")
    if not cleaned:
        raise InvalidOperation
    if "," in cleaned and "." in cleaned:
        cleaned = cleaned.replace(".", "").replace(",", ".")
    elif "," in cleaned:
        if re.search(r",\d{1,2}$", cleaned):
            cleaned = cleaned.replace(",", ".")
        else:
            cleaned = cleaned.replace(",", "")
    elif cleaned.count(".") > 1:
        cleaned = cleaned.replace(".", "")
    elif "." in cleaned and re.search(r"\.\d{3}$", cleaned):
        cleaned = cleaned.replace(".", "")
    if not re.fullmatch(r"\d+(\.\d+)?", cleaned):
        raise InvalidOperation
    return Decimal(cleaned).quantize(Decimal("0.01"))


def _handle_withdrawal_callback(cfg, callback_id, chat_id, message_id, action, wd_id):
    token = cfg["token"]

    if action == "approve":
        outcome = None
        result = {}
        wd = None
        with db_transaction.atomic():
            wd = _lock_withdrawal(wd_id)
            if wd is None:
                outcome = "missing"
            elif wd.status != "PENDING":
                outcome = "invalid"
            else:
                result = initiate_erbaopay_payout(wd, gs=cfg.get("gs"))
                if result.get("ok"):
                    TelegramWithdrawalState.objects.filter(withdrawal=wd).delete()
                    outcome = "ok"
                else:
                    outcome = "failed"
        if outcome == "missing":
            _answer_callback(token, callback_id, "Withdrawal tidak ditemukan", show_alert=True)
            _edit_message(token, chat_id, message_id, "Withdrawal tidak ditemukan.", _REMOVE_KEYBOARD)
            return
        if outcome == "invalid":
            text = _format_withdrawal_message(wd) + f"\n\nStatus sudah {wd.status}; tidak bisa ACC."
            _edit_message(token, chat_id, message_id, text, _REMOVE_KEYBOARD)
            _answer_callback(token, callback_id, f"Status withdrawal sudah {wd.status}", show_alert=True)
            return
        if outcome == "ok":
            text = _format_withdrawal_message(wd) + (
                f"\n\nACC terkirim via Erbaopay. Ref: {result.get('ref_id') or '-'}"
            )
            _edit_message(token, chat_id, message_id, text, _REMOVE_KEYBOARD)
            _answer_callback(token, callback_id, "ACC diproses via Erbaopay")
            return
        detail = result.get("detail") or "Erbaopay payout gagal"
        text = _format_withdrawal_message(wd) + f"\n\nGagal ACC via Erbaopay: {detail}"
        _edit_message(token, chat_id, message_id, text, _pending_keyboard(wd_id))
        _answer_callback(token, callback_id, f"Gagal: {detail}", show_alert=True)
        return

    if action == "reject":
        wd = _load_for_display(wd_id)
        if wd is None:
            _answer_callback(token, callback_id, "Withdrawal tidak ditemukan", show_alert=True)
            return
        if wd.status != "PENDING":
            _edit_message(token, chat_id, message_id, _format_withdrawal_message(wd), _REMOVE_KEYBOARD)
            _answer_callback(token, callback_id, f"Status withdrawal sudah {wd.status}", show_alert=True)
            return
        _answer_callback(token, callback_id)
        text = _format_withdrawal_message(wd) + "\n\nTolak withdrawal ini? Saldo akan dikembalikan ke user."
        _edit_message(token, chat_id, message_id, text, _reject_confirm_keyboard(wd_id))
        return

    if action == "reject_yes":
        outcome = None
        wd = None
        with db_transaction.atomic():
            wd = _lock_withdrawal(wd_id)
            if wd is None:
                outcome = "missing"
            elif wd.status != "PENDING":
                outcome = "invalid"
            else:
                # Withdrawal.save() sync transaksi + auto-refund ke saldo user
                wd.status = "REJECTED"
                wd.save(update_fields=["status"])
                TelegramWithdrawalState.objects.filter(withdrawal=wd).delete()
                outcome = "ok"
        if outcome == "missing":
            _answer_callback(token, callback_id, "Withdrawal tidak ditemukan", show_alert=True)
            return
        if outcome == "invalid":
            _edit_message(token, chat_id, message_id, _format_withdrawal_message(wd), _REMOVE_KEYBOARD)
            _answer_callback(token, callback_id, f"Status withdrawal sudah {wd.status}", show_alert=True)
            return
        text = _format_withdrawal_message(wd) + "\n\nDitolak. Saldo user sudah dikembalikan."
        _edit_message(token, chat_id, message_id, text, _REMOVE_KEYBOARD)
        _answer_callback(token, callback_id, "Withdrawal ditolak & saldo direfund")
        return

    if action == "cancel":
        wd = _load_for_display(wd_id)
        if wd is None:
            _answer_callback(token, callback_id, "Withdrawal tidak ditemukan", show_alert=True)
            return
        _answer_callback(token, callback_id, "Dibatalkan")
        if wd.status == "PENDING":
            _edit_message(token, chat_id, message_id, _format_withdrawal_message(wd), _pending_keyboard(wd_id))
        else:
            _edit_message(token, chat_id, message_id, _format_withdrawal_message(wd), _REMOVE_KEYBOARD)
        return

    if action in ("edit_amount", "edit_bank"):
        wd = _load_for_display(wd_id)
        if wd is None:
            _answer_callback(token, callback_id, "Withdrawal tidak ditemukan", show_alert=True)
            return
        if wd.status != "PENDING":
            _edit_message(token, chat_id, message_id, _format_withdrawal_message(wd), _REMOVE_KEYBOARD)
            _answer_callback(
                token, callback_id, f"Status withdrawal sudah {wd.status}; tidak bisa diedit", show_alert=True
            )
            return
        TelegramWithdrawalState.objects.update_or_create(
            chat_id=str(chat_id),
            defaults={"withdrawal": wd, "action": action, "message_id": message_id},
        )
        _answer_callback(token, callback_id)
        if action == "edit_amount":
            prompt = _edit_amount_prompt(wd)
            placeholder = "Nominal baru, contoh 50000"
        else:
            prompt = _edit_bank_prompt(wd)
            placeholder = "014|1234567890|Nama Pemilik"
        _telegram_api(token, "sendMessage", {
            "chat_id": chat_id,
            "text": prompt,
            "reply_markup": {
                "force_reply": True,
                "selective": True,
                "input_field_placeholder": placeholder,
            },
        })
        return

    _answer_callback(token, callback_id)


def _handle_callback_query(cfg, cq):
    token = cfg["token"]
    callback_id = cq.get("id") or ""
    message = cq.get("message") if isinstance(cq.get("message"), dict) else {}
    chat = message.get("chat") if isinstance(message.get("chat"), dict) else {}
    chat_id = chat.get("id")
    message_id = message.get("message_id")
    user = cq.get("from") if isinstance(cq.get("from"), dict) else {}
    user_id = user.get("id")
    if not _is_authorized(cfg, chat_id, user_id):
        _answer_callback(token, callback_id, "Tidak diizinkan", show_alert=True)
        return
    data = str(cq.get("data") or "")
    parts = data.split(":")
    if len(parts) != 3 or parts[0] != "wd":
        _answer_callback(token, callback_id)
        return
    action = parts[1]
    try:
        wd_id = int(parts[2])
    except ValueError:
        _answer_callback(token, callback_id)
        return
    try:
        _handle_withdrawal_callback(cfg, callback_id, chat_id, message_id, action, wd_id)
    except Exception:
        logger.exception("Gagal proses callback Telegram %s", data)
        _answer_callback(token, callback_id, "Terjadi kesalahan saat memproses aksi", show_alert=True)


def _apply_edit_amount(cfg, state, wd, text, chat_id):
    token = cfg["token"]
    try:
        new_amount = _parse_rupiah(text)
    except InvalidOperation:
        _send_message(
            token, chat_id,
            "Nominal tidak valid. Kirim angka saja, contoh: 50000 atau 75.000. Ketik /cancel untuk batal.",
        )
        return
    new_int = int(round(float(new_amount)))
    if new_amount <= 0 or new_int < ERBAOPAY_PAYOUT_MIN_AMOUNT or new_int > ERBAOPAY_PAYOUT_MAX_AMOUNT:
        _send_message(
            token, chat_id,
            f"Nominal payout harus antara {_format_money(ERBAOPAY_PAYOUT_MIN_AMOUNT)} dan "
            f"{_format_money(ERBAOPAY_PAYOUT_MAX_AMOUNT)}. Ketik /cancel untuk batal.",
        )
        return
    if new_amount > wd.amount:
        _send_message(
            token, chat_id,
            f"Nominal payout tidak boleh melebihi request ({_format_money(wd.amount)}). Ketik /cancel untuk batal.",
        )
        return

    outcome = None
    with db_transaction.atomic():
        locked = _lock_withdrawal(wd.pk)
        if locked is None or locked.status != "PENDING":
            TelegramWithdrawalState.objects.filter(pk=state.pk).delete()
            outcome = locked
        else:
            old_net = locked.net_amount or locked.amount
            locked.net_amount = new_amount
            locked.fee = (locked.amount - new_amount).quantize(Decimal("0.01"))
            note_line = f"Telegram edit amount: {old_net} -> {new_amount}"
            locked.note = f"{note_line}\n{locked.note}" if locked.note else note_line
            locked.updated_at = timezone.now()
            locked.save(update_fields=["net_amount", "fee", "note", "updated_at"])
            TelegramWithdrawalState.objects.filter(pk=state.pk).delete()
            outcome = locked

    if outcome is None or outcome.status != "PENDING":
        status_label = getattr(outcome, "status", "-")
        _send_message(token, chat_id, f"Withdrawal #{wd.pk} sudah berstatus {status_label}; edit dibatalkan.")
        return
    _edit_message(
        token, chat_id, state.message_id,
        _format_withdrawal_message(outcome), _pending_keyboard(outcome.pk),
    )
    _send_message(
        token, chat_id,
        f"Nominal payout Withdrawal #{outcome.pk} diubah ke {_format_money(new_amount)}. "
        "Tekan ACC via Erbaopay untuk memproses.",
    )


def _apply_edit_bank(cfg, state, wd, text, chat_id):
    token = cfg["token"]
    parts = [p.strip() for p in text.split("|")]
    if len(parts) != 3:
        _send_message(
            token, chat_id,
            "Format salah. Kirim: kode_bank|nomor_rekening|nama_pemilik. "
            "Contoh: 014|1234567890|Budi Santoso. Ketik /cancel untuk batal.",
        )
        return
    code_input, account_no, account_name = parts
    bank_code = erbaopay_bank_code(code_input)
    if not bank_code:
        _send_message(
            token, chat_id,
            f"Kode bank {code_input or '-'} tidak didukung Erbaopay. Contoh: 014 BCA, 002 BRI, 009 BNI, "
            "008 Mandiri, 022 CIMB Niaga, 013 Permata, 4510 BSI. Ketik /cancel untuk batal.",
        )
        return
    if not re.fullmatch(r"\d{5,30}", account_no):
        _send_message(token, chat_id, "Nomor rekening harus 5-30 digit angka. Ketik /cancel untuk batal.")
        return
    if not account_name or len(account_name) > 100:
        _send_message(token, chat_id, "Nama pemilik rekening wajib diisi (maks 100 karakter). Ketik /cancel untuk batal.")
        return

    outcome = None
    with db_transaction.atomic():
        locked = _lock_withdrawal(wd.pk)
        if locked is None or locked.status != "PENDING":
            TelegramWithdrawalState.objects.filter(pk=state.pk).delete()
            outcome = locked
        else:
            old_dest = locked.effective_payout_destination()
            locked.payout_bank_code = bank_code
            locked.payout_account_number = account_no
            locked.payout_account_name = account_name
            note_line = (
                f"Telegram edit bank: {old_dest['bank_code']}|{old_dest['account_number']}|{old_dest['account_name']}"
                f" -> {bank_code}|{account_no}|{account_name}"
            )
            locked.note = f"{note_line}\n{locked.note}" if locked.note else note_line
            locked.updated_at = timezone.now()
            locked.save(update_fields=[
                "payout_bank_code", "payout_account_number", "payout_account_name", "note", "updated_at",
            ])
            TelegramWithdrawalState.objects.filter(pk=state.pk).delete()
            outcome = locked

    if outcome is None or outcome.status != "PENDING":
        status_label = getattr(outcome, "status", "-")
        _send_message(token, chat_id, f"Withdrawal #{wd.pk} sudah berstatus {status_label}; edit dibatalkan.")
        return
    _edit_message(
        token, chat_id, state.message_id,
        _format_withdrawal_message(outcome), _pending_keyboard(outcome.pk),
    )
    _send_message(
        token, chat_id,
        f"Bank tujuan Withdrawal #{outcome.pk} diubah ke {ERBAOPAY_BANK_CODES.get(bank_code, bank_code)} "
        f"({bank_code}) {account_no} a.n. {account_name}. Tekan ACC via Erbaopay untuk memproses.",
    )


def _handle_message(cfg, message):
    token = cfg["token"]
    chat = message.get("chat") if isinstance(message.get("chat"), dict) else {}
    chat_id = chat.get("id")
    user = message.get("from") if isinstance(message.get("from"), dict) else {}
    user_id = user.get("id")
    if not _is_authorized(cfg, chat_id, user_id):
        return
    text = str(message.get("text") or "").strip()
    if not text:
        return
    cmd = text.split()[0].split("@")[0].lower()
    if cmd in ("/start", "/help"):
        _send_message(token, chat_id, HELP_TEXT)
        return
    state = TelegramWithdrawalState.objects.filter(chat_id=str(chat_id)).first()
    if cmd in ("/cancel", "/batal", "batal"):
        if state:
            state.delete()
            _send_message(token, chat_id, "Edit dibatalkan.")
        else:
            _send_message(token, chat_id, "Tidak ada edit yang sedang berjalan.")
        return
    if not state:
        _send_message(token, chat_id, "Tidak ada aksi yang menunggu input. Gunakan tombol pada pesan withdrawal.")
        return
    wd = _load_for_display(state.withdrawal_id)
    if wd is None:
        state.delete()
        _send_message(token, chat_id, "Withdrawal tidak ditemukan; edit dibatalkan.")
        return
    if wd.status != "PENDING":
        state.delete()
        _send_message(token, chat_id, f"Withdrawal #{wd.pk} sudah berstatus {wd.status}; edit dibatalkan.")
        return
    try:
        if state.action == "edit_amount":
            _apply_edit_amount(cfg, state, wd, text, chat_id)
        elif state.action == "edit_bank":
            _apply_edit_bank(cfg, state, wd, text, chat_id)
        else:
            state.delete()
    except Exception:
        logger.exception("Gagal memproses input Telegram untuk withdrawal #%s", wd.pk)
        _send_message(token, chat_id, "Terjadi kesalahan saat menyimpan perubahan.")


def handle_telegram_update(update, gs=None):
    cfg = get_telegram_config(gs)
    if not cfg:
        return
    if isinstance(update.get("callback_query"), dict):
        _handle_callback_query(cfg, update["callback_query"])
    elif isinstance(update.get("message"), dict):
        _handle_message(cfg, update["message"])


@csrf_exempt
@require_POST
def telegram_webhook(request, secret):
    """Webhook Telegram (plain Django view; response tidak di-encode renderer DRF)."""
    gs = _latest_settings()
    expected = (getattr(gs, "telegram_webhook_secret", "") or "").strip() if gs else ""
    if not expected or not hmac.compare_digest(str(secret or ""), expected):
        return JsonResponse({"ok": False, "detail": "invalid secret"}, status=403)
    if not gs or not gs.telegram_enabled:
        return JsonResponse({"ok": True})
    try:
        update = json.loads(request.body.decode("utf-8") or "{}")
    except (ValueError, UnicodeDecodeError):
        return JsonResponse({"ok": True})
    if isinstance(update, dict):
        try:
            handle_telegram_update(update, gs=gs)
        except Exception:
            logger.exception("Gagal memproses update Telegram")
    return JsonResponse({"ok": True})
