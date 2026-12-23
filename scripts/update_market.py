import json
import sys
from datetime import datetime, timezone
from pathlib import Path
from zoneinfo import ZoneInfo
import pandas as pd
import yfinance as yf

OUTPUT_PATH = Path("data/market_data.json")
UNIVERSE_PATH = Path("data/universe.json")  # scripts/build_universe.py 가 만든 종목 목록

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


def calc_rsi(close_series, period: int = 14):
    if close_series is None or len(close_series) < period + 1:
        return None
    delta = close_series.diff()
    gain = delta.where(delta > 0, 0.0).rolling(period).mean()
    loss = (-delta.where(delta < 0, 0.0)).rolling(period).mean()
    last_loss = loss.iloc[-1]
    if last_loss is None or last_loss == 0:
        return 100.0 if gain.iloc[-1] > 0 else 50.0  # 하락일이 없으면 RSI 100 (오르기만 함)
    rs = gain.iloc[-1] / last_loss
    return round(float(100 - (100 / (1 + rs))), 2)


def get_premarket_price(ticker: yf.Ticker, prev_close: float | None):
    pre_price = None

    try:
        pre_hist = ticker.history(period="1d", interval="1m", prepost=True)
        if pre_hist is not None and not pre_hist.empty and "Close" in pre_hist:
            now_et = datetime.now(timezone.utc).astimezone(ZoneInfo("America/New_York"))
            et_idx = pre_hist.index.tz_convert("America/New_York") if pre_hist.index.tzinfo else pre_hist.index.tz_localize("UTC").tz_convert("America/New_York")
            pre_rows = pre_hist[
                (et_idx.date() == now_et.date())
                & ((et_idx.hour * 60 + et_idx.minute) >= 4 * 60)
                & ((et_idx.hour * 60 + et_idx.minute) < 9 * 60 + 30)
            ]["Close"].dropna()
            if not pre_rows.empty:
                pre_price = round(float(pre_rows.iloc[-1]), 2)
    except Exception:
        pre_price = None

    if pre_price is None:
        try:
            info = ticker.fast_info or {}
            cand = info.get("preMarketPrice") or info.get("pre_market_price")
            if cand and float(cand) > 0:
                pre_price = round(float(cand), 2)
        except Exception:
            pass

    if pre_price is None:
        try:
            info = ticker.info or {}
            cand = info.get("preMarketPrice")
            if cand and float(cand) > 0:
                pre_price = round(float(cand), 2)
        except Exception:
            pass

    pre_change_pct = None
    if pre_price is not None and prev_close and prev_close > 0:
        pre_change_pct = round(((pre_price - prev_close) / prev_close) * 100, 2)

    return pre_price, pre_change_pct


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


def fetch_quote(symbol: str, session: str = "regular", include_premarket: bool = False, saved=None) -> dict:
    try:
        ticker = yf.Ticker(symbol)
        hist = ticker.history(period="6mo", interval="1d", auto_adjust=False)  # 배당 조정 종가로는 배당락일 등락률이 실제와 다르다
        if hist is None or hist.empty or "Close" not in hist:
            return {"symbol": symbol, "session": session, "price": None, "change_pct": None}

        close = fill_close(hist["Close"].dropna(), saved)
        if close.empty:
            return {"symbol": symbol, "session": session, "price": None, "change_pct": None}

        latest_price = round(float(close.iloc[-1]), 2)
        prev_price = float(close.iloc[-2]) if len(close) >= 2 else latest_price
        if symbol.endswith("=F"):  # 만기 때 일봉의 전일 종가는 이전 월물 가격이라, 현재 월물의 전일 정산가를 쓴다
            try:
                prev_price = float(ticker.info["regularMarketPreviousClose"])
            except Exception as exc:
                print(f"{symbol} 전일 정산가 조회 실패, 일봉으로 계산: {exc}")
        change_pct = round(((latest_price - prev_price) / prev_price) * 100, 2) if prev_price else 0.0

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

        if include_premarket and session == "premarket":
            pre_price, pre_change_pct = get_premarket_price(ticker, latest_price)
            if pre_price is not None:
                result["premarket_price"] = pre_price
                result["price"] = pre_price
            if pre_change_pct is not None:
                result["premarket_change_pct"] = pre_change_pct
                result["change_pct"] = pre_change_pct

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


def fetch_universe_quotes(pairs, closes: dict, chunk: int = 100) -> dict:
    """종목 수백 개를 100개씩 묶어 한 번에 받는다(개별 호출보다 빠르고 요청이 적다)."""
    result = {}
    for i in range(0, len(pairs), chunk):
        part = pairs[i:i + chunk]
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
                quote = quote_from_close(fill_close(_close_series(df, yf_symbol), closes.get(symbol)))
            except Exception:
                quote = None
            if quote:
                result[symbol] = quote
    return result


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
    indices = {key: fetch_quote(sym, session=session, include_premarket=False, saved=closes.get(sym)) for key, sym in INDEX_TICKERS.items()}
    stocks = {sym: fetch_quote(sym, session=session, include_premarket=True, saved=closes.get(sym)) for sym in STOCK_TICKERS}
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
        pairs = load_universe_symbols()
        got = fetch_universe_quotes(pairs, closes)
        fresh.update({s: (q["d"], q["p"]) for s, q in got.items()})
        universe = {s: old_universe[s] if is_older(q, old_universe.get(s)) else q for s, q in got.items()}
        if pairs and len(universe) < len(pairs) * 0.5:
            blocked = blocked and not universe
            print(f"universe 수집이 부족합니다({len(universe)}/{len(pairs)}). 이전 값 {len(old_universe)}개를 유지합니다.")
            if len(old_universe) > len(universe):
                universe = old_universe
        else:
            blocked = False
            print(f"universe 시세 {len(universe)}/{len(pairs)}개 수집")
    except Exception as exc:
        print(f"universe 수집 실패: {exc}")
        universe = old_universe

    if blocked and previous:
        print("시세를 하나도 받지 못해 이전 파일을 그대로 둡니다 (갱신 시각도 그대로라 상태 화면에 지연으로 표시됨).")
        return

    payload = {
        "updated_at_utc": now_utc.strftime("%Y-%m-%d %H:%M:%S UTC"),
        "session": session,
        "indices": indices,
        "kept_indices": kept,  # 이번에 못 받아 이전 값을 쓴 지수 (데이터 상태 화면에 표시)
        "stocks": list(stocks.values()),
        "closes": save_closes(closes, fresh, session, now_utc.astimezone(ZoneInfo("America/New_York"))),
        "universe": universe,
    }

    OUTPUT_PATH.parent.mkdir(parents=True, exist_ok=True)
    OUTPUT_PATH.write_text(dump_payload(payload), encoding="utf-8")
    print(f"Saved {OUTPUT_PATH} successfully (session={session}).")


def self_check() -> None:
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
    print("self_check ok")


if __name__ == "__main__":
    self_check() if "--check" in sys.argv else main()
