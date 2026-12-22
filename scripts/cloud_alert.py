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
import urllib.parse
import urllib.request
from pathlib import Path

BASE_DIR = Path(__file__).resolve().parent
PORTFOLIO_PATH = BASE_DIR.parent / "portfolio.json"
EXPIRY_CACHE_PATH = BASE_DIR / "warrant_expiry_cache.json"

MIS_HEADERS = {
    "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36",
    "Referer": "https://mis.twse.com.tw/stock/fibest.jsp",
    "Accept-Encoding": "gzip, deflate",
}

CAPITAL_HEADERS = {
    "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36",
    "Referer": "https://iwarrant.capital.com.tw/",
    "Accept-Encoding": "gzip, deflate",
}

EXPIRY_KEYS = ("expiry_date", "expire_date", "maturity_date", "due_date", "到期日")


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


def http_get_bytes(url: str, headers: dict | None = None, timeout: int = 15) -> bytes:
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


def http_get_json(url: str, headers: dict | None = None, timeout: int = 15):
    raw = http_get_bytes(url, headers=headers, timeout=timeout).decode("utf-8", errors="replace").strip()
    if not raw:
        return None
    return json.loads(raw)


def parse_float(v):
    if v is None:
        return None
    s = str(v).strip().replace(",", "")
    if s in ("", "-", "--", "除息", "除權"):
        return None
    try:
        return float(s)
    except ValueError:
        return None


def normalize_date_str(raw: str) -> str:
    """將 YYYY/MM/DD、YYYY-MM-DD、YYYYMMDD 或民國年 YYY/MM/DD 轉為 YYYY-MM-DD。"""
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


def fetch_capital_warrant_detail(code: str, zone: int = 3) -> dict:
    """從群益權證分析頁解析到期日與參考/理論價格。"""
    url = f"https://iwarrant.capital.com.tw/warrants/wAnalysis.aspx?zone={zone}&wcode={urllib.parse.quote(code)}"
    raw = http_get_bytes(url, headers=CAPITAL_HEADERS, timeout=15)
    html_text = None
    for enc in ("utf-8", "big5", "cp950"):
        try:
            html_text = raw.decode(enc)
            break
        except UnicodeDecodeError:
            continue
    if not html_text:
        return {}

    plain = re.sub(r"<script\b[^>]*>.*?</script>|<style\b[^>]*>.*?</style>", " ", html_text, flags=re.S | re.I)
    plain = re.sub(r"<[^>]+>", " ", plain)
    plain = html_lib.unescape(plain)
    plain = re.sub(r"\s+", " ", plain)

    expiry = ""
    for pat in (
        r"(?:到期日|最後交易日|存續期間迄日?)[^0-9]{0,30}(\d{4}[/\-.]\d{1,2}[/\-.]\d{1,2})",
        r"(?:到期日|最後交易日|存續期間迄日?)[^0-9]{0,30}(\d{2,3}[/\-.]\d{1,2}[/\-.]\d{1,2})",
    ):
        m = re.search(pat, plain)
        if m:
            norm = normalize_date_str(m.group(1))
            if norm:
                expiry = norm
                break

    fair_price = None
    for pat in (
        r"(?:理論價|合理價|委買委賣均價|參考價)[^0-9.]{0,25}(\d+(?:\.\d+)?)",
    ):
        m = re.search(pat, plain)
        if m:
            val = parse_float(m.group(1))
            if val is not None and 0 < val < 500:
                fair_price = val
                break

    ref_price = None
    for pat in (
        r"(?:成交價|最新價|收盤價)[^0-9.]{0,25}(\d+(?:\.\d+)?)",
    ):
        m = re.search(pat, plain)
        if m:
            val = parse_float(m.group(1))
            if val is not None and 0 < val < 500:
                ref_price = val
                break

    return {
        "expiry_date": expiry,
        "fair_price": fair_price,
        "ref_price": ref_price,
    }


def fetch_warrant_info_map(today_tpe: datetime.date, needed_codes: set[str]) -> tuple[dict[str, str], dict[str, dict]]:
    """自動查詢權證到期日與群益參考/合理價。"""
    if not needed_codes:
        return {}, {}

    expiry_map = load_expiry_cache(today_tpe, max_age_days=3)
    detail_map: dict[str, dict] = {}
    missing = [c for c in sorted(needed_codes) if c not in expiry_map]

    fetched_expiry: dict[str, str] = dict(expiry_map)
    for idx, code in enumerate(sorted(needed_codes)):
        if code not in missing and code in detail_map:
            continue
        if idx > 0:
            time.sleep(0.3)
        best_detail: dict = {}
        for zone in (3, 1, 2):
            try:
                d = fetch_capital_warrant_detail(code, zone=zone)
                if d.get("expiry_date") or d.get("fair_price") or d.get("ref_price"):
                    best_detail = d
                    break
            except Exception as exc:
                print(f"[warn] 群益查詢失敗 ({code}, zone={zone})：{exc}")
        if best_detail:
            detail_map[code] = best_detail
            if best_detail.get("expiry_date"):
                fetched_expiry[code] = best_detail["expiry_date"]

    still_missing = [c for c in sorted(needed_codes) if c not in fetched_expiry]
    if still_missing:
        backup_urls = [
            "https://openapi.twse.com.tw/v1/opendata/t187ap37_L",
            "https://www.tpex.org.tw/openapi/v1/tpex_warrant_basic",
        ]
        for url in backup_urls:
            try:
                data = http_get_json(url, timeout=15)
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


def calc_remaining_days(expiry_str: str, today_tpe: datetime.date) -> tuple[int | None, str]:
    if not expiry_str:
        return None, "到期日未查到"
    norm = normalize_date_str(expiry_str)
    if not norm:
        return None, f"到期日格式錯誤({expiry_str})"
    expiry_date = datetime.date.fromisoformat(norm)
    days = (expiry_date - today_tpe).days
    if days > 0:
        return days, f"剩{days}天({expiry_date.strftime('%m/%d')})"
    if days == 0:
        return 0, f"今日到期({expiry_date.strftime('%m/%d')})"
    return days, f"已到期{abs(days)}天({expiry_date.strftime('%m/%d')})"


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
            data = http_get_json(url, timeout=15)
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
            data = http_get_json(url, timeout=15)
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
            data = http_get_json(url, timeout=15)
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


def fetch_quotes_auto(portfolio: list[dict]) -> tuple[dict, dict[str, str]]:
    channels: list[tuple[str, str, str]] = []
    for item in portfolio:
        code = str(item["id"]).strip()
        itype = item["type"]
        if item["_explicit_market"] and item["market"]:
            channels.append((item["market"], code, code))
        elif itype == "index" and code.lower() == "t00":
            channels.append(("tse", code, code))
        else:
            channels.append(("tse", code, code))
            channels.append(("otc", code, code))

        uid = str(item.get("underlying_id") or "").strip()
        if uid:
            umkt = str(item.get("underlying_market") or "").strip().lower()
            if umkt in ("tse", "otc"):
                channels.append((umkt, uid, uid))
            else:
                channels.append(("tse", uid, uid))
                channels.append(("otc", uid, uid))

    dedup = list(dict.fromkeys((m, c) for m, c, _ in channels if m and c))
    if not dedup:
        return {}, {}

    ex_ch = "|".join(f"{m}_{c}.tw" for m, c in dedup)
    url = f"https://mis.twse.com.tw/stock/api/getStockInfo.jsp?json=1&delay=0&ex_ch={ex_ch}"
    data = http_get_json(url, headers=MIS_HEADERS, timeout=15)
    if not isinstance(data, dict) or "msgArray" not in data:
        raise RuntimeError("MIS 回傳缺少 msgArray 欄位")

    quotes: dict[str, dict] = {}
    resolved_mkt: dict[str, str] = {}

    for row in data.get("msgArray", []):
        code = str(row.get("c") or "").strip()
        ex = str(row.get("ex") or "").strip().lower()
        if not code:
            continue
        last_trade = parse_float(row.get("z"))
        bid1 = parse_float(str(row.get("b") or "").split("_")[0])
        ask1 = parse_float(str(row.get("a") or "").split("_")[0])
        mid_price = (bid1 + ask1) / 2 if (bid1 is not None and ask1 is not None) else None
        price = last_trade if last_trade is not None else (mid_price if mid_price is not None else (bid1 or ask1))

        prev = parse_float(row.get("y"))
        pct = ((price - prev) / prev * 100.0) if (price is not None and prev) else None
        t_str = str(row.get("t") or "").strip()
        name = str(row.get("n") or "").strip()

        existing = quotes.get(code)
        score_new = (1 if price is not None else 0, 1 if t_str else 0)
        score_old = (
            (1 if existing.get("price") is not None else 0, 1 if existing.get("time") else 0)
            if existing
            else (-1, -1)
        )
        if score_new >= score_old:
            quotes[code] = {
                "name": name,
                "price": price,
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
    req = urllib.request.Request(url, data=payload, method="POST")
    with urllib.request.urlopen(req, timeout=15) as resp:
        body = json.loads(resp.read().decode("utf-8", errors="replace"))
        if not body.get("ok"):
            raise RuntimeError(f"Telegram API 錯誤：{body}")
    print("[info] Telegram sent successfully.")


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
    auto_expiry_map, capital_detail_map = fetch_warrant_info_map(today_tpe, warrant_codes)

    try:
        quotes, resolved_mkt = fetch_quotes_auto(portfolio)
    except Exception as exc:
        err_msg = f"🚨 台股查價失敗・{slot}（{now.strftime('%Y-%m-%d %H:%M')}）\n原因：{exc}"
        send_telegram(err_msg, silent=False)
        return 1

    if not any(v.get("time") for v in quotes.values()) and not is_manual:
        print("No intraday timestamp (likely holiday), skip.")
        return 0

    hist_cache: dict[tuple[str, str, str], tuple[list[float], str | None]] = {}

    def get_history(mkt: str, code: str, need_count: int, itype: str = "stock") -> tuple[list[float], str | None]:
        eff_mkt = mkt or resolved_mkt.get(code) or "tse"
        cache_key = (itype, eff_mkt, code)
        if cache_key not in hist_cache:
            try:
                if hist_cache:
                    time.sleep(0.4)
                closes = fetch_prev_closes(eff_mkt, code, today_tpe, count=19, itype=itype)
                hist_cache[cache_key] = (closes, None)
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
    warnings = []
    high_alert = False
    missing_quotes = []

    for item in portfolio:
        itype = item["type"]
        code = item["id"]
        mkt = item["market"] or resolved_mkt.get(code) or "tse"
        name = item["name"]

        eff_expiry = auto_expiry_map.get(code) or item.get("expiry_date", "")
        rem_days, rem_text = calc_remaining_days(eff_expiry, today_tpe) if itype == "warrant" else (None, "")
        exp_suffix = f" | {rem_text}" if rem_text else ""

        q = quotes.get(code)
        cap_detail = capital_detail_map.get(code) or {}
        tag = "權" if itype == "warrant" else ("指" if itype == "index" else "股")

        if not q:
            if itype == "warrant" and cap_detail.get("ref_price") is not None:
                price = cap_detail["ref_price"]
                pct = None
                mid_price = cap_detail.get("fair_price")
            else:
                missing_quotes.append(f"{name or code}({code})")
                if itype == "warrant":
                    quote_lines.append(f"• [{tag}] {name or code}({code}) 查無報價{exp_suffix}")
                continue
        else:
            price, pct = q.get("price"), q.get("pct")
            mid_price = q.get("mid_price") or cap_detail.get("fair_price")
            if price is None and itype == "warrant" and cap_detail.get("ref_price") is not None:
                price = cap_detail["ref_price"]

        display_name = name or (q.get("name") if q else "") or code
        if price is None:
            if itype == "warrant":
                quote_lines.append(f"• [{tag}] {display_name}({code}) 無成交{exp_suffix}")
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
        elif itype == "warrant":
            fair_str = ""
            if mid_price is not None and mid_price > 0:
                diff_fair = (price - mid_price) / mid_price * 100.0
                fair_str = f" | 合理:{mid_price:.2f}({diff_fair:+.1f}%)"
            quote_lines.append(f"• [{tag}] {display_name}({code}) {txt}{fair_str}{exp_suffix}")

        tech_notes = []
        triggered = False

        uid = str(item.get("underlying_id") or "").strip()
        if (want_5ma or want_boll) and itype == "warrant" and uid:
            umkt = str(item.get("underlying_market") or resolved_mkt.get(uid) or "tse").strip()
            uq = quotes.get(uid)
            up = uq.get("price") if uq else None
            if up is not None:
                need = 19 if want_boll else 4
                hist, err = get_history(umkt, uid, need, itype="stock")
                if err:
                    warnings.append(f"{display_name}(標的 {uid}) {err}")
                else:
                    if want_5ma and len(hist) >= 4:
                        ma5 = (sum(hist[-4:]) + up) / 5.0
                        diff5 = (up - ma5) / ma5 * 100.0
                        if up < ma5:
                            tech_notes.append(f"現股5MA:{ma5:.2f} 🔻破線({diff5:+.2f}%)")
                            triggered = True
                            high_alert = True
                    if want_boll and len(hist) >= 19:
                        boll = calc_upper_boll(hist, up, k=boll_k)
                        if boll:
                            _, upper = boll
                            diff_b = (up - upper) / upper * 100.0
                            if up > upper:
                                tech_notes.append(f"現股上Boll:{upper:.2f} 🚀超上軌({diff_b:+.2f}%)")
                                triggered = True
                                high_alert = True
        elif (want_5ma or want_boll) and itype in ("stock", "index") and not hist_err:
            if want_5ma and ma5_val is not None:
                diff5 = (price - ma5_val) / ma5_val * 100.0
                if price < ma5_val:
                    tech_notes.append(f"5MA:{ma5_val:.2f} 🔻破線({diff5:+.2f}%)")
                    triggered = True
                    high_alert = True
            if want_boll and len(hist_19) >= 19:
                boll = calc_upper_boll(hist_19, price, k=boll_k)
                if boll:
                    _, upper = boll
                    diff_b = (price - upper) / upper * 100.0
                    if price > upper:
                        tech_notes.append(f"上Boll:{upper:.2f} 🚀超上軌({diff_b:+.2f}%)")
                        triggered = True
                        high_alert = True

        if itype == "warrant":
            if pct_hit:
                triggered = True
                high_alert = True
            if rem_days is not None and rem_days <= 14:
                tech_notes.append(f"⏳{rem_text}")
                triggered = True

        if triggered:
            suffix = (" | " + " | ".join(tech_notes)) if tech_notes else ""
            alert_lines.append(f"• [{tag}] {display_name}({code}) {txt}{suffix}")

    if missing_quotes:
        warnings.append("MIS 缺少報價：" + ", ".join(missing_quotes))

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
