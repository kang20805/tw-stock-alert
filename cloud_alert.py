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

TWSE_WARRANT_URL = "https://openapi.twse.com.tw/v1/opendata/t187ap37_L"
TPEX_WARRANT_URL = "https://www.tpex.org.tw/openapi/v1/tpex_warrant_issuing"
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


def fetch_prev4_closes(market: str, stock_id: str, today_tpe: datetime.date) -> list[float]:
    """取得不含今日的最近 4 個交易日收盤價（由舊到新）。"""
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
            url = f"https://www.twse.com.tw/exchangeReport/STOCK_DAY?response=json&date={date_param}&stockNo={stock_id}"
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
            url = f"https://www.tpex.org.tw/web/stock/aftertrading/daily_trading_info/st43_result.php?l=zh-tw&d={tw_y}/{m:02d}&stkno={stock_id}"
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


def build_warrant_index() -> dict:
    index = {}
    for mkt, url in [("tse", TWSE_WARRANT_URL), ("otc", TPEX_WARRANT_URL)]:
        try:
            rows = http_get_json(url, timeout=20)
            if not isinstance(rows, list):
                continue
            for r in rows:
                if not isinstance(r, dict):
                    continue
                code = str(r.get("權證代號") or r.get("Code") or r.get("WarrantCode") or "").strip()
                name = str(r.get("權證名稱") or r.get("Name") or r.get("WarrantName") or "").strip()
                if code and name:
                    index[name] = (mkt, code)
        except Exception as exc:
            print(f"[warn] {mkt} warrant list fetch skipped: {exc}", file=sys.stderr)
    return index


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


def main() -> int:
    tz_tpe = datetime.timezone(datetime.timedelta(hours=8))
    now = datetime.datetime.now(tz_tpe)
    slot = detect_slot(now)
    is_manual = bool((os.environ.get("SLOT_OVERRIDE") or "").strip())

    if now.weekday() >= 5 and not is_manual:
        print("Weekend, skip.")
        return 0

    portfolio = load_portfolio()
    need_warrant_lookup = any(
        (p.get("target_warrant_name") or "").strip() and not (p.get("warrant_id") or "").strip()
        for p in portfolio
    )
    w_index = build_warrant_index() if need_warrant_lookup else {}

    targets = [(p["stock_market"], str(p["stock_id"]).strip()) for p in portfolio]
    resolved = {}
    warnings = []

    for p in portfolio:
        wname = (p.get("target_warrant_name") or "").strip()
        wid = str(p.get("warrant_id") or "").strip()
        wmkt = str(p.get("warrant_market") or "tse").strip()
        key = wid or wname
        if not key:
            continue

        if wid:
            resolved[key] = ("direct", wmkt, wid)
            targets.append((wmkt, wid))
        elif wname in w_index:
            mkt, code = w_index[wname]
            resolved[key] = ("exact", mkt, code)
            targets.append((mkt, code))
        else:
            fuzzy = next(((v[0], v[1], k) for k, v in w_index.items() if wname in k), None)
            if fuzzy:
                resolved[key] = (f"fuzzy:{fuzzy[2]}", fuzzy[0], fuzzy[1])
                targets.append((fuzzy[0], fuzzy[1]))
                warnings.append(f"權証模糊命中：{wname} -> {fuzzy[2]} ({fuzzy[1]})")
            else:
                resolved[key] = ("not_found", "", "")
                warnings.append(f"權証未命中（查無代號）：{wname}")

    try:
        quotes = fetch_quotes(targets)
    except Exception as exc:
        err_msg = f"🚨 台股查價失敗・{slot}（{now.strftime('%Y-%m-%d %H:%M')}）\n原因：{exc}"
        send_telegram(err_msg, silent=False)
        return 1

    if not any(v.get("time") for v in quotes.values()) and not is_manual:
        print("No intraday timestamp (likely holiday), skip.")
        return 0

    lines = []
    high_alert = False
    missing_quotes = []

    for idx, p in enumerate(portfolio):
        sid = str(p["stock_id"]).strip()
        sname = p.get("stock_name") or sid
        smkt = p.get("stock_market", "tse")
        sq = quotes.get(sid)
        ma5_note = ""

        if not sq:
            missing_quotes.append(f"{sname}({sid})")
            s_txt = "查無報價"
        else:
            sp, spct = sq.get("price"), sq.get("pct")
            s_txt = f"{sp:.2f} ({spct:+.2f}%)" if sp is not None and spct is not None else "無成交"
            if spct is not None and abs(spct) >= float(p.get("alert_pct", 999)):
                s_txt += " ⚡"
                high_alert = True

            if sp is not None:
                try:
                    if idx > 0:
                        time.sleep(0.35)
                    prev4 = fetch_prev4_closes(smkt, sid, now.date())
                    if len(prev4) == 4:
                        ma5 = (sum(prev4) + sp) / 5.0
                        diff_pct = (sp - ma5) / ma5 * 100.0
                        if sp < ma5:
                            ma5_note = f" | 5MA:{ma5:.2f} 🔻破線({diff_pct:+.2f}%)"
                            if p.get("alert_below_5ma", True):
                                high_alert = True
                        else:
                            ma5_note = f" | 5MA:{ma5:.2f} ({diff_pct:+.2f}%)"
                    else:
                        warnings.append(f"{sname} 歷史收盤不足 4 日（取得 {len(prev4)} 筆）")
                except Exception as ma_exc:
                    warnings.append(f"{sname} 5MA 計算失敗：{ma_exc}")

        wname = (p.get("target_warrant_name") or "").strip()
        wid = str(p.get("warrant_id") or "").strip()
        key = wid or wname
        if not key:
            lines.append(f"• {sname} {s_txt}{ma5_note}")
            continue

        status, _, wcode = resolved.get(key, ("not_found", "", ""))
        label = wname or wid
        if status == "not_found":
            w_txt = "查無代號"
        else:
            wq = quotes.get(wcode)
            if not wq:
                missing_quotes.append(f"{label}({wcode})")
                w_txt = "查無報價"
            else:
                wp, wpct = wq.get("price"), wq.get("pct")
                w_txt = f"{wp:.2f} ({wpct:+.2f}%)" if wp is not None and wpct is not None else "無成交"
                if wq.get("name") and not wname:
                    label = f"{wq['name']}({wcode})"
                elif status.startswith("fuzzy:"):
                    w_txt += f" [近似:{status.split(':', 1)[1]}]"

        lines.append(f"• {sname} {s_txt}{ma5_note}\n  └ {label}：{w_txt}")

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
