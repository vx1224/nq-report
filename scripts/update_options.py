"""옵션 거래량·풋콜 비율: 장중 30분마다 Yahoo 옵션 체인의 '오늘 거래량'(콜·풋 합계)을 찍어 쌓는다 (종목 상세 화면용).

Yahoo 는 시간대별·과거 옵션 거래량을 주지 않는다 → 직접 찍은 기록이 쌓여야 'N일 같은 시각 평균'을 비교할 수 있다.
shortcut: 가까운 만기 8개만 합산 (요청 수 제한), 거래량 대부분이 근월물이라 전체와 큰 차이 없음. 정확도가 중요해지면 전 만기로.
결과: data/options.json  {"tickers": {T: [{"d": "YYYY-MM-DD", "s": [["HH:MM", 콜, 풋], ...]}, ...최근 21일]}}
실행: python scripts/update_options.py  (update-market 워크플로, update_intraday.py 다음)
"""

from __future__ import annotations

import json
import sys
from datetime import datetime, timezone
from pathlib import Path
from zoneinfo import ZoneInfo

import pandas as pd
import yfinance as yf

sys.path.insert(0, str(Path(__file__).resolve().parent))
from update_market import STOCK_TICKERS  # noqa: E402

DATA = Path(__file__).resolve().parent.parent / "data"
OUT = DATA / "options.json"
MAX_EXP, KEEP_DAYS = 8, 21


def traded_on(df: pd.DataFrame, day: str) -> int:
    """그날 거래된 계약의 거래량 합. Yahoo 는 오늘 거래가 없던 계약에 이전 거래일 거래량을 그대로 준다."""
    on = pd.to_datetime(df["lastTradeDate"], utc=True).dt.tz_convert("America/New_York").dt.strftime("%Y-%m-%d") == day
    return int(df["volume"].where(on).fillna(0).sum())


def snapshot(t: str, day: str) -> tuple[int, int]:
    tk = yf.Ticker(t)
    c = p = 0
    for e in tk.options[:MAX_EXP]:
        oc = tk.option_chain(e)
        c += traded_on(oc.calls, day)
        p += traded_on(oc.puts, day)
    return c, p


def add(hist: list, day: str, hhmm: str, c: int, p: int) -> list:
    """오늘 기록에 스냅숏을 붙이고 최근 KEEP_DAYS 일만 남긴다. 같은 시각이면 덮어쓴다."""
    if not hist or hist[-1]["d"] != day:
        hist = hist + [{"d": day, "s": []}]
    s = [x for x in hist[-1]["s"] if x[0] != hhmm] + [[hhmm, c, p]]
    hist[-1] = {"d": day, "s": sorted(s)}
    return hist[-KEEP_DAYS:]


def self_check():
    df = pd.DataFrame({"volume": [5, 7, None], "lastTradeDate": pd.to_datetime(["2026-12-21 14:31", "2026-12-18 20:59", "2026-12-21 15:00"], utc=True)})
    assert traded_on(df, "2026-12-21") == 5 and traded_on(df.iloc[:0], "2026-12-21") == 0
    h = add([], "2026-12-16", "10:00", 1, 2)
    h = add(h, "2026-12-16", "10:30", 3, 4)
    h = add(h, "2026-12-16", "10:30", 5, 6)
    assert h == [{"d": "2026-12-16", "s": [["10:00", 1, 2], ["10:30", 5, 6]]}], h
    for i in range(30):
        h = add(h, f"2027-01-{i + 1:02d}", "16:00", i, i)
    assert len(h) == KEEP_DAYS and h[-1]["d"] == "2027-01-30"


def main():
    self_check()
    now = datetime.now(timezone.utc).astimezone(ZoneInfo("America/New_York"))
    mins = now.hour * 60 + now.minute
    try:  # 휴장일 판단: 오늘 5분봉이 있어야 장이 열린 날
        open_day = json.loads((DATA / "intraday.json").read_text(encoding="utf-8"))["tickers"]["AAPL"]["d"]
    except Exception:
        open_day = None
    today = now.date().isoformat()
    if now.weekday() >= 5 or not 9 * 60 + 35 <= mins <= 16 * 60 + 30 or open_day != today:
        print(f"[options] 장중이 아님 ({now:%a %H:%M} ET, 마지막 거래일 {open_day}) → 건너뜀")
        return
    hhmm = min(now.strftime("%H:%M"), "16:00")
    data = json.loads(OUT.read_text(encoding="utf-8")) if OUT.exists() else {"tickers": {}}
    ok = 0
    for t in STOCK_TICKERS:
        try:
            c, p = snapshot(t, today)
            if c + p:
                data["tickers"][t] = add(data["tickers"].get(t, []), today, hhmm, c, p)
                ok += 1
        except Exception as exc:
            print(f"[options] {t} 실패: {exc}")
    if ok:
        OUT.write_text(json.dumps(data, separators=(",", ":")), encoding="utf-8")
    print(f"[options] {today} {hhmm} {ok}/{len(STOCK_TICKERS)}종목")


if __name__ == "__main__":
    self_check() if "--check" in sys.argv else main()
