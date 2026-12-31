import json
import pickle
import sys
import tempfile
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path
from zoneinfo import ZoneInfo
import pandas as pd
import yfinance as yf
from yfinance.data import YfData

OUTPUT_PATH = Path("data/market_data.json")
UNIVERSE_PATH = Path("data/universe.json")  # scripts/build_universe.py 가 만든 종목 목록
HIST_PATH = Path(tempfile.gettempdir()) / "nq_hist.pkl"  # 같은 작업 안에서 10분 뒤 다시 돌 때 쓰는 종가 기록
HIST_MAX_AGE = 55 * 60  # 초. 이보다 오래되면 일봉을 전부 다시 받는다

INDEX_TICKERS = {
    "sp500_spot": "^GSPC",
    "sp500_futures": "ES=F",
    "nasdaq_spot": "^IXIC",
    "nasdaq_futures": "NQ=F",
    "qqq": "QQQ",
    "ndx_spot": "^NDX",
    "vix": "^VIX",
    "us10y": "^TNX",
    "usdkrw": "KRW=X",
}

STOCK_TICKERS = [
    "NVDA", "MSFT", "AAPL", "AMZN", "META", "SPCX", "INTC", "ANT", "ORCL",
    "GOOGL", "TSLA", "AVGO", "PLTR", "TSM", "GEV", "NFLX", "MU", "BAC",
]


def get_us_market_session(now_utc: datetime | None = None) -> str:
    now_et = (now_utc or datetime.now(timezone.utc)).astimezone(ZoneInfo("America/New_York"))
    if now_et.weekday() >= 5:
        return "closed"
    mins = now_et.hour * 60 + now_et.minute
    if 4 * 60 <= mins < 9 * 60 + 30:
        return "premarket"
    if 9 * 60 + 30 <= mins < 16 * 60:
        return "regular"
    if 16 * 60 <= mins < 20 * 60:
        return "afterhours"
    return "closed"


DUE = [("positions.yml", 8, 30), ("market-env.yml", 16, 45)]  # update-market.yml 이 직접 시작하는 작업(미국 동부 시각)


def plan(now_utc: datetime | None = None) -> str:
    """update-market.yml 용: '다음 갱신까지 쉴 초(0이면 끝) 시작돼 있어야 할작업=예정시각(UTC) …'"""
    now = (now_utc or datetime.now(timezone.utc)).astimezone(ZoneInfo("America/New_York"))
    at = lambda h, m=0, days=0: (now + timedelta(days=days)).replace(hour=h, minute=m, second=0, microsecond=0)
    due = [f"{wf}={at(h, m).astimezone(timezone.utc):%Y-%m-%dT%H:%M:%SZ}" for wf, h, m in DUE if now.weekday() < 5 and now >= at(h, m)]
    if now.weekday() < 5 and at(4) <= now < at(16, 45):
        wait = 600 - int(now.timestamp()) % 600
    else:  # 프리마켓 8시간 전부터는 열릴 때까지 기다린다. shortcut: 휴장일도 평일처럼 돈다
        opens = at(4, days=now.hour >= 4)
        wait = int((opens - now).total_seconds()) + 1
        wait = wait if opens.weekday() < 5 and wait <= 8 * 3600 else 0
    return " ".join([str(wait), *due])


def calc_rsi(close_series, period: int = 14):
    """트레이딩뷰 등 차트 프로그램과 같은 와일더 방식 RSI."""
    if close_series is None or len(close_series) < period + 1:
        return None
    delta = close_series.diff()
    gain = delta.where(delta > 0, 0.0).ewm(alpha=1 / period, adjust=False).mean()
    loss = (-delta.where(delta < 0, 0.0)).ewm(alpha=1 / period, adjust=False).mean()
    last_loss = loss.iloc[-1]
    if last_loss is None or last_loss == 0:
        return 100.0 if gain.iloc[-1] > 0 else 50.0  # 하락일이 없으면 RSI 100 (오르기만 함)
    rs = gain.iloc[-1] / last_loss
    return round(float(100 - (100 / (1 + rs))), 2)


def batch_quotes(symbols: list) -> dict:
    """야후 묶음 시세. 150종목이 요청 1번이라 10분마다 받아도 부담이 작다. {야후 티커: 시세}
    shortcut: yfinance 내부 함수를 쓴다, 막히거나 바뀌면 빈 값이 되고 일봉으로 계산한다."""
    out = {}
    try:
        for _ in range(3):  # 가끔 한두 종목(특히 KRW=X)의 값을 비워서 준다 → 빠진 것만 다시
            for i in range(0, len(symbols), 150):
                got = YfData().get_raw_json("https://query1.finance.yahoo.com/v7/finance/quote", params={"symbols": ",".join(symbols[i:i + 150]), "formatted": "false"})
                out.update({r["symbol"]: r for r in got["quoteResponse"]["result"] if r.get("regularMarketPrice")})
            symbols = [x for x in symbols if x not in out]
            if not symbols:
                break
            time.sleep(2)
    except Exception as exc:
        print(f"묶음 시세 실패: {exc}")
    return out


def with_quote(close, r: dict | None):
    """받아 둔 종가의 마지막 날을 지금 시세로 바꾼다. 새 거래일이면 뒤에 붙인다."""
    price, at = (r or {}).get("regularMarketPrice"), (r or {}).get("regularMarketTime")
    if not price or not at:
        return close
    day = datetime.fromtimestamp(at, ZoneInfo(r.get("exchangeTimezoneName") or "America/New_York")).strftime("%Y-%m-%d")
    last = f"{close.index[-1]:%Y-%m-%d}"
    if day < last:
        return close
    return pd.concat([close.iloc[:-1] if day == last else close, pd.Series([float(price)], index=[pd.Timestamp(day, tz=close.index.tz)])])


def is_ex_dividend(price: float, chg: float, r: dict) -> bool:
    """배당락일인가: 야후가 전일 종가를 배당 1회분(연 배당의 1/1·1/2·1/4·1/12)만큼 낮춰 준다. 우리는 실제 종가를 쓴다.
    shortcut: 특별 배당은 연 배당에 없어 못 알아본다(그날 하루 '다름'으로 남음), 잦아지면 배당락일을 따로 받을 것."""
    prev, div = r.get("regularMarketPreviousClose"), r.get("dividendRate")
    return bool(prev and div) and any(abs((price / (1 + chg / 100) - prev) * n / div - 1) < 0.1 for n in (1, 2, 4, 12))


def cross_check(rows: list, raw: dict, session: str) -> dict:
    """일봉으로 계산한 (이름, 야후 티커, 가격, 등락률)을 야후 묶음 시세와 대조한다.
    등락률은 1%p 넘게 다를 때만, 배당락 때문이 아니면 센다."""
    tol, n, bad = 1.0 if session == "regular" else 0.1, 0, []  # 장중에는 두 번 받는 사이에도 값이 움직인다
    for name, sym, price, chg in rows:
        r = raw.get(sym) or {}
        p, c = r.get("regularMarketPrice"), r.get("regularMarketChangePercent")
        if not p or c is None or price is None:
            continue
        n += 1
        if abs(price / p - 1) * 100 > tol or (abs((chg or 0) - c) > 1 and not is_ex_dividend(price, chg or 0, r)):
            bad.append(name)
    return {"n": n, "bad": bad}


def fill_close(close, saved):
    """야후 일봉에 최근 거래일 종가가 비어 있으면 저장해 둔 종가 [[날짜, 값], ...]로 채운다. 안 채우면 등락률이 이틀치가 된다.
    shortcut: 빈 날 바로 다음 날 액면분할이 겹치면 분할 전 값이 들어간다, 그런 종목이 생기면 비율로 거를 것."""
    if not saved or len(close) < 2:
        return close
    have = [f"{x:%Y-%m-%d}" for x in close.index[-10:]]
    miss = [(d, p) for d, p in saved if d > have[0] and d not in have]
    if not miss:
        return close
    return pd.concat([close, pd.Series([p for _, p in miss], index=[pd.Timestamp(d, tz=close.index.tz) for d, _ in miss])]).sort_index()


def save_closes(old: dict, quotes: dict, session: str, now_et: datetime) -> dict:
    """장이 끝난 뒤 새로 받은 종가를 종목별로 최근 이틀치 [[날짜, 값], ...] 남긴다. quotes: 티커 → (날짜, 가격)"""
    if session not in ("closed", "afterhours"):  # 장중·프리마켓 값은 종가가 아니다
        return old
    today = f"{now_et:%Y-%m-%d}"
    return {**old, **{t: [list(x) for x in sorted({**dict(old.get(t) or []), d: p}.items())[-2:]] for t, (d, p) in quotes.items() if d and p and (d < today or (d == today and now_et.hour >= 16))}}


def fetch_quote(symbol: str, session: str = "regular", include_premarket: bool = False, saved=None, raw: dict | None = None, hist: dict | None = None) -> dict:
    hist, no_quote = {} if hist is None else hist, bool(raw) and symbol not in raw
    raw = (raw or {}).get(symbol) or {}
    if no_quote and (symbol in hist or "=" in symbol):  # 옛 종가로 계산하지 않고, 부른 쪽이 직전 값을 유지하게 한다
        return {"symbol": symbol, "session": session, "price": None, "change_pct": None}
    try:
        if symbol in hist:
            close = with_quote(hist[symbol], raw)
        else:
            df = yf.Ticker(symbol).history(period="6mo", interval="1d", auto_adjust=False)  # 배당 조정 종가로는 배당락일 등락률이 실제와 다르다
            if df is None or df.empty or "Close" not in df:
                return {"symbol": symbol, "session": session, "price": None, "change_pct": None}
            close = hist[symbol] = fill_close(df["Close"].dropna(), saved)
        if close.empty:
            return {"symbol": symbol, "session": session, "price": None, "change_pct": None}

        latest_price = round(float(close.iloc[-1]), 2)
        prev_price = float(close.iloc[-2]) if len(close) >= 2 else latest_price
        if "=" in symbol:  # 일봉의 전일 종가는 선물 만기 때 이전 월물 가격이고, 환율은 실제 마감과 몇 원씩 다르다
            prev_price = float(raw.get("regularMarketPreviousClose") or prev_price)
        change_pct = round((float(close.iloc[-1]) / prev_price - 1) * 100, 2) + 0.0 if prev_price else 0.0  # + 0.0: "-0.0" 방지

        ma20 = round(float(close.rolling(20).mean().iloc[-1]), 2) if len(close) >= 20 else None
        ma60 = round(float(close.rolling(60).mean().iloc[-1]), 2) if len(close) >= 60 else None
        ma120 = round(float(close.rolling(120).mean().iloc[-1]), 2) if len(close) >= 120 else None
        rsi14 = calc_rsi(close, 14)

        result = {
            "symbol": symbol,
            "session": session,
            "price": latest_price,
            "change_pct": change_pct,
            "ma20": ma20,
            "ma60": ma60,
            "ma120": ma120,
            "rsi14": rsi14,
        }
        if "=" not in symbol:  # 선물·환율은 거의 24시간 거래라 날짜로 비교하지 않는다
            result["d"] = f"{close.index[-1]:%Y-%m-%d}"

        if symbol in INDEX_TICKERS.values():
            result["spark"] = [round(float(x), 2) for x in close.iloc[-22:]]  # 지수 카드의 1개월 추세선

        if include_premarket and session == "premarket":
            if raw.get("preMarketPrice"):
                pre = float(raw["preMarketPrice"])
                result["premarket_price"] = result["price"] = round(pre, 2)
                result["premarket_change_pct"] = result["change_pct"] = round((pre / latest_price - 1) * 100, 2)

        return result
    except Exception as exc:
        return {"symbol": symbol, "session": session, "price": None, "change_pct": None, "error": str(exc)}


def load_universe_symbols():
    """[(화면 티커, 야후 티커)] — data/universe.json 이 없거나 깨져도 기존 수집은 계속된다."""
    try:
        data = json.loads(UNIVERSE_PATH.read_text(encoding="utf-8"))
        return [(s["s"], s.get("yf") or s["s"]) for s in data.get("stocks", []) if s.get("s")]
    except Exception as exc:
        print(f"universe.json 을 읽지 못했습니다: {exc}")
        return []


def _close_series(df, yf_symbol):
    cols = df.columns
    if getattr(cols, "nlevels", 1) > 1:
        # group_by="ticker" 일 때 (티커, 항목) 구조
        if yf_symbol in cols.get_level_values(0):
            return df[yf_symbol]["Close"].dropna()
        return df["Close"][yf_symbol].dropna()
    return df["Close"].dropna()


def quote_from_close(close) -> dict | None:
    if close is None or len(close) < 2:
        return None
    price = float(close.iloc[-1])
    prev = float(close.iloc[-2])
    if not price > 0:
        return None
    window = close.iloc[-252:]

    def ma(n):
        return round(float(close.rolling(n).mean().iloc[-1]), 2) if len(close) >= n else None

    def ret(n):
        """n 거래일 전 종가 대비 등락률(%). 데이터가 모자라면 None."""
        if len(close) <= n:
            return None
        base = float(close.iloc[-1 - n])
        return round((price - base) / base * 100, 2) if base > 0 else None

    def ytd():
        try:
            last_year = close.index[-1].year - 1
            prior = close[close.index.year == last_year]
            base = float(prior.iloc[-1]) if len(prior) else None
        except Exception:
            base = None
        return round((price - base) / base * 100, 2) if base and base > 0 else None

    first = float(window.iloc[0])
    return {
        "p": round(price, 2),
        "d": f"{close.index[-1]:%Y-%m-%d}",  # 이 종가의 거래일
        "chg": round((price - prev) / prev * 100, 2) if prev else 0.0,
        "n": len(close),  # 받은 거래일 수(최대 약 1년). 신규 상장 종목은 '상장 n거래일'로 표시
        "w1": ret(5),
        "m1": ret(21),
        "m3": ret(63),
        "m6": ret(126),
        "ytd": ytd(),
        "y1": round((price - first) / first * 100, 2) if len(window) >= 200 and first > 0 else None,
        "ma20": ma(20),
        "ma60": ma(60),
        "ma120": ma(120),
        "rsi": calc_rsi(close, 14),
        "hi": round(float(window.max()), 2),
        "lo": round(float(window.min()), 2),
    }


def fetch_universe_quotes(pairs, closes: dict, raw: dict, hist: dict, chunk: int = 100) -> dict:
    """종목 수백 개를 100개씩 묶어 한 번에 받는다(개별 호출보다 빠르고 요청이 적다)."""
    result = {s: quote_from_close(with_quote(hist[s], raw[y])) for s, y in pairs if s in hist and y in raw}
    todo = [x for x in pairs if x[0] not in hist]
    for i in range(0, len(todo), chunk):
        part = todo[i:i + chunk]
        try:
            df = yf.download(
                [y for _, y in part], period="1y", interval="1d", group_by="ticker",
                auto_adjust=False, progress=False, threads=True,
            )
        except Exception as exc:
            print(f"universe 묶음 {i // chunk + 1} 다운로드 실패: {exc}")
            continue
        for symbol, yf_symbol in part:
            try:
                close = fill_close(_close_series(df, yf_symbol), closes.get(symbol))
                quote = quote_from_close(close)
            except Exception:
                quote = None
            if quote:
                hist[symbol], result[symbol] = close, quote
    return {s: q for s, q in result.items() if q}


def load_hist() -> dict:
    """{"q": 지수·상단 종목 6개월, "u": 전 종목 1년}. 파일이 없거나 오래됐으면 빈 값(= 일봉을 전부 새로 받음)."""
    try:
        if time.time() - HIST_PATH.stat().st_mtime < HIST_MAX_AGE:
            return pickle.loads(HIST_PATH.read_bytes())
    except Exception:
        pass
    return {"q": {}, "u": {}}


def read_previous() -> dict:
    try:
        return json.loads(OUTPUT_PATH.read_text(encoding="utf-8"))
    except Exception:
        return {}


def is_older(q: dict, prev: dict | None) -> bool:
    """이미 가진 값보다 전 거래일 값인가. 야후는 미국 밤 8~9시쯤 당일 종가를 잠시 빼고 준다."""
    return (q.get("d") or "") < ((prev or {}).get("d") or "") and bool(q.get("d"))


def keep_previous(new: dict, old: dict) -> tuple[dict, list]:
    """가격을 못 받았거나 전 거래일로 되돌아간 항목은 이전 값으로 채운다. (채운 결과, 이전 값을 쓴 키 목록)"""
    kept = [k for k, q in new.items() if (old.get(k) or {}).get("price") is not None and (q.get("price") is None or is_older(q, old[k]))]
    return {k: old[k] if k in kept else q for k, q in new.items()}, kept


def dump_payload(payload: dict) -> str:
    """universe 는 종목당 한 줄로 써서 파일 크기와 git diff 를 작게 유지한다."""
    universe, closes = payload.pop("universe", {}), payload.pop("closes", {})
    head = json.dumps(payload, ensure_ascii=False, indent=2)[:-2]  # 끝의 "\n}" 제거
    rows = ",\n".join(
        f"    {json.dumps(sym)}: {json.dumps(q, separators=(',', ':'))}" for sym, q in universe.items()
    )
    return head + ',\n  "closes": ' + json.dumps(closes, separators=(",", ":")) + ',\n  "universe": {\n' + rows + "\n  }\n}\n"


def main():
    now_utc = datetime.now(timezone.utc)
    session = get_us_market_session(now_utc)

    previous = read_previous()
    closes = previous.get("closes") or {}  # 최근에 끝난 이틀의 종가
    pairs = load_universe_symbols()
    raw = batch_quotes(list(dict.fromkeys([*INDEX_TICKERS.values(), *STOCK_TICKERS, *(y for _, y in pairs)])))
    hist = load_hist() if raw else {"q": {}, "u": {}}
    full = not hist["q"]
    indices = {key: fetch_quote(sym, session=session, include_premarket=False, saved=closes.get(sym), raw=raw, hist=hist["q"]) for key, sym in INDEX_TICKERS.items()}
    stocks = {sym: fetch_quote(sym, session=session, include_premarket=True, saved=closes.get(sym), raw=raw, hist=hist["q"]) for sym in STOCK_TICKERS}
    fresh = {q["symbol"]: (q.get("d"), q.get("price")) for q in [*indices.values(), *stocks.values()]}  # 이전 값으로 채우기 전, 이번에 받은 것만
    old_universe = previous.get("universe") or {}
    blocked = all(q.get("price") is None for q in [*indices.values(), *stocks.values()])
    indices, kept = keep_previous(indices, previous.get("indices") or {})
    stocks, _ = keep_previous(stocks, {q.get("symbol"): q for q in previous.get("stocks") or []})
    if kept:
        print(f"못 받은 지수 {', '.join(kept)}는 이전 값을 유지합니다.")

    # 시총 상위 종목 시세 (실패해도 위 지수·종목 데이터는 그대로 저장)
    universe = {}
    try:
        got = fetch_universe_quotes(pairs, closes, raw, hist["u"])
        fresh.update({s: (q["d"], q["p"]) for s, q in got.items()})
        universe = {s: old_universe[s] if s not in got or is_older(got[s], old_universe.get(s)) else got[s] for s, _ in pairs if s in got or s in old_universe}
        if pairs and len(got) < len(pairs) * 0.5:
            blocked = blocked and not got
            print(f"universe 수집이 부족합니다({len(got)}/{len(pairs)}). 나머지는 이전 값을 유지합니다.")
        else:
            blocked = False
            print(f"universe 시세 {len(got)}/{len(pairs)}개 수집")
    except Exception as exc:
        print(f"universe 수집 실패: {exc}")
        universe = old_universe

    if blocked and previous:
        print("시세를 하나도 받지 못해 이전 파일을 그대로 둡니다 (갱신 시각도 그대로라 상태 화면에 지연으로 표시됨).")
        return

    check = previous.get("check")
    if full:
        HIST_PATH.write_bytes(pickle.dumps(hist))
        yf_of = dict(pairs)
        rows = [(k, q["symbol"], q.get("price"), q.get("change_pct")) for k, q in indices.items()] + [(s, yf_of.get(s, s), q["p"], q["chg"]) for s, q in universe.items()]
        check = {"at": now_utc.strftime("%Y-%m-%d %H:%M UTC"), **cross_check(rows, raw, session)}
        print(f"시세 대조 {check['n']}개 중 다른 값 {len(check['bad'])}개 {check['bad'][:10]}")

    payload = {
        "updated_at_utc": now_utc.strftime("%Y-%m-%d %H:%M:%S UTC"),
        "session": session,
        "indices": indices,
        "kept_indices": kept,  # 이번에 못 받아 이전 값을 쓴 지수 (데이터 상태 화면에 표시)
        "check": check,  # 일봉 계산값과 묶음 시세 대조 결과 (데이터 상태 화면에 표시)
        "stocks": list(stocks.values()),
        "closes": save_closes(closes, fresh, session, now_utc.astimezone(ZoneInfo("America/New_York"))),
        "universe": universe,
    }

    OUTPUT_PATH.parent.mkdir(parents=True, exist_ok=True)
    OUTPUT_PATH.write_text(dump_payload(payload), encoding="utf-8")
    print(f"Saved {OUTPUT_PATH} successfully (session={session}).")


def self_check() -> None:
    ny = lambda *a: plan(datetime(2026, 12, *a, tzinfo=ZoneInfo("America/New_York")))  # 12/28 은 월요일
    pos, env = "positions.yml=2026-12-28T13:30:00Z", "market-env.yml=2026-12-28T21:45:00Z"
    assert (ny(28, 4), ny(28, 8, 29, 50), ny(28, 8, 31)) == ("600", "10", f"540 {pos}")
    assert (ny(28, 16, 41), ny(28, 16, 50), ny(28, 19, 59)) == (f"540 {pos}", f"0 {pos} {env}", f"0 {pos} {env}")
    assert ny(28, 20, 1) == f"28741 {pos} {env}" and ny(29, 0, 0) == "14401" and ny(27, 19) == "0" and ny(27, 22) == "21601"
    assert ny(25, 21).startswith("0 ") and ny(26, 10) == ny(26, 23) == ny(27, 3) == "0"  # 금요일 밤과 주말에는 기다리지 않는다
    old = {"a": {"price": 1}, "b": {"price": 2}, "c": {"price": None}}
    got = keep_previous({"a": {"price": None}, "b": {"price": 3}, "c": {"price": None}, "d": {"price": None}}, old)
    assert got == ({"a": {"price": 1}, "b": {"price": 3}, "c": {"price": None}, "d": {"price": None}}, ["a"]), got
    day = lambda p, d: {"price": p, "d": d}
    got = keep_previous({"a": day(1, "2026-12-18"), "b": day(3, "2026-12-22"), "c": day(5, "2026-12-18")}, {"a": day(2, "2026-12-21"), "b": day(2, "2026-12-21"), "c": {"price": 4}})
    assert got == ({"a": day(2, "2026-12-21"), "b": day(3, "2026-12-22"), "c": day(5, "2026-12-18")}, ["a"]), got
    ix = lambda *ds: pd.DatetimeIndex(ds, tz="America/New_York")
    c = fill_close(pd.Series([90.0, 100.0, 121.0], index=ix("2026-12-18", "2026-12-21", "2026-12-23")), [["2026-12-22", 110.0]])
    assert quote_from_close(c)["chg"] == 10.0, c  # 12/22 종가와 비교 (안 채우면 21%)
    c = fill_close(pd.Series([90.0, 100.0], index=ix("2026-12-18", "2026-12-21")), [["2026-12-22", 110.0], ["2026-12-23", 99.0]])  # 이틀이 다 빈 경우
    assert (quote_from_close(c)["p"], quote_from_close(c)["d"], quote_from_close(c)["chg"]) == (99.0, "2026-12-23", -10.0), c
    full = pd.Series([100.0, 111.0], index=ix("2026-12-21", "2026-12-22"))
    assert fill_close(full, [["2026-12-18", 1.0], ["2026-12-22", 110.0]]) is full and fill_close(full, None) is full
    et = lambda h: datetime(2026, 12, 23, h, 30, tzinfo=ZoneInfo("America/New_York"))
    q, old_c = {"A": ("2026-12-22", 5.0), "^VIX": ("2026-12-23", 17.0), "X": (None, None)}, {"A": [["2026-12-18", 3.0], ["2026-12-21", 4.0]]}
    assert save_closes(old_c, q, "closed", et(3)) == {"A": [["2026-12-21", 4.0], ["2026-12-22", 5.0]]}  # 새벽에 도는 VIX 는 아직 종가가 아니다
    assert save_closes(old_c, q, "premarket", et(5)) == old_c == save_closes(old_c, q, "regular", et(11))
    assert save_closes({}, q, "afterhours", et(16))["^VIX"] == [["2026-12-23", 17.0]]
    assert json.loads(dump_payload({"a": 1, "closes": {"A": [["2026-12-22", 5.0]]}, "universe": {"A": {"p": 1}}}))["closes"]["A"][0][1] == 5.0
    at = lambda d, h: datetime(2026, 12, d, h, tzinfo=ZoneInfo("America/New_York")).timestamp()
    assert list(with_quote(full, {"regularMarketPrice": 120, "regularMarketTime": at(22, 15)})) == [100.0, 120.0]  # 같은 날: 마지막 값만 바뀜
    assert list(with_quote(full, {"regularMarketPrice": 120, "regularMarketTime": at(23, 10)})) == [100.0, 111.0, 120.0]  # 새 거래일: 뒤에 붙음
    assert with_quote(full, {"regularMarketPrice": 9, "regularMarketTime": at(18, 10)}) is full and with_quote(full, None) is full
    q = {"A": {"regularMarketPrice": 100, "regularMarketChangePercent": 0.0}, "B": {"regularMarketPrice": 50, "regularMarketChangePercent": 1.0}}
    assert cross_check([("A", "A", 100, -4.6), ("B", "B", 50.0, 1.3), ("C", "C", 1, 1)], q, "closed") == {"n": 2, "bad": ["A"]}  # 이틀치 등락률을 잡아낸다
    ex = {"regularMarketPrice": 55.28, "regularMarketChangePercent": -0.23, "regularMarketPreviousClose": 55.405, "dividendRate": 2.54}  # 2026-12-31 BMY
    assert [cross_check([("BMY", "BMY", p, c)], {"BMY": ex}, "regular")["bad"] for p, c in ((55.28, -1.36), (55.28, -3.5), (50.0, -1.36))] == [[], ["BMY"], ["BMY"]]  # 배당락은 빼고, 이틀치 등락률과 틀린 가격은 그대로 잡는다
    fx = {"KRW=X": pd.Series([1342.4, 1331.51, 1339.0], index=ix("2026-12-21", "2026-12-22", "2026-12-23"))}
    assert fetch_quote("KRW=X", raw={"KRW=X": {"regularMarketPreviousClose": 1336.6}}, hist=fx)["change_pct"] == 0.18
    assert fetch_quote("KRW=X", hist=fx)["spark"] == [1342.4, 1331.51, 1339.0] and "spark" not in fetch_quote("AAPL", hist={"AAPL": full})
    assert fetch_quote("KRW=X", raw={"AAPL": {}}, hist=fx)["price"] is None  # 시세가 비면 틀린 일봉 대신 직전 값을 쓰게 한다
    print("self_check ok")


if __name__ == "__main__":
    self_check() if "--check" in sys.argv else print(plan()) if "--plan" in sys.argv else main()
