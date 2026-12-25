"""TOTP (RFC 6238) helpers for the authenticator feature.

Implemented with the Python standard library so no extra dependency is needed
for code generation/verification. QR rendering uses the already-pinned
`qrcode` package (SVG output, no Pillow required).
"""
import base64
import hashlib
import hmac
import io
import secrets
import struct
import time
from urllib.parse import quote

import qrcode
import qrcode.image.svg

ISSUER = 'Sentra'
DIGITS = 6
PERIOD = 30
# 10 random bytes -> 16 base32 characters (80 bit), formatted as 4 groups of 4.
SECRET_BYTES = 10


def generate_totp_secret():
    raw = secrets.token_bytes(SECRET_BYTES)
    return base64.b32encode(raw).decode('ascii').rstrip('=')


def normalize_secret(secret):
    return ''.join(str(secret or '').split()).upper().replace('=', '')


def format_secret(secret):
    normalized = normalize_secret(secret)
    return ' '.join(normalized[i:i + 4] for i in range(0, len(normalized), 4))


def _hotp(secret_b32, counter):
    normalized = normalize_secret(secret_b32)
    padding = '=' * ((8 - len(normalized) % 8) % 8)
    key = base64.b32decode(normalized + padding)
    digest = hmac.new(key, struct.pack('>Q', counter), hashlib.sha1).digest()
    offset = digest[-1] & 0x0F
    value = struct.unpack('>I', digest[offset:offset + 4])[0] & 0x7FFFFFFF
    return str(value % (10 ** DIGITS)).zfill(DIGITS)


def totp_now(secret_b32, at=None):
    timestamp = time.time() if at is None else float(at)
    return _hotp(secret_b32, int(timestamp // PERIOD))


def verify_totp(secret_b32, code, at=None, window=1):
    """Verify a 6-digit TOTP code allowing +/- `window` steps of clock skew."""
    if not normalize_secret(secret_b32):
        return False
    candidate = ''.join(ch for ch in str(code or '') if ch.isdigit())
    if len(candidate) != DIGITS:
        return False
    timestamp = time.time() if at is None else float(at)
    counter = int(timestamp // PERIOD)
    for offset in range(-window, window + 1):
        try:
            expected = _hotp(secret_b32, counter + offset)
        except Exception:
            return False
        if hmac.compare_digest(expected, candidate):
            return True
    return False


def build_otpauth_uri(secret_b32, account_label, issuer=ISSUER):
    normalized = normalize_secret(secret_b32)
    label = f"{quote(issuer, safe='')}:{quote(str(account_label or ''), safe='')}"
    issuer_query = quote(issuer, safe='')
    return (
        f'otpauth://totp/{label}?secret={normalized}'
        f'&issuer={issuer_query}&algorithm=SHA1&digits={DIGITS}&period={PERIOD}'
    )


def build_qr_data_uri(otpauth_uri):
    qr = qrcode.QRCode(
        version=None,
        error_correction=qrcode.constants.ERROR_CORRECT_M,
        box_size=8,
        border=2,
    )
    qr.add_data(otpauth_uri)
    qr.make(fit=True)
    img = qr.make_image(image_factory=qrcode.image.svg.SvgPathImage)
    buf = io.BytesIO()
    img.save(buf)
    encoded = base64.b64encode(buf.getvalue()).decode('ascii')
    return f'data:image/svg+xml;base64,{encoded}'
