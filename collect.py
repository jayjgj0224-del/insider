"""미국 의원·대통령·부통령 주식 거래를 공식 공시에서 수집해 _site/ 를 만든다.
하원: disclosures-clerk.house.gov / 상원: efdsearch.senate.gov / 대통령·부통령: extapps2.oge.gov
읽지 못한 항목은 지어내지 않고 '원문 확인'으로 남긴다.
"""
import datetime as dt
import difflib
import html
import http.cookiejar
import io
import json
import os
import re
import time
import urllib.parse
import urllib.request
import xml.etree.ElementTree as ET
import zipfile
from pathlib import Path

BASE = Path(__file__).resolve().parent
CACHE = BASE / "cache.json"
DAYS = 120          # 최근 신고분만
MAX_NEW = 150       # 한 번에 새로 읽는 문서 수 (서버 부담 줄이기)
KST = dt.timezone(dt.timedelta(hours=9))
TODAY = dt.datetime.now(KST).date()
SINCE = TODAY - dt.timedelta(days=DAYS)
UA = "Mozilla/5.0 (compatible; DisclosureBoard/1.0; personal non-commercial)"

jar = http.cookiejar.CookieJar()
opener = urllib.request.build_opener(urllib.request.HTTPCookieProcessor(jar))


def fetch(url, data=None, headers=None):
    time.sleep(0.5)
    req = urllib.request.Request(url, data=urllib.parse.urlencode(data).encode() if data else None,
                                 headers={"User-Agent": UA, **(headers or {})})
    with opener.open(req, timeout=60) as res:
        return res.read()


def pdf_text(raw):
    import pdfplumber
    with pdfplumber.open(io.BytesIO(raw)) as pdf:
        return "\n".join(p.extract_text() or "" for p in pdf.pages).replace("\x00", "")


def iso(s):
    m, d, y = (int(x) for x in s.split("/"))
    return dt.date(y, m, d).isoformat()


# ---------- 하원 ----------
def house_list():
    out = []
    for year in {SINCE.year, TODAY.year}:
        try:
            raw = fetch(f"https://disclosures-clerk.house.gov/public_disc/financial-pdfs/{year}FD.zip")
        except urllib.error.HTTPError as e:
            if e.code == 404 and year == TODAY.year:
                continue
            raise
        z = zipfile.ZipFile(io.BytesIO(raw))
        for m in ET.fromstring(z.read(f"{year}FD.xml")).findall("Member"):
            g = lambda k: (m.findtext(k) or "").strip()
            if g("FilingType") != "P" or not g("FilingDate"):
                continue
            filed = iso(g("FilingDate"))
            if filed < SINCE.isoformat():
                continue
            out.append({"id": "H" + g("DocID"), "filed": filed, "name": f"{g('First')} {g('Last')}",
                        "branch": "house", "state": g("StateDst"),
                        "url": f"https://disclosures-clerk.house.gov/public_disc/ptr-pdfs/{year}/{g('DocID')}.pdf"})
    return out


HOUSE_ROW = re.compile(r"(?<![A-Za-z])(P|S \(partial\)|S|E)\s+(\d\d/\d\d/\d{4})\s*(\d\d/\d\d/\d{4})\s*"
                       r"(\$[\d,]+\s*-|Over\s+\$[\d,]+|Spouse/DC\s+Over)")


def parse_house(text):
    rows, unread, prev = [], 0, 0
    matches = list(HOUSE_ROW.finditer(text))
    for i, m in enumerate(matches):
        nxt = matches[i + 1].start() if i + 1 < len(matches) else len(text)
        after = text[m.end():min(nxt, m.end() + 250)]
        block = text[max(prev, m.start() - 200):m.start()] + " " + after
        prev = m.end()
        tag = re.search(r"\[([A-Z]{2})\]", text[text.rfind("\n", 0, m.start()) + 1:m.start()] + after)
        if not tag:
            unread += 1
            continue
        if tag.group(1) not in ("ST", "OP"):
            continue
        amount = m.group(4)
        if amount.endswith("-"):
            high = re.search(r"\$[\d,]+", after)
            if not high:
                unread += 1
                continue
            amount = f"{amount[:-1].strip()} - {high.group(0)}"
        line = text[text.rfind("\n", 0, m.start()) + 1:m.start()].strip()
        name = re.sub(r"^(SP|JT|DC)\s+", "", line)
        ticker = re.search(r"\(([A-Z][A-Z.\-]{0,5})\)", line + " " + after.split("\n", 2)[0] + " " + after[:80])
        name = re.sub(r"\s*(\([A-Z.\-]+\))?\s*(\[[A-Z]{2}\])?\s*$", "", name)
        if not name:
            unread += 1
            continue
        rows.append({"company": name, "ticker": ticker.group(1) if ticker else "",
                     "side": {"P": "buy", "E": "exchange"}.get(m.group(1), "sell"),
                     "partial": "partial" in m.group(1), "date": iso(m.group(2)), "amount": amount,
                     "option": tag.group(1) == "OP"})
    return rows, unread


# ---------- 상원 ----------
EFD = "https://efdsearch.senate.gov"


def token():
    return next(c.value for c in jar if c.name in ("csrftoken", "csrf"))


def senate_list():
    home = f"{EFD}/search/home/"
    page = fetch(home).decode()
    form = re.search(r'name="csrfmiddlewaretoken" value="([^"]+)"', page).group(1)
    fetch(home, {"prohibition_agreement": "1", "csrfmiddlewaretoken": form}, {"Referer": home})
    out, start = [], 0
    while True:
        res = json.loads(fetch(f"{EFD}/search/report/data/", {
            "draw": "1", "start": str(start), "length": "100", "report_types": "[11]",
            "filer_types": "[]", "submitted_start_date": SINCE.strftime("%m/%d/%Y 00:00:00"),
            "submitted_end_date": "", "candidate_state": "", "senator_state": "", "office_id": "",
            "first_name": "", "last_name": "", "csrfmiddlewaretoken": token()},
            {"Referer": f"{EFD}/search/", "X-CSRFToken": token()}))
        for first, last, office, link, filed in res["data"]:
            href = re.search(r'href="([^"]+)"', link).group(1)
            if "Senator" not in office:
                continue
            out.append({"id": "S" + href.strip("/").split("/")[-1], "filed": iso(filed),
                        "name": f"{first.strip().title()} {last.strip().title()}", "branch": "senate",
                        "state": "", "url": EFD + href, "paper": "/paper/" in href})
        start += 100
        if start >= res["recordsTotal"]:
            return out


def parse_senate(page):
    rows = []
    for tr in re.findall(r"<tr[^>]*>(.*?)</tr>", page, re.S):
        c = [" ".join(html.unescape(re.sub(r"<[^>]+>", " ", x)).split())
             for x in re.findall(r"<td[^>]*>(.*?)</td>", tr, re.S)]
        # 번호, 거래일, 소유자, 티커, 자산명, 자산종류, 거래종류, 금액, 비고
        if len(c) < 8 or "Stock" not in c[5]:
            continue
        side = "buy" if c[6].startswith("Purchase") else "sell" if c[6].startswith("Sale") else "exchange"
        rows.append({"company": c[4], "ticker": "" if c[3] == "--" else c[3], "side": side,
                     "partial": "Partial" in c[6], "date": iso(c[1]), "amount": c[7],
                     "option": "Option" in c[5]})
    return rows, 0


# ---------- 대통령·부통령 (OGE) ----------
OGE_API = "https://extapps2.oge.gov/201/Presiden.nsf/API.xsp/v3/rest"
OFFICIALS = {"trump": ("Donald J. Trump", "president"), "vance": ("JD Vance", "vp")}
BANDS = [(1001, 15000), (15001, 50000), (50001, 100000), (100001, 250000), (250001, 500000),
         (500001, 1000000), (1000001, 5000000), (5000001, 25000000), (25000001, 50000000)]


def oge_records():
    start = 0
    while True:
        res = json.loads(fetch(f"{OGE_API}?draw=1&start={start}&length=2000"))
        yield from res["data"]
        start += len(res["data"])
        if not res["data"] or start >= int(res["recordsTotal"]):
            print("OGE 목록", start, "건 확인")
            return


def oge_list():
    out, since = {}, (TODAY - dt.timedelta(days=365)).isoformat()
    for r in oge_records():
        who = next((v for k, v in OFFICIALS.items() if r["name"].lower().startswith(k + ",")), None)
        if not who or "278 Transaction" not in r["type"] or r["docDate"][:10] < since:
            continue
        href = re.search(r"href\s*=\s*['\"]([^'\"]+)", r["type"])
        if not href or ".pdf" not in href.group(1).lower():
            print("원문 링크 없음:", r["name"], r["docDate"][:10], r["type"][:200])
            continue
        url = urllib.parse.urljoin(OGE_API, html.unescape(href.group(1)))
        url = urllib.parse.quote(urllib.parse.unquote(url), safe=":/$()+")
        out[url] = {"id": "O" + url, "filed": r["docDate"][:10], "name": who[0], "branch": who[1],
                    "state": "", "url": url}
    return list(out.values())


OGE_ROW = re.compile(r"^\s*\d+\s+(.+?)\s+(\d{1,2}/\d{1,2}/\d{4})\s+\W{0,3}(?:yes|yos|vos|no)\b\W*(.+)$", re.I)


def ocr_side(word):
    """글자 인식이 깨진 purchase / sale 을 판별. 애매하면 None."""
    w = re.sub(r"[^a-z]", "", word.lower())
    if w in ("sale", "salo", "sala", "sole", "solo"):
        return "sell"
    if re.search(r"ch|cl|ha", w) and difflib.SequenceMatcher(None, w, "purchase").ratio() >= 0.55:
        return "buy"
    return None


def ocr_band(text):
    text = re.sub(r"S[I1l](?=[\s.,]*[0O])", "$1", text.strip())
    parts = re.split(r"\s*[-•~–—]\s*", text)
    if len(parts) != 2:
        return None
    nums = [re.sub(r"\D", "", x.replace("O", "0").replace("D", "0")) for x in parts]
    band = tuple(int(n) for n in nums) if all(nums) else None
    return band if band in BANDS else None


def parse_oge(text):
    """스캔 글자 인식(OCR) 문서라 거래종류·날짜·금액 구간이 모두 확인되는 줄만 받아들인다."""
    rows, unread = [], 0
    for line in text.splitlines():
        if not re.match(r"\s*\d+\s+\S", line) or not re.search(r"\d/\d{1,2}/\d{4}", line):
            continue
        m = OGE_ROW.match(line)
        head = m.group(1).rsplit(None, 1) if m else []
        side = ocr_side(head[1]) if len(head) == 2 else None
        band = ocr_band(m.group(3)) if m else None
        if not side or not band:
            unread += 1
            continue
        name = re.sub(r"(\s+I|[\s.,_•\"']+)$", "", head[0]).lstrip(" .•")
        if re.search(r"%|\bdue\b|\bB/E\b", name, re.I):   # 채권 제외
            continue
        try:
            date = iso(m.group(2))
        except ValueError:
            unread += 1
            continue
        if date > TODAY.isoformat():
            unread += 1
            continue
        rows.append({"company": name, "ticker": "", "side": side, "partial": False, "date": date,
                     "amount": f"${band[0]:,} - ${band[1]:,}", "option": False, "ocr": True})
    return rows, unread


# ---------- 실행 ----------
def build():
    cache = json.loads(CACHE.read_text()) if CACHE.exists() else {}
    sources = [("house", "하원", house_list), ("oge", "대통령·부통령", oge_list)]
    if os.environ.get("SENATE_AGREE") == "yes":
        sources.append(("senate", "상원", senate_list))
    status, docs = {}, []
    for key, label, lister in sources:
        try:
            found = lister()
            status[key] = {"label": label, "docs": len(found), "error": None}
            docs += found
        except Exception as e:
            status[key] = {"label": label, "docs": 0, "error": str(e)[:200]}
        print(label, status[key])
    status.setdefault("senate", {"label": "상원", "docs": 0, "error": "아직 수집을 켜지 않았습니다"})

    new = 0
    for d in sorted(docs, key=lambda d: d["filed"], reverse=True):
        if d["id"] in cache or new >= MAX_NEW:
            continue
        new += 1
        try:
            if d.get("paper"):
                rows, unread = [], 1
            elif d["branch"] == "senate":
                rows, unread = parse_senate(fetch(d["url"]).decode("utf-8", "replace"))
            else:
                text = pdf_text(fetch(d["url"]))
                if d["branch"] == "house" and new <= 4:
                    for x in text.splitlines()[:45]:
                        print("DEBUG R|", x)
                rows, unread = (parse_house if d["branch"] == "house" else parse_oge)(text)
                if not text.strip():
                    unread = 1
                if d["branch"] in ("president", "vp"):
                    print("DEBUG OGE", len(text), len(rows), unread)
            cache[d["id"]] = {"rows": rows, "unread": unread}
        except Exception as e:
            print("건너뜀:", d["url"], e)

    trades, unread_docs = [], []
    for d in docs:
        got = cache.get(d["id"])
        if not got:
            continue
        who = {k: d[k] for k in ("name", "branch", "state", "filed", "url")}
        trades += [{**r, **who} for r in got["rows"]]
        if got["unread"]:
            unread_docs.append({**who, "count": got["unread"]})
    for key in status:
        match = ("president", "vp") if key == "oge" else (key,)
        status[key]["trades"] = sum(t["branch"] in match for t in trades)
    print("결과", {k: (v["docs"], v["trades"]) for k, v in status.items()},
          "거래", len(trades), "일부 판독 실패 문서", len(unread_docs))
    for t in [t for t in trades if t["branch"] == "house"][:12]:
        print("DEBUG H", t["name"], "|", t["company"], "|", t["ticker"], t["side"], t["date"], t["amount"])
    print("DEBUG blank-ticker", sum(not t["ticker"] for t in trades if t["branch"] == "house"),
          "long-name", sum(len(t["company"]) > 70 for t in trades))
    if not trades:
        raise SystemExit("가져온 거래가 없습니다. 사이트를 바꾸지 않습니다.")
    CACHE.write_text(json.dumps(cache))
    out = BASE / "_site"
    out.mkdir(exist_ok=True)
    (out / "index.html").write_bytes((BASE / "index.html").read_bytes())
    (out / "trades.json").write_text(json.dumps({
        "trades": sorted(trades, key=lambda t: (t["filed"], t["date"]), reverse=True),
        "unread": sorted(unread_docs, key=lambda t: t["filed"], reverse=True),
        "status": status, "updated": dt.datetime.now(KST).strftime("%Y-%m-%d %H:%M")}, ensure_ascii=False),
        encoding="utf-8")


if __name__ == "__main__":
    build()
