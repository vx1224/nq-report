"""대시보드 점수(단기/중기/장기 주가 추세 점수) 백테스트.

theme.html 의 autoScores + calculateCompositeScore 를 그대로 옮겨,
매주(5거래일) 종합 점수 상위 N 종목을 동일 비중으로 사서 다음 거래일 종가에 체결한다.
5일 주기를 어느 날 시작하느냐에 따라 결과가 크게 달라서(2026-12 에 총수익 -21% ~ +158%),
자금을 5등분해 하루씩 늦게 시작한 5가지를 모두 계산하고 그 평균과 범위를 쓴다.
비교: QQQ 보유, 같은 종목군 동일 비중(매주 리밸런싱). 결과는 data/backtest.json 에 쓴다.

한계: 종목군은 '지금' 시총 상위 종목(data/universe.json)이라 생존 편향이 있다.
그래서 QQQ보다 '같은 종목군 동일 비중'과 비교하는 것이 점수의 실력에 더 가깝다.

실행: python scripts/backtest_score.py [--top 10] [--years 5]
"""

from __future__ import annotations

import argparse
import json
from pathlib import Path

import numpy as np
import pandas as pd
import yfinance as yf

ROOT = Path(__file__).resolve().parent.parent
WEIGHTS = {"short": 25, "mid": 35, "long": 40}  # theme.html 기본 가중치
COST_BPS = 12  # 편도 매매 비용, ai_fund.py 와 같다
REBALANCE = 5
WARMUP = 252  # 52주 고저·120일선 계산에 필요한 기간


def rsi14(close: pd.DataFrame) -> pd.DataFrame:
    """update_market.calc_rsi 와 같은 와일더 방식 RSI."""
    d = close.diff()
    gain = d.clip(lower=0).ewm(alpha=1 / 14, adjust=False, min_periods=14).mean()
    loss = (-d.clip(upper=0)).ewm(alpha=1 / 14, adjust=False, min_periods=14).mean()
    out = 100 - 100 / (1 + gain / loss)
    return out.where(loss != 0, np.where(gain > 0, 100.0, 50.0))


def scores(p, ma20, ma60, ma120, rsi, chg, hi, lo):
    """theme.html autoScores 를 배열 연산으로 옮긴 것. 입력은 모두 같은 모양의 ndarray."""
    c = np.clip
    short = 62 + np.where(p >= ma20, 8, -8) + c((p / ma20 - 1) * 100, -6, 6)
    short = short + np.select([rsi >= 75, rsi >= 65, rsi >= 45, rsi >= 32], [-6, 2, 7, -2], 3)
    short = short + c(chg, -3, 3) * 1.2
    mid = 62 + np.where(p >= ma60, 10, -10) + c((p / ma60 - 1) * 100, -12, 12) * 0.5
    mid = mid + np.where(ma20 >= ma60, 6, -6)
    long = 62 + np.where(p >= ma120, 10, -10) + np.where(ma60 >= ma120, 6, -6)
    span = np.where(hi > lo, hi - lo, 1)
    rng = np.where(hi > lo, c((p - lo) / span, 0, 1), 0.5)
    long = long + (rng - 0.5) * 16

    def r(x):
        return np.round(c(x, 35, 95))

    return r(short), r(mid), r(long)


def composite(s, m, l):
    w = WEIGHTS
    return (s * w["short"] + m * w["mid"] + l * w["long"]) / sum(w.values())


def self_check():
    # data/market_data.json 의 NVDA 값: 대시보드(autoScores)가 42 / 40 / 40 을 보여줬다
    q = dict(p=138.81, chg=-7.81, ma20=157.08, ma60=198.98, ma120=204.68, rsi=39.8, hi=239.24, lo=125.53)
    keys = ("p", "ma20", "ma60", "ma120", "rsi", "chg", "hi", "lo")
    got = [float(x) for x in scores(*(np.array(q[k]) for k in keys))]
    assert got == [42, 40, 40], got


def stats(nav: pd.Series) -> dict:
    r = nav.pct_change().dropna()
    yrs = len(r) / 252
    return {
        "total": nav.iloc[-1] / nav.iloc[0] - 1,
        "cagr": (nav.iloc[-1] / nav.iloc[0]) ** (1 / yrs) - 1,
        "vol": r.std() * np.sqrt(252),
        "sharpe": r.mean() / r.std() * np.sqrt(252),
        "mdd": (nav / nav.cummax() - 1).min(),
    }


STAT_LABEL = {"total": "총수익", "cagr": "연수익(CAGR)", "vol": "변동성", "sharpe": "샤프(무위험0)", "mdd": "최대낙폭"}


def fmt_stat(k, v):
    return f"{v:.2f}" if k == "sharpe" else f"{v:+.1%}" if k in ("total", "cagr") else f"{v:.1%}"


def run_portfolio(close: pd.DataFrame, target: pd.DataFrame) -> tuple[pd.Series, float]:
    """target 행 = 신호일의 목표 비중. 다음 거래일 종가에 체결하고, 그 사이 비중은 가격 따라 흘러간다."""
    rets = close.pct_change().fillna(0)
    dates = close.index
    nav, w, turns, pending = [1.0], pd.Series(0.0, index=close.columns), [], None
    for i in range(1, len(dates)):
        day_ret = float((w * rets.iloc[i]).sum())
        value = nav[-1] * (1 + day_ret)
        if w.sum() > 0:
            w = w * (1 + rets.iloc[i]) / (1 + day_ret)
        if pending is not None:  # 전 거래일 신호를 오늘 종가에 체결
            turn = float((pending - w).abs().sum())
            value -= value * turn * COST_BPS / 1e4
            turns.append(turn)
            w, pending = pending, None
        if dates[i] in target.index:
            pending = target.loc[dates[i]].fillna(0)
        nav.append(value)
    return pd.Series(nav, index=dates), float(np.mean(turns[1:])) if len(turns) > 1 else 0.0


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--top", type=int, default=10)
    ap.add_argument("--years", type=int, default=5)
    a = ap.parse_args()
    self_check()

    uni = json.loads((ROOT / "data" / "universe.json").read_text(encoding="utf-8"))
    tickers = [s["s"].replace(".", "-") for s in uni["stocks"]]
    raw = yf.download(tickers + ["QQQ"], period=f"{a.years + 1}y", interval="1d",
                      auto_adjust=True, progress=False, threads=True)["Close"]
    raw = raw.dropna(how="all")
    qqq = raw.pop("QQQ")
    close = raw.loc[:, raw.notna().sum() > WARMUP]
    got = int(raw.notna().any().sum())
    if got < 0.9 * len(tickers):  # 다운로드가 많이 실패하면 틀린 결과를 저장하지 않는다
        raise SystemExit(f"가격을 받은 종목이 {got}/{len(tickers)}개뿐이라 중단합니다.")

    ma = {n: close.rolling(n).mean() for n in (20, 60, 120)}
    hi, lo = close.rolling(252).max(), close.rolling(252).min()
    s, m, l = scores(close.values, ma[20].values, ma[60].values, ma[120].values,
                     rsi14(close).values, close.pct_change().values * 100, hi.values, lo.values)
    comp = pd.DataFrame(composite(s, m, l), index=close.index, columns=close.columns)
    comp = comp.where(hi.notna() & close.notna())  # 1년 이상 데이터가 있는 종목만

    test = close.index[WARMUP:]
    close, comp, qqq = close.loc[test], comp.loc[test], qqq.loc[test]
    signal_days = close.index[::REBALANCE][:-1]

    start = close.index[REBALANCE]  # 다섯 번째로 시작한 것까지 체결된 날
    cols, tops, eqs, turns = close.columns, [], [], []
    for k in range(REBALANCE):
        top_w, eq_w = {}, {}
        for d in close.index[k::REBALANCE][:-1]:
            c = comp.loc[d].dropna()
            picks = c.sort_values(ascending=False).index[: a.top]
            top_w[d] = pd.Series(1 / len(picks), index=picks)
            eq_w[d] = pd.Series(1 / len(c), index=c.index)
        nav, turn = run_portfolio(close, pd.DataFrame(top_w).T.reindex(columns=cols))
        tops.append(nav)
        turns.append(turn)
        eqs.append(run_portfolio(close, pd.DataFrame(eq_w).T.reindex(columns=cols))[0])
    mine, eq = f"점수 상위 {a.top}", "종목군 동일비중"
    tops, eqs = ([v.loc[start:] / v.loc[start] for v in xs] for xs in (tops, eqs))
    navs = {mine: sum(tops) / REBALANCE, eq: sum(eqs) / REBALANCE, "QQQ 보유": qqq.loc[start:] / qqq.loc[start]}
    starts = {k: [float(v.iloc[-1] - 1) for v in xs] for k, xs in ((mine, tops), (eq, eqs))}
    top_turn = float(np.mean(turns))

    print(f"기간 {start.date()} ~ {close.index[-1].date()} · 종목 {close.shape[1]}개 · 주 1회 · 비용 {COST_BPS}bp")
    st = {k: stats(v) for k, v in navs.items()}
    print(pd.DataFrame({k: {STAT_LABEL[x]: fmt_stat(x, y) for x, y in v.items()} for k, v in st.items()}).to_string())
    print("\n시작일별 총수익\n" + "\n".join(f"{k}: " + " ".join(f"{x:+.1%}" for x in v) for k, v in starts.items()))
    print(f"\n점수 상위 {a.top} 평균 회전율(리밸런싱당, 매수+매도): {top_turn:.0%}")

    ye = {k: v.resample("YE").last() for k, v in navs.items()}
    yearly = pd.DataFrame({k: v.pct_change().fillna(v.iloc[0] - 1) for k, v in ye.items()})
    yearly.index = yearly.index.year
    print("\n연도별 수익 (첫·마지막 해는 일부 기간)\n" + yearly.map(lambda x: f"{x:+.1%}").to_string())

    # 점수 5분위별 다음 1주 수익(신호 다음날 종가 체결 기준): 점수가 높을수록 수익이 높은가
    fwd = close.shift(-1 - REBALANCE) / close.shift(-1) - 1
    rows = []
    for d in signal_days[:-2]:
        c, f = comp.loc[d], fwd.loc[d]
        ok = c.notna() & f.notna()
        q = pd.qcut(c[ok].rank(method="first"), 5, labels=[1, 2, 3, 4, 5])
        rows.append(f[ok].groupby(q, observed=True).mean())
    qt = pd.DataFrame(rows)
    print("\n점수 5분위(1=낮음, 5=높음)별 다음 1주 평균 수익")
    print(qt.mean().map(lambda x: f"{x:+.2%}").to_string())
    win = float((qt[5] > qt[1]).mean())
    print(f"5분위가 1분위보다 나았던 주: {win:.0%} ({len(qt)}주)")

    # 대시보드(dashboard.html #backtest)용 결과. 곡선은 주 단위로 줄여 파일을 작게 둔다.
    weekly = pd.DataFrame(navs).iloc[::REBALANCE]
    r4 = lambda x: round(float(x), 4)
    out = {
        "generated_at_utc": pd.Timestamp.now(tz="UTC").strftime("%Y-%m-%d %H:%M UTC"),
        "params": {"start": str(start.date()), "end": str(close.index[-1].date()), "stocks": int(close.shape[1]),
                   "top": a.top, "cost_bps": COST_BPS, "rebalance_sessions": REBALANCE, "weights": WEIGHTS},
        "names": list(navs),
        "stats": {k: {x: r4(y) for x, y in v.items()} for k, v in st.items()},
        "starts": {k: [r4(x) for x in v] for k, v in starts.items()},  # 시작일을 하루씩 늦춘 5가지의 총수익
        "turnover": r4(top_turn),
        "yearly": [{"year": int(y), **{k: r4(yearly.loc[y, k]) for k in navs}} for y in yearly.index],
        "quintiles": [r4(x) for x in qt.mean()],
        "quintile_win_rate": r4(win),
        "weeks": len(qt),
        "curve": {"d": [str(d.date()) for d in weekly.index], **{k: [r4(x) for x in weekly[k]] for k in navs}},
    }
    (ROOT / "data" / "backtest.json").write_text(json.dumps(out, ensure_ascii=False), encoding="utf-8")
    print("\n저장: data/backtest.json")


if __name__ == "__main__":
    main()
