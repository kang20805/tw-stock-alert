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
        rows = data.get("data", []) if isinstance(data, dict) else []
        for row in rows:
            if not isinstance(row, list) or len(row) < 4:
                continue
            d_str = str(row[0]).strip()
            if d_str >= today_tw_str:
                continue
            val = parse_float(row[3])
            if val is not None:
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
