"""다가오는 일정: 미국 주요 경제지표 발표, FOMC, 추적 종목 실적 발표일을 data/calendar.json 에 모은다.

출처 (하나가 실패해도 나머지는 저장하고, 실패는 sources 에 남겨 대시보드 '데이터 상태'에 보인다)
- 소비자물가(CPI)·생산자물가(PPI)·고용보고서·구인(JOLTS)·고용비용지수:
  FRED_API_KEY 시크릿이 있으면 FRED 공식 API(발표일 목록), 없으면 BLS 공식 일정(iCal).
  BLS 사이트는 자동 접근을 막는 경우가 있다(403). 그때는 막힌 채로 두고 '데이터 상태'에 사유를 보인다(우회하지 않는다).
- BEA 공식 일정(iCal): GDP, 개인소득·지출(PCE 물가)
- FOMC: 연준이 발표한 회의 일정(아래 FOMC_MEETINGS). 연준이 매년 다음 해 일정을 내면 손으로 갱신한다.
- 휴장일·조기 폐장: 뉴욕증권거래소 공식 표(아래 NYSE_CLOSED). 새 해가 나오면 손으로 추가한다.
- 실적 발표일: yfinance (대시보드 추적 종목 + AI 펀드 종목)
시각은 미국 동부 시간으로 받아 한국 시간으로도 적는다.
"""

from __future__ import annotations

import json
import os
import re
import time
import urllib.request
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from zoneinfo import ZoneInfo

ROOT = Path(__file__).resolve().parent.parent
OUT = ROOT / "data" / "calendar.json"
ET, KST = ZoneInfo("America/New_York"), ZoneInfo("Asia/Seoul")
PAST_DAYS, AHEAD_DAYS = 3, 60
UA = "econ-calendar-bot/1.0 (python-urllib; daily schedule check)"  # 브라우저인 척하지 않는다

BLS_ICS = "https://www.bls.gov/schedule/news_release/bls.ics"
BEA_PAGE = "https://www.bea.gov/news/schedule/icalendar"
BEA_ICS_GUESSES = ["https://www.bea.gov/news/schedule/ical", "https://www.bea.gov/news/schedule/icalendar.ics"]

# (제목에 들어 있는 말, 한국어 이름, 중요도 3=시장을 크게 움직임)
BLS_PICK = [("Consumer Price Index", "소비자물가(CPI)", 3), ("Employment Situation", "고용보고서(비농업 일자리·실업률)", 3),
            ("Producer Price Index", "생산자물가(PPI)", 2), ("Job Openings and Labor Turnover", "구인·이직(JOLTS)", 2),
            ("Employment Cost Index", "고용비용지수(ECI)", 2)]
BEA_PICK = [("Gross Domestic Product", "GDP", 3), ("GDP (", "GDP", 3), ("GDP,", "GDP", 3), ("Personal Income and Outlays", "개인소득·지출(PCE 물가)", 3)]
SKIP_WORDS = ("State", "County", "Metropolitan", "Puerto Rico", "Territor", "Industry")  # 지역·산업별 GDP 는 뺀다

# 연준 발표 기준 회의 일정 (둘째 날 오후 2시 ET 결정 발표). 2027년은 2026-11-12 수정 발표본.
# 2027-10-26~27 회의는 정책 전략 논의 전용이라 금리 결정이 없다.
FOMC_MEETINGS = [
    ("2026-12-08", "2026-12-09", True),
    ("2027-01-26", "2027-01-27", True), ("2027-03-16", "2027-03-17", True), ("2027-04-27", "2027-04-28", True),
    ("2027-06-08", "2027-06-09", True), ("2027-07-27", "2027-07-28", True), ("2027-09-14", "2027-09-15", True),
    ("2027-10-26", "2027-10-27", False), ("2027-11-16", "2027-11-17", True),
    ("2028-01-25", "2028-01-26", True),
]
FOMC_SOURCE = "https://www.federalreserve.gov/monetarypolicy/fomccalendars.htm"

# https://www.nyse.com/markets/hours-calendars (2027-01-01 확인, 2028년 1월 1일은 토요일이라 쉬지 않는다)
NYSE_CLOSED = {
    "2027-01-01": "새해 첫날", "2027-01-18": "마틴 루서 킹 데이", "2027-02-15": "대통령의 날", "2027-03-26": "성금요일",
    "2027-05-31": "메모리얼 데이", "2027-06-18": "준틴스 대체", "2027-07-05": "독립기념일 대체", "2027-09-06": "노동절",
    "2027-11-25": "추수감사절", "2027-12-24": "성탄절 대체",
    "2028-01-17": "마틴 루서 킹 데이", "2028-02-21": "대통령의 날", "2028-04-14": "성금요일", "2028-05-29": "메모리얼 데이",
    "2028-06-19": "준틴스", "2028-07-04": "독립기념일", "2028-09-04": "노동절", "2028-11-23": "추수감사절", "2028-12-25": "성탄절",
}
NYSE_EARLY = ["2027-11-26", "2028-07-03", "2028-11-24"]  # 동부 오후 1시 폐장

# 대시보드 추적 종목(update_market.py) + AI 펀드 종목
EARNINGS_TICKERS = ["NVDA", "MSFT", "AAPL", "AMZN", "META", "GOOGL", "TSLA", "AVGO", "AMD", "TSM", "MU", "INTC", "QCOM",
                    "ORCL", "CRM", "PLTR", "NFLX", "GEV", "VRT", "ETN", "BAC", "ANT", "SPCX"]


def fetch(url: str) -> str:
    req = urllib.request.Request(url, headers={"User-Agent": UA, "Accept": "text/calendar,text/html,*/*"})
    last = None
    for attempt in range(3):
        try:
            return urllib.request.urlopen(req, timeout=60).read().decode("utf-8", "replace")
        except Exception as exc:
            last = exc
            time.sleep(3 * (attempt + 1))
    raise RuntimeError(f"{url}: {last}")


def _zone(name: str | None):
    """iCal 의 TZID 가 'US-Eastern' 처럼 표준 이름이 아니면 미국 동부 시간으로 본다(BLS·BEA 는 모두 동부 시간)."""
    try:
        return ZoneInfo(name) if name else ET
    except Exception:
        return ET


def parse_ics(text: str) -> list[dict]:
    """VEVENT 의 DTSTART·SUMMARY 만 읽는다. 접힌 줄(다음 줄이 공백으로 시작)을 먼저 편다."""
    text = re.sub(r"\r?\n[ \t]", "", text)
    out = []
    for block in text.split("BEGIN:VEVENT")[1:]:
        ev = {}
        for line in block.splitlines():
            key, _, val = line.partition(":")
            name = key.split(";")[0].upper()
            if name in ("DTSTART", "SUMMARY"):
                ev[name] = (key, val.strip())
        if "DTSTART" in ev and "SUMMARY" in ev:
            key, val = ev["DTSTART"]
            tz = re.search(r"TZID=([^;:]+)", key)
            try:
                if len(val) == 8:  # 날짜만
                    when = datetime.strptime(val, "%Y%m%d").replace(tzinfo=ET)
                    has_time = False
                elif val.endswith("Z"):
                    when = datetime.strptime(val, "%Y%m%dT%H%M%SZ").replace(tzinfo=timezone.utc).astimezone(ET)
                    has_time = True
                else:
                    when = datetime.strptime(val[:15], "%Y%m%dT%H%M%S").replace(tzinfo=_zone(tz.group(1) if tz else None)).astimezone(ET)
                    has_time = True
            except Exception:
                continue
            out.append({"when": when, "has_time": has_time, "summary": ev["SUMMARY"][1].replace("\\,", ",")})
    return out


def pick(events: list[dict], rules, source: str) -> list[dict]:
    out = []
    for ev in events:
        if any(w.lower() in ev["summary"].lower() for w in SKIP_WORDS):
            continue
        for needle, name, imp in rules:
            if needle.lower() in ev["summary"].lower():
                out.append(event(ev["when"], ev["has_time"], "macro", name, imp, source=source, detail=ev["summary"]))
                break
    return out


def event(when_et: datetime, has_time: bool, kind: str, title: str, imp: int, **extra) -> dict:
    e = {"d": when_et.date().isoformat(), "kind": kind, "title": title, "imp": imp}
    if has_time:
        k = when_et.astimezone(KST)
        e["et"] = when_et.strftime("%H:%M")
        e["kst"] = k.strftime("%Y-%m-%d %H:%M")
    e.update({k: v for k, v in extra.items() if v is not None})
    return e


# FRED 발표(release) 번호 → (한국어 이름, 중요도). 발표 시각은 release_time().
FRED_RELEASES = {10: ("소비자물가(CPI)", 3), 50: ("고용보고서(비농업 일자리·실업률)", 3), 46: ("생산자물가(PPI)", 2),
                 192: ("구인·이직(JOLTS)", 2), 11: ("고용비용지수(ECI)", 2)}



def release_time(d: date, name: str) -> datetime:
    """BLS 발표 시각(동부): JOLTS 만 오전 10시, 나머지는 오전 8시 30분."""
    return datetime(d.year, d.month, d.day, *((10, 0) if "JOLTS" in name else (8, 30)), tzinfo=ET)


def fred_releases(key: str, lo: date, hi: date) -> list[dict]:
    out = []
    for rid, (name, imp) in FRED_RELEASES.items():
        # realtime_start/end 는 '자료 시점' 필터라 앞으로의 발표일이 잘린다. 기본값(올해 1월 1일~)으로 받고 날짜는 여기서 거른다
        url = (f"https://api.stlouisfed.org/fred/release/dates?release_id={rid}&api_key={key}&file_type=json"
               f"&include_release_dates_with_no_data=true&sort_order=desc&limit=60")
        try:
            rows = json.loads(fetch(url)).get("release_dates", [])
        except Exception as exc:  # 오류 메시지에 키가 섞이지 않게 번호만 남긴다
            raise RuntimeError(f"FRED release {rid}: {str(exc).replace(key, '***')[:120]}")
        ds = sorted(r["date"] for r in rows)
        print(f"[calendar] FRED {name}: {len(ds)}개 {ds[0] if ds else '-'} ~ {ds[-1] if ds else '-'}")
        for r in rows:
            if not lo.isoformat() <= r["date"] <= hi.isoformat():
                continue
            when = release_time(date.fromisoformat(r["date"]), name)
            out.append(event(when, True, "macro", name, imp, source="BLS", detail="FRED 발표 일정"))
        time.sleep(0.6)
    return out


# BLS 발표별 일정 페이지: 한 해 전체 발표일이 표로 있다 (FRED·iCal 은 바로 다음 한 번만 있는 경우가 많다)
BLS_PAGES = {"cpi": ("소비자물가(CPI)", 3), "empsit": ("고용보고서(비농업 일자리·실업률)", 3), "ppi": ("생산자물가(PPI)", 2),
             "jolts": ("구인·이직(JOLTS)", 2), "eci": ("고용비용지수(ECI)", 2)}
MONTHS = {m: i for i, m in enumerate(["jan", "feb", "mar", "apr", "may", "jun", "jul", "aug", "sep", "oct", "nov", "dec"], 1)}


def bls_pages(lo: date, hi: date) -> list[dict]:
    out = []
    for slug, (name, imp) in BLS_PAGES.items():
        html = fetch(f"https://www.bls.gov/schedule/news_release/{slug}.htm")
        # 표의 '발표일' 칸: "Feb. 11, 2027" 처럼 일(day)까지 있는 날짜만 (기준월 칸 "Jan 2027" 은 걸리지 않는다)
        # 표 칸(<td>) 안의 날짜만: 페이지 아래 '최종 수정일' 같은 날짜는 빼야 한다
        for mon, day, yr in re.findall(r"<td[^>]*>\s*(?:<[^>]+>\s*)*(Jan|Feb|Mar|Apr|May|Jun|Jul|Aug|Sep|Sept|Oct|Nov|Dec)[a-z]*\.?\s+(\d{1,2}),\s+(20\d\d)", html):
            try:
                d = date(int(yr), MONTHS[mon[:3].lower()], int(day))
            except ValueError:
                continue
            if lo <= d <= hi:
                out.append(event(release_time(d, name), True, "macro", name, imp, source="BLS",
                                 detail="BLS 발표 일정"))
        time.sleep(1)
    return out


def bls() -> list[dict]:
    """FRED(키가 있으면) 또는 iCal 로 가까운 발표일을, BLS 일정 페이지로 그 뒤 발표일을 채운다. 하나라도 되면 성공."""
    today = datetime.now(ET).date()
    lo, hi = today - timedelta(days=PAST_DAYS), today + timedelta(days=AHEAD_DAYS)
    key = os.environ.get("FRED_API_KEY", "").strip()
    out, errors = [], []
    try:
        out += fred_releases(key, lo, hi) if key else pick(parse_ics(fetch(BLS_ICS)), BLS_PICK, "BLS")
    except Exception as exc:
        errors.append(str(exc)[:150])
    try:
        out += bls_pages(lo, hi)
    except Exception as exc:
        errors.append(f"BLS 일정 페이지: {str(exc)[:150]}")
    if not out:
        raise RuntimeError(" / ".join(errors))
    if errors:
        print(f"[calendar] BLS 일부 실패: {' / '.join(errors)}")
    return out


def bea() -> list[dict]:
    urls = []
    try:  # 안내 페이지에 실제 .ics 주소가 있으면 그걸 쓴다
        page = fetch(BEA_PAGE)
        urls += [u if u.startswith("http") else "https://www.bea.gov" + u
                 for u in re.findall(r'href="([^"]+\.ics[^"]*)"', page) + re.findall(r'(webcal://[^"\s<]+)', page)]
    except Exception as exc:
        print(f"[calendar] BEA 안내 페이지 실패: {exc}")
    urls = [u.replace("webcal://", "https://") for u in urls] + BEA_ICS_GUESSES
    errors = []
    for u in dict.fromkeys(urls):
        try:
            text = fetch(u)
            if "BEGIN:VCALENDAR" in text:
                return pick(parse_ics(text), BEA_PICK, "BEA")
            errors.append(f"{u}: iCal 아님")
        except Exception as exc:
            errors.append(str(exc)[:120])
    raise RuntimeError(" / ".join(errors)[-300:])


def fomc() -> list[dict]:
    out = []
    for d1, d2, decision in FOMC_MEETINGS:
        when = datetime.fromisoformat(d2).replace(hour=14, tzinfo=ET)
        title = "FOMC 금리 결정" if decision else "FOMC 회의 (정책 전략 논의, 금리 결정 없음)"
        out.append(event(when, decision, "fomc", title, 3 if decision else 1, detail=f"{d1} ~ {d2}", source="연준"))
    return out


def holidays() -> list[dict]:
    day = lambda d, h=0: datetime.fromisoformat(d).replace(hour=h, tzinfo=ET)
    return ([event(day(d), False, "holiday", f"미국 증시 휴장 ({name})", 2, source="NYSE") for d, name in NYSE_CLOSED.items()]
            + [event(day(d, 13), True, "holiday", "미국 증시 조기 폐장", 2, source="NYSE") for d in NYSE_EARLY])


def earnings(today: date) -> tuple[list[dict], list[str]]:
    import yfinance as yf

    out, errors, empty = [], [], []
    for t in EARNINGS_TICKERS:
        try:
            tk = yf.Ticker(t)
            cal = tk.calendar or {}
            dates = cal.get("Earnings Date") or []
            if not dates:  # calendar 가 비면 다른 경로로 한 번 더 (2026-12-17 calendar 가 전 종목 빈 값을 준 적 있음)
                ed = tk.get_earnings_dates(limit=8)
                dates = sorted({x.date() for x in ed.index}) if ed is not None else []
                dates = [d for d in dates if d >= today][:1]
            dates = [d.date() if isinstance(d, datetime) else d for d in dates]
            if not dates:
                empty.append(t)
            future = sorted(d for d in dates if isinstance(d, date) and d >= today - timedelta(days=PAST_DAYS))
            if future:
                d = future[0]
                est = cal.get("Earnings Average")
                out.append({"d": d.isoformat(), "kind": "earnings", "title": f"{t} 실적 발표", "ticker": t, "imp": 2,
                            "tentative": len(dates) > 1,  # 날짜가 둘이면 회사가 아직 확정하지 않은 예상 구간
                            **({"eps_est": round(float(est), 2)} if est is not None else {})})
        except Exception as exc:
            errors.append(f"{t}: {str(exc)[:60]}")
        time.sleep(0.5)
    if empty:
        errors.append(f"날짜 없음 {len(empty)}종목 ({', '.join(empty[:5])}…)")
    return out, errors


def next_earnings(today: date) -> dict[str, list]:
    """{화면 티커: [다음 실적일, 예상일이면 1]}. 종목 목록 전체를 야후 스크리너 몇 번으로 받는다(종목마다 부르지 않음)."""
    from yahoo import screen

    stocks = json.loads((OUT.parent / "universe.json").read_text(encoding="utf-8"))["stocks"]
    want = {(s.get("yf") or s["s"]).replace(".", "-"): s["s"] for s in stocks}
    # 목록 기준은 500억 달러지만 주가가 빠진 종목도 잡히게 넉넉히
    out = {}
    for x in screen(25e9):
        days = sorted(datetime.fromtimestamp(x[k], ET).date() for k in ("earningsTimestampStart", "earningsTimestamp") if x.get(k))
        days = [d for d in days if d >= today]
        if x.get("symbol") in want and days:
            out[want[x["symbol"]]] = [days[0].isoformat(), int(bool(x.get("isEarningsDateEstimate")))]
    if len(out) < len(want) * 0.5:
        raise RuntimeError(f"{len(want)}종목 중 {len(out)}종목만 받음")
    return out


def main() -> int:
    now = datetime.now(timezone.utc)
    today = now.astimezone(ET).date()
    lo, hi = today - timedelta(days=PAST_DAYS), today + timedelta(days=AHEAD_DAYS)
    prev = json.loads(OUT.read_text(encoding="utf-8")) if OUT.exists() else {}
    events, sources = [], {}
    for name, fn in (("BLS", bls), ("BEA", bea), ("FOMC", fomc), ("NYSE", holidays)):
        try:
            evs = fn()
            events += evs
            # 출처가 공개한 마지막 날짜: 그 뒤 일정은 아직 비어 있을 수 있다
            sources[name] = {"ok": True, "n": len(evs), "until": max((e["d"] for e in evs), default=None)}
        except Exception as exc:
            print(f"[calendar] {name} 실패: {exc}")
            # 실패하면 지난번에 받은 같은 출처 일정을 그대로 쓴다(일정은 잘 안 바뀐다)
            kept = [e for e in prev.get("events", []) if e.get("source") == name and e["d"] >= lo.isoformat()]
            events += kept
            sources[name] = {"ok": False, "error": str(exc)[:300], "kept": len(kept)}
    try:
        evs, errs = earnings(today)
    except Exception as exc:
        evs, errs = [], [str(exc)]
    src = {"ok": bool(evs), "n": len(evs), **({"error": "; ".join(errs)[:300]} if errs else {})}
    if not evs:  # 하나도 못 받으면 지난번 실적 일정을 유지 (다른 출처와 같은 방식)
        evs = [e for e in prev.get("events", []) if e.get("kind") == "earnings" and e["d"] >= lo.isoformat()]
        src["kept"] = len(evs)
        print(f"[calendar] 실적 0건 → 지난번 {len(evs)}건 유지: {src.get('error', '')}")
    events += evs
    sources["실적(yfinance)"] = src
    try:
        nxt = next_earnings(today)
        sources["종목별 다음 실적일"] = {"ok": True, "n": len(nxt)}
    except Exception as exc:  # 못 받으면 지난번 값 중 아직 안 지난 것만
        nxt = {t: v for t, v in (prev.get("next_earnings") or {}).items() if v[0] >= today.isoformat()}
        sources["종목별 다음 실적일"] = {"ok": False, "error": str(exc)[:300], "kept": len(nxt)}
    future_fomc = [m for m in FOMC_MEETINGS if m[1] >= today.isoformat()]
    if len(future_fomc) <= 2:
        sources["FOMC"]["warning"] = "코드에 넣어 둔 FOMC 일정이 거의 끝났습니다. 연준의 다음 해 일정으로 FOMC_MEETINGS 를 갱신하세요."
    if sum(d > today.isoformat() for d in NYSE_CLOSED) <= 2:
        sources["NYSE"]["warning"] = "코드에 넣어 둔 휴장일이 거의 끝났습니다. 거래소의 다음 해 일정으로 NYSE_CLOSED 를 갱신하세요."
    events = [e for e in events if lo.isoformat() <= e["d"] <= hi.isoformat()]
    seen, uniq = set(), []
    for e in sorted(events, key=lambda e: (e["d"], e.get("et") or "99", -e["imp"], e["title"])):
        k = (e["d"], e["title"])
        if k not in seen:
            seen.add(k)
            uniq.append(e)
    out = {"updated_at_utc": now.strftime("%Y-%m-%d %H:%M UTC"), "today_et": today.isoformat(), "fomc_source": FOMC_SOURCE,
           "sources": sources, "events": uniq, "next_earnings": nxt}
    OUT.parent.mkdir(parents=True, exist_ok=True)
    OUT.write_text(json.dumps(out, ensure_ascii=False, indent=1), encoding="utf-8")
    print(f"[calendar] 일정 {len(uniq)}개 · " + " · ".join(f"{k} {'ok' if v['ok'] else '실패'}" for k, v in sources.items()))
    return 0 if any(v["ok"] for v in sources.values()) else 1


if __name__ == "__main__":
    raise SystemExit(main())
