"""SEC EDGAR 13F-HR 공시 -> data/13f.json

거장(기관 투자자)의 최근 두 분기 13F 보유내역을 받아 포트폴리오와 분기 매매(신규/전량매도/매수/매도)를 계산한다.
GitHub Actions 에서 실행한다(SEC 도메인 접근 필요).

    python scripts/update_13f.py

환경변수
    SEC_USER_AGENT     SEC 요청 헤더. SEC 정책상 "이름 이메일" 형식이 필요하다 (없으면 403)
    OPENFIGI_API_KEY   (선택) CUSIP -> 티커 변환 속도 향상
"""
import json
import os
import re
import statistics
import sys
import time
import urllib.error
import urllib.request
import xml.etree.ElementTree as ET
from collections import Counter, defaultdict
from datetime import datetime, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
OUT_PATH = ROOT / "data" / "13f.json"
CUSIP_CACHE = ROOT / "data" / "cusip_map.json"
SYMBOL_DIR = ROOT / "data" / "symbols"
SECTOR_PATH = ROOT / "data" / "sectors.json"  # 야후 분류 (build_universe.py), 거래소 파일보다 우선

UA = os.environ.get("SEC_USER_AGENT") or "nq-report vx1224@users.noreply.github.com"
TOP_HOLDINGS = 40  # 화면에 쓰는 매니저별 상위 보유 종목 수
DIFF_POOL = 100  # 분기 비교에 쓰는 상위 종목 수 (현재 ∪ 직전)
TOP_MOVES = 25  # 매니저별 저장할 매매 건수
MIN_MANAGERS = 5  # 이보다 적게 성공하면 기존 파일을 유지

# (CIK, 사람/표시 이름, 회사, EDGAR 등록 이름에 들어 있어야 하는 키워드)
# 키워드가 맞지 않으면 CIK 오기입으로 보고 건너뛴다.
MANAGERS = [
    (1067983, "Warren Buffett", "Berkshire Hathaway Inc", "berkshirehathaway"),
    (1350694, "Ray Dalio", "Bridgewater Associates", "bridgewater"),
    (2026053, "Bill Ackman", "Pershing Square Inc.", "pershingsquare"),
    (1649339, "Michael Burry", "Scion Asset Management", "scionasset"),
    (1040273, "Daniel Loeb", "Third Point LLC", "thirdpoint"),
    (1029160, "George Soros", "Soros Fund Management", "sorosfund"),
    (1656456, "David Tepper", "Appaloosa LP", "appaloosa"),
    (1536411, "Stanley Druckenmiller", "Duquesne Family Office", "duquesne"),
    (1167483, "Chase Coleman", "Tiger Global Management", "tigerglobal"),
    (1423053, "Ken Griffin", "Citadel Advisors LLC", "citadeladvisors"),
    (1037389, "Jim Simons", "Renaissance Technologies LLC", "renaissancetechnologies"),
    (1009207, "D. E. Shaw", "D. E. Shaw & Co., Inc.", "deshaw"),
    (1179392, "Two Sigma", "Two Sigma Investments, LP", "twosigmainvestments"),
    (1167557, "Cliff Asness", "AQR Capital Management LLC", "aqrcapital"),
    (850529, "Ken Fisher", "Fisher Asset Management, LLC", "fisherasset"),
    (902219, "Jean Hynes", "Wellington Management Group LLP", "wellingtonmanagement"),
    (1088875, "Baillie Gifford", "Baillie Gifford & Co", "baillie"),
    (1446194, "Jeff Yass", "Susquehanna International Group", "susquehanna"),
    (200217, "Dodge & Cox", "Dodge & Cox", "dodge"),
    (1135730, "Philippe Laffont", "Coatue Management LLC", "coatue"),
    (1061165, "Stephen Mandel", "Lone Pine Capital LLC", "lonepine"),
    (1103804, "Andreas Halvorsen", "Viking Global Investors LP", "vikingglobal"),
    (1489933, "David Einhorn", "Greenlight Capital (DME Capital Management)", "dmecapital"),
    (921669, "Carl Icahn", "Icahn Carl C", "icahn"),
    (1061768, "Seth Klarman", "Baupost Group LLC", "baupost"),
    (949509, "Howard Marks", "Oaktree Capital Management LP", "oaktree"),
    (1345471, "Nelson Peltz", "Trian Fund Management LP", "trianfund"),
    (1418814, "Mason Morfit", "ValueAct Holdings", "valueact"),
    (1791786, "Paul Singer", "Elliott Investment Management LP", "elliott"),
    (1603466, "Steve Cohen", "Point72 Asset Management LP", "point72"),
    (1709323, "Li Lu", "Himalaya Capital Management LLC", "himalaya"),
    (783412, "Charlie Munger", "Daily Journal Corp", "dailyjournal"),
    (1549575, "Mohnish Pabrai", "Dalal Street LLC", "dalalstreet"),
    (1112520, "Chuck Akre", "Akre Capital Management LLC", "akre"),
    (1697748, "Cathie Wood", "ARK Investment Management LLC", "arkinvestment"),
    (813917, "Bill Nygren", "Harris Associates L.P.", "harrisassociates"),
    (1096343, "Tom Gayner", "Markel Group Inc", "markel"),
    (1647251, "Chris Hohn", "TCI Fund Management Ltd", "tcifund"),
    (1318757, "Marshall Wace", "Marshall Wace LLP", "marshallwace"),
]

SECTOR_KO = {
    "Technology": "정보기술",
    "Finance": "금융",
    "Health Care": "헬스케어",
    "Consumer Discretionary": "임의소비재",
    "Consumer Staples": "필수소비재",
    "Telecommunications": "커뮤니케이션",
    "Industrials": "산업재",
    "Energy": "에너지",
    "Basic Materials": "소재",
    "Utilities": "유틸리티",
    "Real Estate": "부동산",
}


# ---------------------------------------------------------------- HTTP
def http_get(url: str, headers=None, data=None, retries: int = 3) -> bytes:
    req = urllib.request.Request(url, data=data, headers={"User-Agent": UA, **(headers or {})})
    last = None
    for attempt in range(retries):
        try:
            with urllib.request.urlopen(req, timeout=60) as resp:
                return resp.read()
        except urllib.error.HTTPError as e:
            last = e
            if e.code == 403:
                body = e.read(300).decode("utf-8", "replace").replace("\n", " ")
                last = f"HTTP 403 (UA={UA!r}) {body}"
            if e.code in (403, 404):  # 재시도해도 같은 결과
                break
            time.sleep(2 * (attempt + 1))
        except Exception as e:  # noqa: BLE001
            last = e
            time.sleep(2 * (attempt + 1))
    raise RuntimeError(f"GET {url} failed: {last}")


def sec_json(url: str):
    time.sleep(0.15)  # SEC 한도(초당 10회)보다 넉넉히
    return json.loads(http_get(url))


# ---------------------------------------------------------------- 파싱
def _local(tag: str) -> str:
    return tag.rsplit("}", 1)[-1]


def parse_info_table(xml_bytes: bytes, report_date: str) -> dict:
    """infotable XML -> {cusip: {n, v(달러), sh}}. 옵션(콜/풋)과 채권(PRN)은 제외한다."""
    root = ET.fromstring(xml_bytes)
    out = {}
    for node in root.iter():
        if _local(node.tag) != "infoTable":
            continue
        f = {_local(c.tag): c for c in node.iter()}

        def txt(name):
            el = f.get(name)
            return (el.text or "").strip() if el is not None and el.text else ""

        if txt("putCall"):
            continue
        if txt("sshPrnamtType") and txt("sshPrnamtType").upper() != "SH":
            continue
        cusip = txt("cusip").upper()
        try:
            value = float(txt("value"))
            shares = float(txt("sshPrnamt"))
        except ValueError:
            continue
        if not cusip or value <= 0 or shares <= 0:
            continue
        cur = out.setdefault(cusip, {"n": txt("nameOfIssuer"), "v": 0.0, "sh": 0.0})
        cur["v"] += value
        cur["sh"] += shares
    # 2023년부터 달러 단위지만 아직 천 달러로 내는 곳(Duquesne, Baupost)이 있다. 주당 가격 중앙값이 1달러도 안 되면 천 달러로 본다
    if out and (report_date < "2022-12-31" or statistics.median(h["v"] / h["sh"] for h in out.values()) < 1):
        for h in out.values():
            h["v"] *= 1000
    return out


def pick_info_table_name(index_items) -> str | None:
    names = [i["name"] for i in index_items if i["name"].lower().endswith(".xml")]
    names = [n for n in names if "primary_doc" not in n.lower()]
    for key in ("infotable", "info_table", "informationtable", "form13f"):
        for n in names:
            if key in n.lower():
                return n
    return names[0] if names else None


def recent_13f_filings(cik: int, limit: int = 2):
    sub = sec_json(f"https://data.sec.gov/submissions/CIK{cik:010d}.json")
    rec = sub["filings"]["recent"]
    rows = []
    for form, acc, rep, filed in zip(rec["form"], rec["accessionNumber"], rec["reportDate"], rec["filingDate"]):
        if form == "13F-HR":
            rows.append({"acc": acc, "report": rep, "filed": filed})
    rows.sort(key=lambda r: r["report"], reverse=True)
    return sub.get("name", ""), rows[:limit]


def load_holdings(cik: int, filing: dict) -> dict:
    base = f"https://www.sec.gov/Archives/edgar/data/{cik}/{filing['acc'].replace('-', '')}"
    idx = sec_json(f"{base}/index.json")
    name = pick_info_table_name(idx["directory"]["item"])
    if not name:
        raise RuntimeError("infotable xml not found")
    time.sleep(0.15)
    return parse_info_table(http_get(f"{base}/{name}"), filing["report"])


# ---------------------------------------------------------------- CUSIP -> 티커
def load_sector_map() -> dict:
    out = {}
    for ex in ("nasdaq", "nyse", "amex"):
        path = SYMBOL_DIR / f"{ex}_full_tickers.json"
        if not path.exists():
            continue
        for row in json.loads(path.read_text(encoding="utf-8")):
            out[row["symbol"]] = SECTOR_KO.get(row.get("sector") or "", "기타")
    if SECTOR_PATH.exists():
        out.update({t: SECTOR_KO[s] for t, s in json.loads(SECTOR_PATH.read_text(encoding="utf-8")).items()})
    return out


def id_type(cusip: str) -> str:
    """외국 기업 번호(CINS)는 영문자로 시작하고, CUSIP 으로 물으면 못 찾는다."""
    return "ID_CINS" if cusip[0].isalpha() else "ID_CUSIP"


def resolve_cusips(cusips, cache: dict) -> None:
    """OpenFIGI 로 캐시에 없는 CUSIP 의 티커를 채운다. 못 찾은 것은 빈 값으로 캐시해 다시 묻지 않는다."""
    todo = [c for c in sorted(set(cusips)) if c not in cache]
    if not todo:
        return
    key = os.environ.get("OPENFIGI_API_KEY")
    batch = 100 if key else 10
    pause = 0.5 if key else 2.6  # 키 없으면 분당 25회 제한
    headers = {"Content-Type": "application/json"}
    if key:
        headers["X-OPENFIGI-APIKEY"] = key
    print(f"CUSIP 변환 {len(todo)}개")
    for i in range(0, len(todo), batch):
        part = todo[i : i + batch]
        body = json.dumps([{"idType": id_type(c), "idValue": c, "exchCode": "US"} for c in part]).encode()
        try:
            res = json.loads(http_get("https://api.openfigi.com/v3/mapping", headers=headers, data=body))
        except Exception as e:  # noqa: BLE001
            print("  OpenFIGI 실패, 이번 실행에서는 건너뜀:", e)
            break
        for cusip, item in zip(part, res):
            if item.get("error"):  # 일시 오류는 저장하지 않고 다음 실행에서 다시 묻는다
                continue
            data = item.get("data") or []
            pick = next((d for d in data if d.get("ticker") and d.get("marketSector") == "Equity"), None) or (
                data[0] if data and data[0].get("ticker") else None
            )
            cache[cusip] = {"t": pick["ticker"].replace("/", "."), "n": pick.get("name", "")} if pick else {"t": ""}
        time.sleep(pause)


# ---------------------------------------------------------------- 계산
def issuer_key(name: str) -> str:
    """기관마다 다르게 적는 회사 이름에서 Corp·Holdings 같은 꼬리말을 뗀다."""
    key = normalize(name)
    while (cut := re.sub(r"(?<=...)(corporation|corporatio|corp|holdings|holding|hldgs|hldg|inc|co|ltd|plc|new)$", "", key)) != key:
        key = cut
    return key


def cusip_changes(loaded) -> dict:
    """{옛 CUSIP: 새 CUSIP}. 증권 번호만 바뀐 회사가 전량 매도와 신규 매수로 잡히지 않게 한다 (2026년 3분기 엑손모빌).
    같은 이름의 번호가 둘뿐이고 하나는 사라지고 하나는 새로 생겼을 때만. 앞 6자리가 같으면 우선주 등 다른 종류의 증권이다."""
    now, before, by = Counter(), Counter(), defaultdict(set)
    for *_, cur, prev in loaded:
        now.update(cur.keys())
        before.update(prev.keys())
        for c, h in [*cur.items(), *prev.items()]:
            by[issuer_key(h["n"])].add(c)
    out = {}
    for cs in by.values():
        old = [c for c in cs if before[c] > 2 * now[c]]
        new = [c for c in cs if now[c] > 2 * before[c]]
        if len(cs) == 2 and len(old) == len(new) == 1 and old[0][:6] != new[0][:6]:
            out[old[0]] = new[0]
    return out


def renumber(holdings: dict, changes: dict) -> dict:
    out = {}
    for c, h in holdings.items():
        cur = out.setdefault(changes.get(c, c), {"n": h["n"], "v": 0.0, "sh": 0.0})
        cur["v"] += h["v"]
        cur["sh"] += h["sh"]
    return out


def summarize_manager(cik, person, firm, filings, cur, prev):
    aum = sum(h["v"] for h in cur.values())
    prev_aum = sum(h["v"] for h in prev.values()) if prev else None
    ranked = sorted(cur.items(), key=lambda kv: kv[1]["v"], reverse=True)
    top = [
        {"c": c, "n": h["n"], "v": round(h["v"]), "sh": round(h["sh"]), "w": round(h["v"] / aum * 100, 2)}
        for c, h in ranked[:TOP_HOLDINGS]
    ]

    moves = []
    if prev:
        pool = {c for c, _ in ranked[:DIFF_POOL]} | {
            c for c, _ in sorted(prev.items(), key=lambda kv: kv[1]["v"], reverse=True)[:DIFF_POOL]
        }
        for c in pool:
            a, b = prev.get(c), cur.get(c)
            if a and not b:
                action, dv, px_up = "exit", -a["v"], None
            elif b and not a:
                action, dv, px_up = "new", b["v"], None
            else:
                dsh = b["sh"] - a["sh"]
                if abs(dsh) / a["sh"] < 0.01:
                    continue
                px_cur, px_prev = b["v"] / b["sh"], a["v"] / a["sh"]
                dv, px_up = dsh * px_cur, px_cur >= px_prev
                action = "add" if dsh > 0 else "trim"
            name = (b or a)["n"]
            moves.append({"c": c, "n": name, "a": action, "dv": round(dv), "up": px_up})
        moves.sort(key=lambda m: abs(m["dv"]), reverse=True)
        moves = moves[:TOP_MOVES]

    return {
        "cik": cik,
        "person": person,
        "firm": firm,
        "period": filings[0]["report"],
        "prev_period": filings[1]["report"] if len(filings) > 1 else None,
        "filed": filings[0]["filed"],
        "aum": round(aum),
        "prev_aum": round(prev_aum) if prev_aum else None,
        "n": len(cur),
        "top": top,
        "moves": moves,
    }


def attach_tickers(managers, cache, sectors) -> None:
    def info(c):
        t = (cache.get(c) or {}).get("t", "")
        return t, sectors.get(t, "기타") if t else "기타"

    for m in managers:
        mix = {}
        for h in m["top"]:
            h["t"], h["sec"] = info(h["c"])
            mix[h["sec"]] = mix.get(h["sec"], 0) + h["w"]
        m["mix"] = {k: round(v, 2) for k, v in sorted(mix.items(), key=lambda kv: -kv[1])}
        for mv in m["moves"]:
            mv["t"], mv["sec"] = info(mv["c"])


def normalize(s: str) -> str:
    return re.sub(r"[^a-z0-9]", "", s.lower())


def self_check() -> None:
    row = "<infoTable><nameOfIssuer>A</nameOfIssuer><cusip>{}</cusip><value>{}</value><sshPrnamt>100</sshPrnamt></infoTable>"
    xml = lambda *v: ("<t>" + "".join(row.format(i, x) for i, x in enumerate(v)) + "</t>").encode()
    val = lambda day, *v: [h["v"] for h in parse_info_table(xml(*v), day).values()]
    assert val("2026-09-30", 25, 8, 40) == [25000, 8000, 40000]  # 천 달러 단위로 낸 공시
    assert val("2026-09-30", 25000, 80, 4000) == [25000, 80, 4000]  # 동전주가 섞여도 달러 그대로
    assert val("2022-09-30", 25) == [25000]
    assert id_type("N07059210") == "ID_CINS" and id_type("02079K305") == "ID_CUSIP"
    h = lambda n, sh: {"n": n, "v": sh * 100.0, "sh": float(sh)}
    loaded = [({"30233Q108": h("EXXONMOBIL HOLDINGS CORPORATIO", 90), "116794207": h("BRUKER CORP", 5), "B1": h("OPEN CO", 7)},
               {"30231G102": h("EXXON MOBIL CORP", 100), "116794108": h("BRUKER CORP", 5), "A1": h("CLOSED CO", 7)}),
              ({}, {"30231G102": h("EXXON MOBIL CORP", 50)})]
    ch = cusip_changes(loaded)
    assert ch == {"30231G102": "30233Q108"}, ch  # 종류가 다른 증권(Bruker 우선주)과 다른 회사는 잇지 않는다
    mv = [summarize_manager(1, "", "", [{"report": "", "filed": ""}], renumber(c, ch), renumber(p, ch))["moves"] for c, p in loaded]
    xom = [(m["a"], m["dv"]) for ms in mv for m in ms if m["c"] == "30233Q108"]
    assert xom == [("trim", -1000), ("exit", -5000)], xom
    print("self_check ok")


def main():
    loaded, errors = [], []
    for cik, person, firm, keyword in MANAGERS:
        try:
            edgar_name, filings = recent_13f_filings(cik)
            if keyword not in normalize(edgar_name):
                errors.append(f"{person}: CIK {cik} 이름 불일치({edgar_name}) - 건너뜀")
                continue
            if not filings:
                errors.append(f"{person}: 13F-HR 없음")
                continue
            cur = load_holdings(cik, filings[0])
            prev = load_holdings(cik, filings[1]) if len(filings) > 1 else {}
            if not cur:
                errors.append(f"{person}: 보유내역 비어 있음")
                continue
            loaded.append((cik, person, firm, filings, cur, prev))
            print(f"OK {person} {filings[0]['report']} {len(cur)}종목")
        except Exception as e:  # noqa: BLE001
            errors.append(f"{person}: {e}")
            print("FAIL", person, e)

    if len(loaded) < MIN_MANAGERS:
        print(f"성공 {len(loaded)}명 < {MIN_MANAGERS}명, 기존 파일 유지")
        sys.exit(0 if OUT_PATH.exists() else 1)

    changes = cusip_changes(loaded)
    print("증권 번호가 바뀐 회사:", changes)
    managers = [summarize_manager(*m, renumber(cur, changes), renumber(prev, changes)) for *m, cur, prev in loaded]

    cache = json.loads(CUSIP_CACHE.read_text(encoding="utf-8")) if CUSIP_CACHE.exists() else {}
    need = {h["c"] for m in managers for h in m["top"]} | {mv["c"] for m in managers for mv in m["moves"]}
    resolve_cusips(need, cache)
    CUSIP_CACHE.write_text(json.dumps(cache, ensure_ascii=False, sort_keys=True, indent=0) + "\n", encoding="utf-8")
    attach_tickers(managers, cache, load_sector_map())

    managers.sort(key=lambda m: m["aum"], reverse=True)
    payload = {
        "generated_at_utc": datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%S UTC"),
        "source": "SEC EDGAR 13F-HR",
        "managers": managers,
        "errors": errors,
    }
    OUT_PATH.write_text(json.dumps(payload, ensure_ascii=False, separators=(",", ":")) + "\n", encoding="utf-8")
    print(f"saved data/{OUT_PATH.name}: {len(managers)}명, 오류 {len(errors)}건")


if __name__ == "__main__":
    self_check() if "--check" in sys.argv else main()
