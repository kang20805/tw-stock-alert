import datetime
import json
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


def fetch_t00_prev4_closes(today_tpe: datetime.date) -> list[float]:
    """抓加權指數 (t00) 不含今日的最近 4 個交易日收盤（由舊到新）。"""
    closes: list[float] = []
    year, month = today_tpe.year, today_tpe.month
    months_to_check = [(year, month)]
    prev_m = month - 1 if month > 1 else 12
    prev_y = year if month > 1 else year - 1
    months_to_check.append((prev_y, prev_m))

    today_tw_str = f"{today_tpe.year - 1911}/{today_tpe.month:02d}/{today_tpe.day:02d}"

    for y, m in reversed(months_to_check):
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
            d_str = str(row[0]).strip()
            if d_str >= today_tw_str:
                continue
            val = parse_float(row[close_idx])
            if val is not None and 5000 <= val <= 150000:
                closes.append(val)

    return closes[-4:]


def fetch_prev4_closes(market: str, code: str, today_tpe: datetime.date, itype: str = "stock") -> list[float]:
    """取得不含今日的最近 4 個交易日收盤價（由舊到新）。"""
    if itype == "index" and code.lower() == "t00":
        return fetch_t00_prev4_closes(today_tpe)

    closes: list[float] = []
    year, month = today_tpe.year, today_tpe.month
    months_to_check = [(year, month)]
    prev_m = month - 1 if month > 1 else 12
    prev_y = year if month > 1 else year - 1
    months_to_check.append((prev_y, prev_m))

    today_tw_str = f"{today_tpe.year - 1911}/{today_tpe.month:02d}/{today_tpe.day:02d}"

    for y, m in reversed(months_to_check):
        if market == "tse":
            date_param = f"{y}{m:02d}01"
            url = f"https://www.twse.com.tw/exchangeReport/STOCK_DAY?response=json&date={date_param}&stockNo={code}"
            data = http_get_json(url, timeout=15)
            for row in data.get("data", []) if isinstance(data, dict) else []:
                if not isinstance(row, list) or len(row) < 7:
                    continue
                d_str = str(row[0]).strip()
                if d_str >= today_tw_str:
                    continue
                c = parse_float(row[6])
                if c is not None:
                    closes.append(c)
        else:
            tw_y = y - 1911
            url = f"https://www.tpex.org.tw/web/stock/aftertrading/daily_trading_info/st43_result.php?l=zh-tw&d={tw_y}/{m:02d}&stkno={code}"
            data = http_get_json(url, timeout=15)
            rows = data.get("aaData", []) if isinstance(data, dict) else []
            for row in rows:
                if not isinstance(row, list) or len(row) < 7:
                    continue
                d_str = str(row[0]).strip().replace("＊", "")
                if d_str >= today_tw_str:
                    continue
                c = parse_float(row[6])
                if c is not None:
                    closes.append(c)

    return closes[-4:]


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

    ma5_cache: dict[tuple[str, str, str], tuple[float | None, str | None]] = {}

    def get_ma5(mkt: str, code: str, price: float | None, itype: str = "stock"):
        if price is None:
            return None, "無成交價"
        cache_key = (itype, mkt, code)
        if cache_key in ma5_cache:
            return ma5_cache[cache_key]
        try:
            if ma5_cache:
                time.sleep(0.35)
            prev4 = fetch_prev4_closes(mkt, code, now.date(), itype=itype)
            if len(prev4) == 4:
                ma5 = (sum(prev4) + price) / 5.0
                ma5_cache[cache_key] = (ma5, None)
                return ma5, None
            err = f"歷史收盤不足 4 日（取得 {len(prev4)} 筆）"
            ma5_cache[cache_key] = (None, err)
            return None, err
        except Exception as exc:
            err = f"5MA 計算失敗：{exc}"
            ma5_cache[cache_key] = (None, err)
            return None, err

    lines = []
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
            lines.append(f"• [{tag}] {name or code}({code})：查無報價")
            continue

        display_name = name or q.get("name") or code
        price, pct = q.get("price"), q.get("pct")
        txt = f"{price:.2f} ({pct:+.2f}%)" if price is not None and pct is not None else "無成交"

        alert_pct = item.get("alert_pct")
        if pct is not None and alert_pct is not None and abs(pct) >= float(alert_pct):
            txt += " ⚡"
            high_alert = True

        ma5_note = ""
        want_5ma = bool(item.get("alert_below_5ma", itype in ("stock", "index")))
        if want_5ma:
            if itype == "warrant" and str(item.get("underlying_id") or "").strip():
                uid = str(item["underlying_id"]).strip()
                umkt = str(item.get("underlying_market") or mkt).strip()
                uq = quotes.get(uid)
                up = uq.get("price") if uq else None
                ma5, err = get_ma5(umkt, uid, up, itype="stock")
                if ma5 is not None and up is not None:
                    diff_pct = (up - ma5) / ma5 * 100.0
                    if up < ma5:
                        ma5_note = f" | 現股5MA:{ma5:.2f} 🔻破線({diff_pct:+.2f}%)"
                        high_alert = True
                    else:
                        ma5_note = f" | 現股5MA:{ma5:.2f} ({diff_pct:+.2f}%)"
                elif err:
                    warnings.append(f"{display_name}(標的 {uid}) {err}")
            else:
                ma5, err = get_ma5(mkt, code, price, itype=itype)
                if ma5 is not None and price is not None:
                    diff_pct = (price - ma5) / ma5 * 100.0
                    if price < ma5:
                        ma5_note = f" | 5MA:{ma5:.2f} 🔻破線({diff_pct:+.2f}%)"
                        high_alert = True
                    else:
                        ma5_note = f" | 5MA:{ma5:.2f} ({diff_pct:+.2f}%)"
                elif err:
                    warnings.append(f"{display_name} {err}")

        lines.append(f"• [{tag}] {display_name}({code}) {txt}{ma5_note}")

    if missing_quotes:
        warnings.append("MIS 缺少報價：" + ", ".join(missing_quotes))

    header = ("🔻⚡ " if high_alert else "📈 ") + f"台股提醒・{slot}（{now.strftime('%H:%M')}）"
    parts = [header, "\n".join(lines)]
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
