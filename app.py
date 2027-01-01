"""SEC EDGAR Form 4(내부자 거래) 수집 + 웹 서버. 추가 패키지 없이 Python 3.9+.

실행:  python app.py 내이메일@example.com
SEC는 자동 수집 요청에 연락처를 요구합니다.
"""
import json
import os
import re
import sys
import threading
import time
import urllib.request
import xml.etree.ElementTree as ET
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

BASE = Path(__file__).resolve().parent
CACHE = BASE / "trades.json"
FEED = ("https://www.sec.gov/cgi-bin/browse-edgar?action=getcurrent"
        "&type=4&owner=include&count=100&start={}&output=atom")
PORT = 8000
REFRESH_SEC = 600

state = {"trades": [], "seen": [], "updated": None, "loading": False, "error": None}
lock = threading.Lock()
contact = ""


def fetch(url):
    time.sleep(0.15)  # SEC 제한(초당 10회)보다 천천히
    req = urllib.request.Request(url, headers={"User-Agent": f"InsiderBoard {contact}"})
    with urllib.request.urlopen(req, timeout=20) as res:
        return res.read().decode("utf-8", "replace")


def parse_feed(xml):
    """Atom 피드 -> {접수번호: 원문 txt 주소}. 같은 공시가 두 번 나와서 중복 제거."""
    ns = {"a": "http://www.w3.org/2005/Atom"}
    out = {}
    for entry in ET.fromstring(xml.encode()).findall("a:entry", ns):
        link = entry.find("a:link", ns)
        href = link.get("href", "") if link is not None else ""
        m = re.search(r"/(\d{10}-\d{2}-\d{6})-index\.htm", href)
        if m:
            out.setdefault(m.group(1), href.replace("-index.htm", ".txt"))
    return out


def text(node, path):
    found = node.find(path)
    if found is None:
        return ""
    value = found.find("value")
    return ((value if value is not None else found).text or "").strip()


def number(s):
    try:
        return float(s)
    except ValueError:
        return None


def parse_filing(raw, url):
    m = re.search(r"<ownershipDocument>.*?</ownershipDocument>", raw, re.S)
    if not m:
        return []
    doc = ET.fromstring(m.group(0))
    owners, roles = [], []
    for o in doc.findall("reportingOwner"):
        owners.append(text(o, "reportingOwnerId/rptOwnerName"))
        rel = o.find("reportingOwnerRelationship")
        if rel is None:
            continue
        if text(rel, "officerTitle"):
            roles.append(text(rel, "officerTitle"))
        elif text(rel, "isDirector") in ("1", "true"):
            roles.append("Director")
        elif text(rel, "isTenPercentOwner") in ("1", "true"):
            roles.append("10% Owner")
    rows = []
    for t in doc.findall("nonDerivativeTable/nonDerivativeTransaction"):
        shares = number(text(t, "transactionAmounts/transactionShares"))
        price = number(text(t, "transactionAmounts/transactionPricePerShare"))
        rows.append({
            "date": text(t, "transactionDate")[:10],
            "ticker": text(doc, "issuer/issuerTradingSymbol").upper(),
            "company": text(doc, "issuer/issuerName"),
            "insider": ", ".join(owners),
            "role": ", ".join(dict.fromkeys(roles)),
            "code": text(t, "transactionCoding/transactionCode"),
            "shares": shares,
            "price": price,
            "value": shares * price if shares and price else None,
            "plan": text(doc, "aff10b5One") in ("1", "true"),
            "url": url.replace(".txt", "-index.htm"),
        })
    return rows


def refresh():
    with lock:
        if state["loading"]:
            return
        state["loading"] = True
    error = None
    try:
        filings = {}
        for start in (0, 100):
            filings.update(parse_feed(fetch(FEED.format(start))))
        seen = set(state["seen"])
        failed = 0
        for acc, url in filings.items():
            if acc in seen:
                continue
            try:
                rows = parse_filing(fetch(url), url)
            except Exception as e:  # 실패한 공시는 다음에 다시 시도
                failed += 1
                print("건너뜀:", acc, e)
                continue
            with lock:
                state["trades"] = sorted(state["trades"] + rows,
                                         key=lambda r: r["date"], reverse=True)[:5000]
                state["seen"] = (state["seen"] + [acc])[-20000:]
        if failed:
            error = f"공시 {failed}건을 가져오지 못했습니다"
        with lock:
            state["updated"] = time.strftime("%Y-%m-%d %H:%M")
            CACHE.write_text(json.dumps({k: state[k] for k in ("trades", "seen", "updated")}),
                             encoding="utf-8")
    except Exception as e:
        error = f"SEC 접속 실패: {e}"
        print(error)
    finally:
        with lock:
            state["error"] = error
            state["loading"] = False


class Handler(BaseHTTPRequestHandler):
    def do_GET(self):
        if self.path == "/":
            self.reply((BASE / "index.html").read_bytes(), "text/html")
        elif self.path.split("?")[0] == "/trades.json":
            with lock:
                body = json.dumps({k: v for k, v in state.items() if k != "seen"})
            self.reply(body.encode(), "application/json")
        else:
            self.send_error(404)

    def reply(self, body, kind):
        self.send_response(200)
        self.send_header("Content-Type", f"{kind}; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, *args):
        pass


def loop():
    while True:
        refresh()
        time.sleep(REFRESH_SEC)


def build():
    """GitHub Actions용: 한 번 수집해서 _site/ 폴더에 정적 사이트를 만든다."""
    global contact
    contact = os.environ.get("SEC_EMAIL", "").strip()
    if "@" not in contact:
        sys.exit("SEC_EMAIL 비밀값이 없습니다")
    if CACHE.exists():
        state.update(json.loads(CACHE.read_text(encoding="utf-8")))
    before = len(state["seen"])
    refresh()
    if state["error"] and len(state["seen"]) == before:
        sys.exit(state["error"])
    out = BASE / "_site"
    out.mkdir(exist_ok=True)
    (out / "index.html").write_bytes((BASE / "index.html").read_bytes())
    public = {"trades": state["trades"][:2000], "updated": state["updated"], "error": state["error"]}
    (out / "trades.json").write_text(json.dumps(public), encoding="utf-8")


if __name__ == "__main__":
    if sys.argv[1:] == ["--build"]:
        build()
        sys.exit()
    if len(sys.argv) != 2 or "@" not in sys.argv[1]:
        sys.exit("사용법: python app.py 내이메일@example.com")
    contact = sys.argv[1]
    if CACHE.exists():
        state.update(json.loads(CACHE.read_text(encoding="utf-8")))
    server = ThreadingHTTPServer(("127.0.0.1", PORT), Handler)
    threading.Thread(target=loop, daemon=True).start()
    print(f"http://localhost:{PORT}  (종료: Ctrl+C)")
    server.serve_forever()
