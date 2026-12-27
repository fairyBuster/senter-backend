import json
import logging
import time

import requests
from django.core.management.base import BaseCommand
from django.db import close_old_connections

from withdrawal.telegram_bot import (
    TELEGRAM_API_BASE,
    _latest_settings,
    get_telegram_config,
    handle_telegram_update,
)

logger = logging.getLogger(__name__)


class Command(BaseCommand):
    help = "Polling update Telegram untuk approval withdrawal (tanpa webhook)."

    def handle(self, *args, **options):
        offset = None
        active_token = None
        while True:
            close_old_connections()
            gs = _latest_settings()
            cfg = get_telegram_config(gs)
            if not cfg:
                active_token = None
                offset = None
                time.sleep(3)
                continue

            token = cfg["token"]
            base = f"{TELEGRAM_API_BASE}/bot{token}/"
            if token != active_token:
                try:
                    requests.post(
                        base + "deleteWebhook",
                        json={"drop_pending_updates": False},
                        timeout=15,
                    )
                except requests.RequestException as exc:
                    logger.warning("Gagal deleteWebhook Telegram: %s", exc)
                    time.sleep(3)
                    continue
                active_token = token
                offset = None
                logger.info("Telegram polling aktif (webhook dihapus).")

            params = {
                "timeout": 25,
                "allowed_updates": json.dumps(["message", "callback_query"]),
            }
            if offset is not None:
                params["offset"] = offset
            try:
                resp = requests.get(base + "getUpdates", params=params, timeout=40)
                data = resp.json()
            except (requests.RequestException, ValueError) as exc:
                logger.warning("getUpdates Telegram gagal: %s", exc)
                time.sleep(3)
                continue

            if not data.get("ok"):
                desc = str(data.get("description") or "")
                logger.warning("getUpdates Telegram error: %s", desc)
                if "webhook" in desc.lower():
                    active_token = None
                time.sleep(3)
                continue

            for update in data.get("result") or []:
                if isinstance(update, dict) and "update_id" in update:
                    offset = update["update_id"] + 1
                try:
                    handle_telegram_update(update, gs=gs)
                except Exception:
                    logger.exception("Gagal memproses update Telegram")
