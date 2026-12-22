"""시장환경점수: 금리·물가·성장·신용·주가 5개 부문 13개 지표로 미국 시장 환경을 0~100점으로 요약한다.

지표 점수 = 1990년 이후 주간 값 가운데 지금보다 '나빴던' 비율(0~100, 50 = 1990년 이후 평소).
부문 점수 = 부문 안 지표 점수의 평균, 시장환경점수 = 5개 부문 평균, 주가를 뺀 점수 = 주가·변동성 빼고 4개 부문 평균.
과거 점수도 같은 전체 분포로 매기므로 '그때 알 수 있던 점수'와는 조금 다르다(설명용 지표, 매매 신호 아님).

데이터: FRED 공식 API(FRED_API_KEY, 없으면 공개 CSV, 금리 7개는 us-finance-data 저장소가 예비) + yfinance(S&P 500·VIX·MOVE·원자재). 결과는 data/market_env.json.
실행: python scripts/market_env.py  (GitHub Actions 가 매일 미국장 마감 후 실행)
      python scripts/market_env.py --fg  (공포·탐욕 지수만 갱신, update-market.yml 이 30분마다 실행)
"""

from __future__ import annotations

import csv
import io
import json
import os
import sys
import time
import urllib.request
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
from pathlib import Path

import numpy as np
import pandas as pd
import yfinance as yf

ROOT = Path(__file__).resolve().parent.parent
OUT = ROOT / "data" / "market_env.json"
START = "1990-01-01"

FRED_IDS = ["DFF", "DGS2", "DGS6MO", "DGS10", "DGS30", "CPILFESL", "PCEPILFE", "UNRATE", "ICSA", "CFNAI",
            "BAA10Y", "NFCI", "VIXCLS", "T10Y2Y", "DFII10", "T10YIE", "BAMLH0A0HYM2", "SOFR", "IORB",
            "RRPONTSYD", "WRESBAL", "WTREGEN"]
YF_IDS = {"^GSPC": "spx", "^VIX": "vix", "^MOVE": "move", "BZ=F": "brent", "CL=F": "wti", "GC=F": "gold", "HG=F": "copper", "TLT": "tlt"}

CATS = [("policy", "통화정책·금리"), ("inflation", "물가"), ("growth", "성장·고용"), ("credit", "신용·금융여건"), ("equity", "주가·변동성")]


# ---------------------------------------------------------------- 데이터
FRED_KEY = os.environ.get("FRED_API_KEY", "").strip()


def _fred_api(series_id: str) -> pd.Series:
    """FRED 공식 API(키 필요). 2026-12-19 부터 GitHub Actions 에서 fredgraph.csv 가 403 으로 막혀 이쪽을 먼저 쓴다."""
    url = (f"https://api.stlouisfed.org/fred/series/observations?series_id={series_id}"
           f"&api_key={FRED_KEY}&file_type=json")
    obs = json.loads(urllib.request.urlopen(url, timeout=60).read().decode("utf-8")).get("observations", [])
    return pd.Series({pd.Timestamp(o["date"]): float(o["value"]) for o in obs if o.get("value") not in (None, "", ".")},
                     name=series_id, dtype=float)


def _fred_csv(series_id: str) -> pd.Series:
    """FRED 웹사이트 CSV(키 불필요). 키가 없을 때와 API 가 안 될 때의 예비."""
    url = f"https://fred.stlouisfed.org/graph/fredgraph.csv?id={series_id}"
    text = urllib.request.urlopen(url, timeout=60).read().decode("utf-8")
    rows = [r for r in csv.reader(io.StringIO(text))][1:]
    return pd.Series({pd.Timestamp(d): float(v) for d, v in rows if v not in ("", ".")}, name=series_id, dtype=float)


# FRED 가 안 될 때만 쓰는 예비: 같은 값을 연준·뉴욕 연은 원본에서 받아 두는 저장소 (키 불필요)
BACKUP_URL = "https://raw.githubusercontent.com/vx1224/us-finance-data/main/data/rates/{}.csv"
BACKUP_FILES = {"DFF": "effr", "SOFR": "sofr", "DGS6MO": "ust_6m", "DGS2": "ust_2y", "DGS10": "ust_10y",
                "DGS30": "ust_30y", "DFII10": "tips_10y"}
BACKUP_MAX_AGE_DAYS = 10  # 예비 저장소의 수집이 멈췄을 때 묵은 금리를 쓰지 않게


def _backup_csv(series_id: str) -> pd.Series:
    text = urllib.request.urlopen(BACKUP_URL.format(BACKUP_FILES[series_id]), timeout=60).read().decode("utf-8")
    s = pd.Series({pd.Timestamp(r["date"]): float(r["value"]) for r in csv.DictReader(io.StringIO(text))},
                  name=series_id, dtype=float)
    if s.empty or (pd.Timestamp.now() - s.index.max()).days > BACKUP_MAX_AGE_DAYS:
        raise ValueError("예비 데이터가 비었거나 오래됨")
    print(f"[market_env] {series_id} 예비 저장소 사용 (최신 {s.index.max().date()})")
    return s


def fred(series_id: str) -> pd.Series:
    sources = ([("API", _fred_api)] if FRED_KEY else []) + [("CSV", _fred_csv)]
    if series_id in BACKUP_FILES:
        sources.append(("예비", _backup_csv))
    for attempt in range(3):
        for name, get in sources:
            try:
                s = get(series_id)
                if s.empty:
                    raise ValueError("빈 시리즈")
                return s.sort_index()
            except Exception as exc:
                msg = str(exc).replace(FRED_KEY, "***") if FRED_KEY else str(exc)
                print(f"[market_env] FRED {series_id} {name} 실패({attempt + 1}/3): {msg}")
        time.sleep(3 * (attempt + 1))
    raise RuntimeError(f"FRED {series_id} 를 받지 못했습니다.")


FG_LABELS = [(25, "극단적 공포"), (45, "공포"), (55, "중립"), (75, "탐욕"), (101, "극단적 탐욕")]


def breadth_parts(c: pd.DataFrame | None):
    """대형주 100개 종가로 CNN 의 '주가 강도'(52주 신고가 − 신저가)와 '주가 폭'(맥클렐런 합산지수) 근사.
    shortcut: CNN 은 NYSE 전 종목·거래량 기준, 여기는 시가총액 상위 100개·종목 수 기준."""
    if c is None or c.shape[1] < 30:
        return None
    c = c.dropna(axis=1, thresh=int(len(c) * 0.8))
    n = c.notna().sum(axis=1).replace(0, np.nan)
    hi = (c >= c.rolling(252, min_periods=200).max()).sum(axis=1)
    lo = (c <= c.rolling(252, min_periods=200).min()).sum(axis=1)
    strength = ((hi - lo) / n).rolling(5).mean().iloc[200:]  # 처음 200일은 52주 고저를 아직 못 셈
    ch = c.diff()
    net = ((ch > 0).sum(axis=1) - (ch < 0).sum(axis=1)) / n
    breadth = (net.ewm(span=19).mean() - net.ewm(span=39).mean()).cumsum()
    return strength, breadth


def fg_score(s: pd.Series, good: bool) -> pd.Series:
    """최근 1년(252거래일) 평균에서 표준편차의 몇 배 벗어났는지를 0~100으로. 평균이면 50, ±3배면 0/100."""
    z = (s - s.rolling(252).mean()) / s.rolling(252).std()
    return (50 + (z if good else -z) * 50 / 3).clip(0, 100)


def fear_greed(d: dict[str, pd.Series]):
    """공포·탐욕 지수(자체 계산, CNN 7개 지표 중 6개를 공개 데이터로 근사). 각 지표를 fg_score 로 0~100점으로 매겨 평균한다.
    50 = 최근 1년 평소. CNN 의 풋/콜 비율은 무료로 받을 곳이 없어 뺐다. 실패하면 None → 화면에서 카드만 빠진다."""
    try:
        spx = d["spx"]
        on = lambda s: s.reindex(spx.index.union(s.index)).ffill().reindex(spx.index)
        vix, hy = on(d["vix"]), on(d["BAMLH0A0HYM2"])
        safe = on(d["tlt"]) if not d.get("tlt", pd.Series(dtype=float)).empty else on(d["gold"])  # CNN: 주식 vs 국채
        bp = breadth_parts(d.get("breadth"))
        strength = ("주가 강도(신고가−신저가)", on(bp[0]), True) if bp else ("52주 고점 거리", spx / spx.rolling(252).max() - 1, True)
        parts = [("주가 모멘텀", spx / spx.rolling(125).mean() - 1, True),        # S&P 500 vs 125일 평균
                 strength,
                 *([("주가 폭(맥클렐런)", on(bp[1]), True)] if bp else []),
                 ("변동성(VIX)", vix / vix.rolling(50).mean(), False),           # VIX vs 50일 평균
                 ("정크본드 스프레드", hy, False),
                 ("안전자산 수요", spx.pct_change(20, fill_method=None) - safe.pct_change(20, fill_method=None), True)]  # 주식 − 국채 20일 수익률
        df = pd.concat([fg_score(s.dropna(), good) for _, s, good in parts], axis=1).dropna()
        total = df.mean(axis=1)
        if len(total) < 2:
            raise ValueError("데이터 부족")
        now = float(total.iloc[-1])
        at = lambda n: round(float(total.iloc[-1 - n]), 1) if len(total) > n else None
        return {"score": round(now, 1), "label": next(t for lim, t in FG_LABELS if now < lim), "as_of": str(total.index[-1].date()),
                "prev_close": at(1), "w1": at(5), "m1": at(21), "y1": at(252),
                "parts": [{"name": n, "score": round(float(df.iloc[-1, i]))} for i, (n, _, _) in enumerate(parts)]}
    except Exception as exc:
        print(f"[market_env] 공포·탐욕 지수 실패: {exc}")
        return None


CNN_FG_URL = "https://raw.githubusercontent.com/JakeLaoyu/fear-greed-index/main/data/fear-greed.json"  # CNN 값 공개 기록(MIT), 평일마다 갱신


def parse_cnn_fg(raw: dict, today: pd.Timestamp) -> dict:
    """[[날짜, 점수, 등급 번호], …] → 화면용. 형식이 다르거나 7일 넘게 멈췄으면 ValueError."""
    rows = raw["data"]
    day, score, rating = rows[-1]
    last = pd.Timestamp(day)
    if not all(0 <= float(r[1]) <= 100 for r in rows[-300:]) or not 0 <= rating < len(FG_LABELS):
        raise ValueError(f"이상한 값: {rows[-1]}")
    if not -1 <= (today - last).days <= 7:
        raise ValueError(f"오래된 값: {day}")
    ago = lambda **kw: next((float(r[1]) for r in reversed(rows) if pd.Timestamp(r[0]) <= last - pd.DateOffset(**kw)), None)
    return {"score": float(score), "label": FG_LABELS[rating][1], "as_of": day, "source": "CNN",
            "prev_close": ago(days=1), "w1": ago(weeks=1), "m1": ago(months=1), "y1": ago(years=1)}


def cnn_fear_greed() -> dict | None:
    """CNN 공포·탐욕 지수. 못 받으면 이미 저장된 CNN 값(7일 이내), 그것도 없으면 None."""
    today = pd.Timestamp(datetime.now(timezone.utc).date())
    try:
        with urllib.request.urlopen(CNN_FG_URL, timeout=30) as r:
            return parse_cnn_fg(json.load(r), today)
    except Exception as exc:
        print(f"[market_env] CNN 공포·탐욕 지수 실패: {exc}")
    try:
        old = json.loads(OUT.read_text(encoding="utf-8")).get("fear_greed") or {}
        return old if old.get("source") == "CNN" and (today - pd.Timestamp(old["as_of"])).days <= 7 else None
    except Exception:
        return None


def load_breadth() -> pd.DataFrame | None:
    """시가총액 상위 100개 종목 4년치 종가 (주가 강도·폭 계산용). 실패하면 None → 그 두 지표만 빠진다."""
    try:
        u = json.loads((ROOT / "data" / "universe.json").read_text(encoding="utf-8"))["stocks"]
        syms = [x["s"].replace(".", "-") for x in sorted(u, key=lambda x: -x["mc"])[:100]]
        c = yf.download(syms, period="4y", interval="1d", auto_adjust=True, progress=False, threads=True)["Close"]
        c.index = pd.DatetimeIndex(c.index).tz_localize(None)
        return c
    except Exception as exc:
        print(f"[market_env] 대형주 종가 실패: {exc}")
        return None


def load_all() -> dict[str, pd.Series]:
    with ThreadPoolExecutor(6) as ex:
        data = dict(zip(FRED_IDS, ex.map(fred, FRED_IDS)))
    raw = yf.download(list(YF_IDS), start=START, interval="1d", auto_adjust=False, progress=False, threads=True)["Close"]
    for sym, key in YF_IDS.items():
        s = raw[sym].dropna() if sym in raw.columns else pd.Series(dtype=float)
        s.index = pd.DatetimeIndex(s.index).tz_localize(None)
        data[key] = s
    if data["spx"].empty:
        raise RuntimeError("S&P 500 주가를 받지 못했습니다.")
    data["breadth"] = load_breadth()
    return data


def weekly(s: pd.Series) -> pd.Series:
    """금요일 기준 주간 값. 월간·주간 지표는 다음 발표까지 앞 값을 이어 쓴다."""
    return s.resample("W-FRI").last().ffill()


# ---------------------------------------------------------------- 지표
def indicators(d: dict[str, pd.Series]) -> list[dict]:
    """13개 지표. good: 값이 클수록 좋은지(True) 나쁜지(False)."""
    core_pce_yoy = (d["PCEPILFE"] / d["PCEPILFE"].shift(12) - 1) * 100
    cpi_3m = ((d["CPILFESL"] / d["CPILFESL"].shift(3)) ** 4 - 1) * 100
    u3 = d["UNRATE"].rolling(3).mean()
    sahm = u3 - u3.shift(1).rolling(12).min()  # 3개월 평균 실업률이 지난 1년 최저보다 얼마나 올랐나
    claims = d["ICSA"].rolling(4).mean()
    spx = d["spx"]
    dff_w, pce_w = weekly(d["DFF"]), weekly(core_pce_yoy)
    return [
        dict(cat="policy", key="rate_dir", name="시장이 반영한 금리 방향", desc="2년 국채금리 − 기준금리. 클수록 시장이 금리 인상(긴축)을 반영",
             s=weekly(d["DGS2"]) - dff_w, unit="%p", good=False),
        dict(cat="policy", key="y10_3m", name="10년 금리의 석 달 변화", desc="10년 국채금리의 13주 변화",
             s=weekly(d["DGS10"]).diff(13), unit="%p", good=False),
        dict(cat="policy", key="real_policy", name="물가를 뺀 정책금리", desc="기준금리 − 근원 PCE 물가 1년 상승률",
             s=dff_w - pce_w, unit="%p", good=False),
        dict(cat="inflation", key="core_cpi_3m", name="근원 소비자물가의 최근 석 달 속도", desc="근원 CPI 3개월 변화의 연율",
             s=weekly(cpi_3m), unit="%", good=False),
        dict(cat="inflation", key="core_pce_yoy", name="근원 PCE 물가 1년 상승률", desc="연준이 보는 근원 PCE 물가의 전년 대비",
             s=pce_w, unit="%", good=False),
        dict(cat="growth", key="unemp_rise", name="실업률 상승 폭", desc="3개월 평균 실업률 − 지난 1년 최저(삼의 법칙 방식)",
             s=weekly(sahm), unit="%p", good=False),
        dict(cat="growth", key="claims", name="신규 실업수당 청구의 추세", desc="4주 평균 신규 청구 건수의 전년 대비",
             s=weekly(claims).pct_change(52) * 100, unit="%", good=False),
        dict(cat="growth", key="cfnai", name="경제활동 종합지수", desc="시카고 연은 경제활동지수(CFNAI) 3개월 평균. 0 = 평균 성장",
             s=weekly(d["CFNAI"].rolling(3).mean()), unit="", good=True),
        dict(cat="credit", key="baa", name="회사채 가산금리", desc="BAA 회사채 금리 − 10년 국채금리",
             s=weekly(d["BAA10Y"]), unit="%p", good=False),
        dict(cat="credit", key="nfci", name="금융여건지수", desc="시카고 연은 NFCI. 0보다 작으면 평소보다 느슨",
             s=weekly(d["NFCI"]), unit="", good=False),
        dict(cat="equity", key="spx_200", name="S&P 500의 200일 평균 대비", desc="S&P 500 ÷ 200일 이동평균 − 1",
             s=weekly(spx / spx.rolling(200).mean() - 1) * 100, unit="%", good=True),
        dict(cat="equity", key="spx_dd", name="S&P 500의 1년 고점 대비", desc="S&P 500 ÷ 지난 1년 최고가 − 1",
             s=weekly(spx / spx.rolling(252, min_periods=200).max() - 1) * 100, unit="%", good=True),
        dict(cat="equity", key="vix", name="변동성 지수(VIX)", desc="S&P 500 옵션으로 본 30일 기대 변동성",
             s=weekly(d["vix"] if len(d["vix"]) > 5000 else d["VIXCLS"]), unit="", good=False),  # 야후가 FRED보다 하루 빠르다
    ]


def score_series(s: pd.Series, good: bool) -> pd.Series:
    """매주 값이 1990년 이후 분포에서 몇 % 지점인지(좋은 방향 기준). 50 = 평소."""
    s = s.loc[START:].dropna()
    hist = np.sort(s.values)
    below = np.searchsorted(hist, s.values, side="left")
    above = len(hist) - np.searchsorted(hist, s.values, side="right")
    worse = below if good else above
    return pd.Series(worse / len(hist) * 100, index=s.index)


def label_of(v: float) -> str:
    return "불안정" if v < 40 else "안정" if v >= 60 else "보통"


# ---------------------------------------------------------------- 표·유동성
def macro_rows(d: dict[str, pd.Series]) -> list[dict]:
    items = [("6개월 국채금리", "DGS6MO", "rate"), ("국채 2년", "DGS2", "rate"), ("국채 10년", "DGS10", "rate"),
             ("국채 30년", "DGS30", "rate"), ("10년−2년 금리차", "T10Y2Y", "spread"), ("10년 실질금리", "DFII10", "rate"),
             ("10년 손익분기 인플레이션", "T10YIE", "rate"), ("하이일드 스프레드", "BAMLH0A0HYM2", "pp"),
             ("S&P 500", "spx", "index"), ("VIX", "vix", "level"), ("MOVE(국채 변동성)", "move", "level"),
             ("브렌트유", "brent", "usd"), ("WTI", "wti", "usd"), ("금", "gold", "usd"), ("구리", "copper", "usd")]
    out = []
    for name, key, kind in items:
        s = d.get(key, pd.Series(dtype=float)).dropna()
        if len(s) < 10:
            continue
        cur_d = s.index[-1]
        prev = s.loc[: cur_d - pd.Timedelta(days=7)]
        if prev.empty:
            continue
        cur, prv = float(s.iloc[-1]), float(prev.iloc[-1])
        year = s.loc[cur_d - pd.Timedelta(days=365):]
        pos = float((year < cur).mean() * 100)
        if kind in ("rate", "spread", "pp"):
            chg = (cur - prv) * 100
            chg_txt = f"{chg:+.0f}bp"
        elif kind == "level":
            chg_txt = f"{cur - prv:+.2f}"
        else:
            chg_txt = f"{(cur / prv - 1) * 100:+.1f}%"
        out.append({"name": name, "kind": kind, "prev": round(prv, 4), "cur": round(cur, 4), "chg": chg_txt,
                    "pos_1y": round(pos), "prev_d": str(prev.index[-1].date()), "cur_d": str(cur_d.date())})
    return out


def liquidity(d: dict[str, pd.Series]) -> list[dict]:
    sofr_iorb = ((d["SOFR"] - d["IORB"].reindex(d["SOFR"].index).ffill()) * 100).dropna()
    specs = [("실효 연방기금금리", d["DFF"], "%", 1), ("6개월 국채금리", d["DGS6MO"], "%", 1),
             ("SOFR − IORB", sofr_iorb, "bp", 1), ("익일물 역레포 잔액", d["RRPONTSYD"], "억 달러", 10),  # 십억 → 억 달러
             ("지급준비금", d["WRESBAL"], "조 달러", 1e-6), ("재무부 일반계정(TGA)", d["WTREGEN"], "억 달러", 1e-2)]  # 백만 달러 기준
    out = []
    for name, s, unit, mul in specs:
        s = (s.dropna() * mul)
        last = s.index[-1]
        y = s.loc[last - pd.Timedelta(days=365):]
        ago = s.loc[: last - pd.Timedelta(days=365)]
        out.append({"name": name, "unit": unit, "cur": round(float(s.iloc[-1]), 4), "cur_d": str(last.date()),
                    "year_ago": round(float(ago.iloc[-1]), 4) if len(ago) else None,
                    "pos_1y": round(float((y < s.iloc[-1]).mean() * 100)),
                    "d": [str(x.date()) for x in y.index], "v": [round(float(x), 4) for x in y.values]})
    return out


def policy_range() -> dict | None:
    """연준 기준금리 목표 범위와 최근 변경 이력. 실효금리(DFF)는 하루 늦게 나오므로 목표 범위를 따로 보여 준다.
    실패해도 점수 계산에는 영향이 없게 None 을 돌려준다."""
    try:
        up, lo = fred("DFEDTARU"), fred("DFEDTARL")
    except Exception as exc:
        print(f"[market_env] 목표 범위 실패: {exc}")
        return None
    df = pd.concat([lo.rename("lo"), up.rename("up")], axis=1).dropna()
    chg = df[df["up"].diff().fillna(0) != 0]
    changes = [{"d": str(d.date()), "lower": float(r.lo), "upper": float(r.up),
                "bp": round(float((r.up - df["up"].shift(1).loc[d]) * 100))} for d, r in chg.iloc[::-1].head(10).iterrows()]
    return {"lower": float(df["lo"].iloc[-1]), "upper": float(df["up"].iloc[-1]), "d": str(df.index[-1].date()),
            "since": changes[0]["d"] if changes else None, "changes": changes}


# ---------------------------------------------------------------- 조립
def build() -> dict:
    d = load_all()
    inds = indicators(d)
    for i in inds:
        i["score_s"] = score_series(i["s"], i["good"])
    # 주가 기준 주간 달력에 맞춘다. 월간 지표(물가·실업률 등)는 발표 지연이 있어 최대 13주까지 직전 값을 쓴다
    cal = weekly(d["spx"]).loc[START:].index
    for i in inds:
        i["score_s"] = i["score_s"].reindex(i["score_s"].index.union(cal)).ffill(limit=13).reindex(cal)
        i["s"] = i["s"].reindex(i["s"].index.union(cal)).ffill(limit=13)
    idx = pd.concat([i["score_s"] for i in inds], axis=1).dropna().index  # 13개가 다 있는 주만
    last = idx[-1]
    cat_s = {}
    for key, _ in CATS:
        cat_s[key] = pd.concat([i["score_s"].reindex(idx) for i in inds if i["cat"] == key], axis=1).mean(axis=1)
    total = pd.concat(cat_s.values(), axis=1).mean(axis=1)
    ex = pd.concat([cat_s[k] for k, _ in CATS if k != "equity"], axis=1).mean(axis=1)

    def at(s, n):  # n주 전 값
        return float(s.iloc[-1 - n])

    now, d1, d4 = at(total, 0), at(total, 0) - at(total, 1), at(total, 0) - at(total, 4)
    categories = [{"key": k, "name": n, "score": round(at(cat_s[k], 0), 1), "d1w": round(at(cat_s[k], 0) - at(cat_s[k], 1), 1),
                   "d4w": round(at(cat_s[k], 0) - at(cat_s[k], 4), 1), "contrib": round((at(cat_s[k], 0) - at(cat_s[k], 4)) / len(CATS), 2)}
                  for k, n in CATS]
    indicators_out = []
    for i in inds:
        raw = i["s"].dropna()
        sc = i["score_s"].reindex(idx)
        indicators_out.append({"cat": i["cat"], "key": i["key"], "name": i["name"], "desc": i["desc"], "unit": i["unit"],
                               "value": round(float(raw.loc[:last].iloc[-1]), 3), "score": round(float(sc.iloc[-1]), 1),
                               "d4w": round(float(sc.iloc[-1] - sc.iloc[-5]), 1)})
    since = total.loc["1995-01-01":]
    five = idx[idx >= last - pd.Timedelta(days=5 * 365 + 7)]
    spx_w = weekly(d["spx"]).reindex(five)
    t5 = total.reindex(five)
    out = {
        "updated_at_utc": datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M UTC"),
        "as_of": str(min(last, d["spx"].index[-1]).date()),  # 주간 칸은 그 주 금요일이라 주중에는 미래 날짜가 된다
        "score": {"now": round(now, 1), "label": label_of(now), "d1w": round(d1, 1), "d4w": round(d4, 1),
                  "direction": "악화 중" if d4 <= -2 else "개선 중" if d4 >= 2 else "횡보",
                  "pct_below_since_1995": round(float((since < now).mean() * 100)),
                  "ex_equity": round(at(ex, 0), 1), "ex_label": label_of(at(ex, 0)),
                  "ex_d1w": round(at(ex, 0) - at(ex, 1), 1), "ex_d4w": round(at(ex, 0) - at(ex, 4), 1),
                  "min5y": {"v": round(float(t5.min()), 1), "d": str(t5.idxmin().date())},
                  "max5y": {"v": round(float(t5.max()), 1), "d": str(t5.idxmax().date())}},
        "categories": categories,
        "indicators": indicators_out,
        "history": {"d": [str(x.date()) for x in five], "total": [round(float(x), 1) for x in t5],
                    "ex": [round(float(x), 1) for x in ex.reindex(five)],
                    "spx": [round(float(x), 2) if pd.notna(x) else None for x in spx_w]},
        "macro": macro_rows(d),
        "liquidity": liquidity(d),
        "policy_range": policy_range(),
        "fear_greed": cnn_fear_greed() or fear_greed(d),
    }
    return out


def self_check():
    s = pd.Series([1.0, 2, 3, 4], index=pd.date_range("2000-01-07", periods=4, freq="W-FRI"))
    assert list(score_series(s, True)) == [0, 25, 50, 75]
    assert list(score_series(s, False)) == [75, 50, 25, 0]
    f = pd.Series([1.0, -1.0] * 126 + [0.0, 1.0, 50.0])
    up, dn = fg_score(f, True), fg_score(f, False)
    assert abs(up.iloc[252] - 50) < 1 and 60 < up.iloc[253] < 70 and up.iloc[254] == 100 and dn.iloc[254] == 0
    raw = {"data": [["2025-12-17", 50.0, 2], ["2026-11-17", 12.0, 0], ["2026-12-10", 24.5, 0], ["2026-12-16", 28.2, 1], ["2026-12-17", 32.0, 1]]}
    fg = parse_cnn_fg(raw, pd.Timestamp("2026-12-18"))
    assert [fg[k] for k in ("score", "label", "prev_close", "w1", "m1", "y1")] == [32.0, "공포", 28.2, 24.5, 12.0, 50.0]
    try:
        parse_cnn_fg(raw, pd.Timestamp("2026-12-30"))
    except ValueError:
        pass
    else:
        raise AssertionError("오래된 값을 걸러야 한다")


def update_fg():
    fg = cnn_fear_greed()
    if fg and OUT.exists():  # 실패하면 기존 값을 그대로 둔다
        out = json.loads(OUT.read_text(encoding="utf-8"))
        out["fear_greed"] = fg
        OUT.write_text(json.dumps(out, ensure_ascii=False), encoding="utf-8")
        print(f"[market_env] CNN 공포·탐욕 지수 {fg['as_of']} {fg['score']} {fg['label']}")


def main():
    self_check()
    if "--fg" in sys.argv:
        return update_fg()
    out = build()
    OUT.write_text(json.dumps(out, ensure_ascii=False), encoding="utf-8")
    sc = out["score"]
    print(f"[market_env] {out['as_of']} 시장환경점수 {sc['now']}({sc['label']}) 4주 {sc['d4w']:+} · 주가 뺀 {sc['ex_equity']}")
    for c in out["categories"]:
        print(f"  {c['name']}: {c['score']} (4주 {c['d4w']:+})")


if __name__ == "__main__":
    main()
