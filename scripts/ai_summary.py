"""매일 미국 증시 데이터를 바탕으로 AI 시황 요약을 만든다.

역할 분담 (위임 계획)
- 숫자: 코드가 market_data.json 에서 직접 뽑는다.
- 해석 초안: AI(GitHub Models, 무료)가 그 숫자만 써서 요약한다.
- 검증: 요약문에 나온 숫자와 티커가 입력 데이터에 실제로 있는지 코드가 확인한다.
  하나라도 없으면 그 요약은 버리고 다시 요청한다. 끝내 실패하면 이전 요약을 남기고
  "업데이트 실패"로 표시한다.

GitHub Actions 에서는 워크플로 권한에 `models: read` 가 있으면 기본 GITHUB_TOKEN 으로
GitHub Models 를 부를 수 있어서 별도 API 키가 필요 없다.
외부 패키지 없이 표준 라이브러리만 쓴다.
"""

import json
import os
import re
import sys
import urllib.error
import urllib.request
from datetime import datetime, timezone
from pathlib import Path

MARKET_PATH = Path("data/market_data.json")
UNIVERSE_PATH = Path("data/universe.json")
OUTPUT_PATH = Path("data/ai_summary.json")

API_URLS = [
    "https://models.github.ai/inference/chat/completions",
    "https://models.inference.ai.azure.com/chat/completions",  # 예전 주소 (같은 GITHUB_TOKEN 사용)
]


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    """POST 가 리다이렉트되면 본문 없는 GET 으로 바뀌어 엉뚱한 응답을 받으므로 따라가지 않는다."""
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        raise RuntimeError(f"리다이렉트 {code} → {newurl}")


_opener = urllib.request.build_opener(_NoRedirect)
# 앞의 모델이 안 되면 다음 모델로 넘어간다. MODELS 환경변수로 바꿀 수 있다 (쉼표로 구분).
DEFAULT_MODELS = ["openai/gpt-4.1-mini", "openai/gpt-4o-mini"]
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
ALLOWED_UPPER = {"AI", "VIX", "S", "P", "SW", "ETF", "USD", "KRW", "TOP", "IT", "EV", "IPO", "PER", "GDP", "CPI", "FOMC", "Fed", "US"}
# 이름에 들어 있는 숫자 (S&P 500, 나스닥 100, 10년물 등)
ALLOWED_NUMBERS = {"500", "100", "10"}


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
    walk(facts)
    return nums, tickers


NUM_RE = re.compile(r"([+\-−]?)(\d[\d,]*(?:\.\d+)?)")
TICKER_RE = re.compile(r"(?<![A-Za-z])[A-Z][A-Z.]{1,5}(?![A-Za-z])")


def verify(summary: dict, facts: dict) -> list[str]:
    """요약문에서 입력 데이터에 없는 숫자·티커를 찾아 문제 목록을 돌려준다."""
    nums, tickers = collect_allowed(facts)
    problems = []
    if not isinstance(summary.get("headline"), str) or not summary["headline"].strip():
        problems.append("headline 이 비어 있음")
    points = summary.get("points")
    if not isinstance(points, list) or not (3 <= len(points) <= 6) or not all(isinstance(p, str) and p.strip() for p in points):
        problems.append("points 는 문자열 3~6개여야 함")
        points = [p for p in points or [] if isinstance(p, str)]
    text = " ".join([summary.get("headline") or ""] + points)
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


def call_model(model: str, messages: list, token: str) -> str:
    body = json.dumps({"model": model, "messages": messages, "temperature": 0.2, "max_tokens": 900}).encode()
    errs = []
    for url in API_URLS:
        m = model if "github.ai" in url else model.split("/")[-1]  # 예전 주소는 'gpt-4o-mini' 처럼 접두어 없이
        req = urllib.request.Request(url, data=json.dumps({**json.loads(body), "model": m}).encode(), method="POST", headers={
            "Authorization": f"Bearer {token}", "Content-Type": "application/json",
            "Accept": "application/json", "User-Agent": "nq-report-ai-summary"})
        try:
            with _opener.open(req, timeout=90) as r:
                status, ctype, raw = r.status, r.headers.get("Content-Type", ""), r.read().decode("utf-8", errors="replace")
        except urllib.error.HTTPError as e:
            errs.append(f"{url} HTTP {e.code}: {e.read().decode(errors='replace')[:200]}")
            continue
        except Exception as e:
            errs.append(f"{url}: {e}")
            continue
        try:
            return json.loads(raw)["choices"][0]["message"]["content"]
        except Exception:
            errs.append(f"{url} 예상과 다른 응답 (HTTP {status}, {ctype}): {raw[:120]!r}")
    raise RuntimeError(" / ".join(errs))


def parse_json(text: str) -> dict:
    m = re.search(r"\{.*\}", text, re.S)
    if not m:
        raise ValueError("응답에서 JSON 을 찾지 못함")
    return json.loads(m.group(0))


def summarize(facts: dict, token: str, models: list[str]) -> tuple[dict, str, int]:
    base = [{"role": "system", "content": SYSTEM_PROMPT},
            {"role": "user", "content": "오늘 데이터:\n" + json.dumps(facts, ensure_ascii=False, indent=1)}]
    errors = []
    for model in models:
        messages = list(base)
        for attempt in range(1, MAX_ATTEMPTS + 1):
            try:
                raw = call_model(model, messages, token)
            except urllib.error.HTTPError as e:
                detail = e.read().decode(errors="replace")[:300]
                errors.append(f"{model} HTTP {e.code}: {detail}")
                print("  ", errors[-1])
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
                problems = verify(summary, facts)
                if not problems:
                    print(f"   {model} {attempt}번째 시도에서 검증 통과")
                    return {"headline": summary["headline"].strip(), "points": [p.strip() for p in summary["points"]]}, model, attempt
            errors.append(f"{model} 검증 실패: " + "; ".join(problems))
            print(f"   {attempt}번째 시도 검증 실패 → {problems}")
            messages = base + [{"role": "assistant", "content": raw},
                               {"role": "user", "content": "다음 문제가 있다. 규칙을 지켜 JSON 으로 다시 써라:\n- " + "\n- ".join(problems)}]
    raise RuntimeError(" | ".join(errors[-4:]) or "알 수 없는 오류")


# ------------------------------------------------------------------ 4. 실행
def main() -> int:
    token = os.environ.get("GITHUB_TOKEN") or os.environ.get("GH_MODELS_TOKEN")
    models = [m.strip() for m in os.environ.get("MODELS", "").split(",") if m.strip()] or DEFAULT_MODELS

    market = json.loads(MARKET_PATH.read_text(encoding="utf-8"))
    universe = json.loads(UNIVERSE_PATH.read_text(encoding="utf-8"))
    facts = build_facts(market, universe)
    prev = json.loads(OUTPUT_PATH.read_text(encoding="utf-8")) if OUTPUT_PATH.exists() else {}

    if "--facts" in sys.argv:  # 디버그: AI 에 보낼 재료만 출력
        print(json.dumps(facts, ensure_ascii=False, indent=1))
        return 0

    try:
        if not token:
            raise RuntimeError("GITHUB_TOKEN 이 없음 (워크플로 permissions 에 models: read 필요)")
        summary, model, attempts = summarize(facts, token, models)
    except Exception as e:
        out = dict(prev)
        out.update({"status": "stale" if prev.get("headline") else "failed",
                    "last_attempt_utc": now_utc(), "last_error": str(e)[:500]})
        OUTPUT_PATH.write_text(json.dumps(out, ensure_ascii=False, indent=1), encoding="utf-8")
        print("요약 실패:", e)
        return 1

    out = {
        "status": "ok",
        "generated_at_utc": now_utc(),
        "data_as_of_utc": facts["데이터기준시각"],
        "model": model,
        "attempts": attempts,
        "verified": True,
        "headline": summary["headline"],
        "points": summary["points"],
        "facts": facts,  # 요약에 쓴 원본 숫자 (대조용)
    }
    OUTPUT_PATH.write_text(json.dumps(out, ensure_ascii=False, indent=1), encoding="utf-8")
    print("저장:", OUTPUT_PATH, "|", summary["headline"])
    return 0


if __name__ == "__main__":
    sys.exit(main())
