"""나스닥·S&P 500·러셀 2000·다우 선물 미결제약정, CFTC 투자자별 포지션, 지수 옵션 미결제약정을 모은다 (선물·옵션 포지션 화면용).

- 선물 미결제약정: Yahoo 가 주는 가까운 분기물 2개의 합. 과거 값은 안 줘서 실행한 날마다 한 줄씩 쌓는다(log, 지우지 말 것).
- 투자자별 포지션: CFTC Traders in Financial Futures(선물만). 매주 금요일 오후(동부)에 그 주 화요일 무렵 기준으로 공개.
- 옵션: 선물 옵션(CME)은 무료 자료가 없어 S&P 는 SPX, 나머지는 거래가 많은 ETF(QQQ·IWM·DIA) 옵션으로 대신하고 행사가를 선물 가격으로 환산한다.
결과: data/positions.json. 실행: python scripts/positions.py  (positions.yml), 자체 점검은 --check
"""

from __future__ import annotations

import json
import sys
import urllib.parse
import urllib.request
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from zoneinfo import ZoneInfo

import pandas as pd
import yfinance as yf

OUT = Path(__file__).resolve().parent.parent / "data" / "positions.json"
COT_URL = "https://publicreporting.cftc.gov/resource/gpe5-46if.json?"
MARKETS = {  # 키: 선물(거래소), CFTC 계약 코드(E-mini), 옵션, 차트에서 묶을 행사가 간격
    "nq": {"fut": "NQ", "cot": "209742", "opt": "QQQ", "step": 5},
    "es": {"fut": "ES", "cot": "13874A", "opt": "^SPX", "step": 50},
    "rty": {"fut": "RTY", "cot": "239742", "opt": "IWM", "step": 2},
    "ym": {"fut": "YM", "ex": "CBT", "cot": "124603", "opt": "DIA", "step": 5},
}
GROUPS = {  # 키: CFTC 열 이름 (매수, 매도)
    "am": ("asset_mgr_positions_long", "asset_mgr_positions_short"),
    "lev": ("lev_money_positions_long", "lev_money_positions_short"),
    "dealer": ("dealer_positions_long_all", "dealer_positions_short_all"),
    "other": ("other_rept_positions_long", "other_rept_positions_short"),
    "small": ("nonrept_positions_long_all", "nonrept_positions_short_all"),
}
WEEKS, YEAR, OPT_DAYS, KEEP_LOG = 157, 53, 35, 260  # CFTC 3년치(월별 화면용), 위치는 최근 1년(53주) 안에서


def contracts(root: str, today: date, ex: str = "CME", n: int = 2) -> list[str]:
    """아직 만기(3·6·9·12월 셋째 금요일)가 안 지난 가까운 분기물 n개."""
    out, y = [], today.year
    while len(out) < n:
        for m, code in ((3, "H"), (6, "M"), (9, "U"), (12, "Z")):
            first = date(y, m, 1)
            third_fri = first + timedelta(days=(4 - first.weekday()) % 7 + 14)
            if third_fri > today and len(out) < n:
                out.append(f"{root}{code}{y % 100}.{ex}")
        y += 1
    return out


class NoValue(Exception):
    """종목은 맞는데 Yahoo 가 미결제약정만 비워 보냄 (2026-12-30 부터 모든 선물). 수집 오류가 아니라 출처에 값이 없는 것."""


def futures(root: str, ex: str, today: date, old_log: list) -> dict:
    rows = []
    for s in contracts(root, today, ex):
        i = yf.Ticker(s).info
        rows.append({"s": s.split(".")[0], "name": i.get("shortName"), "oi": int(i.get("openInterest") or 0), "px": i.get("regularMarketPrice")})
    total = sum(r["oi"] for r in rows)
    if not rows[0]["oi"]:
        raise (NoValue if rows[0]["px"] else RuntimeError)(f"{rows[0]['s']} 미결제약정이 비어 있음")  # 가격도 없으면 종목 코드나 접속 문제
    for r in rows:
        del r["px"]
    log = [x for x in old_log if x[0] != today.isoformat()] + [[today.isoformat(), total]]
    return {"contracts": rows, "oi": total, "log": log[-KEEP_LOG:]}


def cot_summary(rows: list[dict]) -> dict:
    """CFTC 주간 자료(최신순) → 투자자별 순포지션·지난주 대비·최근 1년 범위 안의 위치(0 = 가장 매도 쪽, 100 = 가장 매수 쪽)."""
    rows = sorted(rows, key=lambda r: r["report_date_as_yyyy_mm_dd"])
    net = {k: [int(r[a]) - int(r[b]) for r in rows] for k, (a, b) in GROUPS.items()}
    oi = [int(r["open_interest_all"]) for r in rows]
    groups = []
    for k, (a, b) in GROUPS.items():
        v, lo, hi = net[k], min(net[k][-YEAR:]), max(net[k][-YEAR:])
        groups.append({"k": k, "long": int(rows[-1][a]), "short": int(rows[-1][b]), "net": v[-1], "chg": v[-1] - v[-2],
                       "pos": round((v[-1] - lo) / (hi - lo) * 100) if hi > lo else None})
    d = [r["report_date_as_yyyy_mm_dd"][:10] for r in rows]
    return {"d": d[-1], "oi": oi[-1], "chg": oi[-1] - oi[-2], "groups": groups,
            "hist": {"d": d, "oi": oi, **{k: net[k] for k in ("am", "lev", "dealer")}}}


def cot(code: str) -> dict:
    q = urllib.parse.urlencode({"$where": f"cftc_contract_market_code='{code}'", "$order": "report_date_as_yyyy_mm_dd desc", "$limit": WEEKS})
    with urllib.request.urlopen(COT_URL + q, timeout=60) as r:
        rows = json.load(r)
    if len(rows) < 10:
        raise RuntimeError(f"CFTC 자료가 {len(rows)}주뿐")
    return cot_summary(rows)


def max_pain(calls: pd.Series, puts: pd.Series) -> float:
    """만기 때 옵션을 산 쪽이 받을 돈의 합이 가장 작아지는 행사가. 입력은 행사가 → 미결제약정."""
    ks = sorted(set(calls.index) | set(puts.index))
    pay = {k: sum((k - c) * n for c, n in calls.items() if c < k) + sum((p - k) * n for p, n in puts.items() if p > k) for k in ks}
    return min(pay, key=pay.get)


def options(sym: str, root: str, step: int, now: datetime) -> dict:
    tk = yf.Ticker(sym)
    last_day = (now.date() + timedelta(days=OPT_DAYS)).isoformat()
    first_day = (now.date() + timedelta(days=now.hour >= 16)).isoformat()  # 장이 끝났으면 오늘 만기는 뺀다
    exp, calls, puts = [], [], []
    for e in [e for e in tk.options if first_day <= e <= last_day]:
        ch = tk.option_chain(e)
        c, p = (x.groupby("strike")["openInterest"].sum() for x in (ch.calls, ch.puts))
        c, p = c[c > 0], p[p > 0]
        if c.empty or p.empty:
            continue
        exp.append([e, int(c.sum()), int(p.sum()), float(max_pain(c, p))])
        calls.append(c)
        puts.append(p)
    if not exp:
        raise RuntimeError(f"{sym} 옵션 미결제약정이 비어 있음")
    spot, fut = float(tk.info["regularMarketPrice"]), yf.Ticker(f"{root}=F").info
    # 지수·QQQ 종가와 같은 때의 선물 가격으로 환산: 장중~저녁 6시 전에는 지금 가격, 그 밖에는 전일 정산가
    live = now.weekday() < 5 and (9, 30) <= (now.hour, now.minute) < (18, 0)
    ratio = float(fut["regularMarketPrice" if live else "regularMarketPreviousClose"]) / spot
    c, p = (pd.concat(x).groupby(level=0).sum() for x in (calls, puts))
    up, dn = c[(c.index >= spot) & (c.index <= spot * 1.1)], p[(p.index <= spot) & (p.index >= spot * 0.9)]
    bins = {}
    for i, s in enumerate((c, p)):
        for k, n in s[(s.index >= spot * 0.92) & (s.index <= spot * 1.08)].items():
            bins.setdefault(int(round(k / step) * step), [0, 0])[i] += int(n)
    return {"u": sym.lstrip("^"), "spot": round(spot, 2), "ratio": round(ratio, 4), "call": int(c.sum()), "put": int(p.sum()),
            "call_wall": [float(up.idxmax()), int(up.max())], "put_wall": [float(dn.idxmax()), int(dn.max())],
            "bins": [[k, *v] for k, v in sorted(bins.items())], "exp": exp}


def self_check() -> None:
    assert contracts("NQ", date(2026, 12, 17)) == ["NQZ26.CME", "NQH27.CME"]
    assert contracts("NQ", date(2026, 12, 18)) == ["NQH27.CME", "NQM27.CME"]  # 만기일 아침에 거래가 끝난다
    assert contracts("YM", date(2026, 12, 18), "CBT")[0] == "YMH27.CBT"
    row = lambda d, lo, sh: {"report_date_as_yyyy_mm_dd": d + "T00:00:00.000", "open_interest_all": "100",
                             **{c: v for a, b in GROUPS.values() for c, v in ((a, lo), (b, sh))}}
    g = cot_summary([row("2026-12-16", "30", "20"), row("2026-12-09", "10", "30"), row("2026-12-02", "40", "20")])
    assert g["d"] == "2026-12-16" and (g["groups"][0]["net"], g["groups"][0]["chg"], g["groups"][0]["pos"]) == (10, 30, 75), g
    old = [row(f"{2020 + i // 28}-02-{i % 28 + 1:02d}", "999", "0") for i in range(3)] + [row(f"2026-{i // 28 + 1:02d}-{i % 28 + 1:02d}", str(i), "0") for i in range(53)]
    g = cot_summary(old)
    assert g["groups"][0]["pos"] == 100 and len(g["hist"]["d"]) == 56, g["groups"][0]  # 1년보다 오래된 값은 위치 계산에서 뺀다
    real, day = yf.Ticker, date(2026, 12, 31)
    try:
        for info, want in (({"regularMarketPrice": 27700.75, "openInterest": None}, NoValue), ({}, RuntimeError)):
            yf.Ticker = lambda s, info=info: type("T", (), {"info": info})
            try:
                futures("NQ", "CME", day, [])
                raise AssertionError("빈 값을 저장함")
            except (NoValue, RuntimeError) as exc:
                assert type(exc) is want, exc
        yf.Ticker = lambda s: type("T", (), {"info": {"regularMarketPrice": 1.0, "openInterest": 5, "shortName": "n"}})
        assert futures("NQ", "CME", day, [["2026-12-30", 9]]) == {"contracts": [{"s": s, "name": "n", "oi": 5} for s in ("NQH27", "NQM27")], "oi": 10, "log": [["2026-12-30", 9], ["2026-12-31", 10]]}
    finally:
        yf.Ticker = real
    assert max_pain(pd.Series({90.0: 10, 100.0: 50}), pd.Series({100.0: 50, 110.0: 10})) == 100
    print("self_check ok")


def main() -> int:
    now = datetime.now(timezone.utc).astimezone(ZoneInfo("America/New_York"))
    try:
        old = json.loads(OUT.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        old = {}
    markets, errors, no_oi, done = {}, [], [], 0
    for key, m in MARKETS.items():
        prev = (old.get("markets") or {}).get(key) or {}
        log = (prev.get("fut") or {}).get("log") or []
        cur = markets[key] = {}
        for part, label, get in (("fut", "선물 미결제약정", lambda: futures(m["fut"], m.get("ex", "CME"), now.date(), log)),
                                 ("cot", "CFTC 포지션", lambda: cot(m["cot"])),
                                 ("opt", "옵션", lambda: options(m["opt"], m["fut"], m["step"], now))):
            try:
                cur[part] = get()
                done += 1
            except Exception as exc:  # 못 받은 부분만 이전 값을 유지
                cur[part] = prev.get(part)
                if isinstance(exc, NoValue):
                    no_oi.append(m["fut"])
                    print(f"[positions] {exc} (Yahoo 에 값이 없음)")
                    continue
                errors.append(f"{m['fut']} {label}: {str(exc)[:120]}")
                print(f"[positions] {errors[-1]}")
    if not done:
        print("[positions] 하나도 받지 못해 이전 파일을 유지합니다.")
        return 1
    OUT.write_text(json.dumps({"updated_at_utc": datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M UTC"), "errors": errors, "no_oi": no_oi,
                               "markets": markets}, ensure_ascii=False, separators=(",", ":")), encoding="utf-8")
    print(f"[positions] {done}/{len(MARKETS) * 3} 저장, 오류 {len(errors)}건")
    return 0


if __name__ == "__main__":
    sys.exit(self_check() if "--check" in sys.argv else main())
