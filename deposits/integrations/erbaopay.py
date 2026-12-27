"""Integrasi Erbaopay (api.runzeit.com) untuk deposit (pay-in) & withdrawal (pay-out).

Auth       : X-Client-Key, X-Client-Merchant, X-Client-Time (ms), X-Client-Nonce,
             X-Client-Sign (HMAC-SHA512, 128 hex)
Signature  : HMAC_SHA512(secret, time + "." + nonce + "." + METHOD + "." + path + "." + sha256hex(rawBody))
Callback   : header & formula sama (method POST, path = path callback yang dipanggil)
Response   : {"success": bool, "code": "0000" | "E-xxxx", "message": str, "data": {...}}
Webhook    : "payment" (pay-in status_code 00 = paid) / "disbursement" (00 sukses, 01 gagal)
"""
import hashlib
import hmac
import json
import secrets
import time
from typing import Tuple

import requests

DEFAULT_API_URL = "https://api.runzeit.com"
PAYIN_PATH = "/gateway/v2/payin"
PAYOUT_PATH = "/gateway/v2/payout"
PAYIN_METHODS = ("QRIS", "BRI", "PERMATA", "BNI", "MANDIRI", "CIMB", "DANAMON")


def _sha256_hex(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def build_signature(secret: str, timestamp: str, nonce: str, method: str, path: str, raw_body: str = "") -> str:
    """HMAC_SHA512(secret, time.nonce.METHOD.path.sha256hex(raw_body)) -> lowercase hex."""
    message = ".".join([
        str(timestamp),
        str(nonce),
        (method or "").upper(),
        path,
        _sha256_hex(raw_body or ""),
    ])
    return hmac.new(secret.encode("utf-8"), message.encode("utf-8"), hashlib.sha512).hexdigest()


def build_headers(api_key: str, merchant_code: str, secret: str, method: str, path: str,
                  raw_body: str = "", timestamp: str = None, nonce: str = None) -> dict:
    ts = timestamp or str(int(time.time() * 1000))
    nc = nonce or secrets.token_hex(8)
    return {
        "Content-Type": "application/json",
        "Accept": "application/json",
        "X-Client-Key": api_key,
        "X-Client-Merchant": merchant_code,
        "X-Client-Time": ts,
        "X-Client-Nonce": nc,
        "X-Client-Sign": build_signature(secret, ts, nc, method, path, raw_body),
    }


def post_json(api_key: str, merchant_code: str, secret: str, path: str, payload: dict,
              base_url: str = DEFAULT_API_URL, timeout: int = 30) -> Tuple[dict, int]:
    """Kirim request POST JSON ke Erbaopay. Return (response_dict, http_status)."""
    body = json.dumps(payload, separators=(",", ":"), ensure_ascii=False)
    headers = build_headers(api_key, merchant_code, secret, "POST", path, body)
    url = f"{(base_url or DEFAULT_API_URL).rstrip('/')}{path}"
    resp = requests.post(url, data=body.encode("utf-8"), headers=headers, timeout=timeout)
    try:
        data = resp.json()
    except Exception:
        data = {}
    return data, resp.status_code


def get_json(api_key: str, merchant_code: str, secret: str, path: str,
             base_url: str = DEFAULT_API_URL, timeout: int = 30) -> Tuple[dict, int]:
    """Kirim request GET ke Erbaopay. Return (response_dict, http_status)."""
    headers = build_headers(api_key, merchant_code, secret, "GET", path, "")
    url = f"{(base_url or DEFAULT_API_URL).rstrip('/')}{path}"
    resp = requests.get(url, headers=headers, timeout=timeout)
    try:
        data = resp.json()
    except Exception:
        data = {}
    return data, resp.status_code


def verify_callback_signature(secret: str, timestamp: str, nonce: str, method: str, path: str,
                              raw_body: str, signature: str) -> bool:
    if not secret or not timestamp or not nonce or not signature:
        return False
    expected = build_signature(secret, timestamp, nonce, method, path, raw_body)
    return hmac.compare_digest(expected, signature.strip().lower())
