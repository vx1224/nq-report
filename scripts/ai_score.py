"""AI 거장 판단 성적표: 매수·매도 의견을 낸 종목이 1주·1개월·3개월 뒤 실제로 QQQ 를 이겼는지 채점한다.

hedge_fund.json(펀드)과 hf_checks.json(종목 점검)의 의견을 data/ai_calls.json 에 계속 쌓고, 결과를 data/ai_score.json 에 쓴다.
- 판단 다음 거래일 종가에 사서 5·21·63거래일 뒤 종가에 판 것으로 친다(펀드 체결 방식과 같고, 미래 정보를 쓰지 않는다).
- 같은 사람이 같은 종목에 같은 의견을 매일 반복하면 기간이 겹치므로, 채점 기간이 끝날 때까지는 한 번만 센다.
- 같은 주에 나온 의견은 시장 분위기를 함께 타므로, 횟수(n)와 따로 서로 겹치지 않는 기간 수(p)를 센다.
- 거장 5명 평균의 매수·매도 의견은 판단하기 전 3개월 동안 QQQ 보다 약했던 종목(weak)과 강했던 종목(strong)으로 나눠서도 채점한다.
"""

from __future__ import annotations

import json
import sys
from datetime import date, datetime, timedelta, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
CALLS, SCORE = ROOT / "data" / "ai_calls.json", ROOT / "data" / "ai_score.json"
BENCH, HORIZONS = "QQQ", (5, 21, 63)
PAST = 63  # 이미 떨어진 종목인지 보는 기간(거래일)
LEGENDS = ("buffett", "munger", "graham", "lynch", "druckenmiller")
WHO = (*LEGENDS, "all", "pead")  # all = 거장 5명 평균
# 이 날짜까지의 기록은 git 이력에서 한 번에 옮겨 뒀다. 그때는 외국 기업 재무 숫자가 틀려 있어 그 종목들은 뺐으므로 다시 담지 않는다
IMPORTED_UNTIL = "2026-12-18"


def load(path: Path):
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None


def harvest(hf: dict | None, checks: dict | None) -> dict:
    """{(날짜, 티커): {"v": {에이전트: -1~1}, "m": 모델, "src": fund|check}}. 보류한 의견은 뺀다."""
    out = {}

    def add(d, t, sigs, model, src):
        v = {s["agent"]: s["value"] for s in sigs if not s.get("abstained")}
        if d and any(a in v for a in LEGENDS):
            out[(d, t)] = {"v": v, "m": model, "src": src}

    for t, c in ((checks or {}).get("checks") or {}).items():
        add(c.get("as_of"), t, c.get("signals") or [], c.get("model"), "check")
    dec = (hf or {}).get("decision") or {}
    by: dict = {}
    for s in dec.get("signals") or []:
        by.setdefault(s["t"], []).append(s)
    for t, sigs in by.items():
        add(dec.get("as_of"), t, sigs, (dec.get("models") or {}).get(t), "fund")
    return out


def signal(who: str, v: dict) -> int:
    """1 매수, -1 매도, 0 중립, None 의견 없음."""
    if who == "all":
        xs = [v[a] for a in LEGENDS if a in v]
        x = sum(xs) / len(xs) if xs else None
    else:
        x = v.get(who)
    cut = 0.2 if who == "all" else 0.0  # 평균은 0 근처가 흔해 어느 정도 기울어야 의견으로 친다
    return None if x is None else 1 if x > cut else -1 if x < -cut else 0


def periods(idx, h: int) -> int:
    """판단일 번호들에서 채점 기간(h 거래일)이 서로 겹치지 않게 고를 수 있는 최대 개수."""
    n, end = 0, None
    for i in sorted(set(idx)):
        if end is None or i >= end:
            n, end = n + 1, i + h
    return n


def score(calls: list[dict], closes: dict, days: list[str]) -> dict:
    """closes: {티커: {날짜: 종가}}, days: 벤치마크 거래일. 결과는 % 단위 QQQ 대비 초과 수익."""
    idx = {d: i for i, d in enumerate(days)}
    out = {}
    for h in HORIZONS:
        got: dict = {w: {1: [], -1: [], 0: []} for w in WHO}
        base, last, waiting = [], {}, 0
        split = {g: {1: [], -1: [], "base": []} for g in ("weak", "strong")}
        for c in sorted(calls, key=lambda c: (c["d"], c["t"])):
            i, px = idx.get(c["d"]), closes.get(c["t"], {})
            if i is None:
                waiting += c["d"] > (days[-1] if days else "")
                continue
            if i + 1 + h >= len(days):
                waiting += 1
                continue
            a, b = days[i + 1], days[i + 1 + h]
            if not px.get(a) or not px.get(b):
                continue
            q = closes[BENCH]
            ex = ((px[b] / px[a]) - (q[b] / q[a])) * 100
            p = days[i - PAST] if i >= PAST else None
            group = ("weak" if px[c["d"]] / px[p] < q[c["d"]] / q[p] else "strong") if px.get(p) and px.get(c["d"]) else None  # 상장 3개월이 안 됐으면 나누지 않는다
            for w in (*WHO, "base"):
                s = 0 if w == "base" else signal(w, c["v"])
                prev = last.get((w, c["t"]))
                if s is None or (prev and prev[0] == s and i < prev[1] + h):
                    continue
                last[(w, c["t"])] = (s, i)
                (base if w == "base" else got[w][s]).append((ex, i))
                if group and (w == "base" or (w == "all" and s)):
                    split[group][s or "base"].append((ex, i))

        def stat(rows, side=1):
            xs = [x for x, _ in rows]
            return {"n": len(xs), "p": periods([i for _, i in rows], h), "avg": round(sum(xs) / len(xs), 2) if xs else None,
                    "hit": round(sum(x * side > 0 for x in xs) / len(xs) * 100, 1) if xs else None}

        out[str(h)] = {"base": stat(base), "waiting": waiting,
                       "split": {g: {"buy": stat(x[1]), "sell": stat(x[-1], -1), "base": stat(x["base"])} for g, x in split.items()},
                       "who": {w: {"buy": stat(g[1]), "sell": stat(g[-1], -1), "hold": len(g[0])} for w, g in got.items()}}
    return out


def self_check() -> None:
    days = [f"d{i:02d}" for i in range(30)]
    closes = {BENCH: {d: 100.0 for d in days}, "UP": {d: 100.0 + i for i, d in enumerate(days)}, "DN": {d: 100.0 - i for i, d in enumerate(days)}}
    v = {"buffett": 0.7, "munger": -0.5}
    calls = [{"d": "d00", "t": "UP", "v": v}, {"d": "d01", "t": "UP", "v": v}, {"d": "d05", "t": "UP", "v": v},
             {"d": "d00", "t": "DN", "v": v}, {"d": "d28", "t": "UP", "v": v}]
    r = score(calls, closes, days)["5"]
    b = r["who"]["buffett"]["buy"]
    assert (periods([0, 0, 1, 4, 5, 9, 10], 5), periods([], 5), b["p"]) == (3, 0, 2), b  # d00·d05 만 겹치지 않는다
    assert b["n"] == 3 and b["hit"] == 66.7 and r["waiting"] == 1, r  # d01 은 d00 과 기간이 겹쳐 세지 않는다
    assert r["who"]["munger"]["sell"] == {"n": 3, "p": 2, "avg": b["avg"], "hit": 33.3}
    assert r["who"]["all"]["hold"] == 3 and r["who"]["lynch"]["buy"]["n"] == 0
    days = [f"d{i:03d}" for i in range(80)]  # 앞 3개월 동안 A 는 QQQ 보다 약했고 B 는 강했다. 판단 뒤에는 A 가 오르고 B 가 내린다. C 는 상장한 지 얼마 안 됐다
    closes = {BENCH: {d: 100.0 for d in days}, "A": {d: 100.0 - i if i <= 65 else 40.0 for i, d in enumerate(days)},
              "B": {d: 100.0 + i if i <= 65 else 160.0 for i, d in enumerate(days)}, "C": {d: 50.0 for d in days[30:]}}
    closes["A"][days[66]], closes["B"][days[66]] = 35.0, 165.0
    r = score([{"d": "d065", "t": t, "v": {"buffett": x}} for t, x in (("A", -0.7), ("B", -0.7), ("C", -0.7))] + [{"d": "d064", "t": "A", "v": {"buffett": 0.7}}], closes, days)["5"]
    w, s = r["split"]["weak"], r["split"]["strong"]
    assert r["who"]["all"]["sell"]["n"] == 3 and (w["sell"]["n"], w["sell"]["hit"], s["sell"]["n"], s["sell"]["hit"], w["base"]["n"]) == (1, 0.0, 1, 100.0, 1), r
    assert (w["buy"]["n"], w["buy"]["hit"], s["buy"]["n"]) == (1, 100.0, 0), r
    got = harvest({"decision": {"as_of": "d1", "signals": [{"t": "A", "agent": "buffett", "value": 0.0, "abstained": True}]}},
                  {"checks": {"B": {"as_of": "d1", "model": "m", "signals": [{"agent": "lynch", "value": 0.5, "abstained": False}]}}})
    assert list(got) == [("d1", "B")]


def main() -> int:
    if "--check" in sys.argv:
        self_check()
        print("self_check ok")
        return 0
    import yfinance as yf
    from ai_fund import closed_only

    log = load(CALLS)
    if log is None and CALLS.exists():
        raise RuntimeError("ai_calls.json 을 읽지 못했습니다. 쌓인 기록을 덮어쓰지 않고 멈춥니다.")
    calls = {(c["d"], c["t"]): c for c in (log or {}).get("calls", [])}
    for (d, t), c in harvest(load(ROOT / "data" / "hedge_fund.json"), load(ROOT / "data" / "hf_checks.json")).items():
        if d > IMPORTED_UNTIL:
            calls[(d, t)] = {"d": d, "t": t, **c}
    rows = [calls[k] for k in sorted(calls)]
    if not rows:
        print("[ai_score] 쌓인 판단이 없습니다.")
        return 0
    CALLS.write_text('{"calls": [\n' + ",\n".join(json.dumps(r, ensure_ascii=False) for r in rows) + "\n]}\n", encoding="utf-8")

    px = closed_only(yf.download(sorted({r["t"] for r in rows} | {BENCH}), start=str(date.fromisoformat(rows[0]["d"]) - timedelta(days=110)), interval="1d", auto_adjust=True, progress=False)["Close"])
    closes = {t: {d.strftime("%Y-%m-%d"): float(x) for d, x in px[t].dropna().items()} for t in px.columns}
    days = sorted(closes.get(BENCH) or {})
    if not days:
        raise RuntimeError(f"{BENCH} 주가를 받지 못했습니다.")
    SCORE.write_text(json.dumps({"updated_at_utc": datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%S UTC"), "since": rows[0]["d"],
                                 "until": days[-1], "calls": len(rows), "tickers": len({r["t"] for r in rows}), "bench": BENCH,
                                 "horizons": score(rows, closes, days)}, ensure_ascii=False, indent=1), encoding="utf-8")
    print(f"[ai_score] {len(rows)} calls -> {SCORE.relative_to(ROOT)}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
