"""Anonymous JD CZBank two-sided quotations for market analysis."""

from datetime import datetime, timedelta, timezone
from decimal import Decimal, InvalidOperation
from hashlib import sha256
from http.client import IncompleteRead
import json
import logging
import os
import re
from ssl import SSLError
from urllib.error import URLError
from urllib.parse import urlencode
from urllib.request import Request, urlopen

from openinvest.utils.market_observation import observation_now, utc_time


log = logging.getLogger(__name__)
_JD_TRANSPORT_ERRORS = (URLError, IncompleteRead, SSLError, ConnectionError, TimeoutError)


SKU = "1961543816"
PRODUCT = f"JD:{SKU}"
PRICE_URL = "https://api.jdjygold.com/gw2/generic/hj/h5/m/cfGetLatestPriceInfo"
TERMS_URL = "https://api.jdjygold.com/gw2/generic/CfGoldWeb/h5/m/cfQueryGoldProductInfo"
PUBLIC_PAGE = f"https://m.jdjygold.com/finance-gold/gold-standard/home/?productSku={SKU}"
MAX_QUOTE_AGE = timedelta(minutes=5)
_SIZE_LIMIT = 16_384
_PRICE = re.compile(r"[0-9]+(?:\.[0-9]+)?")
_TRADE_STATUS = {0: "trading", 1: "market closed", 2: "under maintenance"}


def _unique_pairs(pairs):
    result = {}
    for name, value in pairs:
        if name in result:
            raise ValueError("duplicate JD response field")
        result[name] = value
    return result


def _response_row(raw):
    """Validate the external JSON envelope before accessing product fields."""
    if not isinstance(raw, bytes) or not 0 < len(raw) <= _SIZE_LIMIT:
        return None
    try:
        text = raw.decode("utf-8")
        response = json.loads(text, object_pairs_hook=_unique_pairs, parse_float=Decimal)
    except (InvalidOperation, ValueError, RecursionError):
        return None
    if not isinstance(response, dict) or response.get("success") is not True:
        return None
    code = response.get("resultCode")
    result = response.get("resultData")
    if type(code) is not int or code != 0 or not isinstance(result, dict) or result.get("code") != "00000000":
        return None
    row = result.get("data")
    return (text, row) if isinstance(row, dict) else None


def _decode(raw, requested, received, cutoff):
    requested, received, cutoff = map(utc_time, (requested, received, cutoff))
    if not (requested and received and cutoff and requested <= received <= cutoff):
        return None
    parsed = _response_row(raw)
    if parsed is None:
        return None
    text, row = parsed
    if (row.get("productSku") != SKU or row.get("demode") is not False
            or {"line", "dots", "dataList", "cycle", "periodType"} & row.keys()):
        return None
    stamp = row.get("time")
    if type(stamp) not in (int, str) or not re.fullmatch(r"[0-9]{13}", str(stamp)):
        return None
    seconds, millis = divmod(int(stamp), 1000)
    observed = datetime(1970, 1, 1, tzinfo=timezone.utc) + timedelta(seconds=seconds, milliseconds=millis)
    if observed > received or cutoff - observed > MAX_QUOTE_AGE:
        return None
    buy, sell = row.get("buyPrice"), row.get("sellPrice")
    if not all(type(value) in (str, int, Decimal) and _PRICE.fullmatch(str(value)) for value in (buy, sell)):
        return None
    if not 0 < Decimal(sell) <= Decimal(buy):
        return None
    return {"schema": "openinvest.jd_czbank_public_quote.v1", "product": PRODUCT, "source_url": PRICE_URL,
            "observed_at": observed.isoformat(), "requested_at": requested.isoformat(), "received_at": received.isoformat(),
            "currency": "CNY", "unit": "g", "customer_buy": str(buy), "customer_sell": str(sell),
            "source_sha256": sha256(raw).hexdigest(), "raw_response": text}


def _decode_terms(raw, requested, received, cutoff):
    requested, received, cutoff = map(utc_time, (requested, received, cutoff))
    if not (requested and received and cutoff and requested <= received <= cutoff
            and cutoff - received <= MAX_QUOTE_AGE):
        return None
    parsed = _response_row(raw)
    if parsed is None:
        return None
    text, row = parsed
    status, sku = row.get("tradeStatus"), row.get("productSku")
    if type(sku) not in (int, str) or str(sku) != SKU or type(status) is not int or status not in _TRADE_STATUS:
        return None
    rates = (row.get("buyRate"), row.get("sellRate"))
    if not all(type(rate) in (str, int, Decimal) and _PRICE.fullmatch(str(rate))
               and 0 <= Decimal(rate) <= 100 for rate in rates):
        return None
    return {
        "source_url": TERMS_URL, "product": PRODUCT, "public_trade_status": _TRADE_STATUS[status],
        "published_buy_fee_percent": str(rates[0]), "published_sell_fee_percent": str(rates[1]),
        "requested_at": requested.isoformat(), "received_at": received.isoformat(),
        "source_sha256": sha256(raw).hexdigest(), "raw_response": text,
    }


def _fetch_product(url):
    selectors = json.dumps({"productSku": SKU, "appChannel": "11"}, separators=(",", ":"))
    request = Request(url, data=urlencode({"reqData": selectors}).encode(), headers={
        "Content-Type": "application/x-www-form-urlencoded", "Referer": PUBLIC_PAGE, "Accept": "application/json",
    })
    requested = observation_now()
    with urlopen(request, timeout=7) as response:
        if response.status != 200 or response.geturl() != url:
            log.warning("jd_gold_source_unavailable", extra={
                "product": PRODUCT, "source_stage": "price" if url == PRICE_URL else "terms",
                "fetch_status": "failed", "http_status": response.status, "error_type": "unexpected_response",
            })
            return b"", requested, observation_now()
        raw = response.read(_SIZE_LIMIT + 1)
        received = observation_now()
    return raw, requested, received


def _fetch_public():
    return _fetch_product(PRICE_URL)


def _fetch_public_terms():
    return _fetch_product(TERMS_URL)


def capture_jd_gold_quote(*, fetch=None, now=None, fetch_terms=None):
    """Fetch only in an ordinary run; a fixed clock can exercise saved bytes."""
    if fetch is None:
        if now is not None or os.getenv("INVEST_TEST_ISOLATED") == "1":
            return None
        fetch = _fetch_public
        if fetch_terms is None:
            fetch_terms = _fetch_public_terms
    try:
        price_response = fetch()
    except _JD_TRANSPORT_ERRORS as exc:
        log.warning("jd_gold_source_unavailable", extra={
            "product": PRODUCT, "source_stage": "price", "fetch_status": "failed", "error_type": type(exc).__name__,
        })
        return None
    raw, requested, received = price_response
    quote = _decode(raw, requested, received, observation_now() if now is None else now)
    if quote is None or fetch_terms is None:
        return quote
    try:
        terms_response = fetch_terms()
    except _JD_TRANSPORT_ERRORS as exc:
        log.warning("jd_gold_source_unavailable", extra={
            "product": PRODUCT, "source_stage": "terms", "fetch_status": "failed", "error_type": type(exc).__name__,
        })
        terms = None
    else:
        term_bytes, term_requested, term_received = terms_response
        terms = _decode_terms(term_bytes, term_requested, term_received, observation_now() if now is None else now)
    if terms is not None and utc_time(terms["requested_at"]) >= utc_time(quote["received_at"]):
        quote["public_product_terms"] = terms
    return validate_jd_gold_quote(quote, as_of=observation_now() if now is None else now)


def validate_jd_gold_quote(observation, *, as_of):
    """Rebuild an observation from its original bytes and captured request clocks."""
    if not isinstance(observation, dict) or not isinstance(observation.get("raw_response"), str):
        return None
    raw = observation["raw_response"].encode("utf-8", errors="surrogatepass")
    rebuilt = _decode(raw, observation.get("requested_at"), observation.get("received_at"), as_of)
    if "public_product_terms" in observation:
        terms = observation["public_product_terms"]
        if rebuilt is None or not isinstance(terms, dict) or not isinstance(terms.get("raw_response"), str):
            return None
        term_bytes = terms["raw_response"].encode("utf-8", errors="surrogatepass")
        checked = _decode_terms(term_bytes, terms.get("requested_at"), terms.get("received_at"), as_of)
        if checked is None or utc_time(checked["requested_at"]) < utc_time(rebuilt["received_at"]):
            return None
        rebuilt["public_product_terms"] = checked
    return rebuilt if rebuilt == observation else None


def jd_gold_current_source_text(observation):
    """Render the parts of the public observation tied to a current posting."""
    posting = (
        f"Quote time {observation['observed_at']}. "
        f"Bank bid {observation['customer_sell']} (sellPrice), bank ask {observation['customer_buy']} (buyPrice) CNY/g.\n"
        f"Source {PRICE_URL}, requested {observation['requested_at']}, received {observation['received_at']}, "
        f"response SHA-256 {observation['source_sha256']}."
    )
    terms = observation.get("public_product_terms")
    status = (
        f"JD marks this public product as {terms['public_trade_status']} "
        f"at product metadata receipt {terms['received_at']}."
        if terms else ""
    )
    return posting, status


def jd_gold_quote_brief(observation):
    """Render public market facts without giving the quote account authority."""
    title = f"Public JD CZBank accumulation gold ({PRODUCT}), CNY per gram."
    if observation is None:
        return title + " Current independently time-bound two-sided prices are unknown."
    posting, status = jd_gold_current_source_text(observation)
    brief = (
        f"{title} {posting}\n"
        "Public JD channel observation. Account prices, additional charges, order availability and fills remain unverified."
    )
    if status:
        terms = observation["public_product_terms"]
        brief += (
            f"\n{status}\n"
            f"Public product terms report purchase fee {terms['published_buy_fee_percent']}% "
            f"and redemption fee {terms['published_sell_fee_percent']}%.\n"
            "Account-specific charges and the customer's ability to execute remain unknown.\n"
            f"Product terms source {TERMS_URL}, response SHA-256 {terms['source_sha256']}."
        )
    return brief
