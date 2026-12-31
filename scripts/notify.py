"""디스코드 알림, 채널 4개: 오류(작업 실패·데이터 오류) · 매매(AI 펀드 체결·스코어 업데이트) · 공시(SEC 8-K·공포탐욕 극단·매일 경제 일정 요약) · 포지션(선물·옵션).

DISCORD_WEBHOOK_URL 시크릿이 없으면 아무것도 하지 않는다. 이미 보낸 것은 data/notify_state.json 에 적어 다시 안 보낸다.
처음 실행 때는 기존 공시를 '이미 본 것'으로만 적고 보내지 않는다 (옛 공시 수십 개가 한꺼번에 오는 것 방지).
사용: python scripts/notify.py            → 데이터 변화 알림
      python scripts/notify.py --fail 이름 주소 → 워크플로 실패 알림
      python scripts/notify.py --test         → 연결 확인 메시지 + 데이터 변화 알림
"""

from __future__ import annotations

import json
import os
import sys
import urllib.request
from datetime import datetime, timezone
from pathlib import Path
from zoneinfo import ZoneInfo

DATA = Path(__file__).resolve().parent.parent / "data"
STATE = DATA / "notify_state.json"
SITE = "https://vx1224.github.io/nq-report/dashboard.html"
EXTREME = {"극단적 공포", "극단적 탐욕"}
MAX_SEC = 10  # 한 번에 보낼 공시 수 상한


def load(name: str):
    try:
        return json.loads((DATA / name).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None


def post(url: str, msg) -> None:
    """msg: 글(2000자 제한이라 나눠 보냄) 또는 embed 가 든 dict(그대로 한 번)."""
    bodies = [msg] if isinstance(msg, dict) else [{"content": msg[i:i + 1900]} for i in range(0, len(msg), 1900)]
    for body in bodies:
        req = urllib.request.Request(url, data=json.dumps(body).encode(),
                                     headers={"Content-Type": "application/json", "User-Agent": "nq-report-notify"})
        urllib.request.urlopen(req, timeout=20).read()


def perf_line(hf: dict) -> str:
    s = hf.get("summary") or {}
    perf = []
    if "nav" in s:
        perf.append(f"순자산 **${s['nav']:,.0f}**")
    if "return_pct" in s:
        perf.append(f"수익 **{s['return_pct']:+.2f}%** (QQQ {s.get('bench_return_pct', 0):+.2f}%)")
    if s.get("nav") and "cash" in s:
        perf.append(f"현금 {s['cash'] / s['nav'] * 100:.1f}%")
    return "펀드: " + " · ".join(perf) if perf else ""


def trade_msg(hf: dict, day: str) -> dict:
    """AI 펀드 리밸런스를 메시지 하나로(카드 아님): 제목(운용 현황 링크) · 매수 · 매도 · 펀드 성과."""
    trs = [tr for tr in hf["trades"] if tr["d"] == day]

    def block(side: str, label: str) -> str:
        xs = sorted((tr for tr in trs if tr["side"] == side), key=lambda tr: -tr["qty"] * tr["price"])
        total = sum(tr["qty"] * tr["price"] for tr in xs)
        lines, used = [f"{label} {len(xs)}건 · ${total:,.0f}**"], 0
        for i, tr in enumerate(xs):
            ln = f"`{tr['t']:<5}` {tr['qty']}주 × ${tr['price']:,.2f} = **${tr['qty'] * tr['price']:,.0f}**"
            if used + len(ln) > 800:  # 메시지 하나는 2000자 제한 → 매수·매도 각각 800자까지
                lines.append(f"…외 {len(xs) - i}건")
                break
            lines.append(ln)
            used += len(ln) + 1
        return "\n".join(lines if xs else lines + ["없음"])

    perf = perf_line(hf)
    parts = [f"**[AI 펀드 리밸런스 · {day}](<{SITE}#aiops>)**\n총 {len(trs)}건 체결 (그날 장 마감 가격)",
             block("buy", "🟢 **매수"), block("sell", "🔴 **매도")]
    if perf:
        parts.append(perf)
    return {"content": "\n\n".join(parts)}


def score_msg(hf: dict) -> str:
    """AI 펀드 스코어가 새로 올라왔을 때: 펀드 성과 · 다음 거래일 목표 비중(지금 비중) 상위 10개."""
    dec = hf["decision"]
    now = {p["t"]: p.get("weight_pct") or 0 for p in hf.get("positions") or []}
    ws = sorted((dec.get("final_weights") or {}).items(), key=lambda x: -abs(x[1]))
    lines = [f"`{t:<5}` **{w * 100:.1f}%** (지금 {now.get(t, 0):.1f}%)" for t, w in ws[:10]]
    if len(ws) > 10:
        lines.append(f"…외 {len(ws) - 10}종목")
    out = sorted(t for t in now if t not in dict(ws))
    if out:
        lines.append(f"전량 매도 예정: {', '.join(out)}")
    if dec.get("skipped"):
        lines.append(f"시간 초과로 판단 보류: {', '.join(x['t'] for x in dec['skipped'])}")
    parts = [f"**[AI 펀드 스코어 업데이트 · {dec['as_of']}](<{SITE}#aihf>)**", perf_line(hf),
             "**다음 거래일 목표 비중** (그날 장 마감 가격으로 체결)\n" + "\n".join(lines or ["전액 현금"])]
    return "\n\n".join(p for p in parts if p)


CAL_DAYS = 3  # 경제 일정 알림: 미국 날짜 기준 앞으로 며칠
WD = "월화수목금토일"


def cal_msg(cal: dict, now_kst: str | None = None) -> str | None:
    """미국 날짜 오늘~CAL_DAYS일 뒤 일정 중 아직 안 지난 것을 날짜별로 한 메시지에. 없으면 None (보내지 않음).
    오늘 실적(시간 없음)은 장 마감 뒤 발표일 수 있어 남기고, 시간이 있는 발표는 지났으면 뺀다."""
    from datetime import date, datetime, timedelta, timezone
    today = date.fromisoformat(cal["today_et"])
    end = (today + timedelta(days=CAL_DAYS)).isoformat()
    now_kst = now_kst or (datetime.now(timezone.utc) + timedelta(hours=9)).strftime("%Y-%m-%d %H:%M")
    evs = [e for e in cal.get("events") or []
           if today.isoformat() <= e["d"] <= end and not (e.get("kst") and e["kst"] < now_kst)]
    if not evs:
        return None
    lines = [f"**[경제 일정 · 앞으로 {CAL_DAYS}일](<{SITE}#calendar>)** (시간은 한국 시간)"]
    for d in sorted({e["d"] for e in evs}):
        dd = date.fromisoformat(d)
        lines.append(f"\n**{dd.month}/{dd.day}({WD[dd.weekday()]})** 미국 날짜{' · 오늘' if d == cal['today_et'] else ''}")
        day = sorted((e for e in evs if e["d"] == d), key=lambda e: (e["kind"] == "earnings", e.get("kst") or "", e["title"]))
        for e in day:
            when = f"`{e['kst'][5:].replace('-', '/')}`" if e.get("kst") else "`종일`" if e["kind"] == "holiday" else "`장 전·후`"
            star = "🔴" if e.get("imp") == 3 else "⚪"
            extra = f" · EPS 예상 {e['eps_est']}" if isinstance(e.get("eps_est"), (int, float)) else ""
            extra += " · 날짜 미확정" if e.get("tentative") else ""
            lines.append(f"{star} {when} **{e['title']}**{extra}")
    return "\n".join(lines)


POS_MK = {"nq": ("나스닥 100", "NQ"), "es": ("S&P 500", "ES"), "rty": ("러셀 2000", "RTY"), "ym": ("다우", "YM")}


def pos_day(p: dict) -> str | None:
    """마지막으로 받은 날짜(미국 동부). 선물 미결제약정이 비어도 옵션 요약은 보내야 해서 그 기록 날짜를 쓰지 않는다."""
    at = p.get("updated_at_utc")
    return at and datetime.strptime(at, "%Y-%m-%d %H:%M UTC").replace(tzinfo=timezone.utc).astimezone(ZoneInfo("America/New_York")).date().isoformat()


def pos_msg(p: dict) -> str:
    """선물·옵션 포지션 매일 요약: 지수마다 미결제약정 변화 · 풋콜 비율 · 콜과 풋이 가장 많은 가격(선물 환산)."""
    day = pos_day(p)
    parts = [f"**[선물·옵션 포지션 · {int(day[5:7])}/{int(day[8:])}](<{SITE}#positions>)**"]
    for k, (name, root) in POS_MK.items():
        m = p["markets"].get(k) or {}
        f, o, lines = m.get("fut"), m.get("opt"), [f"**{name}**"]
        if f:
            log = f["log"]
            old = f" ({int(log[-1][0][5:7])}/{int(log[-1][0][8:])}에 받은 값)" if log[-1][0] != day else ""  # 이번에 못 받아 이전 값을 유지한 것
            lines.append(f"미결제약정 **{f['oi']:,}**" + (old or (f" (지난 기록 대비 {f['oi'] - log[-2][1]:+,})" if len(log) > 1 else "")))
        if o:
            at = lambda w: f"**{root} {round(w[0] * o['ratio'] / 5) * 5:,}** ({(w[0] / o['spot'] - 1) * 100:+.1f}%)"
            lines += [f"풋콜 비율 **{o['put'] / o['call']:.2f}**", f"콜 최다 {at(o['call_wall'])} · 풋 최다 {at(o['put_wall'])}"]
        parts.append("\n".join(lines if len(lines) > 1 else lines + ["이번에 받지 못했어요"]))
    return "\n\n".join(parts)


def cot_msg(p: dict, day: str) -> str:
    """CFTC 주간 자료가 새로 나왔을 때: 투자자별 순포지션(지난주 대비)."""
    parts = [f"**[투자자별 선물 순포지션 · {int(day[5:7])}/{int(day[8:])} 기준](<{SITE}#positions>)** (괄호는 지난주 대비)"]
    for k, (name, _) in POS_MK.items():
        g = {x["k"]: x for x in ((p["markets"].get(k) or {}).get("cot") or {}).get("groups") or []}
        if g:
            parts.append(f"**{name}**\n" + "\n".join(f"{ko} **{g[x]['net']:+,}** ({g[x]['chg']:+,})" for x, ko in (("am", "자산운용사"), ("lev", "헤지펀드"), ("dealer", "딜러"))))
    return "\n\n".join(parts)


def cot_day(p: dict) -> str | None:
    return max((m["cot"]["d"] for m in (p.get("markets") or {}).values() if m.get("cot")), default=None)


def sec_msg(t: str, x: dict) -> str:
    return f"📄 **{t} 공시(8-K)** {x.get('ko') or x['t']}\n<{x['url']}> · <{SITE}#stock/{t}>"


def sec_items() -> list:
    news = load("news.json") or {}
    return [(t, x) for t, items in (news.get("tickers") or {}).items() for x in items if x.get("k") == "sec"]


def messages(state: dict) -> tuple[list[tuple[str, object]], dict]:
    """([(채널, 메시지)], 새 상태). 채널: news(공시·공포탐욕) · trade(AI 펀드 매매) · pos(선물·옵션 포지션) · alert(오류).
    데이터만 보고 판단하므로 네트워크 없이 시험할 수 있다."""
    out, new = [], dict(state)

    secs = sec_items()
    seen = set(state.get("sec_seen", []))
    if seen:  # 본 공시가 하나도 없으면 첫 수집 → 지난 공시를 한꺼번에 보내지 않고 기억만
        fresh = sorted([(t, x) for t, x in secs if x["url"] not in seen], key=lambda p: p[1].get("at", ""))
        for t, x in fresh[-MAX_SEC:]:
            out.append(("news", sec_msg(t, x)))
    new["sec_seen"] = sorted(seen | {x["url"] for _, x in secs})[-500:]

    hf = load("hedge_fund.json") or {}
    day = max((tr["d"] for tr in hf.get("trades") or []), default=None)
    if day and day != state.get("hf_trade_day"):
        if "hf_trade_day" in state:
            out.append(("trade", trade_msg(hf, day)))
        new["hf_trade_day"] = day
    scored = (hf.get("decision") or {}).get("as_of")
    if scored and scored != state.get("hf_score_day"):  # 같은 장 마감일을 다시 판단(재시도)한 것은 또 보내지 않음
        if "hf_score_day" in state:
            out.append(("trade", score_msg(hf)))
        new["hf_score_day"] = scored

    fg = (load("market_env.json") or {}).get("fear_greed") or {}
    label = fg.get("label")
    if label:
        if label in EXTREME and state.get("fg_label") not in (None, label):
            out.append(("news", f"{'😱' if '공포' in label else '🤑'} **공포·탐욕 지수 {fg['score']:.0f} — {label}** (전날 {fg.get('prev_close', '-')})\n<{SITE}#macro>"))
        new["fg_label"] = label

    cal = load("calendar.json") or {}
    if cal.get("today_et") and cal["today_et"] != state.get("cal_day"):  # 경제 일정이 새로 갱신될 때(하루 1번)
        msg = cal_msg(cal)
        if msg:
            out.append(("cal", msg))
        new["cal_day"] = cal["today_et"]

    pos = load("positions.json") or {}
    day = pos_day(pos)
    if day and day != state.get("pos_day"):  # 하루 1번 (금요일 오후에 한 번 더 받아도 다시 안 보냄)
        out.append(("pos", pos_msg(pos)))
        new["pos_day"] = day
    day = cot_day(pos)
    if day and day != state.get("cot_day"):  # CFTC 주간 자료가 새로 나온 때만
        out.append(("pos", cot_msg(pos, day)))
        new["cot_day"] = day

    # 데이터 상태 화면의 '오류'와 같은 기준. 작업은 성공했지만 안의 출처가 실패한 경우라 --fail 로는 안 잡힌다.
    errs = {}
    for k, v in ((load("calendar.json") or {}).get("sources") or {}).items():
        if not v.get("ok"):
            errs[f"경제 일정 · {k}"] = v.get("error") or "받기 실패"
    for name, f in (("AI 시장 요약", "ai_summary.json"), ("AI 펀드 스코어", "hedge_fund.json")):
        d = load(f)
        if d and d.get("status") not in (None, "ok"):
            errs[name] = d.get("last_error") or d["status"]
    bad = ((load("market_data.json") or {}).get("check") or {}).get("bad") or []
    if len(bad) >= 5:  # 한두 종목은 배당·분할로 다를 수 있다
        errs["시세 대조"] = f"야후의 다른 시세와 값이 다른 항목 {len(bad)}개: {', '.join(bad[:10])}"
    if pos.get("errors"):
        errs["선물·옵션 포지션"] = " / ".join(pos["errors"])
    me = load("market_env.json") or {}
    if "policy_range" in me and not me["policy_range"]:
        errs["시장환경점수"] = "기준금리 목표 범위를 받지 못함"
    for k in sorted(set(errs) - set(state.get("data_errs", []))):  # 새로 생긴 오류만, 고쳐졌다가 다시 나면 또 보냄
        out.append(("alert", f"⚠️ **데이터 오류: {k}** — {str(errs[k])[:300]}\n<{SITE}#status>"))
    new["data_errs"] = sorted(errs)
    return out, new


def self_check():
    global load
    real = load
    fake = {"news.json": {"tickers": {"NVDA": [{"k": "sec", "t": "8-K: x", "ko": "실적 발표", "url": "u1", "at": "2026-12-01"},
                                               {"k": "news", "t": "n", "url": "u0"}]}},
            "hedge_fund.json": {"trades": [{"d": "2026-12-15", "t": "TSM", "side": "buy", "qty": 10, "price": 317.57}],
                                "summary": {"return_pct": -0.97, "bench_return_pct": -4.26}},
            "market_env.json": {"fear_greed": {"score": 9.6, "label": "극단적 공포", "prev_close": 10.2}}}
    load = lambda n: fake.get(n)  # noqa: E731
    try:
        msgs, st = messages({})
        assert msgs == [] and st["sec_seen"] == ["u1"], msgs  # 첫 실행: 보내지 않고 기억만
        assert messages(st)[0] == []  # 변화 없음
        fake["news.json"]["tickers"]["NVDA"].append({"k": "sec", "t": "8-K: y", "url": "u2", "at": "2026-12-02"})
        fake["hedge_fund.json"]["trades"].append({"d": "2026-12-16", "t": "VRT", "side": "sell", "qty": 4, "price": 168.3})
        msgs, st2 = messages({**st, "fg_label": "공포"})
        assert [c for c, _ in msgs] == ["news", "trade", "news"], msgs
        assert "u2" in msgs[0][1] and "극단적 공포" in msgs[2][1], msgs
        txt = msgs[1][1]["content"]
        assert "리밸런스 · 2026-12-16" in txt and "`VRT  ` 4주" in txt and "매수 0건" in txt and "없음" in txt, txt
        big = {"trades": [{"d": "d", "t": f"T{i}", "side": s, "qty": 1000, "price": 1000.0} for i in range(60) for s in ("buy", "sell")]}
        assert len(trade_msg(big, "d")["content"]) < 2000  # 디스코드 2000자 제한
        assert messages(st2)[0] == []
        fake["hedge_fund.json"].update(decision={"as_of": "2026-12-17", "final_weights": {"NVDA": 0.2}, "skipped": [{"t": "BAC"}]},
                                       positions=[{"t": "TSM", "weight_pct": 9.5}])
        msgs, st2 = messages({**st2, "hf_score_day": "2026-12-16"})
        assert [c for c, _ in msgs] == ["trade"] and messages(st2)[0] == [], msgs  # 새 판단 1번만
        assert "**20.0%** (지금 0.0%)" in msgs[0][1] and "매도 예정: TSM" in msgs[0][1] and "보류: BAC" in msgs[0][1], msgs
        fake["calendar.json"] = {"sources": {"BLS": {"ok": True}, "실적(yfinance)": {"ok": False, "n": 0}}}
        msgs, st3 = messages(st2)
        assert len(msgs) == 1 and msgs[0][0] == "alert" and "경제 일정 · 실적(yfinance)" in msgs[0][1], msgs  # 새 오류 1번 알림
        assert messages(st3)[0] == []  # 같은 오류는 다시 안 보냄
        fake["calendar.json"]["sources"]["실적(yfinance)"]["ok"] = True
        assert messages(st3)[1]["data_errs"] == []  # 고쳐지면 기록에서 빠짐
        cal = {"today_et": "2026-12-17", "events": [
            {"d": "2026-12-17", "kind": "macro", "title": "지난 것", "imp": 3, "kst": "2026-12-17 22:30"},
            {"d": "2026-12-17", "kind": "earnings", "title": "오늘 실적", "imp": 2},
            {"d": "2026-12-18", "kind": "earnings", "title": "MU 실적 발표", "imp": 2, "eps_est": 4.2, "tentative": True},
            {"d": "2026-12-18", "kind": "macro", "title": "소비자물가(CPI)", "imp": 3, "kst": "2026-12-18 22:30"},
            {"d": "2026-12-18", "kind": "holiday", "title": "휴장", "imp": 2},
            {"d": "2026-12-25", "kind": "macro", "title": "너무 먼 것", "imp": 3, "kst": "2026-12-25 22:30"}]}
        fake["calendar.json"].update(cal)
        msgs, st4 = messages(st3)
        assert [c for c, _ in msgs] == ["cal"], msgs
        assert messages(st4)[0] == []  # 같은 날은 한 번만
        m = cal_msg(cal, now_kst="2026-12-18 07:00")
        assert "12/17(목)** 미국 날짜 · 오늘" in m and "오늘 실적" in m, m  # 오늘 실적(장 마감 뒤일 수 있음)은 남김
        assert "12/18(금)" in m and m.index("CPI") < m.index("MU") and "`12/18 22:30`" in m and "날짜 미확정" in m, m
        assert "지난 것" not in m and "너무 먼 것" not in m, m
        mk = {"fut": {"oi": 120, "log": [["2026-12-21", 100], ["2026-12-22", 120]]},
              "opt": {"spot": 100.0, "ratio": 41.0, "call": 10, "put": 15, "call_wall": [110.0, 5], "put_wall": [90.0, 6]},
              "cot": {"d": "2026-12-16", "groups": [{"k": x, "net": -5, "chg": 3} for x in ("am", "lev", "dealer")]}}
        fake["positions.json"] = {"updated_at_utc": "2026-12-22 13:31 UTC", "errors": [], "markets": {"nq": mk, "es": {"fut": None, "cot": None, "opt": None}}}
        msgs, st5 = messages(st4)
        assert [c for c, _ in msgs] == ["pos", "pos"] and messages(st5)[0] == [], msgs
        assert "**120** (지난 기록 대비 +20)" in msgs[0][1] and "NQ 4,510** (+10.0%)" in msgs[0][1] and "받지 못했어요" in msgs[0][1], msgs
        late = {**mk, "fut": {"oi": 90, "log": [["2026-12-20", 80], ["2026-12-21", 90]]}}
        assert "**90** (12/21에 받은 값)" in pos_msg({**fake["positions.json"], "markets": {"nq": mk, "es": late}})
        assert "12/16 기준" in msgs[1][1] and "헤지펀드 **-5** (+3)" in msgs[1][1], msgs
        fake["positions.json"]["updated_at_utc"] = "2026-12-22 21:20 UTC"
        assert messages(st5)[0] == []  # 같은 날 다시 받은 것은 안 보냄
        fake["positions.json"].update(updated_at_utc="2026-12-23 13:30 UTC", no_oi=["NQ"])
        msgs = messages(st5)[0]
        assert len(msgs) == 1 and "**120** (12/22에 받은 값)" in msgs[0][1] and "풋콜 비율" in msgs[0][1], msgs  # 주간 자료가 그대로면 매일 요약만. 미결제약정이 비어도 보낸다
        assert cal_msg({"today_et": "2026-12-20", "events": cal["events"]}) is None  # 일정 없으면 안 보냄
    finally:
        load = real


def main():
    url = os.environ.get("DISCORD_WEBHOOK_URL", "").strip()
    if len(sys.argv) > 1 and sys.argv[1] == "--fail":
        name, link = (sys.argv[2:] + ["", ""])[:2]
        if url:
            post(url, f"⚠️ **{name} 실패** — 데이터가 갱신되지 않았을 수 있어요.\n<{link}>")
        return
    # 채널별 웹훅. 전용 채널 시크릿이 없으면 기본 채널(오류 알림 채널)로 보낸다.
    urls = {"alert": url,
            "trade": os.environ.get("DISCORD_TRADES_WEBHOOK_URL", "").strip() or url,
            "news": os.environ.get("DISCORD_NEWS_WEBHOOK_URL", "").strip() or url}
    urls["cal"] = urls["news"] if urls["news"] != url else ""  # 매일 오는 일정 요약은 오류 채널로 보내지 않음
    urls["pos"] = os.environ.get("DISCORD_POSITIONS_WEBHOOK_URL", "").strip()  # 매일 오는 요약이라 전용 채널이 있을 때만
    if not any(urls.values()):
        print("DISCORD_WEBHOOK_URL 없음 → 알림 생략")
        return
    if "--test" in sys.argv:  # Run workflow: 따로 둔 채널마다 실제 모양의 최근 알림 1건 (기본 채널은 혼자일 때만)
        if url and urls["trade"] == url and urls["news"] == url:
            post(url, f"✅ **NQ 대시보드 알림 연결됨** — 공시·공포탐욕 극단·작업 실패를 여기로 보내요.\n<{SITE}>")
        hf = load("hedge_fund.json") or {}
        last = max((tr["d"] for tr in hf.get("trades") or []), default=None)
        if urls["trade"] != url and last:
            post(urls["trade"], trade_msg(hf, last))
        if urls["news"] != url:
            secs = sorted(sec_items(), key=lambda p: p[1].get("at", ""))
            post(urls["news"], sec_msg(*secs[-1]) if secs else "✅ **경제일정·공시 알림 연결됨** — 새 공시·공포탐욕 극단을 여기로 보내요.")
            cal = load("calendar.json") or {}
            msg = cal_msg(cal) if cal.get("today_et") else None
            post(urls["news"], msg or f"📅 앞으로 {CAL_DAYS}일 안에 경제 일정이 없어요. 일정이 있으면 매일 아침 여기로 정리해서 보내요.")
        pos = load("positions.json")
        if urls["pos"] and pos and (load("notify_state.json") or {}).get("pos_day") == pos_day(pos):  # 아직 안 보낸 것이면 아래에서 보낸다
            post(urls["pos"], pos_msg(pos))
    state = json.loads(STATE.read_text(encoding="utf-8")) if STATE.exists() else {}
    msgs, new = messages(state)
    for ch, m in msgs:
        if urls[ch]:
            post(urls[ch], m)
    if not urls["pos"]:  # 못 보낸 것은 기록하지 않는다 → 시크릿을 넣으면 그때 보낸다
        print("DISCORD_POSITIONS_WEBHOOK_URL 없음 → 포지션 알림 생략")
        new.pop("pos_day", None), new.pop("cot_day", None)
    STATE.write_text(json.dumps(new, ensure_ascii=False, indent=1), encoding="utf-8")  # 다 보낸 뒤에만 기록 → 실패하면 다음에 다시
    print(f"알림 {len(msgs)}건 보냄")


if __name__ == "__main__":
    if "--check" in sys.argv:
        self_check()
        print("self_check ok")
    else:
        main()
