"""야후 스크리너로 미국 상장 종목을 한꺼번에 받는다 (종목마다 부르지 않아 빠르고 한도에 덜 걸린다)."""


def screen(min_cap: float, sector: str | None = None):
    """시가총액 min_cap 달러 초과 종목의 시세·EPS·실적일이 담긴 dict 를 하나씩 준다."""
    import yfinance as yf
    from yfinance import EquityQuery as Q

    cond = [Q("eq", ["region", "us"]), Q("is-in", ["exchange", "NMS", "NYQ", "NGM", "NCM", "ASE"]), Q("gt", ["intradaymarketcap", min_cap])]
    if sector:
        cond.append(Q("eq", ["sector", sector]))
    offset = 0
    while True:
        r = yf.screen(Q("and", cond), size=250, offset=offset, sortField="intradaymarketcap", sortAsc=False)
        rows = r.get("quotes") or []
        yield from rows
        offset += len(rows)
        if not rows or offset >= (r.get("total") or 0):
            return
