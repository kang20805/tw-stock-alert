import datetime
import gzip
import html as html_lib
import json
import math
import os
import re
import sys
import time
import traceback
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path

BASE_DIR = Path(__file__).resolve().parent
PORTFOLIO_PATH = BASE_DIR.parent / "portfolio.json"
EXPIRY_CACHE_PATH = BASE_DIR / "warrant_expiry_cache.json"
COOLDOWN_PATH = BASE_DIR.parent / "state" / "alert_cooldown.json"
LEGACY_MA5_COOLDOWN_PATH = BASE_DIR.parent / "state" / "ma5_cooldown.json"
HIST_CACHE_PATH = BASE_DIR.parent / "state" / "hist_cache.json"
NAME_CACHE_PATH = BASE_DIR.parent / "state" / "name_cache.json"
INDUSTRY_CACHE_PATH = BASE_DIR.parent / "state" / "industry_cache.json"
ALERT_COOLDOWN_SECONDS = 3600  # 1 小時

DEFAULT_INDUSTRY_MAP: dict[str, str] = {
    "0050": "台灣大型股 ETF（追蹤臺灣50指數）",
    "2330": "晶圓代工",
    "3702": "半導體通路／IC 代理",
    "2355": "PCB 印刷電路板",
}

MIS_HEADERS = {
    "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36",
    "Referer": "https://mis.twse.com.tw/stock/fibest.jsp",
    "Accept-Encoding": "gzip, deflate",
}

WEB_HEADERS = {
    "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36",
    "Accept-Language": "zh-TW,zh;q=0.9,en;q=0.8",
    "Accept-Encoding": "gzip, deflate",
}

EXPIRY_KEYS = ("expiry_date", "expire_date", "maturity_date", "due_date", "到期日")


def load_alert_cooldown() -> dict[str, dict[str, float]]:
    state: dict[str, dict[str, float]] = {"ma5": {}, "boll": {}, "pct": {}}
    target = COOLDOWN_PATH if COOLDOWN_PATH.exists() else (LEGACY_MA5_COOLDOWN_PATH if LEGACY_MA5_COOLDOWN_PATH.exists() else None)
    if not target:
        return state
    try:
        raw = json.loads(target.read_text(encoding="utf-8"))
        if not isinstance(raw, dict):
            return state
        if "ma5" in raw or "boll" in raw or "pct" in raw:
            state["ma5"] = {str(k): float(v) for k, v in (raw.get("ma5") or {}).items()}
            state["boll"] = {str(k): float(v) for k, v in (raw.get("boll") or {}).items()}
            state["pct"] = {str(k): float(v) for k, v in (raw.get("pct") or {}).items()}
        else:
            state["ma5"] = {str(k): float(v) for k, v in raw.items()}
    except Exception:
        pass
    return state


def save_alert_cooldown(state: dict[str, dict[str, float]]) -> None:
    COOLDOWN_PATH.parent.mkdir(parents=True, exist_ok=True)
    COOLDOWN_PATH.write_text(json.dumps(state, ensure_ascii=False, indent=2), encoding="utf-8")


def load_daily_hist_cache(today_tpe: datetime.date) -> dict[str, list[float]]:
    if not HIST_CACHE_PATH.exists():
        return {}
    try:
        payload = json.loads(HIST_CACHE_PATH.read_text(encoding="utf-8"))
        if str(payload.get("date") or "") != today_tpe.isoformat():
            return {}
        items = payload.get("items") or {}
        out: dict[str, list[float]] = {}
        for k, vals in items.items():
            if isinstance(vals, list) and vals:
                out[str(k)] = [float(x) for x in vals]
        return out
    except Exception:
        return {}


def save_daily_hist_cache(today_tpe: datetime.date, items: dict[str, list[float]]) -> None:
    if not items:
        return
    try:
        HIST_CACHE_PATH.parent.mkdir(parents=True, exist_ok=True)
        HIST_CACHE_PATH.write_text(
            json.dumps({"date": today_tpe.isoformat(), "items": items}, ensure_ascii=False, indent=2),
            encoding="utf-8",
        )
    except Exception as exc:
        print(f"[warn] 寫入歷史收盤快取失敗：{exc}")


def load_name_cache() -> dict[str, str]:
    if not NAME_CACHE_PATH.exists():
        return {}
    try:
        raw = json.loads(NAME_CACHE_PATH.read_text(encoding="utf-8"))
        if not isinstance(raw, dict):
            return {}
        return {str(k).strip(): str(v).strip() for k, v in raw.items() if str(k).strip() and str(v).strip()}
    except Exception:
        return {}


def save_name_cache(mapping: dict[str, str]) -> None:
    clean = {str(k).strip(): str(v).strip() for k, v in mapping.items() if str(k).strip() and str(v).strip()}
    if not clean:
        return
    try:
        NAME_CACHE_PATH.parent.mkdir(parents=True, exist_ok=True)
        NAME_CACHE_PATH.write_text(json.dumps(clean, ensure_ascii=False, indent=2), encoding="utf-8")
    except Exception as exc:
        print(f"[warn] 寫入名稱快取失敗：{exc}")


def load_industry_cache() -> dict[str, str]:
    merged = dict(DEFAULT_INDUSTRY_MAP)
    if not INDUSTRY_CACHE_PATH.exists():
        return merged
    try:
        raw = json.loads(INDUSTRY_CACHE_PATH.read_text(encoding="utf-8"))
        if isinstance(raw, dict):
            for k, v in raw.items():
                if str(k).strip() and str(v).strip():
                    merged[str(k).strip()] = str(v).strip()
    except Exception:
        pass
    return merged


def save_industry_cache(mapping: dict[str, str]) -> None:
    clean = {str(k).strip(): str(v).strip() for k, v in mapping.items() if str(k).strip() and str(v).strip()}
    if not clean:
        return
    try:
        INDUSTRY_CACHE_PATH.parent.mkdir(parents=True, exist_ok=True)
        INDUSTRY_CACHE_PATH.write_text(json.dumps(clean, ensure_ascii=False, indent=2), encoding="utf-8")
    except Exception as exc:
        print(f"[warn] 寫入產業快取失敗：{exc}")


def filter_due_hits(
    hits: list[tuple[str, str, float, float, float]],
    bucket: dict[str, float],
    now_ts: float,
    cooldown_seconds: int = ALERT_COOLDOWN_SECONDS,
    label: str = "",
) -> list[tuple[str, str, float, float, float]]:
    due = []
    for code, display_name, price, ref_val, diff_pct in hits:
        last_ts = bucket.get(code, 0.0)
        elapsed = now_ts - last_ts
        if elapsed >= cooldown_seconds:
            due.append((code, display_name, price, ref_val, diff_pct))
            bucket[code] = now_ts
        else:
            remain = int(cooldown_seconds - elapsed)
            print(f"[info] Cooldown skip ({label}) {display_name}({code}), remain={remain}s")
    return due


def load_portfolio() -> list[dict]:
    if not PORTFOLIO_PATH.exists():
        raise RuntimeError(f"找不到設定檔：{PORTFOLIO_PATH}")
    data = json.loads(PORTFOLIO_PATH.read_text(encoding="utf-8"))
    if not isinstance(data, list) or not data:
        raise RuntimeError("portfolio.json 格式錯誤或清單為空（最外層必須是 [...] 陣列）")
    return data


def detect_slot(now_tpe: datetime.datetime) -> str:
    override = (os.environ.get("SLOT_OVERRIDE") or "").strip()
    if override:
        return override
    hm = (now_tpe.hour, now_tpe.minute)
    if hm < (10, 0):
        return "開盤"
    if hm < (12, 30):
        return "盤中"
    return "尾盤"


def http_get_bytes(
    url: str,
    headers: dict | None = None,
    timeout: int = 22,
    retries: int = 3,
    backoff: float = 1.5,
) -> bytes:
    last_exc: Exception | None = None
    for attempt in range(retries):
        try:
            req = urllib.request.Request(url, headers=headers or {"User-Agent": "Mozilla/5.0"})
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                raw = resp.read()
                enc = (resp.headers.get("Content-Encoding") or "").lower()
                if "gzip" in enc or raw[:2] == b"\x1f\x8b":
                    try:
                        raw = gzip.decompress(raw)
                    except Exception:
                        pass
                return raw
        except urllib.error.HTTPError as exc:
            last_exc = exc
            if exc.code not in (429, 500, 502, 503, 504) or attempt == retries - 1:
                raise
        except Exception as exc:
            last_exc = exc
            if attempt == retries - 1:
                raise
        sleep_sec = backoff * (2**attempt)
        print(f"[warn] HTTP retry {attempt + 1}/{retries - 1} in {sleep_sec:.1f}s ({url[:75]}): {last_exc}")
        time.sleep(sleep_sec)
    raise last_exc or RuntimeError("HTTP request failed")


def http_get_json(url: str, headers: dict | None = None, timeout: int = 22, retries: int = 3):
    raw = http_get_bytes(url, headers=headers, timeout=timeout, retries=retries).decode("utf-8", errors="replace").strip()
    if not raw:
        return None
    return json.loads(raw)


def parse_float(v):
    if v is None:
        return None
    s = str(v).strip().replace(",", "").replace("%", "")
    if s in ("", "-", "--", "除息", "除權"):
        return None
    try:
        return float(s)
    except ValueError:
        return None


def normalize_date_str(raw: str) -> str:
    s = str(raw or "").strip().replace(".", "-").replace("/", "-")
    if not s:
        return ""
    m = re.fullmatch(r"(\d{4})-?(\d{1,2})-?(\d{1,2})", s)
    if m:
        y, mo, d = int(m.group(1)), int(m.group(2)), int(m.group(3))
        if y < 1911:
            y += 1911
        try:
            return datetime.date(y, mo, d).isoformat()
        except ValueError:
            return ""
    m_roc = re.fullmatch(r"(\d{2,3})-(\d{1,2})-(\d{1,2})", s)
    if m_roc:
        y = int(m_roc.group(1)) + 1911
        mo, d = int(m_roc.group(2)), int(m_roc.group(3))
        try:
            return datetime.date(y, mo, d).isoformat()
        except ValueError:
            return ""
    return ""


def load_expiry_cache(today_tpe: datetime.date, max_age_days: int = 3) -> dict[str, str]:
    if (os.environ.get("FORCE_REFRESH_EXPIRY") or "").strip() == "1":
        return {}
    if not EXPIRY_CACHE_PATH.exists():
        return {}
    try:
        payload = json.loads(EXPIRY_CACHE_PATH.read_text(encoding="utf-8"))
        cached_date = datetime.date.fromisoformat(str(payload.get("date") or ""))
        if (today_tpe - cached_date).days > max_age_days:
            return {}
        items = payload.get("items") or {}
        return {
            str(k).strip(): str(v).strip()
            for k, v in items.items()
            if k and normalize_date_str(str(v))
        }
    except Exception:
        return {}


def save_expiry_cache(today_tpe: datetime.date, mapping: dict[str, str]) -> None:
    clean_map = {k: v for k, v in mapping.items() if k and normalize_date_str(v)}
    if not clean_map:
        return
    try:
        EXPIRY_CACHE_PATH.write_text(
            json.dumps({"date": today_tpe.isoformat(), "items": clean_map}, ensure_ascii=False, indent=2),
            encoding="utf-8",
        )
    except Exception as exc:
        print(f"[warn] 寫入權證到期日快取失敗：{exc}")


def _decode_html(raw: bytes) -> str:
    for enc in ("utf-8", "big5", "cp950"):
        try:
            return raw.decode(enc)
        except UnicodeDecodeError:
            continue
    return ""


def _plain_text(html_text: str) -> str:
    plain = re.sub(r"<script\b[^>]*>.*?</script>|<style\b[^>]*>.*?</style>", " ", html_text, flags=re.S | re.I)
    plain = re.sub(r"<[^>]+>", " ", plain)
    plain = html_lib.unescape(plain)
    return re.sub(r"\s+", " ", plain).strip()


def _extract_title_name(html_text: str, code: str) -> str:
    m_title = re.search(r"<title[^>]*>(.*?)</title>", html_text, flags=re.S | re.I)
    if not m_title:
        return ""
    t = html_lib.unescape(m_title.group(1)).strip()
    t = re.split(r"[-|｜_—]", t)[0].strip()
    t = re.sub(rf"\(?{re.escape(code)}\)?", "", t).strip()
    if len(t) >= 2 and "權證查詢" not in t and "Error" not in t:
        return t
    return ""


def fetch_stock_industry_map(needed_codes: set[str], cache: dict[str, str]) -> tuple[dict[str, str], bool]:
    missing = sorted(c for c in needed_codes if c not in cache)
    if not missing:
        return cache, False

    dirty = False
    openapi_urls = [
        "https://openapi.twse.com.tw/v1/opendata/t187ap03_L",
        "https://www.tpex.org.tw/openapi/v1/mopsfin_t187ap03_O",
    ]
    sector_code_map = {
        "01": "水泥工業", "02": "食品工業", "03": "塑膠工業", "04": "紡織纖維",
        "05": "電機機械", "06": "電器電纜", "08": "玻璃陶瓷", "09": "造紙工業",
        "10": "鋼鐵工業", "11": "橡膠工業", "12": "汽車工業", "14": "建材營造",
        "15": "航運業", "16": "觀光餐旅", "17": "金融保險", "18": "貿易百貨",
        "20": "其他", "21": "化學工業", "22": "生技醫療", "23": "油電燃氣",
        "24": "半導體業", "25": "電腦及週邊設備業", "26": "光電業", "27": "通信網路業",
        "28": "電子零組件業", "29": "電子通路業", "30": "資訊服務業", "31": "其他電子業",
        "32": "文化創意業", "33": "農業科技業", "34": "電子商務", "35": "綠能環保",
        "36": "數位雲端", "37": "運動休閒", "38": "居家生活",
    }

    for url in openapi_urls:
        if not missing:
            break
        try:
            data = http_get_json(url, timeout=12, retries=1)
            if not isinstance(data, list):
                continue
            for row in data:
                if not isinstance(row, dict):
                    continue
                code = str(row.get("公司代號") or row.get("SecuritiesCompanyCode") or row.get("Code") or "").strip()
                if code not in missing:
                    continue
                raw_ind = str(
                    row.get("產業別") or row.get("Industry") or row.get("Sector") or row.get("市場別") or ""
                ).strip()
                ind_name = sector_code_map.get(raw_ind, raw_ind)
                if ind_name:
                    cache[code] = ind_name
                    dirty = True
                    missing.remove(code)
        except Exception as exc:
            print(f"[warn] 產業別查詢失敗 ({url})：{exc}")

    return cache, dirty


def fetch_yahoo_quote(code: str) -> dict | None:
    url = f"https://tw.stock.yahoo.com/quote/{urllib.parse.quote(code)}.TW"
    headers = dict(WEB_HEADERS, Referer="https://tw.stock.yahoo.com/")
    try:
        html_text = _decode_html(http_get_bytes(url, headers=headers, timeout=15, retries=2))
    except Exception as exc:
        print(f"[warn] Yahoo 查價失敗 ({code})：{exc}")
        return None
    if not html_text:
        return None

    price = None
    pct = None
    name = ""

    m_price = re.search(r'"regularMarketPrice"\s*:\s*\{[^}]*"raw"\s*:\s*([0-9.]+)', html_text)
    if not m_price:
        m_price = re.search(r'"regularMarketPrice"\s*:\s*([0-9.]+)', html_text)
    if m_price:
        price = parse_float(m_price.group(1))

    m_pct = re.search(r'"regularMarketChangePercent"\s*:\s*\{[^}]*"raw"\s*:\s*(-?[0-9.]+)', html_text)
    if not m_pct:
        m_pct = re.search(r'"regularMarketChangePercent"\s*:\s*(-?[0-9.]+)', html_text)
    if m_pct:
        pct = parse_float(m_pct.group(1))

    m_name = re.search(r'"(?:shortName|longName|symbolName|stockName)"\s*:\s*"([^"]+)"', html_text)
    if m_name:
        name = html_lib.unescape(m_name.group(1)).strip()

    if price is None:
        plain = _plain_text(html_text)
        m_txt = re.search(rf"{re.escape(code)}[^0-9]{{0,20}}([0-9]+(?:\.[0-9]+)?)\s*([+-]?[0-9]+(?:\.[0-9]+)?%)", plain)
        if m_txt:
            price = parse_float(m_txt.group(1))
            pct = parse_float(m_txt.group(2))

    if not name:
        title_name = _extract_title_name(html_text, code)
        if title_name:
            name = title_name.replace(".TW", "").strip()

    if price is None:
        return None

    return {
        "name": name,
        "price": price,
        "has_trade": True,
        "pct": pct,
        "source": "yahoo",
    }


def fetch_cmoney_detail(code: str) -> dict:
    url = f"https://www.cmoney.tw/finance/warrantsquery.aspx?warrant={urllib.parse.quote(code)}"
    headers = dict(WEB_HEADERS, Referer="https://www.cmoney.tw/finance/")
    html_text = _decode_html(http_get_bytes(url, headers=headers, timeout=15, retries=2))
    if not html_text:
        return {}
    plain = _plain_text(html_text)
    out: dict = {}

    title_name = _extract_title_name(html_text, code)
    if title_name:
        out["name"] = title_name

    m_exp = re.search(r"(?:到期日|最後交易日)[^0-9]{0,25}(\d{4}[/\-.]\d{1,2}[/\-.]\d{1,2})", plain)
    if m_exp:
        out["expiry_date"] = normalize_date_str(m_exp.group(1))

    m_rem = re.search(r"剩餘天數[^0-9-]{0,15}(-?\d+)\s*天", plain)
    if m_rem:
        out["rem_days_web"] = int(m_rem.group(1))

    m_fair = re.search(r"(?:理論價|合理價)[^0-9.]{0,20}(\d+(?:\.\d+)?)", plain)
    if m_fair:
        out["fair_price"] = parse_float(m_fair.group(1))
    return out


def fetch_histock_detail(code: str) -> dict:
    url = f"https://histock.tw/stock/warrantinfo.aspx?no={urllib.parse.quote(code)}"
    headers = dict(WEB_HEADERS, Referer="https://histock.tw/")
    html_text = _decode_html(http_get_bytes(url, headers=headers, timeout=15, retries=2))
    if not html_text:
        return {}
    plain = _plain_text(html_text)
    out: dict = {}

    title_name = _extract_title_name(html_text, code)
    if title_name:
        out["name"] = title_name

    m_exp = re.search(r"(?:到期日|最後交易日)[^0-9]{0,25}(\d{4}[/\-.]\d{1,2}[/\-.]\d{1,2})", plain)
    if m_exp:
        out["expiry_date"] = normalize_date_str(m_exp.group(1))

    m_fair = re.search(r"理論價格[^0-9.]{0,20}(\d+(?:\.\d+)?)", plain)
    if m_fair:
        out["fair_price"] = parse_float(m_fair.group(1))

    m_strike = re.search(r"履約價[^0-9.]{0,20}(\d+(?:\.\d+)?)", plain)
    if m_strike:
        out["strike"] = parse_float(m_strike.group(1))

    m_cr = re.search(r"(?:行使比例|執行比例)[^0-9.]{0,20}(\d+(?:\.\d+)?)", plain)
    if m_cr:
        out["cr"] = parse_float(m_cr.group(1))

    out["is_put"] = "認售" in plain and "認購" not in plain
    return out


def bs_warrant_price(
    spot: float,
    strike: float,
    days: int,
    rate: float = 0.017,
    vol: float = 0.35,
    is_put: bool = False,
) -> float | None:
    if spot <= 0 or strike <= 0 or days <= 0 or vol <= 0:
        return None
    t = days / 365.0
    sqrt_t = math.sqrt(t)
    d1 = (math.log(spot / strike) + (rate + 0.5 * vol * vol) * t) / (vol * sqrt_t)
    d2 = d1 - vol * sqrt_t
    norm_cdf = lambda x: 0.5 * (1.0 + math.erf(x / math.sqrt(2.0)))
    if not is_put:
        return spot * norm_cdf(d1) - strike * math.exp(-rate * t) * norm_cdf(d2)
    return strike * math.exp(-rate * t) * norm_cdf(-d2) - spot * norm_cdf(-d1)


def fetch_warrant_info_map(
    today_tpe: datetime.date, needed_codes: set[str]
) -> tuple[dict[str, str], dict[str, dict]]:
    if not needed_codes:
        return {}, {}

    expiry_map = load_expiry_cache(today_tpe, max_age_days=3)
    detail_map: dict[str, dict] = {}
    fetched_expiry: dict[str, str] = dict(expiry_map)

    for idx, code in enumerate(sorted(needed_codes)):
        if idx > 0:
            time.sleep(0.35)
        merged: dict = {}
        for fn in (fetch_cmoney_detail, fetch_histock_detail):
            try:
                d = fn(code)
                for k, v in d.items():
                    if v is not None and v != "" and k not in merged:
                        merged[k] = v
                if merged.get("expiry_date") and merged.get("fair_price") is not None and merged.get("name"):
                    break
            except Exception as exc:
                print(f"[warn] {fn.__name__} 查詢失敗 ({code})：{exc}")
        if merged:
            detail_map[code] = merged
            if merged.get("expiry_date"):
                fetched_expiry[code] = merged["expiry_date"]

    still_missing = [c for c in sorted(needed_codes) if c not in fetched_expiry]
    if still_missing:
        backup_urls = [
            "https://openapi.twse.com.tw/v1/opendata/t187ap37_L",
            "https://www.tpex.org.tw/openapi/v1/tpex_warrant_basic",
        ]
        for url in backup_urls:
            try:
                data = http_get_json(url, timeout=18, retries=2)
                if isinstance(data, list):
                    for row in data:
                        if not isinstance(row, dict):
                            continue
                        code = str(row.get("權證代號") or row.get("WarrantId") or row.get("Code") or "").strip()
                        if code not in still_missing:
                            continue
                        raw_exp = (
                            row.get("最後交易日")
                            or row.get("到期日")
                            or row.get("LastTradingDate")
                            or row.get("MaturityDate")
                            or ""
                        )
                        norm = normalize_date_str(str(raw_exp))
                        if norm:
                            fetched_expiry[code] = norm
                        wname = str(row.get("權證名稱") or row.get("WarrantName") or row.get("Name") or "").strip()
                        if wname:
                            detail_map.setdefault(code, {}).setdefault("name", wname)
            except Exception as exc:
                print(f"[warn] 備援到期日查詢失敗 ({url})：{exc}")

    save_expiry_cache(today_tpe, fetched_expiry)
    return fetched_expiry, detail_map


def extract_manual_expiry_str(item: dict) -> str:
    for k in EXPIRY_KEYS:
        val = item.get(k)
        if val is not None and str(val).strip():
            return str(val).strip()
    return ""


def calc_remaining_days(
    expiry_str: str, today_tpe: datetime.date, fallback_days: int | None = None
) -> tuple[int | None, str]:
    if expiry_str:
        norm = normalize_date_str(expiry_str)
        if norm:
            expiry_date = datetime.date.fromisoformat(norm)
            days = (expiry_date - today_tpe).days
            if days > 0:
                return days, f"到期:{expiry_date.strftime('%m/%d')}(剩{days}天)"
            if days == 0:
                return 0, f"到期:{expiry_date.strftime('%m/%d')}(今日到期)"
            return days, f"到期:{expiry_date.strftime('%m/%d')}(已過{abs(days)}天)"
    if fallback_days is not None:
        return fallback_days, f"剩{fallback_days}天"
    return None, "到期:查無"


def infer_type(code: str, raw_type: str | None) -> str:
    if raw_type and str(raw_type).strip():
        return str(raw_type).strip().lower()
    c = code.strip().lower()
    if c == "t00":
        return "index"
    if re.fullmatch(r"0[3-8]\d{4}", c):
        return "warrant"
    return "stock"


def normalize_portfolio(raw_list: list) -> list[dict]:
    normalized = []
    for entry in raw_list:
        if isinstance(entry, str):
            code = entry.strip()
            if not code:
                continue
            item = {"id": code, "name": ""}
        elif isinstance(entry, dict):
            item = dict(entry)
            code = str(item.get("id") or item.get("code") or item.get("stockNo") or "").strip()
            if not code:
                continue
            item["id"] = code
        else:
            continue

        itype = infer_type(code, item.get("type"))
        item["type"] = itype
        item["name"] = str(item.get("name") or "").strip()
        item["industry"] = str(item.get("industry") or "").strip()
        item["expiry_date"] = extract_manual_expiry_str(item)
        explicit_mkt = str(item.get("market") or "").strip().lower()
        item["_explicit_market"] = explicit_mkt in ("tse", "otc")
        item["market"] = explicit_mkt if item["_explicit_market"] else ("tse" if itype == "index" else "")
        item.setdefault("alert_pct", 1.5 if itype != "warrant" else 5.0)
        item.setdefault("alert_below_5ma", itype in ("stock", "index"))
        item.setdefault("alert_above_boll", itype in ("stock", "index"))
        item.setdefault("boll_k", 2.0)
        normalized.append(item)
    return normalized


def fetch_prev_closes(
    market: str, code: str, today_tpe: datetime.date, count: int = 19, itype: str = "stock"
) -> list[float]:
    closes: list[float] = []
    months_to_check = []
    y, m = today_tpe.year, today_tpe.month
    for _ in range(3):
        months_to_check.append((y, m))
        m -= 1
        if m == 0:
            m = 12
            y -= 1

    today_tw_str = f"{today_tpe.year - 1911}/{today_tpe.month:02d}/{today_tpe.day:02d}"

    for y, m in reversed(months_to_check):
        if itype == "index" and code.lower() == "t00":
            url = f"https://www.twse.com.tw/rwd/zh/afterTrading/FMTQIK?date={y}{m:02d}01&response=json"
            data = http_get_json(url, timeout=22, retries=3)
            if not isinstance(data, dict):
                continue
            fields = data.get("fields") or []
            close_idx = next((i for i, f in enumerate(fields) if "收盤" in str(f) or "指數" in str(f)), 3)
            for row in data.get("data") or []:
                if not isinstance(row, list) or close_idx >= len(row):
                    continue
                if str(row[0]).strip() >= today_tw_str:
                    continue
                val = parse_float(row[close_idx])
                if val is not None and 5000 <= val <= 150000:
                    closes.append(val)
        elif market == "tse":
            url = f"https://www.twse.com.tw/exchangeReport/STOCK_DAY?response=json&date={y}{m:02d}01&stockNo={code}"
            data = http_get_json(url, timeout=22, retries=3)
            for row in data.get("data", []) if isinstance(data, dict) else []:
                if not isinstance(row, list) or len(row) < 7:
                    continue
                if str(row[0]).strip() >= today_tw_str:
                    continue
                c = parse_float(row[6])
                if c is not None:
                    closes.append(c)
        else:
            tw_y = y - 1911
            url = f"https://www.tpex.org.tw/web/stock/aftertrading/daily_trading_info/st43_result.php?l=zh-tw&d={tw_y}/{m:02d}&stkno={code}"
            data = http_get_json(url, timeout=22, retries=3)
            for row in data.get("aaData", []) if isinstance(data, dict) else []:
                if not isinstance(row, list) or len(row) < 7:
                    continue
                if str(row[0]).strip().replace("＊", "") >= today_tw_str:
                    continue
                c = parse_float(row[6])
                if c is not None:
                    closes.append(c)

    return closes[-count:]


def calc_upper_boll(prev19: list[float], price: float, k: float = 2.0) -> tuple[float, float] | None:
    if len(prev19) < 19:
        return None
    series = prev19[-19:] + [price]
    mid = sum(series) / 20.0
    variance = sum((x - mid) ** 2 for x in series) / 20.0
    upper = mid + k * math.sqrt(variance)
    return mid, upper


def _query_mis_channels(channels: list[tuple[str, str]]) -> list[dict]:
    ex_ch = "|".join(f"{m}_{c}.tw" for m, c in channels)
    url = f"https://mis.twse.com.tw/stock/api/getStockInfo.jsp?json=1&delay=0&ex_ch={ex_ch}"
    data = http_get_json(url, headers=MIS_HEADERS, timeout=22, retries=3)
    if not isinstance(data, dict) or "msgArray" not in data:
        raise RuntimeError("MIS 回傳缺少 msgArray 欄位")
    return data.get("msgArray") or []


def fetch_quotes_auto(portfolio: list[dict]) -> tuple[dict, dict[str, str]]:
    channels: list[tuple[str, str]] = []
    for item in portfolio:
        code = str(item["id"]).strip()
        itype = item["type"]
        if item["_explicit_market"] and item["market"]:
            channels.append((item["market"], code))
        elif itype == "index" and code.lower() == "t00":
            channels.append(("tse", code))
        else:
            channels.append(("tse", code))
            channels.append(("otc", code))

        uid = str(item.get("underlying_id") or "").strip()
        if uid:
            umkt = str(item.get("underlying_market") or "").strip().lower()
            if umkt in ("tse", "otc"):
                channels.append((umkt, uid))
            else:
                channels.append(("tse", uid))
                channels.append(("otc", uid))

    dedup = list(dict.fromkeys((m, c) for m, c in channels if m and c))
    if not dedup:
        return {}, {}

    rows: list[dict] = []
    try:
        rows = _query_mis_channels(dedup)
    except Exception as batch_exc:
        print(f"[warn] MIS 整批查詢逾時或失敗，改採分批逐檔容錯查詢：{batch_exc}")
        last_err: Exception | None = batch_exc
        for m, c in dedup:
            try:
                time.sleep(0.3)
                rows.extend(_query_mis_channels([(m, c)]))
            except Exception as single_exc:
                last_err = single_exc
                print(f"[warn] MIS 單檔查詢失敗 ({m}_{c})：{single_exc}")
        if not rows:
            raise last_err or RuntimeError("MIS 全部通道查詢失敗")

    quotes: dict[str, dict] = {}
    resolved_mkt: dict[str, str] = {}

    for row in rows:
        code = str(row.get("c") or "").strip()
        ex = str(row.get("ex") or "").strip().lower()
        if not code:
            continue
        last_trade = parse_float(row.get("z"))
        bid1 = parse_float(str(row.get("b") or "").split("_")[0])
        ask1 = parse_float(str(row.get("a") or "").split("_")[0])
        mid_price = (bid1 + ask1) / 2 if (bid1 is not None and ask1 is not None) else None
        prev = parse_float(row.get("y"))
        has_trade = last_trade is not None
        price = last_trade if has_trade else (mid_price if mid_price is not None else prev)

        pct = ((price - prev) / prev * 100.0) if (price is not None and prev) else None
        t_str = str(row.get("t") or "").strip()
        name = str(row.get("n") or "").strip()

        existing = quotes.get(code)
        score_new = (1 if has_trade else 0, 1 if price is not None else 0, 1 if t_str else 0)
        score_old = (
            (1 if existing.get("has_trade") else 0, 1 if existing.get("price") is not None else 0, 1 if existing.get("time") else 0)
            if existing
            else (-1, -1, -1)
        )
        if score_new >= score_old:
            quotes[code] = {
                "name": name,
                "price": price,
                "has_trade": has_trade,
                "bid1": bid1,
                "ask1": ask1,
                "prev": prev,
                "mid_price": mid_price,
                "pct": pct,
                "time": t_str,
            }
            if ex in ("tse", "otc"):
                resolved_mkt[code] = ex

    return quotes, resolved_mkt


def send_telegram(text: str, silent: bool = False) -> None:
    token = (os.environ.get("TG_BOT_TOKEN") or "").strip()
    chat_id = (os.environ.get("TG_CHAT_ID") or "").strip()
    if not token or not chat_id:
        raise RuntimeError("缺少 TG_BOT_TOKEN 或 TG_CHAT_ID 環境變數")

    url = f"https://api.telegram.org/bot{token}/sendMessage"
    payload = urllib.parse.urlencode(
        {
            "chat_id": chat_id,
            "text": text[:4000],
            "disable_notification": "true" if silent else "false",
        }
    ).encode("utf-8")

    last_exc: Exception | None = None
    for attempt in range(3):
        try:
            req = urllib.request.Request(url, data=payload, method="POST")
            with urllib.request.urlopen(req, timeout=20) as resp:
                body = json.loads(resp.read().decode("utf-8", errors="replace"))
                if not body.get("ok"):
                    raise RuntimeError(f"Telegram API 錯誤：{body}")
            print("[info] Telegram sent successfully.")
            return
        except Exception as exc:
            last_exc = exc
            if attempt == 2:
                raise
            time.sleep(1.5 * (2**attempt))
    raise last_exc or RuntimeError("Telegram send failed")


def main() -> int:
    tz_tpe = datetime.timezone(datetime.timedelta(hours=8))
    now = datetime.datetime.now(tz_tpe)
    today_tpe = now.date()
    slot = detect_slot(now)
    is_manual = bool((os.environ.get("SLOT_OVERRIDE") or "").strip())

    if now.weekday() >= 5 and not is_manual:
        print("Weekend, skip.")
        return 0

    portfolio = normalize_portfolio(load_portfolio())
    print(f"[info] Loaded {len(portfolio)} items from {PORTFOLIO_PATH.name}, slot={slot}, manual={is_manual}")

    warrant_codes = {str(item["id"]).strip() for item in portfolio if item["type"] == "warrant"}
    auto_expiry_map, warrant_detail_map = fetch_warrant_info_map(today_tpe, warrant_codes)

    stock_codes = {str(item["id"]).strip() for item in portfolio if item["type"] == "stock"}
    industry_cache = load_industry_cache()
    industry_cache, industry_dirty = fetch_stock_industry_map(stock_codes, industry_cache)

    try:
        quotes, resolved_mkt = fetch_quotes_auto(portfolio)
    except Exception as exc:
        err_msg = f"🚨 台股查價失敗・{slot}（{now.strftime('%Y-%m-%d %H:%M')}）\n原因：{exc}"
        send_telegram(err_msg, silent=False)
        return 1

    if not any(v.get("time") for v in quotes.values()) and not is_manual:
        print("No intraday timestamp (likely holiday), skip.")
        return 0

    persisted_hist = load_daily_hist_cache(today_tpe)
    hist_dirty = False
    hist_cache: dict[tuple[str, str, str], tuple[list[float], str | None]] = {}

    name_cache = load_name_cache()
    name_dirty = False

    def get_history(mkt: str, code: str, need_count: int, itype: str = "stock") -> tuple[list[float], str | None]:
        nonlocal hist_dirty
        eff_mkt = mkt or resolved_mkt.get(code) or "tse"
        cache_key = (itype, eff_mkt, code)
        persist_key = f"{itype}:{eff_mkt}:{code}"

        if cache_key not in hist_cache:
            cached_closes = persisted_hist.get(persist_key)
            if cached_closes and len(cached_closes) >= need_count:
                hist_cache[cache_key] = (cached_closes, None)
            else:
                try:
                    if hist_cache:
                        time.sleep(0.4)
                    closes = fetch_prev_closes(eff_mkt, code, today_tpe, count=19, itype=itype)
                    hist_cache[cache_key] = (closes, None)
                    if closes:
                        persisted_hist[persist_key] = closes
                        hist_dirty = True
                except Exception as exc:
                    hist_cache[cache_key] = ([], f"歷史收盤抓取失敗：{exc}")
        closes, err = hist_cache[cache_key]
        if err:
            return [], err
        if len(closes) < need_count:
            return closes, f"歷史收盤不足 {need_count} 日（取得 {len(closes)} 筆）"
        return closes[-need_count:], None

    quote_lines = []
    alert_lines = []
    industry_lines = []
    warnings = []
    high_alert = False
    missing_quotes = []
    below_5ma_hits: list[tuple[str, str, float, float, float]] = []
    above_boll_hits: list[tuple[str, str, float, float, float]] = []
    pct_hits: list[tuple[str, str, float, float, float]] = []
    hourly_signal_by_code: dict[str, list[str]] = {}

    for item in portfolio:
        itype = item["type"]
        code = item["id"]
        mkt = item["market"] or resolved_mkt.get(code) or "tse"
        name = item["name"]

        w_detail = warrant_detail_map.get(code) or {}
        eff_expiry = auto_expiry_map.get(code) or item.get("expiry_date", "")
        rem_days, rem_text = (
            calc_remaining_days(eff_expiry, today_tpe, fallback_days=w_detail.get("rem_days_web"))
            if itype == "warrant"
            else (None, "")
        )

        q = quotes.get(code)
        tag = "權" if itype == "warrant" else ("指" if itype == "index" else "股")
        industry_txt = item.get("industry") or (industry_cache.get(code, "") if itype == "stock" else "")

        uid = str(item.get("underlying_id") or "").strip()
        uq = quotes.get(uid) if uid else None
        spot_price = uq.get("price") if uq else None
        spot_str = f" | 現股:{spot_price:.2f}" if (itype == "warrant" and spot_price is not None) else ""

        fair_label = "合理"
        fair_price = w_detail.get("fair_price")
        if itype == "warrant" and fair_price is None:
            strike = parse_float(item.get("strike_price")) or w_detail.get("strike")
            cr = parse_float(item.get("exercise_ratio")) or w_detail.get("cr") or 1.0
            if spot_price and strike and rem_days and rem_days > 0:
                bs_val = bs_warrant_price(spot_price, strike, rem_days, is_put=bool(w_detail.get("is_put")))
                if bs_val is not None:
                    fair_price = bs_val * cr
                    fair_label = "BS"

        mis_name = (q.get("name") if q else "") or ""
        w_name = str(w_detail.get("name") or "").strip()
        default_name = "加權指數" if (itype == "index" and code.lower() == "t00") else ""
        auto_name = mis_name or w_name or name_cache.get(code, "") or default_name
        display_name = name or auto_name or code
        if auto_name and name_cache.get(code) != auto_name:
            name_cache[code] = auto_name
            name_dirty = True

        if itype == "stock" and industry_txt:
            industry_lines.append(f"• {display_name}({code})：{industry_txt}")

        price = q.get("price") if q else None
        pct = q.get("pct") if q else None
        has_trade = bool(q.get("has_trade")) if q else False
        yahoo_used = False

        if itype == "warrant" and (not q or not has_trade or price is None):
            yq = fetch_yahoo_quote(code)
            if yq and yq.get("price") is not None:
                price = yq["price"]
                has_trade = True
                yahoo_used = True
                if yq.get("pct") is not None:
                    pct = yq["pct"]
                elif q and q.get("prev"):
                    pct = (price - q["prev"]) / q["prev"] * 100.0
                if not name and not mis_name and yq.get("name"):
                    display_name = yq["name"]
                    name_cache[code] = yq["name"]
                    name_dirty = True

        if itype == "warrant":
            fair_txt = f"{fair_label}:{fair_price:.2f}" if fair_price is not None else "合理:查無"
            if not q and not yahoo_used:
                missing_quotes.append(f"{display_name}({code})")
                quote_lines.append(f"• [{tag}] {display_name}({code}) 無成交(查無報價) | {fair_txt} | {rem_text}{spot_str}")
                continue
            if has_trade and price is not None:
                txt = f"{price:.2f} ({pct:+.2f}%)" if pct is not None else f"{price:.2f}"
                if yahoo_used:
                    txt += " [Y]"
                alert_pct = item.get("alert_pct")
                pct_hit = pct is not None and alert_pct is not None and abs(pct) >= float(alert_pct)
                if pct_hit:
                    txt += " ⚡"
                if fair_price is not None and fair_price > 0:
                    diff_fair = (price - fair_price) / fair_price * 100.0
                    fair_txt = f"{fair_label}:{fair_price:.2f}({diff_fair:+.1f}%)"
                quote_lines.append(f"• [{tag}] {display_name}({code}) {txt} | {fair_txt} | {rem_text}{spot_str}")
            else:
                ref_parts = []
                if q.get("mid_price") is not None:
                    ref_parts.append(f"中價:{q['mid_price']:.2f}")
                elif q.get("prev") is not None:
                    ref_parts.append(f"昨收:{q['prev']:.2f}")
                ref_txt = f"無成交({','.join(ref_parts)})" if ref_parts else "無成交"
                quote_lines.append(f"• [{tag}] {display_name}({code}) {ref_txt} | {fair_txt} | {rem_text}{spot_str}")
                pct_hit = False
        else:
            if price is None:
                if not q:
                    missing_quotes.append(f"{display_name}({code})")
                quote_lines.append(f"• [{tag}] {display_name}({code}) 無成交")
                continue
            txt = f"{price:.2f} ({pct:+.2f}%)" if pct is not None else f"{price:.2f}"
            alert_pct = item.get("alert_pct")
            pct_hit = pct is not None and alert_pct is not None and abs(pct) >= float(alert_pct)
            if pct_hit:
                txt += " ⚡"

        want_5ma = bool(item.get("alert_below_5ma", itype in ("stock", "index")))
        want_boll = bool(item.get("alert_above_boll", itype in ("stock", "index")))
        boll_k = float(item.get("boll_k", 2.0))

        ma5_val = None
        hist_19 = []
        hist_err = None

        if itype in ("stock", "index"):
            need = 19 if want_boll else 4
            hist_19, hist_err = get_history(mkt, code, need, itype=itype)
            if hist_err:
                warnings.append(f"{display_name} {hist_err}")
            elif len(hist_19) >= 4:
                ma5_val = (sum(hist_19[-4:]) + price) / 5.0

            ma5_str = f" | 5MA:{ma5_val:.2f}" if ma5_val is not None else ""
            quote_lines.append(f"• [{tag}] {display_name}({code}) {txt}{ma5_str}")

        tech_notes = []
        triggered = False
        item_hourly_parts = []

        if (want_5ma or want_boll) and itype == "warrant" and uid:
            umkt = str(item.get("underlying_market") or resolved_mkt.get(uid) or "tse").strip()
            if spot_price is not None:
                need = 19 if want_boll else 4
                hist, err = get_history(umkt, uid, need, itype="stock")
                if err:
                    warnings.append(f"{display_name}(標的 {uid}) {err}")
                else:
                    if want_5ma and len(hist) >= 4:
                        ma5 = (sum(hist[-4:]) + spot_price) / 5.0
                        diff5 = (spot_price - ma5) / ma5 * 100.0
                        if spot_price < ma5:
                            tech_notes.append(f"現股5MA:{ma5:.2f} 🔻破線({diff5:+.2f}%)")
                            triggered = True
                            high_alert = True
                    if want_boll and len(hist) >= 19:
                        boll = calc_upper_boll(hist, spot_price, k=boll_k)
                        if boll:
                            _, upper = boll
                            diff_b = (spot_price - upper) / upper * 100.0
                            if spot_price > upper:
                                tech_notes.append(f"現股上Boll:{upper:.2f} 🚀超上軌({diff_b:+.2f}%)")
                                triggered = True
                                high_alert = True
        elif (want_5ma or want_boll) and itype in ("stock", "index") and not hist_err:
            if want_5ma and ma5_val is not None:
                diff5 = (price - ma5_val) / ma5_val * 100.0
                if price < ma5_val:
                    tech_notes.append(f"5MA:{ma5_val:.2f} 🔻破線({diff5:+.2f}%)")
                    below_5ma_hits.append((code, display_name, price, ma5_val, diff5))
                    item_hourly_parts.append(f"🔻破線({diff5:+.2f}%)")
                    triggered = True
                    high_alert = True
            if want_boll and len(hist_19) >= 19:
                boll = calc_upper_boll(hist_19, price, k=boll_k)
                if boll:
                    _, upper = boll
                    diff_b = (price - upper) / upper * 100.0
                    if price > upper:
                        tech_notes.append(f"上Boll:{upper:.2f} 🚀超上軌({diff_b:+.2f}%)")
                        above_boll_hits.append((code, display_name, price, upper, diff_b))
                        item_hourly_parts.append(f"上Boll:{upper:.2f} 🚀超上軌({diff_b:+.2f}%)")
                        triggered = True
                        high_alert = True

        if itype == "warrant":
            if pct_hit:
                triggered = True
                high_alert = True
            if rem_days is not None and rem_days <= 14:
                tech_notes.append(f"⏳{rem_text}")
                triggered = True
        elif pct_hit and pct is not None and price is not None:
            pct_hits.append((code, display_name, price, float(item.get("alert_pct") or 1.5), pct))
            triggered = True
            high_alert = True

        if triggered:
            suffix = (" | " + " | ".join(tech_notes)) if tech_notes else ""
            alert_lines.append(f"• [{tag}] {display_name}({code}) {txt}{suffix}")
            if itype in ("stock", "index"):
                parts_h = []
                if pct_hit:
                    parts_h.append("⚡")
                parts_h.extend(item_hourly_parts)
                if parts_h:
                    hourly_signal_by_code[code] = parts_h

    if hist_dirty:
        save_daily_hist_cache(today_tpe, persisted_hist)
    if name_dirty:
        save_name_cache(name_cache)
    if industry_dirty:
        save_industry_cache(industry_cache)

    if missing_quotes:
        warnings.append("MIS 缺少報價：" + ", ".join(missing_quotes))

    hourly_mode = (os.environ.get("MA5_HOURLY_MODE") or "").strip() == "1"
    if hourly_mode:
        now_ts = now.timestamp()
        cooldown = load_alert_cooldown()
        due_5ma = filter_due_hits(below_5ma_hits, cooldown["ma5"], now_ts, label="5MA")
        due_boll = filter_due_hits(above_boll_hits, cooldown["boll"], now_ts, label="BOLL")
        due_pct = filter_due_hits(pct_hits, cooldown["pct"], now_ts, label="PCT")
        save_alert_cooldown(cooldown)

        if not due_5ma and not due_boll and not due_pct:
            print("[info] Hourly mode: no due alerts, skip Telegram.")
            return 0

        due_5ma_codes = {c for c, *_ in due_5ma}
        due_boll_codes = {c for c, *_ in due_boll}
        due_pct_codes = {c for c, *_ in due_pct}
        due_codes = due_5ma_codes | due_boll_codes | due_pct_codes

        name_by_code: dict[str, str] = {}
        for c, n, *_ in due_boll + due_5ma + due_pct:
            name_by_code[c] = n

        compact_by_code: dict[str, list[str]] = {}
        for item in portfolio:
            code = item["id"]
            if code not in due_codes:
                continue
            segs: list[str] = []
            has_bolt = code in due_pct_codes
            if code in due_boll_codes:
                boll_hit = next((h for h in above_boll_hits if h[0] == code), None)
                if boll_hit:
                    _, _, _, upper, diff_b = boll_hit
                    bolt = "⚡ | " if has_bolt else ""
                    segs.append(f"{bolt}上Boll:{upper:.2f} 🚀超上軌({diff_b:+.2f}%)")
            if code in due_5ma_codes:
                ma5_hit = next((h for h in below_5ma_hits if h[0] == code), None)
                if ma5_hit:
                    _, _, _, _, diff5 = ma5_hit
                    bolt = "⚡ " if (has_bolt and code not in due_boll_codes) else ""
                    segs.append(f"{bolt}🔻破線({diff5:+.2f}%)")
            if not segs and has_bolt:
                pct_hit_row = next((h for h in pct_hits if h[0] == code), None)
                if pct_hit_row:
                    _, _, _, _, pct_val = pct_hit_row
                    segs.append(f"⚡ 漲跌({pct_val:+.2f}%)")
            if segs:
                compact_by_code[code] = segs

        sections = [f"⏱️ 盤中即時追蹤（每小時去重）・{now.strftime('%H:%M')}"]
        if due_boll:
            lines = [f"• {name_by_code.get(code, code)}({code}) {' | '.join(compact_by_code.get(code) or [])}".strip() for code, *_ in due_boll]
            sections.append("🚀 高於上布林線：\n" + "\n".join(lines))
        if due_5ma:
            lines = [f"• {name_by_code.get(code, code)}({code}) {' | '.join(compact_by_code.get(code) or [])}".strip() for code, *_ in due_5ma]
            sections.append("🔻 低於 5MA：\n" + "\n".join(lines))
        only_pct = [c for c in due_pct_codes if c not in due_5ma_codes and c not in due_boll_codes]
        if only_pct:
            lines = [f"• {name_by_code.get(code, code)}({code}) {' | '.join(compact_by_code.get(code) or [])}".strip() for code in only_pct]
            sections.append("⚡ 漲跌幅達標：\n" + "\n".join(lines))

        send_telegram("\n\n".join(sections), silent=False)
        return 0

    if not alert_lines and not warnings and not is_manual:
        print("[info] No targets below 5MA or above upper Bollinger band, skip Telegram.")
        return 0

    header = ("🔻⚡ " if high_alert else "📈 ") + f"台股提醒・{slot}（{now.strftime('%H:%M')}）"
    parts = [header]

    if quote_lines:
        parts.append("📊 即時報價：\n" + "\n".join(quote_lines))

    if alert_lines:
        parts.append("🔔 觸發訊號：\n" + "\n".join(alert_lines))
    elif is_manual:
        parts.append("🔔 觸發訊號：目前無標的低於 5MA 或高於上布林通道。")

    if industry_lines:
        parts.append("🏭 個股產業：\n" + "\n".join(industry_lines))

    if warnings:
        parts.append("⚠️ 告警：\n- " + "\n- ".join(warnings))

    send_telegram("\n\n".join(parts), silent=not high_alert and not warnings)
    return 0


if __name__ == "__main__":
    try:
        sys.exit(main())
    except Exception as exc:
        print(traceback.format_exc(), file=sys.stderr)
        try:
            send_telegram(f"🚨 腳本未預期例外・{exc}", silent=False)
        except Exception:
            pass
        sys.exit(1)
