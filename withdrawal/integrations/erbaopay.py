"""Pemetaan kode bank aplikasi ke kode payout Erbaopay (IDR).

Erbaopay memakai kode bank numerik klasik Indonesia (014 = BCA, 002 = BRI) dan
kode 10001-10009 untuk e-wallet. Payout hanya bank/e-wallet yang ada di daftar
statis dokumentasi Erbaopay (https://api.runzeit.com, halaman Bank codes).
"""
from urllib.parse import quote

from deposits.integrations.erbaopay import (
    DEFAULT_API_URL,
    PAYOUT_PATH,
    get_json,
)

# kode tujuan payout yang didukung Erbaopay (sumber: dokumentasi bank codes)
ERBAOPAY_BANK_CODES = {
    "014": "BCA",
    "009": "BNI",
    "002": "BRI",
    "008": "Mandiri",
    "022": "CIMB Niaga",
    "013": "Permata",
    "011": "Danamon",
    "016": "Maybank",
    "019": "Panin",
    "020": "Bank Syariah Mandiri",
    "021": "BJB",
    "023": "UOB",
    "028": "OCBC NISP",
    "031": "Citibank",
    "037": "Artha Graha",
    "041": "HSBC",
    "042": "MUFG Bank",
    "046": "DBS",
    "050": "Standard Chartered",
    "054": "Capital Indonesia",
    "060": "Rabobank",
    "061": "ANZ Indonesia",
    "068": "Woori Indonesia",
    "069": "Bank of China",
    "097": "Mayapada",
    "113": "BPD Jateng",
    "114": "BPD Jatim",
    "116": "BPD Aceh",
    "121": "BPD Lampung",
    "128": "BPD NTB",
    "129": "BPD Bali",
    "131": "BPD Maluku Malut",
    "132": "BPD Papua",
    "145": "BNP",
    "147": "Muamalat",
    "151": "Mestika",
    "153": "Sinarmas",
    "157": "Maspion",
    "161": "Ganesha",
    "164": "ICBC",
    "167": "QNB Indonesia",
    "200": "BTN",
    "212": "Woori Saudara",
    "213": "BTPN",
    "425": "BJB Syariah",
    "426": "Mega",
    "441": "Bukopin",
    "472": "Jasa Jakarta",
    "484": "Hana",
    "490": "Neo Commerce",
    "498": "SBI Indonesia",
    "501": "Digital BCA",
    "503": "Nationalnobu",
    "506": "Mega Syariah",
    "513": "Ina Perdana",
    "521": "Bukopin Syariah",
    "523": "Sahabat Sampoerna",
    "535": "SeaBank",
    "536": "BCA Syariah",
    "542": "Bank Jago",
    "566": "Victoria International",
    "949": "CTBC Indonesia",
    "950": "Commonwealth",
    "4510": "BSI",
    "10001": "OVO",
    "10002": "DANA",
    "10003": "GoPay",
    "10008": "ShopeePay",
    "10009": "LinkAja",
}


def erbaopay_bank_code(app_code: str) -> str:
    """Kembalikan kode payout Erbaopay, atau '' bila bank tidak didukung."""
    code = (app_code or "").strip()
    return code if code in ERBAOPAY_BANK_CODES else ""


def erbaopay_withdraw_status(api_key: str, merchant_code: str, secret: str, ref_id: str,
                             base_url: str = DEFAULT_API_URL, timeout: int = 20):
    """Ambil status transfer terbaru: GET /gateway/v2/payout/{ref_id}."""
    return get_json(api_key, merchant_code, secret,
                    f"{PAYOUT_PATH}/{quote(str(ref_id), safe='')}",
                    base_url=base_url, timeout=timeout)
