"""디스코드 알림: 새 SEC 8-K 공시, AI 펀드 매매, 공포·탐욕 극단 진입, 워크플로 실패.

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
from pathlib import Path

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


def post(url: str, text: str) -> None:
    for i in range(0, len(text), 1900):  # 디스코드 메시지는 2000자 제한
        req = urllib.request.Request(url, data=json.dumps({"content": text[i:i + 1900]}).encode(),
                                     headers={"Content-Type": "application/json", "User-Agent": "nq-report-notify"})
        urllib.request.urlopen(req, timeout=20).read()


def messages(state: dict) -> tuple[list[str], dict]:
    """(보낼 메시지들, 새 상태). 데이터만 보고 판단하므로 네트워크 없이 시험할 수 있다."""
    out, new = [], dict(state)

    news = load("news.json") or {}
    secs = [(t, x) for t, items in (news.get("tickers") or {}).items() for x in items if x.get("k") == "sec"]
    seen = set(state.get("sec_seen", []))
    if "sec_seen" in state:
        fresh = sorted([(t, x) for t, x in secs if x["url"] not in seen], key=lambda p: p[1].get("at", ""))
        for t, x in fresh[-MAX_SEC:]:
            out.append(f"📄 **{t} 공시(8-K)** {x.get('ko') or x['t']}\n<{x['url']}> · <{SITE}#stock/{t}>")
    new["sec_seen"] = sorted(seen | {x["url"] for _, x in secs})[-500:]

    hf = load("hedge_fund.json") or {}
    day = max((tr["d"] for tr in hf.get("trades") or []), default=None)
    if day and day != state.get("hf_trade_day"):
        if "hf_trade_day" in state:
            trs = [tr for tr in hf["trades"] if tr["d"] == day]
            lines = [f"{'매수' if tr['side'] == 'buy' else '매도'} {tr['t']} {tr['qty']}주 @ ${tr['price']:,.2f}" for tr in trs]
            s = hf.get("summary") or {}
            tail = f"\n펀드 {s['return_pct']:+.2f}% (QQQ {s['bench_return_pct']:+.2f}%)" if "return_pct" in s else ""
            out.append(f"🤖 **AI 펀드 리밸런스 {day}** ({len(trs)}건)\n" + "\n".join(lines[:25]) + tail + f"\n<{SITE}#aihf>")
        new["hf_trade_day"] = day

    fg = (load("market_env.json") or {}).get("fear_greed") or {}
    label = fg.get("label")
    if label:
        if label in EXTREME and state.get("fg_label") not in (None, label):
            out.append(f"{'😱' if '공포' in label else '🤑'} **공포·탐욕 지수 {fg['score']:.0f} — {label}** (전날 {fg.get('prev_close', '-')})\n<{SITE}#macro>")
        new["fg_label"] = label

    # 데이터 상태 화면의 '오류'와 같은 기준. 작업은 성공했지만 안의 출처가 실패한 경우라 --fail 로는 안 잡힌다.
    errs = {}
    for k, v in ((load("calendar.json") or {}).get("sources") or {}).items():
        if not v.get("ok"):
            errs[f"경제 일정 · {k}"] = v.get("error") or "받기 실패"
    for name, f in (("AI 시장 요약", "ai_summary.json"), ("AI 펀드 스코어", "hedge_fund.json")):
        d = load(f)
        if d and d.get("status") not in (None, "ok"):
            errs[name] = d.get("last_error") or d["status"]
    me = load("market_env.json") or {}
    if "policy_range" in me and not me["policy_range"]:
        errs["시장환경점수"] = "기준금리 목표 범위를 받지 못함"
    for k in sorted(set(errs) - set(state.get("data_errs", []))):  # 새로 생긴 오류만, 고쳐졌다가 다시 나면 또 보냄
        out.append(f"⚠️ **데이터 오류: {k}** — {str(errs[k])[:300]}\n<{SITE}#status>")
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
        assert len(msgs) == 3 and "u2" in msgs[0] and "매도 VRT" in msgs[1] and "극단적 공포" in msgs[2], msgs
        assert messages(st2)[0] == []
        fake["calendar.json"] = {"sources": {"BLS": {"ok": True}, "실적(yfinance)": {"ok": False, "n": 0}}}
        msgs, st3 = messages(st2)
        assert len(msgs) == 1 and "경제 일정 · 실적(yfinance)" in msgs[0], msgs  # 새 오류 1번 알림
        assert messages(st3)[0] == []  # 같은 오류는 다시 안 보냄
        fake["calendar.json"]["sources"]["실적(yfinance)"]["ok"] = True
        assert messages(st3)[1]["data_errs"] == []  # 고쳐지면 기록에서 빠짐
    finally:
        load = real


def main():
    url = os.environ.get("DISCORD_WEBHOOK_URL", "").strip()
    if len(sys.argv) > 1 and sys.argv[1] == "--fail":
        name, link = (sys.argv[2:] + ["", ""])[:2]
        if url:
            post(url, f"⚠️ **{name} 실패** — 데이터가 갱신되지 않았을 수 있어요.\n<{link}>")
        return
    if not url:
        print("DISCORD_WEBHOOK_URL 없음 → 알림 생략")
        return
    if "--test" in sys.argv:  # Actions 에서 수동 실행(Run workflow) 하면 연결 확인용 한 줄
        post(url, f"✅ **NQ 대시보드 알림 연결됨** — 공시·펀드 매매·공포탐욕 극단·작업 실패를 여기로 보내요.\n<{SITE}>")
    state = json.loads(STATE.read_text(encoding="utf-8")) if STATE.exists() else {}
    msgs, new = messages(state)
    for m in msgs:
        post(url, m)
    STATE.write_text(json.dumps(new, ensure_ascii=False, indent=1), encoding="utf-8")  # 다 보낸 뒤에만 기록 → 실패하면 다음에 다시
    print(f"알림 {len(msgs)}건 보냄")


if __name__ == "__main__":
    if "--check" in sys.argv:
        self_check()
        print("self_check ok")
    else:
        main()
