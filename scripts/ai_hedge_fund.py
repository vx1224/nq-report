"""AI 헤지펀드(aihf) 모의투자 펀드를 하루치 진행하고 대시보드용 JSON 을 만든다.

https://github.com/virattt/ai-hedge-fund (pip 패키지 aihf) 를 그대로 쓴다.
- 펀드 상태(원장)는 저장소의 aihf/paper/nq-ai/ 에 둔다. 워크플로가 매일 커밋하므로
  GitHub Actions 가 매번 새 컴퓨터에서 돌아도 이어서 진행된다.
- 아직 기록하지 않은 장 마감 세션을 오래된 것부터 하나씩 진행한다(최대 MAX_TICKS 개).
  매매 판단(에이전트 호출)은 mandate 의 rebalance 주기(주 1회)에만 일어난다.
- 결과를 data/hedge_fund.json 으로 정리한다. 실패해도 이전 결과는 남기고 last_error 만 적는다.

필요한 시크릿
- FINANCIAL_DATASETS_API_KEY : financialdatasets.ai 데이터 키 (주가·재무)
- GEMINI_API_KEY (또는 GOOGLE_API_KEY / ANTHROPIC_API_KEY / OPENAI_API_KEY 등) : 에이전트용 LLM 키
선택 변수: HF_UNIVERSE (예: "AAPL,MSFT,NVDA"), HEDGE_FUND_LLM_MODEL (예: gemini-3.8-flash)
"""

from __future__ import annotations

import json
import os
import sys
import traceback
from datetime import datetime, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
MANDATE_PATH = ROOT / "aihf" / "mandate.yaml"
PAPER_ROOT = ROOT / "aihf" / "paper"
FUND_NAME = "nq-ai"
OUTPUT_PATH = ROOT / "data" / "hedge_fund.json"
DEFAULT_UNIVERSE = "AAPL,MSFT,NVDA,AMZN,GOOGL,META,AVGO,TSLA"
MAX_TICKS = 10           # 한 번 실행에 따라잡는 최대 세션 수 (밀린 날 복구용)
NAV_HISTORY_LIMIT = 400  # JSON 에 남길 NAV 기록 수
REASONING_LIMIT = 1200   # 에이전트 근거 글자 수 제한 (JSON 크기 관리)


def now_utc() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%S UTC")


def prepare_env() -> None:
    # 대시보드의 다른 워크플로가 쓰는 GEMINI_API_KEY 를 aihf 가 읽는 이름으로 넘겨준다.
    if os.environ.get("GEMINI_API_KEY") and not os.environ.get("GOOGLE_API_KEY"):
        os.environ["GOOGLE_API_KEY"] = os.environ["GEMINI_API_KEY"]
    if not os.environ.get("HEDGE_FUND_LLM_MODEL"):
        if os.environ.get("GOOGLE_API_KEY") and not os.environ.get("ANTHROPIC_API_KEY"):
            os.environ["HEDGE_FUND_LLM_MODEL"] = "gemini-3.8-flash"
    for k in [k for k, v in os.environ.items() if k.endswith("_API_KEY") and not v.strip()]:
        del os.environ[k]  # 비어 있는 시크릿은 없는 것으로 친다


def check_keys() -> str | None:
    from hedge_fund.data import has_data_credential
    from hedge_fund.llm.registry import env_var_for, provider_for
    from hedge_fund.llm.client import DEFAULT_MODEL

    if not has_data_credential():
        return "FINANCIAL_DATASETS_API_KEY 시크릿이 없습니다."
    model = os.environ.get("HEDGE_FUND_LLM_MODEL") or DEFAULT_MODEL
    provider = provider_for(model)
    env_var = env_var_for(provider) if provider else None
    if env_var and not os.environ.get(env_var):
        return f"LLM 모델 {model} 에 필요한 {env_var} 시크릿이 없습니다."
    return None


def ensure_fund() -> Path:
    from hedge_fund.fund import load_spec, normalize_universe
    from hedge_fund.paper import deploy

    directory = PAPER_ROOT / FUND_NAME
    if (directory / "fund.yaml").exists():
        return directory
    universe = normalize_universe((os.environ.get("HF_UNIVERSE") or DEFAULT_UNIVERSE).replace(",", " ").split())
    spec = load_spec(str(MANDATE_PATH))
    PAPER_ROOT.mkdir(parents=True, exist_ok=True)
    print(f"[hedge_fund] deploying {FUND_NAME}: {spec.name} over {', '.join(universe)}")
    return deploy(FUND_NAME, spec, universe, root=PAPER_ROOT)


def advance(directory: Path) -> int:
    from hedge_fund.data import CachedDataClient, FDClient
    from hedge_fund.paper import NothingDue, tick

    done = 0
    with FDClient() as raw:
        fd = CachedDataClient(raw)
        for _ in range(MAX_TICKS):
            try:
                record = tick(directory, fd)
            except NothingDue as exc:
                print(f"[hedge_fund] nothing due: {exc}")
                break
            done += 1
            note = "decision" if record.decision is not None else "mark"
            print(f"[hedge_fund] session {record.session}  NAV ${record.nav:,.2f}  ({note})")
    return done


def _r(v, n=4):
    return None if v is None else round(float(v), n)


def export(directory: Path, previous: dict | None, error: str | None) -> dict:
    from hedge_fund.paper import Ledger, load_deployed

    deployed = load_deployed(directory)
    spec = deployed.spec
    ledger = Ledger(directory)
    records = ledger.records()
    capital = float(spec.capital)

    out: dict = {
        "updated_at_utc": now_utc(),
        "status": "ok" if error is None else "error",
        "last_error": error,
        "fund": deployed.name,
        "mandate": {
            "name": spec.name,
            "rebalance": spec.rebalance,
            "benchmark": spec.benchmark,
            "capital": capital,
            "strategies": [
                {"name": s.name, "weight": _r(s.weight), "mode": s.blend.mode,
                 "models": [m.name for m in s.models]}
                for s in spec.strategies
            ],
        },
        "universe": list(deployed.universe),
        "created": deployed.created,
        "halted": ledger.halted(),
    }
    if error and previous and previous.get("last_success_utc"):
        out["last_success_utc"] = previous["last_success_utc"]
    elif error is None:
        out["last_success_utc"] = out["updated_at_utc"]

    if not records:
        out.update(sessions=0, nav_history=[], positions=[], decision=None, trades=[], summary=None)
        return out

    first, latest = records[0], records[-1]
    out["llm_model"] = next((r.llm_model for r in reversed(records) if r.llm_model), None)
    out["sessions"] = len(records)
    out["nav_history"] = [
        {"d": r.session[:10], "nav": round(r.nav, 2), "bench": round(r.benchmark_close, 4)}
        for r in records[-NAV_HISTORY_LIMIT:]
    ]
    bench_ret = (latest.benchmark_close / first.benchmark_close - 1) if first.benchmark_close else None
    out["summary"] = {
        "session": latest.session,
        "nav": round(latest.nav, 2),
        "cash": round(latest.cash, 2),
        "return_pct": _r((latest.nav / capital - 1) * 100, 3),
        "bench_return_pct": _r(bench_ret * 100, 3) if bench_ret is not None else None,
        "since": first.session,
    }
    out["positions"] = sorted(
        [
            {"t": t, "shares": sh, "mark": _r(latest.marks.get(t), 2),
             "value": round(sh * latest.marks.get(t, 0.0), 2),
             "weight_pct": _r(sh * latest.marks.get(t, 0.0) / latest.nav * 100, 2) if latest.nav else None}
            for t, sh in latest.positions.items() if sh
        ],
        key=lambda p: -abs(p["value"]),
    )

    # 가장 최근 매매 판단: 에이전트별·종목별 신호와 근거
    last = next((r for r in reversed(records) if r.decision is not None), None)
    if last is None:
        out["decision"] = None
    else:
        d = last.decision
        signals = []
        for s in d.strategies:
            for sig in s.signals:
                md = sig.metadata or {}
                reasoning = (sig.reasoning or "").strip()
                signals.append({
                    "strategy": s.name, "agent": sig.model_name, "t": sig.ticker,
                    "value": _r(sig.value, 3),
                    "signal": md.get("signal") or ("bullish" if sig.value > 0.05 else "bearish" if sig.value < -0.05 else "neutral"),
                    "confidence": _r(md.get("confidence"), 1),
                    "abstained": bool(md.get("abstained")),
                    "reasoning": reasoning[:REASONING_LIMIT] + ("…" if len(reasoning) > REASONING_LIMIT else ""),
                })
        out["decision"] = {
            "as_of": d.as_of,
            "final_weights": {t: _r(w) for t, w in sorted(d.final_weights.items(), key=lambda x: -abs(x[1]))},
            "target_weights": {t: _r(w) for t, w in d.target_weights.items()},
            "convictions": {s.name: {t: _r(c, 3) for t, c in s.convictions.items()} for s in d.strategies},
            "skipped": [{"t": k.ticker, "reason": k.reason} for k in d.skipped],
            "clamps": [c.model_dump(mode="json") for c in d.clamps],
            "stopped_out": d.is_stopped_out,
            "signals": signals,
        }

    trades = []
    for r in reversed(records):
        if r.executed is None:
            continue
        for f in r.executed.fills:
            trades.append({"d": r.session[:10], "t": f.ticker, "side": f.side, "qty": f.quantity, "price": round(f.price, 2)})
        if len(trades) >= 60:
            break
    out["trades"] = trades[:60]
    return out


def write(payload: dict) -> None:
    OUTPUT_PATH.parent.mkdir(parents=True, exist_ok=True)
    OUTPUT_PATH.write_text(json.dumps(payload, ensure_ascii=False, indent=1), encoding="utf-8")
    print(f"[hedge_fund] wrote {OUTPUT_PATH.relative_to(ROOT)}")


def main() -> int:
    previous = None
    if OUTPUT_PATH.exists():
        try:
            previous = json.loads(OUTPUT_PATH.read_text(encoding="utf-8"))
        except ValueError:
            previous = None

    prepare_env()
    error = None
    directory = PAPER_ROOT / FUND_NAME
    try:
        error = check_keys()
        if error is None:
            directory = ensure_fund()
            advance(directory)
    except Exception as exc:  # 실패해도 대시보드에 이유를 남긴다
        traceback.print_exc()
        error = f"{type(exc).__name__}: {exc}"[:400]

    if (directory / "fund.yaml").exists():
        payload = export(directory, previous, error)
    else:
        payload = dict(previous or {})
        payload.update(updated_at_utc=now_utc(), status="error", last_error=error)
    write(payload)
    if error:
        print(f"[hedge_fund] error: {error}", file=sys.stderr)
    return 1 if error else 0


if __name__ == "__main__":
    sys.exit(main())
