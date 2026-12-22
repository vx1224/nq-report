"""종목 뉴스: 대시보드에서 따로 보는 종목(update_market.STOCK_TICKERS)의 최근 기사와 SEC 8-K 공시를 모은다.

기사: yfinance Ticker.news (제목·언론사·링크만 저장, 본문은 원문 링크로)
공시: SEC EDGAR submissions (8-K)
한국어 한 줄: 무료 LLM(llm.py 순서)이 있으면 새 기사 제목만 번역·요약. 없거나 실패해도 기사는 저장된다.
결과: data/news.json (종목별 최근 KEEP_DAYS일, 기사는 최대 MAX_PER개·공시는 전부). 실행: python scripts/update_news.py
"""

from __future__ import annotations

import json
import re
import sys
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path

import yfinance as yf

sys.path.insert(0, str(Path(__file__).resolve().parent))
import llm  # noqa: E402  (여러 무료 LLM 을 성능 순으로)
from update_13f import sec_json  # noqa: E402  (SEC User-Agent·속도 제한 포함)
from update_market import STOCK_TICKERS  # noqa: E402

ROOT = Path(__file__).resolve().parent.parent
OUT = ROOT / "data" / "news.json"
KEEP_DAYS, MAX_PER, MAX_KO, KO_ROUNDS = 14, 25, 80, 3  # 한 번에 80개씩, 실행마다 최대 3번 (미국장 시간엔 새 기사가 80개를 넘는다)

ITEM_KO = {"1.01": "중요 계약", "1.02": "계약 해지", "1.05": "사이버보안 사고", "2.01": "인수·매각 완료", "2.02": "실적 발표",
           "2.05": "구조조정", "2.06": "자산 손상", "3.01": "상장 관련", "5.02": "임원 변경", "5.03": "정관 변경",
           "5.07": "주총 결과", "7.01": "공정공시", "8.01": "기타 주요사항"}


def now_iso() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def parse_yf_item(it: dict) -> dict | None:
    """yfinance 뉴스 한 건 -> {k,t,src,url,at}. 새 형식(content 안)과 옛 형식 둘 다 받는다."""
    c = it.get("content") if isinstance(it.get("content"), dict) else None
    if c:
        url = (c.get("clickThroughUrl") or {}).get("url") or (c.get("canonicalUrl") or {}).get("url")
        title, src, at = c.get("title"), (c.get("provider") or {}).get("displayName"), c.get("pubDate")
    else:
        url, title, src = it.get("link"), it.get("title"), it.get("publisher")
        ts = it.get("providerPublishTime")
        at = datetime.fromtimestamp(ts, timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ") if ts else None
    if not (url and title and at):
        return None
    return {"k": "news", "t": str(title).strip(), "src": src or "", "url": url, "at": str(at)[:19] + "Z"}


def yf_news(t: str) -> list[dict]:
    try:
        return [x for x in (parse_yf_item(i) for i in (yf.Ticker(t).news or [])) if x]
    except Exception as exc:
        print(f"[news] {t} 기사 실패: {exc}")
        return []


def sec_8k(t: str, ciks: dict) -> list[dict]:
    cik = ciks.get(t.upper().replace("-", "."))
    if not cik:
        return []
    try:
        r = sec_json(f"https://data.sec.gov/submissions/CIK{cik:010d}.json")["filings"]["recent"]
    except Exception as exc:
        print(f"[news] {t} 공시 실패: {exc}")
        return []
    since = (datetime.now(timezone.utc) - timedelta(days=KEEP_DAYS)).strftime("%Y-%m-%d")
    out = []
    for form, d, acc, doc, items in zip(r["form"], r["filingDate"], r["accessionNumber"], r["primaryDocument"], r.get("items") or [""] * len(r["form"])):
        if form != "8-K" or d < since:
            continue
        labels = [ITEM_KO[i] for i in str(items).split(",") if i in ITEM_KO] or ["주요사항 보고"]
        out.append({"k": "sec", "t": "8-K: " + " · ".join(labels), "src": "SEC EDGAR",
                    "url": f"https://www.sec.gov/Archives/edgar/data/{cik}/{acc.replace('-', '')}/{doc}", "at": d + "T21:00:00Z"})
    return out


def korean_lines(titles: list[str]) -> dict[str, str]:
    """영어 제목 -> 한국어 한 줄. 키가 없거나 실패하면 빈 dict."""
    models = llm.chain()
    if not models or not titles:
        return {}
    prompt = ("다음 미국 주식 뉴스 제목들을 한국어 한 줄(30자 이내, 핵심만, 종목명은 한글 통용 표기)로 옮겨라. "
              'JSON 객체 {"0": "...", "1": "..."} 형식으로만 답하라.\n' + json.dumps(dict(enumerate(titles)), ensure_ascii=False))
    for model in models:
        try:
            text = llm.call(model, [{"role": "user", "content": prompt}], temperature=0.2, json_mode=True)
            data = json.loads(re.search(r"\{.*\}", text, re.S).group(0))
            return {titles[int(k)]: str(v).strip()[:60] for k, v in data.items() if str(k).isdigit() and int(k) < len(titles) and str(v).strip()}
        except Exception as exc:
            print(f"[news] {model} 실패: {str(exc)[:150]}")
    return {}


def merge(old: list[dict], new: list[dict], cutoff: str) -> list[dict]:
    """링크로 중복 제거(이미 있던 한국어 줄은 유지), 기간이 지난 것 버리고 최신순. 기사만 MAX_PER개로 자른다(공시가 기사에 밀려나지 않게)."""
    by = {x["url"]: x for x in old}
    for x in new:
        by[x["url"]] = {**x, **({"ko": by[x["url"]]["ko"]} if by.get(x["url"], {}).get("ko") else {})}
    items = sorted((x for x in by.values() if x["at"] >= cutoff), key=lambda x: x["at"], reverse=True)
    news = [x for x in items if x["k"] != "sec"][:MAX_PER]
    return [x for x in items if x["k"] == "sec" or x in news]


def self_check():
    new = {"content": {"title": "A", "pubDate": "2026-12-16T10:00:00Z", "provider": {"displayName": "Reuters"}, "canonicalUrl": {"url": "u1"}}}
    old = {"title": "B", "publisher": "CNBC", "link": "u2", "providerPublishTime": 1797400000}
    assert parse_yf_item(new)["src"] == "Reuters" and parse_yf_item(old)["url"] == "u2" and parse_yf_item({}) is None
    a = {"k": "news", "t": "A", "src": "", "url": "u", "at": "2026-12-16T00:00:00Z", "ko": "가"}
    m = merge([a, {**a, "url": "x", "at": "2000-01-01T00:00:00Z"}], [{**a, "ko": None, "t": "A2"}], "2026-12-01")
    assert len(m) == 1 and m[0]["ko"] == "가" and m[0]["t"] == "A2"
    many = [{**a, "url": f"n{i}", "at": "2026-12-18T00:00:00Z"} for i in range(MAX_PER + 5)]
    m = merge([], many + [{**a, "k": "sec", "url": "s", "at": "2026-12-09T21:00:00Z"}], "2026-12-01")
    assert len(m) == MAX_PER + 1 and m[-1]["k"] == "sec"  # 오래된 공시도 새 기사에 밀려나지 않는다


def main() -> int:
    self_check()
    prev = {}
    try:
        prev = json.loads(OUT.read_text(encoding="utf-8")).get("tickers", {})
    except (OSError, ValueError):
        pass
    try:
        ciks = {v["ticker"].upper(): int(v["cik_str"]) for v in sec_json("https://www.sec.gov/files/company_tickers.json").values()}
    except Exception as exc:
        print(f"[news] SEC 티커 목록 실패, 공시 없이 진행: {exc}")
        ciks = {}
    cutoff = (datetime.now(timezone.utc) - timedelta(days=KEEP_DAYS)).strftime("%Y-%m-%d")
    out, ok = {}, 0
    for t in STOCK_TICKERS:
        fresh = yf_news(t) + sec_8k(t, ciks)
        ok += bool(fresh)
        out[t] = merge(prev.get(t, []), fresh, cutoff)
        time.sleep(1)
    todo = list(dict.fromkeys(x["t"] for items in out.values() for x in items if x["k"] == "news" and not x.get("ko")))
    ko = {}
    for i in range(0, min(len(todo), MAX_KO * KO_ROUNDS), MAX_KO):
        got = korean_lines(todo[i:i + MAX_KO])
        if not got:  # 모든 모델이 막힌 것 → 나머지는 다음 실행에서
            break
        ko.update(got)
    for items in out.values():
        for x in items:
            if not x.get("ko") and x["t"] in ko:
                x["ko"] = ko[x["t"]]
    if not ok and prev:
        print("[news] 새로 받은 게 하나도 없어 이전 파일을 유지합니다.")
        return 1
    OUT.write_text(json.dumps({"updated_at_utc": now_iso(), "days": KEEP_DAYS, "tickers": out}, ensure_ascii=False, indent=1), encoding="utf-8")
    print(f"[news] {ok}/{len(STOCK_TICKERS)} 종목 갱신, 기사 {sum(map(len, out.values()))}건, 한국어 {len(ko)}건")
    return 0


if __name__ == "__main__":
    sys.exit(main())
