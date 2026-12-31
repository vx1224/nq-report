"""매일 미국 증시 데이터를 바탕으로 AI 시황 요약을 만든다.

역할 분담 (위임 계획)
- 숫자: 코드가 market_data.json 에서 직접 뽑는다.
- 해석 초안: AI(Google Gemini API 무료 등급)가 그 숫자만 써서 요약한다.
- 검증: 요약문에 나온 숫자와 티커가 입력 데이터에 실제로 있는지 코드가 확인한다.
  하나라도 없으면 그 요약은 버리고 다시 요청한다. 끝내 실패하면 이전 요약을 남기고
  "업데이트 실패"로 표시한다.

필요한 것: GitHub 저장소 시크릿 GEMINI_API_KEY (Google AI Studio 에서 무료 발급).
무료 등급에서는 보낸 데이터가 Google 제품 개선에 쓰일 수 있다 (공개 시세 데이터만 보냄).
AI 회사·모델 순서는 scripts/llm.py 에서 바꾼다 (OpenAI 호환 형식).
외부 패키지 없이 표준 라이브러리와 curl 만 쓴다.
"""

import time
import json
import re
import sys
import urllib.error
import urllib.request
from datetime import datetime, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import llm  # noqa: E402  (여러 무료 LLM 을 성능 순으로)

MARKET_PATH = Path("data/market_data.json")
UNIVERSE_PATH = Path("data/universe.json")
OUTPUT_PATH = Path("data/ai_summary.json")

# 모델 순서는 llm.py (Gemini 3.6 Flash → Cerebras → Groq → OpenRouter → Gemini Lite)
MAX_ATTEMPTS = 3  # 검증 실패 시 다시 요청하는 횟수

INDEX_LABEL = {
    "sp500_spot": "S&P 500",
    "nasdaq_spot": "나스닥 종합",
    "ndx_spot": "나스닥 100",
    "vix": "VIX",
    "us10y": "미국 10년물 금리(%)",
    "usdkrw": "원/달러 환율",
}

# 요약문에 숫자 없이 들어가도 되는 대문자 단어 (티커 검사에서 제외)
ALLOWED_UPPER = {"AI", "VIX", "S", "P", "SW", "ETF", "USD", "KRW", "TOP", "IT", "EV", "IPO", "PER", "GDP", "CPI", "FOMC", "Fed", "US",
                 "RSI", "PCE", "PPI", "EPS", "NQ", "ES", "NDX", "QQQ"}
# 이름에 들어 있는 숫자 (S&P 500, 나스닥 100, 10년물 등)
ALLOWED_NUMBERS = {"500", "100", "10", "14", "20", "60", "120"}  # + 이동평균·RSI 기간


def now_utc() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%S UTC")


def r2(v):
    return None if v is None else round(float(v), 2)


# ------------------------------------------------------------------ 1. 요약 재료 (코드가 만든다)
def build_facts(market: dict, universe: dict) -> dict:
    quotes = market.get("universe", {})
    rows = []
    for s in universe.get("stocks", []):
        q = quotes.get(s["s"])
        if not q or q.get("chg") is None:
            continue
        rows.append({"t": s["s"], "name": s["n"], "theme": s.get("th") or "기타", "mc": s.get("mc") or 0,
                     "chg": r2(q["chg"]), "w1": r2(q.get("w1"))})

    indices = {}
    for key, label in INDEX_LABEL.items():
        i = market.get("indices", {}).get(key)
        if i and i.get("price") is not None:
            indices[label] = {"값": r2(i["price"]), "등락률%": r2(i.get("change_pct"))}

    # 테마별 시총 가중 등락률 (대시보드 히트맵과 같은 계산)
    themes = {}
    for r in rows:
        g = themes.setdefault(r["theme"], {"w": 0, "s1": 0, "sw": 0, "ww": 0, "n": 0, "members": []})
        g["w"] += r["mc"]; g["s1"] += r["chg"] * r["mc"]; g["n"] += 1; g["members"].append(r)
        if r["w1"] is not None:
            g["ww"] += r["mc"]; g["sw"] += r["w1"] * r["mc"]
    theme_list = []
    for name, g in themes.items():
        top = sorted(g["members"], key=lambda r: r["mc"], reverse=True)[:3]
        theme_list.append({
            "테마": name, "종목수": g["n"],
            "1일등락률%": r2(g["s1"] / g["w"]) if g["w"] else None,
            "1주등락률%": r2(g["sw"] / g["ww"]) if g["ww"] else None,
            "시총상위종목": [{"티커": r["t"], "1일%": r["chg"]} for r in top],
        })
    theme_list.sort(key=lambda t: t["1일등락률%"] if t["1일등락률%"] is not None else 0, reverse=True)

    def pick(r):
        return {"티커": r["t"], "종목명": r["name"], "테마": r["theme"], "1일%": r["chg"]}

    by_chg = sorted(rows, key=lambda r: r["chg"], reverse=True)
    up = sum(1 for r in rows if r["chg"] > 0)
    down = sum(1 for r in rows if r["chg"] < 0)

    return {
        "데이터기준시각": market.get("updated_at_utc", ""),
        "장상태": market.get("session", ""),
        "지수": indices,
        "종목상승하락": {"대상종목수": len(rows), "상승": up, "하락": down},
        "테마별_시총가중_등락률(1일 높은 순)": theme_list,
        "급등TOP5": [pick(r) for r in by_chg[:5]],
        "급락TOP5": [pick(r) for r in by_chg[::-1][:5]],
    }


# ------------------------------------------------------------------ 2. 검증용 허용 목록
def fmt_variants(v) -> set:
    """숫자 하나가 요약문에 적힐 수 있는 모양들. 부호 없는 모양 + 부호 붙은 모양."""
    f = float(v)
    a = abs(f)
    short = round(a, 2)
    plain = {f"{a:.2f}", f"{a:,.2f}", str(short), f"{short:,}"}  # 1.10 / 1.1, 1,322.70 / 1,322.7
    if a == int(a):
        plain |= {str(int(a)), f"{int(a):,}"}
    sign = "-" if f < 0 else "+"
    signed = {sign + p for p in plain}
    if f == 0:
        signed |= {"-" + p for p in plain}
    return plain | signed


def collect_allowed(facts) -> tuple[set, set]:
    nums, tickers = set(ALLOWED_NUMBERS), set()

    def walk(x, key=""):
        if isinstance(x, dict):
            for k, v in x.items():
                walk(v, k)
        elif isinstance(x, list):
            for v in x:
                walk(v, key)
        elif isinstance(x, bool):
            return
        elif isinstance(x, (int, float)):
            nums.update(fmt_variants(x))
        elif isinstance(x, str) and key == "티커":
            tickers.add(x)
        elif isinstance(x, str) and key == "날짜":  # 2026-12-23 → 2026, 12, 23 (앞자리 0 제거)
            nums.update(str(int(n)) for n in re.findall(r"\d+", x))
    walk(facts)
    return nums, tickers


NUM_RE = re.compile(r"([+\-−]?)(\d[\d,]*(?:\.\d+)?)")
TICKER_RE = re.compile(r"(?<![A-Za-z])[A-Z][A-Z.]{1,5}(?![A-Za-z])")


def verify(summary: dict, facts: dict) -> list[str]:
    """요약문에서 입력 데이터에 없는 숫자·티커를 찾아 문제 목록을 돌려준다."""
    problems = []
    if not isinstance(summary.get("headline"), str) or not summary["headline"].strip():
        problems.append("headline 이 비어 있음")
    points = summary.get("points")
    if not isinstance(points, list) or not (3 <= len(points) <= 6) or not all(isinstance(p, str) and p.strip() for p in points):
        problems.append("points 는 문자열 3~6개여야 함")
        points = [p for p in points or [] if isinstance(p, str)]
    return check_text(" ".join([summary.get("headline") or ""] + points), facts, problems)


def check_text(text: str, facts: dict, problems: list) -> list[str]:
    """글에 나온 숫자·티커가 facts 에 있는지 검사해 problems 에 더한다."""
    nums, tickers = collect_allowed(facts)
    for m in NUM_RE.finditer(text):
        sign = m.group(1).replace("−", "-")
        n = m.group(2).rstrip(",")
        after = text[m.end():m.end() + 1]
        before = text[max(0, m.start() - 1):m.start()]
        if before.isalpha() and before.isascii():
            continue  # 티커 안의 숫자 등
        if sign + n in nums:
            continue  # 부호까지 데이터와 일치
        if sign and n in nums:
            problems.append(f"부호가 데이터와 다른 숫자: {sign}{n}")
            continue
        # '1일', '3개', 'TOP 5' 같은 작은 정수는 허용. 단 % 가 붙으면 반드시 데이터에 있어야 함
        if not sign and "." not in n and n.isdigit() and int(n) <= 10 and after != "%":
            continue
        problems.append(f"입력 데이터에 없는 숫자: {sign}{n}")
    for t in TICKER_RE.findall(text):
        t = t.rstrip(".")
        if t not in tickers and t not in ALLOWED_UPPER:
            problems.append(f"입력 데이터에 없는 티커/약어: {t}")
    return sorted(set(problems))


# ------------------------------------------------------------------ 3. AI 호출
SYSTEM_PROMPT = """너는 한국 개인투자자를 위한 미국 증시 시황 요약가다.
규칙:
1. 사용자가 준 JSON 데이터에 있는 숫자만 쓴다. 숫자는 데이터에 적힌 값 그대로(소수 둘째 자리까지) 복사한다. 반올림, 합산, 차이 계산, 새 숫자 만들기 금지.
2. 데이터에 없는 사실(뉴스, 실적, 원인, 전망)은 쓰지 않는다. 원인을 추측하지 말고 움직임만 설명한다.
3. 티커는 데이터에 있는 것만 쓴다.
4. 매수·매도 권유, 목표가, 예측은 쓰지 않는다.
5. 한국어로, 짧고 읽기 쉽게 쓴다. 퍼센트는 "+1.23%" 또는 "-1.23%"처럼 적는다.
6. 아래 JSON 형식으로만 답한다. 다른 글은 쓰지 않는다.
{"headline": "오늘 시장을 한 문장으로", "points": ["지수 흐름", "강한 테마", "약한 테마", "눈에 띄는 종목", "...(3~5개)"]}"""


def call_model(model: str, messages: list, token=None) -> str:
    return llm.call(model, messages, temperature=0.2, max_tokens=4000)

def parse_json(text: str) -> dict:
    m = re.search(r"\{.*\}", text, re.S)
    if not m:
        raise ValueError("응답에서 JSON 을 찾지 못함")
    return json.loads(m.group(0))


def summarize(facts: dict, token: str, models: list[str], system: str = SYSTEM_PROMPT, check=verify) -> tuple[dict, str, int]:
    base = [{"role": "system", "content": system},
            {"role": "user", "content": "오늘 데이터:\n" + json.dumps(facts, ensure_ascii=False, indent=1)}]
    errors = []
    for model in models:
        messages = list(base)
        for attempt in range(1, MAX_ATTEMPTS + 1):
            try:
                raw = call_model(model, messages, token)
            except urllib.error.HTTPError as e:
                detail = str(e.msg)[:300]
                errors.append(f"{model} HTTP {e.code}: {detail}")
                print("  ", errors[-1])
                if e.code == 503 and attempt < MAX_ATTEMPTS:  # 과부하: 잠시 기다렸다 같은 모델로 다시 (429 한도 초과는 바로 다음 모델)
                    time.sleep(30 * attempt)
                    continue
                break  # 이 모델은 포기하고 다음 모델로
            except Exception as e:  # 네트워크 오류, 이상한 응답 등
                errors.append(f"{model} 호출 실패: {e}")
                print("  ", errors[-1])
                continue
            try:
                summary = parse_json(raw)
            except Exception as e:
                problems = [f"JSON 형식 오류: {e}"]
            else:
                problems = check(summary, facts)
                if not problems:
                    print(f"   {model} {attempt}번째 시도에서 검증 통과")
                    return summary, model, attempt
            errors.append(f"{model} 검증 실패: " + "; ".join(problems))
            print(f"   {attempt}번째 시도 검증 실패 → {problems}")
            messages = base + [{"role": "assistant", "content": raw},
                               {"role": "user", "content": "다음 문제가 있다. 규칙을 지켜 JSON 으로 다시 써라:\n- " + "\n- ".join(problems)}]
    raise RuntimeError(" | ".join(errors[-4:]) or "알 수 없는 오류")


# ------------------------------------------------------------------ 4. 기간별 시나리오 (theme.html 방향성 카드)
HORIZONS = ["short", "mid", "long"]
DIRECTIONS = {"up", "mixed", "down"}


def build_outlook_facts(market: dict, env: dict, calendar: dict, summary_facts: dict) -> dict:
    idx = {}
    for key, label in {**INDEX_LABEL, "nasdaq_futures": "나스닥 100 선물", "sp500_futures": "S&P 500 선물"}.items():
        i = market.get("indices", {}).get(key)
        if i and i.get("price") is not None:
            # 이동평균은 원값 대신 '몇 % 위/아래'로 넘긴다 (읽는 사람이 바로 이해하도록)
            gap = lambda ma: r2((i["price"] / ma - 1) * 100) if ma else None
            rsi = i.get("rsi14")
            idx[label] = {"현재": r2(i["price"]), "하루변화%": r2(i.get("change_pct")),
                          "1개월평균(20일선)대비%": gap(i.get("ma20")), "3개월평균(60일선)대비%": gap(i.get("ma60")),
                          "6개월평균(120일선)대비%": gap(i.get("ma120")),
                          "과열도": None if rsi is None else "많이 떨어진 상태(과매도)" if rsi <= 30 else "과열" if rsi >= 70 else "보통"}
    sc = env.get("score") or {}
    fg = env.get("fear_greed") or {}
    pr = env.get("policy_range") or {}
    today = calendar.get("today_et") or ""
    events = [{"날짜": e["d"], "일정": e["title"], **({"티커": e["ticker"]} if e.get("ticker") else {})}
              for e in calendar.get("events", []) if e.get("d", "") >= today and (e.get("imp") or 0) >= 2][:12]
    return {
        "데이터기준시각": market.get("updated_at_utc", ""),
        "지수(이동평균·RSI 포함)": idx,
        "테마별_등락률": [{k: t[k] for k in ("테마", "1일등락률%", "1주등락률%")}
                       for t in summary_facts.get("테마별_시총가중_등락률(1일 높은 순)", [])],
        # 내부 점수 숫자는 빼고 말로만 준다 (점수 이름을 그대로 옮겨 쓰면 독자가 모른다)
        "경제·금융_여건": {"종합": sc.get("label"), "최근_한달_흐름": sc.get("direction"),
                       "분야별": [{"분야": c["name"],
                                "상태": "주식에 부담" if c["score"] < 35 else "주식에 우호적" if c["score"] > 65 else "중립",
                                "최근_한달": "좋아짐" if c["d4w"] > 2 else "나빠짐" if c["d4w"] < -2 else "비슷"}
                               for c in env.get("categories", [])]},
        "공포탐욕지수(0~100)": {"현재": fg.get("score"), "판정": fg.get("label"), "1개월전": fg.get("m1")},
        "미국_기준금리(%)": {"범위_아래": pr.get("lower"), "범위_위": pr.get("upper"), "최근변경일": pr.get("since"),
                         # 인상인지 인하인지 말로 준다 (범위 숫자만 주면 '최고 4.25% → 부담 완화' 같은 엉뚱한 해석이 나옴)
                         "최근변경": next((("인상" if c["bp"] > 0 else "인하") for c in pr.get("changes", [])[:1] if c.get("bp")), None)},
        "국채금리(%)": [{"이름": m["name"], "현재": m["cur"], "1주전": m["prev"]} for m in env.get("macro", []) if m.get("kind") == "rate"],
        "다가오는_주요일정": events,
    }


OUTLOOK_PROMPT = """너는 한국 개인투자자를 위한 미국 증시(나스닥·S&P 500) 기간별 시나리오 작성자다.
규칙:
1. 사용자가 준 JSON 데이터에 있는 숫자만 쓴다. 값 그대로 복사한다. 계산·반올림·새 숫자 금지.
2. 목표 지수, 목표가, 기대수익률, 확률·확신도 같은 예측 숫자는 절대 쓰지 않는다.
3. 근거는 데이터에 있는 사실만 쓴다. 뉴스나 실적 내용을 지어내지 않는다.
4. 주식을 막 시작한 사람도 한 번에 알아듣게 쓴다.
   - 데이터의 항목 이름(하루변화%, 대비%, 경제·금융_여건, 과열도 등)을 그대로 옮기지 말고 일상어로 풀어 쓴다.
   - 근거 하나는 "사실 → 그래서 무슨 뜻" 한 문장, 30자 안팎. 숫자는 근거당 최대 1개.
   - 지수 원래 값(예: 6984.58)보다 "1개월 평균보다 3.5% 아래"처럼 % 거리를 쓴다.
   - 좋은 예: "VIX 24.4, 불안 구간(20 이상) → 흔들림 큼", "나스닥 100, 1개월 평균보다 2.7% 아래 → 단기 약세", "물가 부담 큼 → 금리 인하 기대 낮음"
   - 나쁜 예: "시장환경점수 방향 개선 중", "등락률% 2.22", "기준금리 하단 4.0 및 상단 4.25", "물가 상태 '주식에 부담', 최근 한달 '비슷'"
   - 평균과 비교할 때는 부호를 빼고 위/아래로만 쓴다: 데이터가 -0.85 면 "0.85% 아래" ("-0.85% 아래"는 틀림).
   - "→" 뒤의 뜻은 앞의 사실에서 바로 따라 나와야 한다. 금리 인상·높은 금리·물가 부담은 주식에 부담이고, 금리 인하·물가 둔화가 부담 완화다. 반대로 쓰지 않는다.
5. short=1주~1개월(가격·변동성·다가오는 일정), mid=3개월~1년(금리·물가·성장 여건), long=1년 이상(큰 흐름, 숫자는 최소한).
6. direction 은 up, mixed, down 중 하나. 데이터가 엇갈리면 mixed.
7. 매수·매도 권유 대신 "앞으로 지켜볼 것"을 strategy 에 쉬운 말로 쓴다 (예: "VIX가 20 아래로 내려오는지"). 이미 이루어진 조건은 쓰지 않는다: 현재 값을 보고, 이미 20 아래면 "20 아래를 유지하는지"로 쓴다.
8. 아래 JSON 형식으로만 답한다.
{"short": {"direction": "mixed", "label": "한 줄 판단(20자 안팎)", "catalysts": ["근거1", "근거2", "근거3"], "strategy": "확인할 조건 한 줄"}, "mid": {...같은 형식}, "long": {...같은 형식}}"""


# 데이터 키 이름이 그대로 새어 나온 흔적 (독자가 모르는 말)
JARGON = ["등락률", "변화%", "대비%", "시장환경점수", "경제·금융_여건", "과열도", "하단", "상단", "_"]


QUOTED_STATE_RE = re.compile(r"""['"‘“](?:주식에 부담|주식에 우호적|중립|좋아짐|나빠짐|비슷|보통)['"’”]""")
GAP_RE = re.compile(r"보다\s*([+\-−]?)(\d[\d,]*(?:\.\d+)?)\s*%\s*(위|높|상회|아래|낮|하회|밑)?")
WATCH_RE = re.compile(r"(VIX|(?<!기준)금리)\D*?(\d+(?:\.\d+)?)\s*%?\s*(이하|아래|밑|이상|위)(.*)")


def check_wording(text: str, facts: dict) -> list[str]:
    """숫자는 맞아도 읽으면 이상한 문장: 데이터 상태값 인용, 부호와 위/아래 겹침, 방향 반대."""
    problems = [f"데이터 상태값 {m} 을 따옴표로 옮김 → 문장으로 풀어 쓸 것" for m in QUOTED_STATE_RE.findall(text)]
    nums, _ = collect_allowed(facts)
    for m in GAP_RE.finditer(text):
        sign, n, word = m.groups()
        if sign:
            problems.append(f"'{m.group(0)}' → 부호를 빼고 '{n}% 위' 또는 '{n}% 아래'로 쓸 것")
        elif word and ("+" if word in ("위", "높", "상회") else "-") + n not in nums:
            problems.append(f"'{m.group(0)}' 의 위/아래 방향이 데이터와 반대")
    return problems


def check_watch(strategy: str, facts: dict) -> list[str]:
    """'지켜볼 것'이 현재 값과 어긋나는지 (금리 5.07%인데 '5% 이하 유지' 등). VIX 와 10년물 금리만 본다."""
    m = WATCH_RE.search(strategy)
    if not m or re.search(r"(?<!\d)(?:2|30)년", strategy):
        return []
    idx = facts.get("지수(이동평균·RSI 포함)", {})
    cur = (idx.get("VIX" if m[1] == "VIX" else INDEX_LABEL["us10y"]) or {}).get("현재")
    x, below, rest = float(m[2]), m[3] in ("이하", "아래", "밑"), m[4]
    if cur is None or cur == x:
        return []
    met = (cur < x) == below
    if "유지" in rest and not met:
        return [f"'{strategy}' → 현재 {m[1]} 는 {cur} 라서 '유지'가 아님"]
    if met and re.search("내려|떨어|낮아" if below else "오르|올라|넘", rest):
        return [f"'{strategy}' → 현재 {m[1]} 는 {cur} 라서 이미 이루어진 조건"]
    return []


def verify_outlook(o: dict, facts: dict) -> list[str]:
    problems, texts = [], []
    for h in HORIZONS:
        c = o.get(h)
        if not isinstance(c, dict):
            problems.append(f"{h} 가 없음")
            continue
        if c.get("direction") not in DIRECTIONS:
            problems.append(f"{h}.direction 은 up/mixed/down 중 하나여야 함")
        cats = c.get("catalysts")
        if not isinstance(cats, list) or not (2 <= len(cats) <= 4) or not all(isinstance(x, str) and x.strip() for x in cats):
            problems.append(f"{h}.catalysts 는 문자열 2~4개여야 함")
            cats = []
        for k in ("label", "strategy"):
            if not isinstance(c.get(k), str) or not c[k].strip():
                problems.append(f"{h}.{k} 가 비어 있음")
        if isinstance(c.get("strategy"), str):
            problems += check_watch(c["strategy"], facts)
        texts += [c.get("label") or "", c.get("strategy") or ""] + cats
    text = " ".join(t for t in texts if isinstance(t, str))
    for w in JARGON:
        if w in text:
            problems.append(f"데이터 항목 이름 '{w}' 을 그대로 씀 → 쉬운 말로 풀어 쓸 것")
    return check_text(text, facts, problems + check_wording(text, facts))


def selftest() -> None:
    facts = {"지수(이동평균·RSI 포함)": {"VIX": {"현재": 15.6}, "미국 10년물 금리(%)": {"현재": 5.07},
                                 "S&P 500": {"3개월평균(60일선)대비%": -0.85, "1개월평균(20일선)대비%": 1.98}}}
    for t in ("S&P 500 3개월 평균보다 0.85% 아래 → 약세", "S&P 500 1개월 평균보다 1.98% 위", "물가 부담 큼"):
        assert not check_wording(t, facts), t
    for t in ("3개월 평균보다 -0.85% 아래", "3개월 평균보다 0.85% 위", "물가 상태 '주식에 부담' 지속"):
        assert check_wording(t, facts), t
    for t in ("VIX가 20 이하 유지되는지 확인", "10년물 금리가 5% 아래로 떨어지는지", "기준금리 4.25% 이하 유지되는지", "1월 27일 FOMC 결과"):
        assert not check_watch(t, facts), t
    for t in ("금리 5% 이하 유지되는지 관찰", "VIX가 20 아래로 내려오는지"):
        assert check_watch(t, facts), t
    print("selftest ok")


def read_json(path: Path) -> dict:
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}


# ------------------------------------------------------------------ 5. 실행
def main() -> int:
    if "--selftest" in sys.argv:
        selftest()
        return 0
    models = llm.chain()
    token = "llm" if models else ""

    market = json.loads(MARKET_PATH.read_text(encoding="utf-8"))
    universe = json.loads(UNIVERSE_PATH.read_text(encoding="utf-8"))
    facts = build_facts(market, universe)
    ofacts = build_outlook_facts(market, read_json(Path("data/market_env.json")), read_json(Path("data/calendar.json")), facts)
    prev = read_json(OUTPUT_PATH)

    if "--facts" in sys.argv:  # 디버그: AI 에 보낼 재료만 출력
        print(json.dumps({"summary": facts, "outlook": ofacts}, ensure_ascii=False, indent=1))
        return 0

    out, failed = dict(prev), False
    try:
        if not token:
            raise RuntimeError("AI 키가 하나도 없음 (Settings → Secrets and variables → Actions 에 GEMINI_API_KEY 등 추가 필요)")
        summary, model, attempts = summarize(facts, token, models)
        out.update({
            "status": "ok",
            "generated_at_utc": now_utc(),
            "data_as_of_utc": facts["데이터기준시각"],
            "model": model,
            "attempts": attempts,
            "verified": True,
            "headline": summary["headline"].strip(),
            "points": [p.strip() for p in summary["points"]],
            "facts": facts,  # 요약에 쓴 원본 숫자 (대조용)
        })
        out.pop("last_error", None)
        print("저장:", OUTPUT_PATH, "|", out["headline"])
    except Exception as e:
        out.update({"status": "stale" if prev.get("headline") else "failed",
                    "last_attempt_utc": now_utc(), "last_error": str(e)[:500]})
        print("요약 실패:", e)
        failed = True

    # 시나리오는 요약과 따로: 실패해도 요약은 살리고, 이전 시나리오를 stale 로 남긴다
    prev_o = prev.get("outlook") or {}
    try:
        if not token:
            raise RuntimeError("AI 키가 하나도 없음")
        o, model, attempts = summarize(ofacts, token, models, OUTLOOK_PROMPT, verify_outlook)
        out["outlook"] = {"status": "ok", "generated_at_utc": now_utc(), "data_as_of_utc": ofacts["데이터기준시각"],
                          "model": model, "attempts": attempts, "verified": True,
                          **{h: {k: (o[h][k].strip() if isinstance(o[h][k], str) else [x.strip() for x in o[h][k]])
                                 for k in ("direction", "label", "catalysts", "strategy")} for h in HORIZONS},
                          "facts": ofacts}
        print("시나리오 저장:", {h: o[h]["label"] for h in HORIZONS})
    except Exception as e:
        out["outlook"] = {**prev_o, "status": "stale" if prev_o.get("short") else "failed",
                          "last_attempt_utc": now_utc(), "last_error": str(e)[:500]}
        print("시나리오 실패:", e)
        failed = True

    OUTPUT_PATH.write_text(json.dumps(out, ensure_ascii=False, indent=1), encoding="utf-8")
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
