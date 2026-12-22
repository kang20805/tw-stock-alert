import datetime
import json
import math
import os
import sys
import time
import traceback
import urllib.parse
import urllib.request
from pathlib import Path

PORTFOLIO_PATH = Path(__file__).resolve().parent.parent / "portfolio.json"

MIS_HEADERS = {
    "User-Agent": "Mozilla/5.0",
    "Referer": "https://mis.twse.com.tw/stock/fibest.jsp",
}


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


def http_get_json(url: str, headers: dict | None = None, timeout: int = 15):
    req = urllib.request.Request(url, headers=headers or {"User-Agent": "Mozilla/5.0"})
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        raw = resp.read().decode("utf-8", errors="replace").strip()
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


def fetch_prev_closes(
    market: str, code: str, today_tpe: datetime.date, count: int = 19, itype: str = "stock"
) -> list[float]:
    """取得不含今日的最近 count 個交易日收盤價（由舊到新）。"""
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
            close_idx = next(
                (i for i, f in enumerate(fields) if "收盤" in str(f) or "指數" in str(f)),
                3,
            )
            rows = data.get("data") or []
            if rows and not any("收盤" in str(f) or "指數" in str(f) for f in fields):
                print(f"[debug] FMTQIK {y}{m:02d} fields={fields} sample={rows[-1]}")
            for row in rows:
                if not isinstance(row, list) or close_idx >= len(row):
                    continue
                if str(row[0]).strip() >= today_tw_str:
                    continue
                val = parse_float(row[close_idx])
                if val is not None and 5000 <= val <= 150000:
                    closes.append(val)
        elif market == "tse":
            date_param = f"{y}{m:02d}01"
            url = f"https://www.twse.com.tw/exchangeReport/STOCK_DAY?response=json&date={date_param}&stockNo={code}"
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
    """回傳 (20MA中軌, 上布林通道)。"""
    if len(prev19) < 19:
        return None
    series = prev19[-19:] + [price]
    mid = sum(series) / 20.0
    variance = sum((x - mid) ** 2 for x in series) / 20.0
    upper = mid + k * math.sqrt(variance)
    return mid, upper


def fetch_quotes(targets: list[tuple[str, str]]) -> dict:
    dedup = list(dict.fromkeys((m, c) for m, c in targets if m and c))
    if not dedup:
        return {}
    ex_ch = "|".join(f"{m}_{c}.tw" for m, c in dedup)
    url = f"https://mis.twse.com.tw/stock/api/getStockInfo.jsp?json=1&delay=0&ex_ch={ex_ch}"
    data = http_get_json(url, headers=MIS_HEADERS, timeout=15)
    if not isinstance(data, dict) or "msgArray" not in data:
        raise RuntimeError("MIS 回傳缺少 msgArray 欄位")
    out = {}
    for row in data.get("msgArray", []):
        code = str(row.get("c") or "").strip()
        if not code:
            continue
        price = parse_float(row.get("z"))
        if price is None:
            b = parse_float(str(row.get("b") or "").split("_")[0])
            a = parse_float(str(row.get("a") or "").split("_")[0])
            price = (b + a) / 2 if (b is not None and a is not None) else (b if b is not None else a)
        prev = parse_float(row.get("y"))
        pct = ((price - prev) / prev * 100.0) if (price is not None and prev) else None
        out[code] = {
            "name": str(row.get("n") or "").strip(),
            "price": price,
            "pct": pct,
            "time": str(row.get("t") or "").strip(),
        }
    return out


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
    slot = detect_slot(now)
    is_manual = bool((os.environ.get("SLOT_OVERRIDE") or "").strip())

    if now.weekday() >= 5 and not is_manual:
        print("Weekend, skip.")
        return 0

    portfolio = load_portfolio()
    print(f"[info] Loaded {len(portfolio)} items from {PORTFOLIO_PATH.name}, slot={slot}, manual={is_manual}")

    targets = []
    for item in portfolio:
        code = str(item.get("id") or "").strip()
        mkt = str(item.get("market") or "tse").strip()
        if code:
            targets.append((mkt, code))
        uid = str(item.get("underlying_id") or "").strip()
        umkt = str(item.get("underlying_market") or mkt).strip()
        if uid:
            targets.append((umkt, uid))

    try:
        quotes = fetch_quotes(targets)
    except Exception as exc:
        err_msg = f"🚨 台股查價失敗・{slot}（{now.strftime('%Y-%m-%d %H:%M')}）\n原因：{exc}"
        send_telegram(err_msg, silent=False)
        return 1

    if not any(v.get("time") for v in quotes.values()) and not is_manual:
        print("No intraday timestamp (likely holiday), skip.")
        return 0

    hist_cache: dict[tuple[str, str, str], tuple[list[float], str | None]] = {}

    def get_history(mkt: str, code: str, need_count: int, itype: str = "stock") -> tuple[list[float], str | None]:
        cache_key = (itype, mkt, code)
        if cache_key not in hist_cache:
            try:
                if hist_cache:
                    time.sleep(0.4)
                closes = fetch_prev_closes(mkt, code, now.date(), count=19, itype=itype)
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
        itype = str(item.get("type") or "stock").strip().lower()
        code = str(item.get("id") or "").strip()
        mkt = str(item.get("market") or "tse").strip()
        name = str(item.get("name") or "").strip()
        if not code:
            continue

        q = quotes.get(code)
        tag = "權" if itype == "warrant" else ("指" if itype == "index" else "股")
        if not q:
            missing_quotes.append(f"{name or code}({code})")
            continue

        display_name = name or q.get("name") or code
        price, pct = q.get("price"), q.get("pct")
        if price is None:
            continue

        txt = f"{price:.2f} ({pct:+.2f}%)" if pct is not None else f"{price:.2f}"
        alert_pct = item.get("alert_pct")
        if pct is not None and alert_pct is not None and abs(pct) >= float(alert_pct):
            txt += " ⚡"

        want_5ma = bool(item.get("alert_below_5ma", itype in ("stock", "index")))
        want_boll = bool(item.get("alert_above_boll", itype in ("stock", "index")))
        boll_k = float(item.get("boll_k", 2.0))

        ma5_val = None
        ma5_err = None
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

        if (want_5ma or want_boll) and itype == "warrant" and str(item.get("underlying_id") or "").strip():
            uid = str(item["underlying_id"]).strip()
            umkt = str(item.get("underlying_market") or mkt).strip()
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
        elif (want_5ma or want_boll) and not hist_err:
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
        parts.append("📊 即時報價（大盤／個股）：\n" + "\n".join(quote_lines))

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
