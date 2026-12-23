"""장중 거래량: 대시보드 종목의 오늘 5분봉 누적 거래량을 지난 20거래일 같은 시각 평균과 비교 (종목 상세 화면용).

데이터: yfinance 5분봉 (정규장 09:30~16:00 ET, 약 15분 지연). 결과는 data/intraday.json.
실행: python scripts/update_intraday.py  (update-market 워크플로가 시세와 함께)
"""

from __future__ import annotations

import json
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pandas as pd
import yfinance as yf

sys.path.insert(0, str(Path(__file__).resolve().parent))
from update_market import STOCK_TICKERS  # noqa: E402

OUT = Path(__file__).resolve().parent.parent / "data" / "intraday.json"
SLOTS = [f"{h:02d}:{m:02d}" for h in range(9, 16) for m in range(0, 60, 5) if (h, m) >= (9, 30)]  # 09:30 ~ 15:55, 78칸
PAST = 20


def build_one(df: pd.DataFrame) -> dict | None:
    """한 종목 5분봉(Close, Volume) → 오늘 누적·20일 평균 누적·가격."""
    df = df.dropna(subset=["Close"])
    if df.empty:
        return None
    df.index = df.index.tz_convert("America/New_York")
    df = df[df.index.strftime("%H:%M").isin(SLOTS)]
    days = sorted(set(df.index.date))
    if len(days) < 2:
        return None
    today, past = days[-1], days[-PAST - 1:-1]

    def day(d):
        g = df[df.index.date == d]
        return g, g["Volume"].groupby(g.index.strftime("%H:%M")).sum().reindex(SLOTS).fillna(0).cumsum()

    # shortcut: 조기 폐장일도 평균에 넣어 오후 평균이 조금 낮아질 수 있음, 문제 되면 거래 시간이 짧은 날을 빼기
    avg = pd.concat([day(d)[1] for d in past], axis=1).mean(axis=1)
    g, cum = day(today)
    n = SLOTS.index(g.index.max().strftime("%H:%M")) + 1
    px = g["Close"].groupby(g.index.strftime("%H:%M")).last().reindex(SLOTS).ffill().bfill()
    prev = df[df.index.date == days[-2]]["Close"].iloc[-1]
    return {"d": str(today), "days": len(past), "prev": round(float(prev), 2),
            "cum": [int(v) for v in cum[:n]], "avg": [int(v) for v in avg], "px": [round(float(v), 2) for v in px[:n]]}


def self_check():
    idx = pd.date_range("2026-12-14 09:30", periods=78, freq="5min", tz="America/New_York")
    idx = idx.append([idx + pd.Timedelta(days=1), (idx + pd.Timedelta(days=2))[:10]])
    df = pd.DataFrame({"Close": range(len(idx)), "Volume": [10] * len(idx)}, index=idx.tz_convert("UTC"))
    r = build_one(df)
    assert r["d"] == "2026-12-16" and r["days"] == 2 and len(r["cum"]) == 10 and r["cum"][-1] == 100, r
    assert r["avg"][-1] == 780 and r["prev"] == 155 and r["px"][0] == 156, r


def main():
    self_check()
    start = (datetime.now(timezone.utc) - timedelta(days=40)).date()  # 5분봉은 최근 60일까지만 받을 수 있다
    raw = yf.download(STOCK_TICKERS, start=str(start), interval="5m", group_by="ticker", progress=False, threads=True)
    out = {}
    for t in STOCK_TICKERS:
        try:
            r = build_one(raw[t][["Close", "Volume"]])
            if r:
                out[t] = r
        except Exception as exc:
            print(f"[intraday] {t} 실패: {exc}")
    if not out:
        raise SystemExit("[intraday] 받은 종목이 없어 파일을 그대로 둡니다.")
    OUT.write_text(json.dumps({"slots": SLOTS, "tickers": out}, separators=(",", ":")), encoding="utf-8")
    print(f"[intraday] {len(out)}종목 저장 ({next(iter(out.values()))['d']})")


if __name__ == "__main__":
    self_check() if "--check" in sys.argv else main()
