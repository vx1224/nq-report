"""종목 화면의 PER·실적 추이와 실적 전망 화면: 목록 전 종목의 EPS, 최근 4분기·4년 매출·순이익, 예상 EPS 의 변화 -> data/fundamentals.json

    python scripts/fundamentals.py [--check]

출처는 야후. PER 은 화면에서 현재가 ÷ EPS 로 계산한다. 이번에 못 받은 종목은 지난번 값을 유지한다.
"""
from __future__ import annotations

import json
import sys
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
from pathlib import Path

from yahoo import screen

ROOT = Path(__file__).resolve().parent.parent
OUT = ROOT / "data" / "fundamentals.json"


def outlook(res: dict) -> list | None:
    """earningsTrend -> [다음 회계연도가 끝나는 달, 예상 EPS 지금, 7·30·60·90일 전, 최근 30일에 올린·내린 분석가 수].
    통화가 종목마다 달라(엔·위안 등) 화면에서는 변화율로만 쓴다. 분석가가 3명도 안 되면 한 사람의 수정이 -31% 처럼 나와 뺀다"""
    raw = lambda d, k: ((d or {}).get(k) or {}).get("raw")
    for x in (res.get("earningsTrend") or {}).get("trend") or []:
        if x.get("period") != "+1y":
            continue
        t, v = x.get("epsTrend"), x.get("epsRevisions")
        e = [raw(t, k) or None for k in ("current", "7daysAgo", "30daysAgo", "60daysAgo", "90daysAgo")]  # 야후는 모르는 값을 0 으로 준다
        ok = e[0] and (raw(x.get("earningsEstimate"), "numberOfAnalysts") or 0) >= 3
        return [(x.get("endDate") or "")[:7], *e, raw(v, "upLast30days"), raw(v, "downLast30days")] if ok else None
    return None


def parse(res: dict, year: int) -> dict:
    """quoteSummary(earnings, financialData, earningsTrend) -> {cur, g(매출 전년 대비 %), e(outlook), q: [분기, 끝난 달, 매출, 순이익, EPS, 예상 EPS], y: [연도, 매출, 순이익]}"""
    e, growth = res.get("earnings") or {}, (res.get("financialData") or {}).get("revenueGrowth")
    fin = e.get("financialsChart") or {}
    eps = {x["date"]: x for x in (e.get("earningsChart") or {}).get("quarterly") or []}
    q = []
    for x in fin.get("quarterly") or []:
        if int(x["date"][-4:]) < year - 2:  # BTI 처럼 분기 보고를 안 하는 회사에 2008년 값이 온다
            continue
        s = eps.get(x["date"]) or {}
        end = s.get("periodEndDate")
        # 야후는 모르는 값을 0 으로 준다
        q.append([x["date"], end and datetime.fromtimestamp(end, timezone.utc).strftime("%Y-%m"), x.get("revenue") or None,
                  x.get("earnings") or None, s.get("actual"), s.get("estimate")])
    return {"cur": e.get("financialCurrency"), "g": None if growth is None else round(growth * 100, 1), "e": outlook(res), "q": q,
            "y": [[x["date"], x.get("revenue") or None, x.get("earnings") or None] for x in fin.get("yearly") or []]}


def fetch(symbol: str, year: int) -> dict:
    import yfinance as yf

    # shortcut: 비공개 함수라 yfinance 가 바뀌면 깨질 수 있다. 공개된 quarterly_income_stmt 는 최신 분기가 몇 주씩 늦어 쓰지 않는다
    r = yf.Ticker(symbol)._quote._fetch(modules=["earnings", "financialData", "earningsTrend"])
    return parse(r["quoteSummary"]["result"][0], year)


def main() -> int:
    now = datetime.now(timezone.utc)
    stocks = json.loads((ROOT / "data" / "universe.json").read_text(encoding="utf-8"))["stocks"]
    want = {(s.get("yf") or s["s"]).replace(".", "-"): s["s"] for s in stocks}
    try:
        old = json.loads(OUT.read_text(encoding="utf-8"))["stocks"]
    except (OSError, ValueError, KeyError):
        old = {}
    eps = {x["symbol"]: {"eps": x.get("epsTrailingTwelveMonths"), "fwd": x.get("epsForward")} for x in screen(25e9) if x["symbol"] in want}

    def one(sym):
        try:
            return fetch(sym, now.year)
        except Exception as exc:  # noqa: BLE001
            return f"{want[sym]}: {str(exc)[:80]}"

    with ThreadPoolExecutor(4) as pool:
        got = dict(zip(want, pool.map(one, want)))
    errors = [v for v in got.values() if isinstance(v, str)]
    if len(errors) > len(want) / 2 or len(eps) < len(want) / 2:
        sys.exit(f"실적 {len(want) - len(errors)}개, EPS {len(eps)}개만 받음. 기존 파일을 유지합니다. {errors[:3]}")
    out = {t: {**old.get(t, {}), **eps.get(sym, {}), **(got[sym] if isinstance(got[sym], dict) else {})} for sym, t in want.items()}
    OUT.write_text(json.dumps({"updated_at_utc": now.strftime("%Y-%m-%d %H:%M UTC"), "errors": errors, "stocks": out},
                              ensure_ascii=False, separators=(",", ":")) + "\n", encoding="utf-8")
    print(f"[fundamentals] {len(out)}종목, 실적 못 받음 {len(errors)} {errors[:5]}, 전망 없음 {[t for t, x in out.items() if not x.get('e')]}")
    return 0


def self_check() -> None:
    trend = [{"period": "0y", "endDate": "2027-08-31", "epsTrend": {"current": {"raw": 1.0}}},
             {"period": "+1y", "endDate": "2028-08-31", "epsTrend": {"current": {"raw": 2.0}, "7daysAgo": {"raw": 1.9}, "30daysAgo": {"raw": 0}, "60daysAgo": {}, "90daysAgo": {"raw": -0.5}},
              "epsRevisions": {"upLast30days": {"raw": 3}, "downLast30days": {"raw": 0}}, "earningsEstimate": {"numberOfAnalysts": {"raw": 3}}}]
    assert outlook({"earningsTrend": {"trend": trend}}) == ["2028-08", 2.0, 1.9, None, None, -0.5, 3, 0]
    trend[1]["earningsEstimate"]["numberOfAnalysts"]["raw"] = 2
    assert outlook({"earningsTrend": {"trend": trend}}) is None
    res = {"financialData": {"revenueGrowth": 0.5}, "earnings": {
        "financialCurrency": "USD",
        "earningsChart": {"quarterly": [{"date": "3Q2026", "actual": 2.0, "estimate": 1.8, "periodEndDate": 1793404800}]},
        "financialsChart": {"yearly": [{"date": 2025, "revenue": 0, "earnings": -5}],
                            "quarterly": [{"date": "2Q2008", "revenue": 9, "earnings": 9}, {"date": "3Q2026", "revenue": 100, "earnings": 0}]}}}
    assert parse(res, 2027) == {"cur": "USD", "g": 50.0, "e": None, "q": [["3Q2026", "2026-10", 100, None, 2.0, 1.8]], "y": [[2025, None, -5]]}
    assert parse({}, 2027) == {"cur": None, "g": None, "e": None, "q": [], "y": []}
    print("self_check ok")


if __name__ == "__main__":
    self_check() if "--check" in sys.argv else sys.exit(main())
