"""Sumber harga grafik produk: coin (CoinGecko) dan saham/futures/index (Yahoo Finance).

CoinGecko free tier itu rate limited. Setiap fetch sukses disimpan ke
CoinPriceSnapshot (harian) atau ChartPriceSnapshot (intraday/mingguan/bulanan/
tahunan), jadi kalau kena 429/timeout grafik tetap disajikan dari snapshot
terakhir yang tersimpan (gratis, tanpa API key).
"""
import logging
from datetime import datetime, timedelta, timezone as dt_timezone
from decimal import Decimal

import requests
from django.utils import timezone

from .models import ChartPriceSnapshot, CoinPriceSnapshot

logger = logging.getLogger(__name__)

COINGECKO_URL = "https://api.coingecko.com/api/v3/coins/{}/market_chart"
YAHOO_URL = "https://query1.finance.yahoo.com/v8/finance/chart/{}"
YAHOO_RANGE = "6mo"  # selalu ambil window terlebar, lalu slice sesuai request
YAHOO_HEADERS = {"User-Agent": "Mozilla/5.0"}
CHART_DAYS = (7, 14, 30, 90)
MAX_DAYS = CHART_DAYS[-1]  # selalu ambil window terlebar, lalu slice sesuai request
FRESH_SECONDS = 600  # jangan tembak upstream lebih sering dari ini per simbol
HTTP_TIMEOUT = 15

# Range & interval yang didukung endpoint chart (saham/futures/index via Yahoo).
YAHOO_RANGES = ("1d", "5d", "7d", "1mo", "3mo", "6mo", "1y", "2y", "5y", "10y", "max")
RANGE_DAYS = {
    "1d": 1, "5d": 5, "7d": 7, "1mo": 30, "3mo": 90, "6mo": 180,
    "1y": 365, "2y": 730, "5y": 1825, "10y": 3650, "max": None,
}
YAHOO_INTERVALS = ("1m", "5m", "15m", "30m", "1h", "1d", "1wk", "1mo", "1y")
DEFAULT_INTERVAL_BY_RANGE = {
    "1d": "1m", "5d": "15m", "7d": "1h", "1mo": "1d", "3mo": "1d", "6mo": "1d",
    "1y": "1wk", "2y": "1wk", "5y": "1mo", "10y": "1mo", "max": "1y",
}
# Batas range Yahoo untuk data intraday (lebih lebar akan ditolak Yahoo).
INTERVAL_MAX_DAYS = {"1m": 7, "5m": 60, "15m": 60, "30m": 60, "1h": 730}

# Simbol produk -> id CoinGecko
COIN_IDS = {
    "USDT": "tether",
    "USDC": "usd-coin",
    "BTC": "bitcoin",
    "ETH": "ethereum",
    "BNB": "binancecoin",
    "SOL": "solana",
    "ADA": "cardano",
    "DOT": "polkadot",
    "AVAX": "avalanche-2",
    "ATOM": "cosmos",
    "DOGE": "dogecoin",
    "SHIB": "shiba-inu",
    "PEPE": "pepe",
    "FLOKI": "floki",
    "BONK": "bonk",
    "XRP": "ripple",
    "TRX": "tron",
    "LTC": "litecoin",
    "LINK": "chainlink",
    "SUI": "sui",
    "TON": "the-open-network",
    "APT": "aptos",
    "NEAR": "near",
    "INJ": "injective-protocol",
    "SEI": "sei-network",
    "TIA": "celestia",
    "POL": "polygon-ecosystem-token",
    "ARB": "arbitrum",
    "OP": "optimism",
    "UNI": "uniswap",
}

# Nama produk saham/futures/index -> simbol Yahoo Finance (sumber grafik non-coin).
# Simpan per simbol (bukan nama produk) karena kolom snapshot coin max_length=20.
YAHOO_SYMBOLS = {
    "POG": "0857.HK",  # PetroChina
    "TTE": "TTE",  # TotalEnergies
    "CNO": "0883.HK",  # CNOOC
    "SKI": "096770.KS",  # SK Innovation
    "XOM": "XOM",
    "CVX": "CVX",
    "SHEL": "SHEL",
    "BP": "BP",
    "SAO": "2222.SR",  # Saudi Aramco
    "RIGD": "RELIANCE.NS",  # Reliance Industries
    "PD1!": "PA=F",
    "PL1!": "PL=F",
    "SIL1!": "SIL=F",
    "SI1!": "SI=F",
    "GC1!": "GC=F",
    "HG1!": "HG=F",
    "CL1!": "CL=F",
    "BRN1!": "BZ=F",
    "NG1!": "NG=F",
    "RB1!": "RB=F",
    "GLOBAL TECHNOLOGY INDEX": "IXN",
    "GLOBAL CLEAN ENERGY INDEX": "ICLN",
    "GLOBAL REAL ESTATE INDEX": "REET",
    "GLOBAL INFRASTRUCTURE INDEX": "IGF",
    "GLOBAL HEALTHCARE INDEX": "IXJ",
    "SEMICONDUCTOR INDEX": "SOXX",
    "GLOBAL FINANCIALS INDEX": "IXG",
    "ARTIFICIAL INTELLIGENCE INDEX": "BOTZ",
    "GLOBAL CONSUMER DISCRETIONARY INDEX": "RXI",
    "GLOBAL COMMUNICATION SERVICES INDEX": "IXP",
}


def _daily_close(points):
    """[ts_ms, price] dari CoinGecko -> {tanggal: harga terakhir hari itu}."""
    per_day = {}
    for ts_ms, price in points or []:
        day = datetime.fromtimestamp(ts_ms / 1000, tz=dt_timezone.utc).date()
        per_day[day] = price
    return per_day


def _store(coin, per_day):
    if not per_day:
        return
    CoinPriceSnapshot.objects.bulk_create(
        [
            CoinPriceSnapshot(coin=coin, day=day, price_usd=Decimal(str(price)))
            for day, price in per_day.items()
        ],
        update_conflicts=True,
        update_fields=["price_usd", "updated_at"],
        unique_fields=["coin", "day"],
    )


def _fetch_upstream(coin_id, days):
    resp = requests.get(
        COINGECKO_URL.format(coin_id),
        params={"vs_currency": "usd", "days": days},
        timeout=HTTP_TIMEOUT,
    )
    if resp.status_code != 200:
        logger.warning(
            "CoinGecko %s -> HTTP %s (rate limit?), pakai snapshot tersimpan",
            coin_id,
            resp.status_code,
        )
        return None
    return resp.json().get("prices") or []


def _fetch_yahoo_points(symbol, range_str, interval):
    """Ambil titik (datetime UTC naive, harga) dari Yahoo Finance -> list atau None."""
    resp = requests.get(
        YAHOO_URL.format(symbol),
        params={"range": range_str, "interval": interval},
        headers=YAHOO_HEADERS,
        timeout=HTTP_TIMEOUT,
    )
    if resp.status_code != 200:
        logger.warning(
            "Yahoo %s [%s/%s] -> HTTP %s (rate limit?), pakai snapshot tersimpan",
            symbol,
            range_str,
            interval,
            resp.status_code,
        )
        return None
    chart = (resp.json().get("chart") or {}).get("result") or []
    if not chart:
        return None
    timestamps = chart[0].get("timestamp") or []
    closes = ((chart[0].get("indicators") or {}).get("quote") or [{}])[0].get("close") or []
    points = []
    for ts_sec, price in zip(timestamps, closes):
        if price is None:
            continue
        ts = datetime.fromtimestamp(ts_sec, tz=dt_timezone.utc).replace(tzinfo=None)
        points.append((ts, price))
    return points


def _fetch_yahoo(symbol):
    """Ambil daily close dari Yahoo Finance -> {tanggal: harga} atau None."""
    points = _fetch_yahoo_points(symbol, YAHOO_RANGE, "1d")
    if points is None:
        return None
    return {ts.date(): price for ts, price in points}


def get_chart(coin, days):
    """Return (rows, source). None kalau simbol tidak punya mapping.

    Mendukung coin (CoinGecko) dan saham/futures/index (Yahoo Finance).
    rows bisa kosong kalau upstream gagal dan belum ada snapshot sama sekali.
    """
    name = (coin or "").strip().upper()
    coin_id = COIN_IDS.get(name)
    yahoo_symbol = None if coin_id else YAHOO_SYMBOLS.get(name)
    if not coin_id and not yahoo_symbol:
        return None
    key = name if coin_id else yahoo_symbol

    source = "cache"
    last_fetch = (
        CoinPriceSnapshot.objects.filter(coin=key)
        .order_by("-updated_at")
        .values_list("updated_at", flat=True)
        .first()
    )
    fresh = last_fetch is not None and (timezone.now() - last_fetch).total_seconds() < FRESH_SECONDS
    if not fresh:
        try:
            if coin_id:
                points = _fetch_upstream(coin_id, MAX_DAYS)
            else:
                points = _fetch_yahoo(yahoo_symbol)
        except requests.RequestException as exc:
            logger.warning("Grafik %s gagal: %s - pakai snapshot tersimpan", key, exc)
            points = None
        if points is not None:
            if coin_id:
                _store(key, _daily_close(points))
                source = "coingecko"
            else:
                _store(key, points)
                source = "yahoo"

    # USE_TZ=False di project ini, jadi pakai date() biasa (bukan timezone.localdate)
    since = datetime.now(dt_timezone.utc).date() - timedelta(days=days)
    rows = list(
        CoinPriceSnapshot.objects.filter(coin=key, day__gte=since)
        .order_by("day")
        .values("day", "price_usd")
    )
    return rows, source


def range_for_days(days):
    """Map jumlah hari (param ?days= legacy) ke range Yahoo standar."""
    for limit, rng in (
        (1, "1d"), (5, "5d"), (7, "7d"), (30, "1mo"), (90, "3mo"),
        (180, "6mo"), (365, "1y"), (730, "2y"), (1825, "5y"), (3650, "10y"),
    ):
        if days <= limit:
            return rng
    return "max"


def _fresh_seconds(interval):
    if interval == "1m":
        return 60
    if interval in ("5m", "15m", "30m", "1h"):
        return 180
    return FRESH_SECONDS


def _store_points(key, points):
    if not points:
        return
    per_ts = {ts: price for ts, price in points}
    ChartPriceSnapshot.objects.bulk_create(
        [
            ChartPriceSnapshot(key=key, ts=ts, price_usd=Decimal(str(price)))
            for ts, price in per_ts.items()
        ],
        update_conflicts=True,
        update_fields=["price_usd", "updated_at"],
        unique_fields=["key", "ts"],
    )
    ChartPriceSnapshot.objects.filter(key=key).exclude(ts__in=list(per_ts)).delete()


def _aggregate_yearly(points):
    """Ambil harga terakhir tiap tahun dari data bulanan (interval 1y)."""
    per_year = {}
    for ts, price in sorted(points):
        per_year[ts.year] = (ts, price)
    return list(per_year.values())


def get_chart_series(coin, range_str="7d", interval=None):
    """Return (rows, source, interval) untuk range/interval tertentu.

    rows berisi {day, ts, price_usd} terurut naik. None kalau simbol tanpa mapping.
    Mendukung interval 1m..1h (intraday), 1d, 1wk, 1mo, dan 1y (agregasi tahunan).
    """
    name = (coin or "").strip().upper()
    coin_id = COIN_IDS.get(name)
    yahoo_symbol = None if coin_id else YAHOO_SYMBOLS.get(name)
    if not coin_id and not yahoo_symbol:
        return None
    interval = interval or DEFAULT_INTERVAL_BY_RANGE.get(range_str, "1d")

    if coin_id:
        # CoinGecko free tier: pakai jalur harian yang sudah ada, bungkus timestamp.
        days = RANGE_DAYS.get(range_str) or MAX_DAYS
        result = get_chart(name, min(days, MAX_DAYS))
        if result is None:
            return None
        raw_rows, source = result
        rows = [
            {
                "day": row["day"],
                "ts": datetime.combine(row["day"], datetime.min.time()),
                "price_usd": row["price_usd"],
            }
            for row in raw_rows
        ]
        return rows, source, "1d"

    key = f"{yahoo_symbol}|{interval}|{range_str}"
    source = "cache"
    last_fetch = (
        ChartPriceSnapshot.objects.filter(key=key)
        .order_by("-updated_at")
        .values_list("updated_at", flat=True)
        .first()
    )
    fresh = last_fetch is not None and (timezone.now() - last_fetch).total_seconds() < _fresh_seconds(interval)
    if not fresh:
        fetch_range = range_str
        fetch_interval = interval
        if interval == "1y":
            # Yahoo tidak punya interval tahunan; ambil bulanan lalu agregasi per tahun.
            fetch_range = "max" if range_str == "max" else range_str
            fetch_interval = "1mo"
        try:
            points = _fetch_yahoo_points(yahoo_symbol, fetch_range, fetch_interval)
        except requests.RequestException as exc:
            logger.warning(
                "Grafik %s [%s/%s] gagal: %s - pakai snapshot tersimpan",
                yahoo_symbol, range_str, interval, exc,
            )
            points = None
        if points:
            if interval == "1y":
                points = _aggregate_yearly(points)
            _store_points(key, points)
            source = "yahoo"

    rows = list(
        ChartPriceSnapshot.objects.filter(key=key)
        .order_by("ts")
        .values("ts", "price_usd")
    )
    for row in rows:
        row["day"] = row["ts"].date()
    return rows, source, interval
