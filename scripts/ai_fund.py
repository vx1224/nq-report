"""AI 펀드 스코어: 투자 거장 AI 에이전트들이 운용하는 모의투자 펀드 (무료 버전).

github.com/virattt/ai-hedge-fund 의 구조(거장 페르소나 LLM 에이전트 + 실적 모멘텀 계량 모델 →
비중 결정 → 다음 장 마감가 체결 → 순자산 기록)를 따르되, 유료 데이터 API 대신
- 주가·재무: yfinance (무료)
- 금리·물가: market_env.py 가 모은 data/market_env.json (2026-12-21 판단부터 에이전트에게 함께 준다)
- 에이전트 판단: Google Gemini API 무료 등급 (GEMINI_API_KEY, ai_summary.py 와 같은 키)
를 쓴다. 실제 주문은 나가지 않는다.

매일 미국장 마감 후 실행:
1. 아직 기록하지 않은 장 마감일을 오래된 것부터 처리한다(최대 MAX_CATCHUP 일).
   전날 내린 판단이 있으면 그날 종가로 체결하고, 순자산(NAV)을 기록한다.
2. 마지막 판단 후 REBALANCE_SESSIONS 거래일이 지났으면(매일) 최신 데이터로 새 판단을 내린다.
   판단은 다음 거래일 종가에 체결된다.
3. 시가 체결 펀드(state["open"]): 같은 판단을 다음 거래일 종가 대신 시가에 체결하는 비교용 장부. AI 를 더 부르지 않는다.
4. 상태는 ai_fund/state.json, 대시보드용 결과는 data/hedge_fund.json 에 쓴다.

선택 환경변수: HF_UNIVERSE (예: "AAPL,MSFT,NVDA"; 처음 시작할 때만 적용), LLM_CHAIN (모델 순서, llm.py 참고)
무료 등급에서는 보낸 데이터(공개 재무·주가 수치)가 Google 제품 개선에 쓰일 수 있다.
"""

from __future__ import annotations

import json
import math
import os
import re
import sys
import time
import traceback
from datetime import date, datetime, timezone
from functools import lru_cache
from pathlib import Path
from zoneinfo import ZoneInfo

import pandas as pd
import yfinance as yf

sys.path.insert(0, str(Path(__file__).resolve().parent))
import llm  # noqa: E402

ROOT = Path(__file__).resolve().parent.parent
STATE_PATH = ROOT / "ai_fund" / "state.json"
OUTPUT_PATH = ROOT / "data" / "hedge_fund.json"

# 대시보드가 추적하는 종목(테마 리포트 + market_data.json stocks). 시총 상위 300개 전부는 무료 Gemini 호출 한도·실행 시간 때문에 넣지 않는다
DEFAULT_UNIVERSE = ["NVDA", "AVGO", "AMD", "TSM", "MU", "INTC", "QCOM", "MSFT", "GOOGL", "AMZN", "META", "AAPL", "ORCL", "CRM", "PLTR", "ANT", "TSLA", "NFLX", "GEV", "VRT", "ETN", "SPCX", "BAC"]
BENCHMARK = "QQQ"
CAPITAL = 100_000.0
FUND_NAME = "nq-legends"
REBALANCE_SESSIONS = 1          # 거래일마다 (매일 판단, 다음 장 마감에 전부 체결)
MAX_CATCHUP = 10                # 한 번에 따라잡는 최대 거래일 수
LEGENDS_WEIGHT, PEAD_WEIGHT = 0.7, 0.3
MAX_POSITION = 0.25             # 종목당 최대 비중
MAX_GROSS = 1.0                 # 레버리지 없음
COST_BPS = 12                   # 매매 비용 (편도): 메리츠 Super365 수수료 7 + 불리한 체결 5(가정). 2026-12-22 체결분까지는 5
PEAD_WINDOW_DAYS = 60           # 실적 발표 후 이 기간 안에서만 PEAD 신호를 낸다

# gemini-2.5-flash / 2.5-flash-lite 는 새 사용자에게 404(사용 중단). 3.6-flash 는 자주 503(과부하) → 기다렸다 재시도
CALL_GAP_SEC = 5                # 무료 등급 분당 호출 제한 여유
RETRY_WAIT_SEC = 180            # 모든 모델이 실패한 종목을 마지막에 다시 묻기 전에 기다리는 시간
# 실행 시간 예산(분). 넘기면 남은 종목은 AI 호출 없이 보류하고 그때까지의 결과를 저장한다.
# 워크플로 timeout-minutes 보다 작게 둬야 강제 종료로 결과를 통째로 잃지 않는다.
TIME_BUDGET_SEC = float(os.environ.get("HF_TIME_BUDGET_MIN") or 40) * 60
_START = time.monotonic()


def out_of_time() -> bool:
    return time.monotonic() - _START > TIME_BUDGET_SEC

AGENTS = {
    "buffett": "Warren Buffett: durable competitive moat, consistent high ROE, low debt, strong free cash flow, "
               "honest owner-oriented management; buys wonderful businesses at fair prices with a margin of safety.",
    "munger": "Charlie Munger: business quality above all, high returns on capital, pricing power, simple predictable "
              "economics; avoids stupidity and over-paying, inverts to look for what could go wrong.",
    "graham": "Benjamin Graham: deep value and margin of safety; low P/E and P/B, strong balance sheet (current ratio, "
              "low debt), earnings stability; skeptical of growth stories and high multiples.",
    "lynch": "Peter Lynch: growth at a reasonable price (PEG near or below 1), understandable businesses, strong "
             "earnings and revenue growth, looks for ten-baggers but avoids overhyped valuations.",
    "druckenmiller": "Stanley Druckenmiller: macro-aware momentum and asymmetric risk/reward; follows price trend and "
                     "earnings revisions, concentrates in the strongest names, cuts losers fast.",
}
STRATEGIES = [
    {"name": "legends", "weight": LEGENDS_WEIGHT, "mode": "long_only", "models": list(AGENTS)},
    {"name": "earnings-drift", "weight": PEAD_WEIGHT, "mode": "long_short", "models": ["pead"]},
]
SYSTEM_PROMPT = (
    "You role-play five legendary investors and give each one's independent view on ONE stock, using ONLY the "
    "data provided (do not invent numbers). Investors:\n"
    + "\n".join(f"- {k}: {v}" for k, v in AGENTS.items())
    + "\n\nReturn ONLY a JSON object with exactly these keys: " + ", ".join(AGENTS)
    + ". Each value: {\"signal\": \"bullish\"|\"neutral\"|\"bearish\", \"confidence\": 0-100 integer, "
      "\"summary\": \"one-line Korean verdict, max 30 characters, no numbers\", "
      "\"key_metrics\": [2-3 short Korean labels with the exact figures this investor relied on, e.g. \"ROE 117%\", \"PER 14.9\", \"3개월 -39.6%\"], "
      "\"reasoning\": \"2-3 sentences in Korean, in that investor's voice, citing the specific figures used\"}. "
      "Use these exact Korean terms: current_ratio = 유동비율 (never 현재비율), fcf_yield_pct = 잉여현금흐름 수익률 "
      "(not a dividend, never 배당), free_cash_flow = 잉여현금흐름, dividend_yield_pct = 배당수익률, debt_to_equity_pct = 부채비율, "
      "P/E = PER, forward P/E = 선행 PER, P/B = PBR, margin of safety = 안전마진. "
      "Disagreement between investors is expected; judge each strictly by his own philosophy. "
      "If a macro backdrop (US rates, inflation) is given, it is the same for every stock: use it only as far as each "
      "investor would. Druckenmiller weighs it heavily (tightening or easing, direction of yields); Buffett and Graham "
      "compare the earnings or FCF yield with the 10-year Treasury yield and look at debt cost; Munger and Lynch stay "
      "mostly company-specific. Do not forecast rates, and do not cite macro when it does not matter for this stock."
)
SIGN = {"bullish": 1.0, "neutral": 0.0, "bearish": -1.0}


# ---------------------------------------------------------------- 유틸
def now_utc() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%S UTC")


def num(v, nd=4):
    try:
        f = float(v)
    except (TypeError, ValueError):
        return None
    return None if math.isnan(f) or math.isinf(f) else round(f, nd)


def pct(v, nd=1):
    f = num(v, 8)
    return None if f is None else round(f * 100, nd)


def load_json(path: Path):
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None


def write_json(path: Path, data) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(data, ensure_ascii=False, indent=1), encoding="utf-8")
    os.replace(tmp, path)


# ---------------------------------------------------------------- 데이터 (yfinance)
def closed_only(df: pd.DataFrame, now: datetime | None = None) -> pd.DataFrame:
    """장중에 실행하면 오늘 행은 아직 확정 종가가 아니다 → 뺀다 (ai_score.py 도 쓴다)."""
    ny = now or datetime.now(ZoneInfo("America/New_York"))
    last = df.index[-1] if len(df) else None
    today = (last.date() if hasattr(last, "date") else last) == ny.date()
    return df.iloc[:-1] if today and (ny.hour, ny.minute) < (16, 20) else df


def download_closes(tickers: list[str], field: str = "Close", period: str = "14mo") -> pd.DataFrame:
    try:
        df = yf.download(tickers, period=period, interval="1d", auto_adjust=True, progress=False, threads=False)
        closes = df[field] if isinstance(df.columns, pd.MultiIndex) else df[[field]].rename(columns={field: tickers[0]})
    except Exception as exc:
        print(f"[ai_fund] bulk download failed: {exc}")
        closes = pd.DataFrame()
    # 한꺼번에 받기가 일부/전부 실패하면 종목별로 다시 받는다
    for t in tickers:
        if t in closes.columns and closes[t].notna().any():
            continue
        for attempt in range(3):
            try:
                h = yf.Ticker(t).history(period=period, interval="1d", auto_adjust=True)[field]
                if len(h):
                    h.index = h.index.tz_localize(None) if getattr(h.index, "tz", None) else h.index
                    closes = closes.drop(columns=[t], errors="ignore").join(h.rename(t), how="outer") if len(closes.columns) else h.rename(t).to_frame()
                    break
            except Exception as exc:
                print(f"[ai_fund] {t} history failed: {exc}")
            time.sleep(2 * (attempt + 1))
    if getattr(closes.index, "tz", None) is not None:
        closes.index = closes.index.tz_localize(None)
    closes.index = [d.date() if hasattr(d, "date") else d for d in closes.index]
    return closed_only(closes.groupby(level=0).last().sort_index().dropna(how="all"))


def fill_last_close(closes: pd.DataFrame, mk: dict | None) -> pd.DataFrame:
    """야후 일봉에 마지막 거래일 종가가 비어 있으면 market_data.json 의 종가로 채운다 (밤부터 다음 날 아침까지 자주 빈다)."""
    if (mk or {}).get("session") not in ("closed", "afterhours"):  # 장중 값은 종가가 아니다
        return closes
    for t in closes.columns:
        q, have = (mk.get("universe") or {}).get(t.replace("-", ".")) or {}, closes[t].dropna()
        if q.get("d") and q.get("p") and len(have) and date.fromisoformat(q["d"]) > have.index[-1]:
            closes.loc[date.fromisoformat(q["d"]), t] = q["p"]
    return closes.sort_index()


def ret(series: pd.Series, days: int):
    s = series.dropna()
    if len(s) <= days:
        return None
    return num((s.iloc[-1] / s.iloc[-1 - days] - 1) * 100, 2)


@lru_cache(maxsize=None)
def per_usd(cur: str) -> float:
    """1달러가 그 통화로 얼마인지."""
    return 1.0 if cur == "USD" else float(yf.Ticker(f"{cur}=X").history(period="5d")["Close"].dropna().iloc[-1])


def book_equity(t: str) -> tuple[float | None, float | None]:
    """(보통주 자본, 총부채) 최근 재무상태표, 재무제표 통화."""
    tk = yf.Ticker(t)
    for name in ("quarterly_balance_sheet", "balance_sheet"):
        bs = getattr(tk, name)
        for row in ("Common Stock Equity", "Stockholders Equity"):
            vals = bs.loc[row].dropna() if row in bs.index else []
            if len(vals):
                debt = bs.loc["Total Debt"].get(vals.index[0]) if "Total Debt" in bs.index else None
                return float(vals.iloc[0]), num(debt)
    return None, None


def needs_fix(info: dict) -> bool:
    """야후가 주가(달러)와 재무제표(자국 통화·원주 기준)를 섞어 PBR·EV·FCF 를 틀리게 주는 종목. BRK-B 는 A주 장부가로 나눈다."""
    return (info.get("financialCurrency") or "USD") != (info.get("currency") or "USD") \
        or (info.get("country") or "United States") != "United States" or 0 < (num(info.get("priceToBook")) or 1) < 0.1


def fix_foreign(info: dict, fx: float | None, equity: float | None, bs_debt: float | None) -> dict:
    """PBR·EV/EBITDA·FCF 를 시가총액(달러) 기준으로 다시 계산한 info. 믿을 수 없는 값은 None (AI 에게 안 준다)."""
    out = {**info, "priceToBook": None, "enterpriseToEbitda": None, "freeCashflow": None}
    mc = num(info.get("marketCap"))
    if mc and fx:
        debt, cash, ebitda, fcf = (num(info.get(k)) for k in ("totalDebt", "totalCash", "ebitda", "freeCashflow"))
        # 재무상태표가 info 와 다른 통화면(PBR: 달러 보고) 총부채가 몇 배씩 어긋난다 → PBR 을 버린다
        same_unit = not (debt and bs_debt) or 1 / 3 < bs_debt / debt < 3
        if equity and same_unit:
            out["priceToBook"] = mc / (equity / fx)
        if ebitda and debt is not None and cash is not None:
            out["enterpriseToEbitda"] = (mc + (debt - cash) / fx) / (ebitda / fx)
        if fcf:
            out["freeCashflow"] = fcf / fx
    te, fe = num(info.get("trailingEps")), num(info.get("forwardEps"))
    if info.get("financialCurrency") != info.get("currency") and te and fe and te > 0 and not 1 / 3 < fe / te < 3:
        out["forwardPE"] = None  # 예상 EPS 가 원주 기준이거나 다른 통화 (SNY, SMFG)
    return out


def drop_nonsense(snap: dict) -> dict:
    """AI 가 근거로 쓰면 안 되는 값을 뺀다. 실제로 PEG 0.04 (GEV) 를 보고 확신 90 매수가 나온 적이 있다."""
    ratios = ("trailing_pe", "forward_pe", "peg_ratio", "price_to_book", "ev_to_ebitda")  # 0 이하면 적자·자본 잠식이라 배수로 읽을 수 없다
    out = {k: v for k, v in snap.items() if v is not None and not (k in ratios and v <= 0)
           and not (k == "gross_margin_pct" and v == 0)}  # 야후는 은행의 매출총이익률을 0 으로 준다
    pe, fwd, peg, net, op = (out.get(k) for k in ("trailing_pe", "forward_pe", "peg_ratio", "net_margin_pct", "operating_margin_pct"))
    if peg and (not pe or pe / peg > 100):  # 이익이 해마다 두 배 넘게 는다고 본 PEG
        out.pop("peg_ratio")
    # 순이익률이 영업이익률보다 높고 앞으로 이익이 준다고 예상되면, 지분 매각 같은 영업 밖 이익이 최근 이익을 부풀렸을 수 있다
    if pe and fwd and fwd > pe * 1.1 and net is not None and op is not None and net > op:
        out.pop("peg_ratio", None)
        out["earnings_caution"] = ("Net margin exceeds operating margin and forward P/E is above trailing P/E, so trailing earnings may include "
                                   "one-time or non-operating gains. Trailing P/E, net margin, ROE and earnings growth may look better than the business is.")
    return out


def snapshot(t: str, closes: pd.DataFrame) -> dict:
    """에이전트에게 보여 줄 재무·주가 요약. 없는 값은 빠진다."""
    info = {}
    try:
        info = yf.Ticker(t).info or {}
    except Exception as exc:
        print(f"[ai_fund] {t} info failed: {exc}")
    if needs_fix(info):
        fx, equity, bs_debt = None, None, None
        try:
            fx = per_usd(info.get("financialCurrency") or "USD")
            equity, bs_debt = book_equity(t)
        except Exception as exc:
            print(f"[ai_fund] {t} 환율·재무상태표 실패: {exc}")
        info = fix_foreign(info, fx, equity, bs_debt)
    s = closes[t].dropna()
    px = float(s.iloc[-1]) if len(s) else None
    mc, fcf = num(info.get("marketCap")), num(info.get("freeCashflow"))
    if fcf and mc and abs(fcf / mc) > 0.25:  # 금융 자회사 현금이 섞인 값(GM) 등은 주지 않는다
        fcf = None
    target = num(info.get("targetMeanPrice"))
    snap = {
        "ticker": t, "name": info.get("longName") or info.get("shortName"),
        "sector": info.get("sector"), "industry": info.get("industry"),
        "price": num(px, 2),
        "market_cap_usd_bn": num(mc / 1e9, 1) if mc else None,
        "trailing_pe": num(info.get("trailingPE"), 1), "forward_pe": num(info.get("forwardPE"), 1),
        "peg_ratio": num(info.get("trailingPegRatio") or info.get("pegRatio"), 2),
        "price_to_book": num(info.get("priceToBook"), 2), "ev_to_ebitda": num(info.get("enterpriseToEbitda"), 1),
        "roe_pct": pct(info.get("returnOnEquity")),
        "gross_margin_pct": pct(info.get("grossMargins")),
        "operating_margin_pct": pct(info.get("operatingMargins")),
        "net_margin_pct": pct(info.get("profitMargins")),
        "revenue_growth_yoy_pct": pct(info.get("revenueGrowth")),
        "earnings_growth_yoy_pct": pct(info.get("earningsGrowth")),
        "debt_to_equity_pct": num(info.get("debtToEquity"), 1), "current_ratio": num(info.get("currentRatio"), 2),
        "free_cash_flow_usd_bn": num(fcf / 1e9, 2) if fcf else None,
        "fcf_yield_pct": num(fcf / mc * 100, 2) if fcf and mc else None,
        "dividend_yield_pct": num(info.get("dividendYield"), 2), "beta": num(info.get("beta"), 2),
        "return_1m_pct": ret(s, 21), "return_3m_pct": ret(s, 63), "return_6m_pct": ret(s, 126), "return_12m_pct": ret(s, 252),
        # 상장한 지 얼마 안 된 종목(ANT, SPCX 등)은 1·3·6·12개월 수익률이 없으니 상장 후 흐름을 대신 준다
        "trading_days_of_history": len(s) if len(s) < 252 else None,
        "return_since_first_close_pct": num((px / float(s.iloc[0]) - 1) * 100, 2) if px and 1 < len(s) < 252 else None,
        "below_52w_high_pct": num((px / s.iloc[-252:].max() - 1) * 100, 1) if px else None,
        "analyst_target_upside_pct": num((target / px - 1) * 100, 1) if target and px else None,
    }
    return drop_nonsense(snap)


def pead_signal(t: str, closes: pd.DataFrame, as_of: date) -> dict:
    """실적 발표 후 주가 흐름(PEAD): 최근 실적 서프라이즈 + 발표 후 주가 반응."""
    base = {"strategy": "earnings-drift", "agent": "pead", "t": t, "confidence": None}
    try:
        ed = yf.Ticker(t).get_earnings_dates(limit=8)
        if ed is None or ed.empty:
            raise ValueError("실적 일정 없음")
        ed = ed.dropna(subset=["Reported EPS"])
        ed.index = [d.date() for d in ed.index]
        ed = ed[[d <= as_of for d in ed.index]]
        if ed.empty:
            raise ValueError("발표된 실적 없음")
        when = max(ed.index)
        row = ed.loc[when]
        row = row.iloc[0] if isinstance(row, pd.DataFrame) else row
        age = (as_of - when).days
        if age > PEAD_WINDOW_DAYS:
            return {**base, "value": 0.0, "signal": "neutral", "abstained": False,
                    "reasoning": f"최근 실적 발표({when})가 {age}일 전이라 실적 모멘텀 신호가 없습니다."}
        surprise = num(row.get("Surprise(%)")) or 0.0
        s = closes[t].dropna()
        before = s[[d < when for d in s.index]]
        drift = float(s.iloc[-1] / before.iloc[-1] - 1) if len(before) else 0.0
        value = max(-1.0, min(1.0, 0.6 * math.tanh(surprise / 15) + 0.4 * math.tanh(drift * 6)))
        sig = "bullish" if value > 0.1 else "bearish" if value < -0.1 else "neutral"
        return {**base, "value": round(value, 3), "signal": sig, "abstained": False,
                "summary": f"{when.month}/{when.day} 실적 발표, {age}일 경과",
                "metrics": [f"EPS 서프 {surprise:+.1f}%", f"발표 후 {drift * 100:+.1f}%"],
                "reasoning": f"{when} 실적 발표: EPS 서프라이즈 {surprise:+.1f}%, 발표 후 주가 {drift * 100:+.1f}% ({age}일 경과)."}
    except Exception as exc:
        return {**base, "value": 0.0, "signal": "neutral", "abstained": True, "reasoning": f"실적 데이터 없음: {exc}"[:200]}


# ---------------------------------------------------------------- LLM (llm.py: Gemini → Cerebras → Groq → GitHub → OpenRouter → Lite)
def call_model(model: str, messages: list, token=None) -> str:
    return llm.call(model, messages, temperature=0.3, max_tokens=3000, json_mode=True)

def parse_views(text: str) -> dict:
    m = re.search(r"\{.*\}", text, re.S)
    if not m:
        raise ValueError("응답에서 JSON 을 찾지 못함")
    data = json.loads(m.group(0))
    out = {}
    for a in AGENTS:
        v = data.get(a)
        if not isinstance(v, dict):
            raise ValueError(f"{a} 의견 없음")
        sig = str(v.get("signal", "")).lower()
        conf = float(v.get("confidence", -1))
        if sig not in SIGN or not 0 <= conf <= 100:
            raise ValueError(f"{a} 형식 오류")
        km = v.get("key_metrics") if isinstance(v.get("key_metrics"), list) else []
        out[a] = {"signal": sig, "confidence": round(conf), "reasoning": str(v.get("reasoning", "")).strip()[:1200],
                  "summary": str(v.get("summary", "")).strip()[:60],
                  "metrics": [str(x).strip()[:24] for x in km if str(x).strip()][:3]}
    return out


def macro_backdrop(me: dict | None, mk: dict | None, today: date) -> dict:
    """모든 종목에 공통으로 주는 금리·물가. 없거나 10일 넘게 묵었으면 빈 dict (금리 없이 판단)."""
    me = me or {}
    try:
        if (today - date.fromisoformat(me["as_of"])).days > 10:
            return {}
    except (KeyError, TypeError, ValueError):
        return {}
    rate = {x["name"]: x.get("cur") for x in me.get("macro") or []}
    ind = {x["key"]: x.get("value") for x in me.get("indicators") or []}
    effr = next((x for x in me.get("liquidity") or [] if x.get("name") == "실효 연방기금금리"), {})
    pr = me.get("policy_range") or {}
    last = (pr.get("changes") or [None])[0]
    live10 = (((mk or {}).get("indices") or {}).get("us10y") or {}).get("price")  # FRED 값은 하루 이상 늦어 시세를 먼저 쓴다
    out = {
        "as_of": me["as_of"],
        "fed_funds_target_pct": f"{pr['lower']:.2f}-{pr['upper']:.2f}" if pr.get("upper") is not None else None,
        "last_fed_move": f"{last['bp']:+d}bp on {last['d']}" if last else None,
        "effective_fed_funds_pct": num(effr.get("cur"), 2), "effective_fed_funds_1y_ago_pct": num(effr.get("year_ago"), 2),
        "treasury_2y_pct": num(rate.get("국채 2년"), 2),
        "treasury_10y_pct": num(live10 or rate.get("국채 10년"), 2),
        "treasury_10y_change_13w_pctpt": num(ind.get("y10_3m"), 2), "real_10y_yield_pct": num(rate.get("10년 실질금리"), 2),
        "core_pce_yoy_pct": num(ind.get("core_pce_yoy"), 1), "core_cpi_3m_annualized_pct": num(ind.get("core_cpi_3m"), 1),
    }
    return {k: v for k, v in out.items() if v is not None}


def current_macro() -> dict:
    return macro_backdrop(load_json(ROOT / "data" / "market_env.json"), load_json(ROOT / "data" / "market_data.json"), date.today())


def agent_views(snap: dict, token: str | None, models: list[str]):
    """(에이전트별 의견, 쓴 모델, 오류)"""
    if not token:
        return None, None, "AI 키가 하나도 없습니다 (GEMINI_API_KEY 등 Secrets 확인)."
    macro = current_macro()
    messages = [{"role": "system", "content": SYSTEM_PROMPT},
                {"role": "user", "content": "Data as of the latest close:\n" + json.dumps(snap, ensure_ascii=False, indent=1)
                 + ("\n\nMacro backdrop:\n" + json.dumps(macro, ensure_ascii=False, indent=1) if macro else "")}]
    errors = []
    for model in models:
        for attempt in range(3):
            try:
                return parse_views(call_model(model, messages)), model, None
            except Exception as exc:
                code = getattr(exc, "code", None)
                errors.append(f"{model.split('/')[-1]} {code or str(exc)[:60]}")
                if code in llm.SKIP_CODES or attempt == 2:
                    break  # 한도 초과·없는 모델·키 문제: 기다리지 말고 다음 모델로
                time.sleep((20 if code == 503 else CALL_GAP_SEC) * (attempt + 1))  # 과부하(503)면 20·40초 기다린다
    return None, None, ", ".join(dict.fromkeys(errors))[:300]  # 모델마다 실패한 이유(HTTP 코드)


# ---------------------------------------------------------------- 포트폴리오
def log_inputs(as_of: date, snap: dict) -> None:
    """AI 에게 준 자료를 월별 파일에 한 줄씩 남긴다. 나중에 판단을 검증할 때 쓴다 (화면에서는 안 읽음)."""
    path = ROOT / "data" / "ai_inputs" / f"{as_of:%Y-%m}.jsonl"
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a", encoding="utf-8") as f:
        f.write(json.dumps({"d": as_of.isoformat(), "at": now_utc(), "snap": snap, "macro": current_macro()}, ensure_ascii=False) + "\n")


def ticker_signals(t: str, closes: pd.DataFrame, as_of: date, token: str | None, models: list[str]):
    """한 종목에 대한 거장 5명 + PEAD 신호. (신호 목록, 쓴 모델, 오류, 스냅숏)"""
    snap = snapshot(t, closes)
    views, model, err = agent_views(snap, token, models)
    if views:
        log_inputs(as_of, snap)
    signals = []
    for a in AGENTS:
        v = (views or {}).get(a)
        if v:
            signals.append({"strategy": "legends", "agent": a, "t": t, "value": round(SIGN[v["signal"]] * v["confidence"] / 100, 3),
                            "signal": v["signal"], "confidence": v["confidence"], "abstained": False, "reasoning": v["reasoning"],
                            "summary": v["summary"], "metrics": v["metrics"]})
        else:
            signals.append({"strategy": "legends", "agent": a, "t": t, "value": 0.0, "signal": "neutral",
                            "confidence": None, "abstained": True, "reasoning": "AI 호출 실패로 판단을 보류했습니다."})
    signals.append(pead_signal(t, closes, as_of))
    return signals, model, err, snap


def decide(universe: list[str], closes: pd.DataFrame, as_of: date, reuse: dict | None = None, reuse_models: dict | None = None):
    """reuse: {티커: 신호 목록} - 같은 장 마감일 판단을 이어서 할 때 이미 의견을 받은 종목은 다시 묻지 않는다. reuse_models: 그 종목들에 답한 모델."""
    models = llm.chain()
    token = "llm" if models else None  # 쓸 수 있는 모델이 하나라도 있으면 AI 판단
    signals, used, errors, skipped, failed = [], None, [], [], {}
    reuse = reuse or {}
    by_model = {t: m for t, m in (reuse_models or {}).items() if t in reuse}  # 종목마다 실제로 답한 모델
    for i, t in enumerate(universe):
        if t in reuse:
            signals += reuse[t]
            continue
        if out_of_time():  # 남은 종목은 보류하고 다음 실행에서 다시 판단한다
            skipped.append(t)
            signals += [{"strategy": "legends", "agent": a, "t": t, "value": 0.0, "signal": "neutral", "confidence": None,
                         "abstained": True, "reasoning": "실행 시간 초과로 판단을 보류했습니다."} for a in AGENTS]
            signals.append({"strategy": "earnings-drift", "agent": "pead", "t": t, "value": 0.0, "signal": "neutral",
                            "confidence": None, "abstained": True, "reasoning": "실행 시간 초과로 판단을 보류했습니다."})
            continue
        sigs, model, err, _ = ticker_signals(t, closes, as_of, token, models)
        signals += sigs
        used = used or model
        if model:
            by_model[t] = model
        if err:
            failed[t] = err
        print(f"[ai_fund] decided {t} ({i + 1}/{len(universe)}){' - ' + err[:80] if err else ''}")
        if token and i < len(universe) - 1:
            time.sleep(CALL_GAP_SEC)

    # 서버 과부하는 잠깐인 때가 많다: 의견을 못 받은 종목만 잠시 뒤 한 번 더 묻는다
    if failed and token and not out_of_time():
        print(f"[ai_fund] retrying {', '.join(failed)} in {RETRY_WAIT_SEC}s")
        time.sleep(RETRY_WAIT_SEC)
        for t in list(failed):
            if out_of_time():
                break
            sigs, model, err, _ = ticker_signals(t, closes, as_of, token, models)
            print(f"[ai_fund] retried {t}{' - ' + err[:80] if err else ' ok'}")
            if err:
                failed[t] = err
            else:
                signals = sorted([s for s in signals if s["t"] != t] + sigs, key=lambda s: universe.index(s["t"]))
                used = used or model
                by_model[t] = model
                del failed[t]
            time.sleep(CALL_GAP_SEC)
    errors += [f"{t}: {err}" for t, err in failed.items()]

    def conviction(strategy):
        out = {}
        for t in universe:
            vals = [s["value"] for s in signals if s["t"] == t and s["strategy"] == strategy and not s["abstained"]]
            out[t] = sum(vals) / len(vals) if vals else 0.0
        return out

    if skipped:
        errors.append(f"시간 초과로 {len(skipped)}종목 보류: {', '.join(skipped)}")
        print(f"[ai_fund] out of time, skipped {', '.join(skipped)}")
    legends, pead = conviction("legends"), conviction("earnings-drift")
    long_only = {t: max(c, 0.0) for t, c in legends.items()}
    tot = sum(long_only.values())
    sleeve_l = {t: c / tot for t, c in long_only.items()} if tot > 0 else {}
    gross_p = sum(abs(c) for c in pead.values())
    sleeve_p = {t: c / gross_p for t, c in pead.items()} if gross_p > 0 else {}
    target = {t: LEGENDS_WEIGHT * sleeve_l.get(t, 0.0) + PEAD_WEIGHT * sleeve_p.get(t, 0.0) for t in universe}

    final, clamps = {}, []
    for t, w in target.items():
        c = max(-MAX_POSITION, min(MAX_POSITION, w))
        if abs(c - w) > 1e-9:
            clamps.append({"limit": "max_position_pct", "t": t, "before": round(w, 4), "after": round(c, 4)})
        final[t] = c
    gross = sum(abs(w) for w in final.values())
    if gross > MAX_GROSS:
        clamps.append({"limit": "max_gross_exposure", "before": round(gross, 4), "after": MAX_GROSS})
        final = {t: w * MAX_GROSS / gross for t, w in final.items()}
    final = {t: round(w, 4) for t, w in final.items() if abs(w) >= 0.005}

    decision = {
        "as_of": as_of.isoformat(), "macro": current_macro(),  # 이 판단에 쓴 금리·물가 (빈 값이면 없이 판단)
        "models": by_model,
        "final_weights": dict(sorted(final.items(), key=lambda x: -abs(x[1]))),
        "target_weights": {t: round(w, 4) for t, w in target.items()},
        "convictions": {"legends": {t: round(c, 3) for t, c in legends.items()},
                        "earnings-drift": {t: round(c, 3) for t, c in pead.items()}},
        "skipped": [{"t": t, "reason": "시간 초과로 보류"} for t in skipped], "clamps": clamps, "stopped_out": False, "signals": signals,
    }
    return decision, used, errors


def execute(state: dict, weights: dict, prices: dict, day: str) -> None:
    nav = state["cash"] + sum(sh * prices.get(t, 0.0) for t, sh in state["positions"].items())
    for t in sorted(set(state["positions"]) | set(weights)):
        px = prices.get(t)
        if not px:
            continue
        want = int(weights.get(t, 0.0) * nav / px)
        qty = want - state["positions"].get(t, 0)
        if qty == 0:
            continue
        fill = px * (1 + COST_BPS / 1e4 * (1 if qty > 0 else -1))
        state["cash"] -= qty * fill
        state["positions"][t] = want
        state["trades"].insert(0, {"d": day, "t": t, "side": "buy" if qty > 0 else "sell", "qty": abs(qty), "price": round(fill, 2)})
    state["positions"] = {t: sh for t, sh in state["positions"].items() if sh}
    # 매매 기록은 자르지 않고 전부 남긴다(운용 현황 화면의 종목별 손익이 전체 기록으로 계산됨).
    # 매일 20건 안팎 × 건당 약 80바이트라 1년에 0.4MB 정도


# ---------------------------------------------------------------- 실행
def new_state(universe: list[str]) -> dict:
    return {"version": 1, "fund": FUND_NAME, "created": date.today().isoformat(), "capital": CAPITAL,
            "benchmark": BENCHMARK, "universe": universe, "cash": CAPITAL, "positions": {}, "nav_history": [],
            "pending": None, "decision": None, "last_decision_session": None, "llm_model": None,
            "trades": [], "last_marks": {}}


def start_open_book(state: dict) -> None:
    """시가 체결 펀드를 지금 펀드의 보유 종목·현금·순자산을 그대로 복사해 시작한다 (한 번만)."""
    if state.get("open") or not state["nav_history"]:
        return
    h, marks = state["nav_history"][-1], state["last_marks"]
    state["open"] = {"cash": state["cash"], "positions": dict(state["positions"]), "trades": [], "nav_history": [dict(h)],
                     "start": {"d": h["d"], "nav": h["nav"], "positions": {t: [sh, marks[t]] for t, sh in state["positions"].items()}}}


def settle(state: dict, ds: str, closes: dict, opens: dict, bench: float) -> list[str]:
    """하루 처리: 대기 중인 판단을 본 펀드는 종가, 시가 체결 펀드는 시가에 체결하고 둘 다 종가로 순자산을 적는다. 시가가 없던 종목을 돌려준다."""
    books, no_open = [(state, closes)], []
    if state.get("open"):
        books.append((state["open"], {**closes, **opens}))  # 시가가 빈 종목만 그날 종가
    if state["pending"]:
        weights = state["pending"]["final_weights"]
        for book, px in books:
            execute(book, weights, px, ds)
        if len(books) > 1:
            no_open = sorted(t for t in set(weights) | {f["t"] for f in state["open"]["trades"] if f["d"] == ds} if t in closes and t not in opens)
        print(f"[ai_fund] {ds} executed decision from {state['pending']['as_of']}")
        state["pending"] = None
    for book, _ in books:
        nav = book["cash"] + sum(sh * closes.get(t, 0.0) for t, sh in book["positions"].items())
        book["nav_history"].append({"d": ds, "nav": round(nav, 2), "bench": bench})
        print(f"[ai_fund] {ds} NAV ${nav:,.2f}{'' if book is state else ' (시가 체결)'}")
    state["last_marks"] = {t: round(p, 4) for t, p in closes.items()}
    return no_open


def missed_session(state: dict, mk: dict | None) -> list[str]:
    """시세에는 있는데 펀드가 아직 반영하지 못한 장 마감일. 야후 일봉이 비면 조용히 건너뛰므로 오류로 알린다."""
    saved = ((mk or {}).get("closes") or {}).get(state["benchmark"]) or []
    if saved and state["nav_history"] and saved[-1][0] > state["nav_history"][-1]["d"]:
        return [f"{saved[-1][0]} 장 마감 체결이 빠짐: 야후 일봉에 종가가 아직 없음"]
    return []


def run(state: dict) -> list[str]:
    universe, bench = state["universe"], state["benchmark"]
    closes = download_closes(universe + [bench])
    missing = [t for t in universe + [bench] if t not in closes.columns or closes[t].dropna().empty]
    if bench in missing:
        raise RuntimeError(f"벤치마크 {bench} 주가를 받지 못했습니다.")
    errors = [f"{t}: 주가 없음" for t in missing]
    days = [d for d in closes.index if pd.notna(closes.loc[d, bench])]
    last = state["nav_history"][-1]["d"] if state["nav_history"] else None
    todo = [d for d in days if last is None or d.isoformat() > last]
    if last is None:
        todo = todo[-1:]  # 처음에는 가장 최근 장 마감일부터 시작
    todo = todo[-MAX_CATCHUP:]
    if not todo:
        print("[ai_fund] no new session")
    start_open_book(state)
    opens = download_closes(sorted(set(universe) | set(state["positions"])), "Open", "3mo") if todo and state["pending"] else pd.DataFrame()
    for d in todo:
        ds = d.isoformat()
        prices = {}
        for t in set(universe) | set(state["positions"]):
            if t in closes.columns:
                prev = closes[t].loc[:d].dropna()  # 그날 값이 비면 직전 종가
                if len(prev):
                    prices[t] = float(prev.iloc[-1])
        o = opens.loc[d].dropna() if d in opens.index else {}
        no_open = settle(state, ds, prices, {t: float(o[t]) for t in prices if t in o}, round(float(closes.loc[d, bench]), 4))
        if no_open:
            errors.append(f"{ds} 시가 없음, 시가 체결 펀드도 종가로 체결: {', '.join(no_open)}")

    # 판단: 최신 장 마감일에만. 첫 실행, 마지막 판단 후 REBALANCE_SESSIONS 거래일 경과,
    # 또는 지난번에 AI 의견을 못 받은 종목이 있을 때(같은 장 마감일이라도 다시 판단).
    latest = state["nav_history"][-1]["d"] if state["nav_history"] else None
    if not latest:
        return errors
    since = sum(1 for h in state["nav_history"] if h["d"] > (state["last_decision_session"] or ""))
    # 지난 판단에서 AI 의견을 하나도 못 받은 종목이 있으면(모델 오류·과부하) 주기를 기다리지 않고 다시 판단한다
    leg = [x for x in (state["decision"] or {}).get("signals", []) if x["strategy"] == "legends"]
    all_failed = any(all(x["abstained"] for x in leg if x["t"] == t) for t in {x["t"] for x in leg})
    incomplete = bool((state["decision"] or {}).get("skipped"))  # 지난번에 시간 초과로 못 본 종목이 있으면 다시 판단
    if state["last_decision_session"] is None or since >= REBALANCE_SESSIONS or all_failed or incomplete:
        reuse = {}
        if (all_failed or incomplete) and since < REBALANCE_SESSIONS:  # 정기 판단이 아닌 재시도: 못 받은 종목만 다시
            bad = {t for t in {x["t"] for x in leg} if all(x["abstained"] for x in leg if x["t"] == t)}
            for x in state["decision"]["signals"]:
                if x["t"] not in bad:
                    reuse.setdefault(x["t"], []).append(x)
            print(f"[ai_fund] retrying {', '.join(sorted(bad))} (keeping {len(reuse)} tickers)")
        decision, model, errs = decide(universe, closes.loc[: date.fromisoformat(latest)], date.fromisoformat(latest), reuse, state["decision"].get("models") if reuse else None)
        state["decision"], state["pending"] = decision, {"as_of": latest, "final_weights": decision["final_weights"]}
        state["last_decision_session"] = latest
        state["llm_model"] = model or state.get("llm_model")
        errors += errs
    return errors


def book_view(book: dict, marks: dict, base: float, since: str | None = None) -> tuple[dict, list]:
    """장부 하나의 (요약, 보유 종목). base: 수익률을 재는 시작 금액, since: 벤치마크와 비교를 시작하는 날"""
    hist = book["nav_history"]
    nav, first = hist[-1]["nav"], next((h for h in hist if h["d"] == since), hist[0])
    summary = {
        "session": hist[-1]["d"], "nav": nav, "cash": round(book["cash"], 2),
        "return_pct": round((nav / base - 1) * 100, 3),
        "bench_return_pct": round((hist[-1]["bench"] / first["bench"] - 1) * 100, 3), "since": first["d"],
    }
    positions = sorted(
        [{"t": t, "shares": sh, "mark": round(marks.get(t, 0.0), 2), "value": round(sh * marks.get(t, 0.0), 2),
          "weight_pct": round(sh * marks.get(t, 0.0) / nav * 100, 2) if nav else None}
         for t, sh in book["positions"].items()],
        key=lambda p: -abs(p["value"]))
    return summary, positions


def export(state: dict, error: str | None, previous: dict | None) -> dict:
    hist, marks = state["nav_history"], state.get("last_marks", {})
    out = {
        "updated_at_utc": now_utc(), "status": "ok" if not error else "error", "last_error": error,
        "engine": "yfinance + Gemini (virattt/ai-hedge-fund 방식)",
        "fund": state["fund"],
        "mandate": {"name": FUND_NAME, "rebalance": "매일", "benchmark": state["benchmark"],
                    "capital": state["capital"], "strategies": STRATEGIES},
        "universe": state["universe"], "created": state["created"], "halted": None,
        "llm_model": state.get("llm_model"), "sessions": len(hist), "nav_history": hist[-400:],
        "decision": state["decision"], "pending": state["pending"], "trades": state["trades"],  # 백테스트 화면이 전체 기록으로 종목별 손익을 계산
        "summary": None, "positions": [],
    }
    if error and previous and previous.get("last_success_utc"):
        out["last_success_utc"] = previous["last_success_utc"]
    elif not error:
        out["last_success_utc"] = out["updated_at_utc"]
    if hist:
        # 첫 체결일부터 비교한다: 그 전에는 전액 현금이라 QQQ 만 움직였다 (dashboard.html hfFair 와 같은 규칙)
        out["summary"], out["positions"] = book_view(state, marks, state["capital"], state["trades"][-1]["d"] if state["trades"] else None)
        out["sessions"] = sum(h["d"] >= out["summary"]["since"] for h in hist)
    o = state.get("open")
    if o:
        summary, positions = book_view(o, marks, o["start"]["nav"])
        base = next((h["nav"] for h in hist if h["d"] == o["start"]["d"]), None)
        summary["close_return_pct"] = round((hist[-1]["nav"] / base - 1) * 100, 3) if base else None  # 종가 체결 펀드의 같은 기간
        out["open"] = {"start": o["start"], "nav_history": o["nav_history"][-400:], "trades": o["trades"], "summary": summary, "positions": positions}
    return out


CHECK_PATH = ROOT / "data" / "hf_checks.json"
MAX_CHECK, KEEP_CHECKS = 5, 500  # 수동 점검 한 번에 넣을 종목 수, 보관할 점검 결과 수(universe.json 전체 + 수동 점검)
UNIVERSE_PATH = ROOT / "data" / "universe.json"


def pick_batch(universe: list[str], checks: dict, skip: set, n: int) -> list[str]:
    """자동 점검 순서: 한 번도 점검 안 한 종목(시총 순) → 다시 점검하라고 표시한 종목(recheck) → 가장 오래전에 점검한 종목. 펀드가 이미 판단한 종목은 뺀다."""
    cands = [t for t in universe if t not in skip]
    return sorted(cands, key=lambda t: (t in checks, not (checks.get(t) or {}).get("recheck"), (checks.get(t) or {}).get("checked_at_utc") or ""))[:n]


def batch_tickers(n: int) -> list[str]:
    uni = [s["s"].upper().replace(".", "-") for s in (load_json(UNIVERSE_PATH) or {}).get("stocks", [])]
    state = load_json(STATE_PATH) or {}
    uni += [t for t in state.get("universe", DEFAULT_UNIVERSE) if t not in uni]
    skip = {s["t"] for s in (((load_json(OUTPUT_PATH) or {}).get("decision") or {}).get("signals") or [])}
    return pick_batch(uni, (load_json(CHECK_PATH) or {}).get("checks", {}), skip, n)


def parse_check_tickers(raw: str) -> list[str]:
    """'aapl, brk.b nvda' -> ['AAPL', 'BRK-B', 'NVDA']. 이상한 글자는 버린다(워크플로 입력은 신뢰하지 않는다)."""
    out = []
    for t in re.split(r"[\s,]+", raw.upper()):
        t = t.replace(".", "-")
        if re.fullmatch(r"[A-Z][A-Z0-9\-]{0,9}", t) and t not in out:
            out.append(t)
    return out[:MAX_CHECK]


def run_check(tickers: list[str]) -> int:
    """펀드와 별개로 종목을 하나씩 점검해 data/hf_checks.json 에 쌓는다. 매매·순자산에는 영향이 없다."""
    if not tickers:
        print("[ai_fund] 점검할 티커가 없습니다.")
        return 1
    models = llm.chain()
    token = "llm" if models else None  # 쓸 수 있는 모델이 하나라도 있으면 AI 판단
    closes = fill_last_close(download_closes(tickers), load_json(ROOT / "data" / "market_data.json"))
    data = load_json(CHECK_PATH) or {"checks": {}}
    done = 0

    def save():
        recent = sorted(data["checks"].items(), key=lambda kv: kv[1].get("checked_at_utc") or "", reverse=True)[:KEEP_CHECKS]
        write_json(CHECK_PATH, {"updated_at_utc": now_utc(), "checks": dict(recent)})

    for i, t in enumerate(tickers):
        if out_of_time():  # 못 본 종목은 다음 자동 점검에서 먼저 고른다
            print(f"[ai_fund] out of time, {len(tickers) - i} tickers left for next run")
            break
        if t not in closes.columns or closes[t].dropna().empty:
            data["checks"][t] = {"as_of": None, "checked_at_utc": now_utc(), "error": "가격 데이터를 찾지 못했습니다 (티커 확인).", "signals": []}
            print(f"[ai_fund] check {t}: no price data")
            continue
        as_of = closes[t].dropna().index[-1]
        sigs, model, err, snap = ticker_signals(t, closes, as_of, token, models)
        data["checks"][t] = {"as_of": as_of.isoformat(), "checked_at_utc": now_utc(), "model": model,
                             "name": snap.get("name"), "price": snap.get("price"), "error": err, "signals": sigs}
        done += 0 if err else 1
        print(f"[ai_fund] checked {t}{' - ' + err[:80] if err else ''}")
        save()  # 종목마다 저장: 중간에 강제 종료돼도 앞의 결과는 남는다
        if token and i < len(tickers) - 1:
            time.sleep(CALL_GAP_SEC)
    save()
    print(f"[ai_fund] wrote {CHECK_PATH.relative_to(ROOT)} ({done}/{len(tickers)} ok)")
    return 0 if done else 1


def self_check() -> None:
    tsm = {"currency": "USD", "financialCurrency": "TWD", "marketCap": 1800e9, "priceToBook": 68.2, "enterpriseToEbitda": 3.3,
           "totalDebt": 1000e9, "totalCash": 4000e9, "ebitda": 3600e9, "freeCashflow": 1000e9, "trailingEps": 15, "forwardEps": 23, "forwardPE": 15}
    assert needs_fix(tsm) and not needs_fix({"currency": "USD", "financialCurrency": "USD", "country": "United States", "priceToBook": 5})
    f = fix_foreign(tsm, 32.0, 6400e9, 1000e9)
    assert (f["priceToBook"], f["freeCashflow"], f["forwardPE"], round(f["enterpriseToEbitda"], 2)) == (9.0, 31.25e9, 15, 15.17), f
    assert fix_foreign(tsm, 32.0, 6400e9, 31e9)["priceToBook"] is None  # 재무상태표 통화가 다름
    f = fix_foreign({**tsm, "forwardEps": 80}, None, None, None)  # 환율을 못 받으면 틀린 값 대신 비운다
    assert f["priceToBook"] is f["freeCashflow"] is f["enterpriseToEbitda"] is f["forwardPE"] is None
    me = {"as_of": "2026-12-18", "macro": [{"name": "국채 10년", "cur": 4.99}], "indicators": [{"key": "core_pce_yoy", "value": 3.261}],
          "policy_range": {"lower": 4.0, "upper": 4.25, "changes": [{"d": "2026-12-10", "bp": 25}]}}
    day = date(2026, 12, 21)
    m = macro_backdrop(me, {"indices": {"us10y": {"price": 4.98}}}, day)
    assert m == {"as_of": "2026-12-18", "fed_funds_target_pct": "4.00-4.25", "last_fed_move": "+25bp on 2026-12-10",
                 "treasury_10y_pct": 4.98, "core_pce_yoy_pct": 3.3}, m
    assert macro_backdrop(me, None, day)["treasury_10y_pct"] == 4.99  # 시세가 없으면 FRED 값
    # 은행 매출총이익률 0, 음수 배수, 말이 안 되는 PEG 는 AI 에게 주지 않는다. 멀쩡한 값은 그대로
    ok = {"trailing_pe": 30.0, "forward_pe": 25.0, "peg_ratio": 1.5, "price_to_book": 9.0, "gross_margin_pct": 40.0, "net_margin_pct": 20.0, "operating_margin_pct": 30.0}
    assert drop_nonsense({**ok, "beta": None}) == ok
    assert drop_nonsense({"gross_margin_pct": 0.0, "price_to_book": -584.2, "ev_to_ebitda": -22006.5, "forward_pe": -62.1, "peg_ratio": 0.02, "return_1m_pct": -3.0}) == {"return_1m_pct": -3.0}
    assert "peg_ratio" not in drop_nonsense({**ok, "trailing_pe": 26.5, "peg_ratio": 0.02}) and drop_nonsense({**ok, "trailing_pe": 6.3, "peg_ratio": 0.08})["peg_ratio"] == 0.08
    gev = drop_nonsense({"trailing_pe": 21.2, "forward_pe": 30.4, "peg_ratio": 0.5, "net_margin_pct": 23.5, "operating_margin_pct": 8.2})
    assert "peg_ratio" not in gev and "earnings_caution" in gev and gev["trailing_pe"] == 21.2, gev
    # 장중이면 오늘 행을 뺀다 (날짜·Timestamp 둘 다)
    ny = lambda h: datetime(2026, 12, 22, h, 30, tzinfo=ZoneInfo("America/New_York"))
    for ix in ([date(2026, 12, 21), date(2026, 12, 22)], pd.to_datetime(["2026-12-21", "2026-12-22"])):
        assert [len(closed_only(pd.DataFrame({"A": [1, 2]}, index=ix), ny(h))) for h in (10, 17)] == [1, 2]
    c = pd.DataFrame({"BRK-B": [570.0], "A": [1.0]}, index=[date(2026, 12, 21)])
    mk = {"session": "closed", "universe": {"BRK.B": {"p": 577.0, "d": "2026-12-22"}, "A": {"p": 9.0, "d": "2026-12-21"}}}
    assert len(fill_last_close(c.copy(), {**mk, "session": "regular"})) == 1
    c = fill_last_close(c, mk)
    assert c["BRK-B"].iloc[-1] == 577.0 and c["A"].dropna().tolist() == [1.0], c
    st = {**new_state(["A", "B"]), "cash": 500.0, "capital": 1000.0, "positions": {"A": 5}, "last_marks": {"A": 100.0, "B": 10.0},
          "nav_history": [{"d": "2026-12-22", "nav": 1000.0, "bench": 50.0}], "pending": {"as_of": "2026-12-22", "final_weights": {"B": 0.5}}}
    sv = lambda d: missed_session(st, {"closes": {st["benchmark"]: [["2026-12-21", 1.0], [d, 1.0]]}})
    assert sv("2026-12-22") == [] == missed_session(st, None) and sv("2026-12-23")[0].startswith("2026-12-23 장")
    start_open_book(st)
    assert settle(st, "2026-12-23", {"A": 120.0, "B": 20.0}, {"A": 110.0, "B": 10.0}, 51.0) == [] and st["pending"] is None
    o = st["open"]
    assert (st["positions"], o["positions"]) == ({"B": 27}, {"B": 52}), (st["positions"], o["positions"])  # 종가 1100달러의 절반 / 20, 시가 1050달러의 절반 / 10
    assert abs(o["trades"][0]["price"] - 10) < 0.02, o["trades"]  # 시가 + 매매 비용
    c = COST_BPS / 1e4
    assert abs(o["cash"] - (500 + 550 * (1 - c) - 520 * (1 + c))) < 1e-6, o["cash"]  # 매도·매수 모두 비용만큼 불리하게
    assert o["nav_history"][-1]["nav"] > st["nav_history"][-1]["nav"] and len(o["nav_history"]) == 2
    start_open_book(st)
    assert st["open"] is o  # 두 번 시작하지 않는다
    v = export(st, None, None)
    assert v["open"]["start"]["positions"] == {"A": [5, 100.0]} and v["open"]["summary"]["close_return_pct"] == v["summary"]["return_pct"], v["open"]
    assert (v["summary"]["since"], v["summary"]["bench_return_pct"], v["open"]["summary"]["bench_return_pct"]) == ("2026-12-23", 0.0, 2.0), v["summary"]  # 첫 체결일부터 비교
    st["pending"] = {"as_of": "2026-12-23", "final_weights": {"A": 0.5}}
    assert settle(st, "2026-12-24", {"A": 120.0, "B": 20.0}, {"B": 21.0}, 51.0) == ["A"]  # 시가가 없으면 종가로 체결하고 알린다
    # 과부하: A 는 두 번째에 답을 받고 B 는 끝까지 못 받는다. 나머지는 다시 묻지 않는다
    asked, keep = [], (globals()["ticker_signals"], time.sleep, llm.chain)
    def fake(t, *_):
        asked.append(t)
        ok = t == "C" or (t == "A" and asked.count("A") == 2)
        sig = [{"strategy": s, "agent": a, "t": t, "value": 0.5 if ok else 0.0, "abstained": not ok} for s, a in (("legends", "munger"), ("earnings-drift", "pead"))]
        return sig, "m" if ok else None, None if ok else "gemini 503", None
    try:
        globals()["ticker_signals"], time.sleep, llm.chain = fake, lambda s: None, lambda: ["m"]
        px = pd.DataFrame({t: [1.0, 1.0] for t in "ABC"})
        dec, used, errs = decide(["A", "B", "C"], px, day)
        first = list(asked)
        again = decide(["A", "B", "C"], px, day, {"C": [s for s in dec["signals"] if s["t"] == "C"]}, {"C": "old", "B": "x"})[0]
    finally:
        globals()["ticker_signals"], time.sleep, llm.chain = keep
    assert dec["models"] == {"A": "m", "C": "m"} and again["models"]["C"] == "old" and "B" not in again["models"], (dec["models"], again["models"])
    assert first == ["A", "B", "C", "A", "B"] and errs == ["B: gemini 503"] and used == "m", (asked, errs, used)
    assert [(s["t"], s["abstained"]) for s in dec["signals"]] == [("A", False)] * 2 + [("B", True)] * 2 + [("C", False)] * 2, dec["signals"]
    assert macro_backdrop(me, None, date(2027, 1, 15)) == {} == macro_backdrop(None, None, day)  # 묵었거나 없으면 금리 없이


def main() -> int:
    if "--check" in sys.argv:
        self_check()
        print("self_check ok")
        return 0
    sys.stdout.reconfigure(line_buffering=True)  # Actions 로그에 진행 상황이 바로 보이게
    if os.environ.get("HF_CHECK_BATCH", "").strip():  # 평일 자동 점검: universe.json 종목을 N개씩 돌아가며
        return run_check(batch_tickers(int(os.environ["HF_CHECK_BATCH"])))
    if os.environ.get("HF_CHECK", "").strip():
        return run_check(parse_check_tickers(os.environ["HF_CHECK"]))
    previous = load_json(OUTPUT_PATH)
    state = load_json(STATE_PATH)
    if not state:
        raw = os.environ.get("HF_UNIVERSE") or ",".join(DEFAULT_UNIVERSE)
        universe = [t.strip().upper() for t in raw.replace(" ", ",").split(",") if t.strip()]
        state = new_state(universe)
        print(f"[ai_fund] new fund over {', '.join(universe)}")
    error = None
    try:
        errs = run(state) + missed_session(state, load_json(ROOT / "data" / "market_data.json"))
        if errs:
            error = "; ".join(errs)[:400]
    except Exception as exc:
        traceback.print_exc()
        error = f"{type(exc).__name__}: {exc}"[:400]
    write_json(STATE_PATH, state)
    write_json(OUTPUT_PATH, export(state, error, previous))
    print(f"[ai_fund] wrote {OUTPUT_PATH.relative_to(ROOT)}" + (f" (error: {error})" if error else ""))
    # 일부 종목 AI 호출 실패는 결과를 남기고 성공 처리, 기록 자체를 못 했을 때만 실패
    return 1 if error and not state["nav_history"] else 0


if __name__ == "__main__":
    sys.exit(main())
