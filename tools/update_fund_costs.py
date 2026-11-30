"""
Maverick Investor — monthly expense-ratio (TER) refresh from AMFI.

AMFI publishes every scheme's daily expense ratio on
https://www.amfiindia.com/ter-of-mf-schemes. That page's own "Download Excel"
button calls the endpoint used here, one fund house at a time; the owner
approved reading it in Nov 2026 (AMFI's robots.txt allows it).

For each fund in data/candidates.json that carries an `amfi` block
({"mfId": fund house id, "nsdl": NSDL scheme code}), this takes the latest
Direct Plan Total TER for the current month (falling back to last month
before AMFI posts the new month) and writes it to the fund's `ter`, with
`terAsOf`. Matching is on the NSDL code, so scheme renames don't break it.

Safety, because TER is 15% of every fund's score:
  - a change of more than MAX_JUMP percentage points is NOT applied; it is
    reported so a person can check it (run with --accept to take it)
  - a fund that can't be found keeps its old figure and is reported
  - nothing is written if fewer than MIN_COVERAGE of funds were found

AUM is not in this data and stays a manual quarterly figure
(tools/import_fund_costs.py).

Stdlib only. Run:
    python tools/update_fund_costs.py            # monthly
    python tools/update_fund_costs.py --dry-run  # show the changes only
    python tools/update_fund_costs.py --accept   # also apply held-back jumps
"""
import datetime
import io
import json
import os
import sys
import tempfile
import time
import urllib.request
import xml.etree.ElementTree as ET
import zipfile

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
CANDIDATES = os.path.join(ROOT, "MaverickInvestor", "data", "candidates.json")
URL = ("https://www.amfiindia.com/api/populate-te-rdata-revised"
       "?MF_ID={mf}&Month={month}&strCat=-1&strType=-1&excel=true")
UA = {"User-Agent": "MaverickInvestorBot/1.0 (+https://maverickinvestor.in)"}
MAX_JUMP = 0.30        # percentage points
MIN_COVERAGE = 0.80
PAUSE = 3              # seconds between requests to AMFI
NS = "{http://schemas.openxmlformats.org/spreadsheetml/2006/main}"


def read_xlsx(blob):
    """Rows of the first sheet as lists of str/float (no openpyxl needed)."""
    z = zipfile.ZipFile(io.BytesIO(blob))
    shared = []
    if "xl/sharedStrings.xml" in z.namelist():
        for si in ET.fromstring(z.read("xl/sharedStrings.xml")).iter(NS + "si"):
            shared.append("".join(t.text or "" for t in si.iter(NS + "t")))
    sheet = sorted(n for n in z.namelist() if n.startswith("xl/worksheets/sheet"))[0]
    rows = []
    for row in ET.fromstring(z.read(sheet)).iter(NS + "row"):
        out = {}
        for c in row.iter(NS + "c"):
            ref = "".join(ch for ch in c.get("r") if ch.isalpha())
            col = 0
            for ch in ref:
                col = col * 26 + ord(ch) - 64
            t, v = c.get("t"), c.find(NS + "v")
            if t == "s" and v is not None:
                val = shared[int(v.text)]
            elif t == "inlineStr":
                val = "".join(x.text or "" for x in c.iter(NS + "t"))
            elif v is not None and v.text is not None:
                try:
                    val = float(v.text)
                except ValueError:
                    val = v.text
            else:
                val = None
            out[col - 1] = val
        rows.append([out.get(i) for i in range(max(out) + 1)] if out else [])
    return rows


def excel_date(v):
    if isinstance(v, float):
        return datetime.date(1899, 12, 30) + datetime.timedelta(days=int(v))
    return datetime.date.fromisoformat(str(v)[:10])


def fetch(mf, month):
    req = urllib.request.Request(URL.format(mf=mf, month=month), headers=UA)
    with urllib.request.urlopen(req, timeout=120) as r:
        blob = r.read()
    if not blob.startswith(b"PK"):
        raise ValueError("not an Excel file")
    latest = {}  # nsdl -> (date, direct TER)
    for r in read_xlsx(blob)[1:]:
        if len(r) < 15 or not r[0] or r[14] is None:
            continue
        d, ter = excel_date(r[4]), float(r[14])
        if r[0] not in latest or d > latest[r[0]][0]:
            latest[r[0]] = (d, ter)
    return latest


def dump_candidates(cand):
    """candidates.json's own layout: indented, one fund per line."""
    tokens = {}
    def tok(f):
        key = f"@@FUND{len(tokens)}@@"
        tokens[key] = "{ " + json.dumps(f, ensure_ascii=False)[1:-1] + " }"
        return key
    shell = json.loads(json.dumps(cand))
    for c in shell["categories"].values():
        c["funds"] = [tok(f) for f in c["funds"]]
    text = json.dumps(shell, indent=2, ensure_ascii=False)
    for key, line in tokens.items():
        text = text.replace(f'"{key}"', line)
    return text + "\n"


def main():
    dry, accept = "--dry-run" in sys.argv, "--accept" in sys.argv
    cand = json.load(open(CANDIDATES, encoding="utf-8"))
    funds = [f for c in cand["categories"].values() for f in c["funds"] if f.get("amfi")]
    today = datetime.date.today()
    this_m = today.strftime("%m-%Y")
    prev = (today.replace(day=1) - datetime.timedelta(days=1)).strftime("%m-%Y")

    found = {}
    for i, mf in enumerate(sorted({f["amfi"]["mfId"] for f in funds})):
        if i:
            time.sleep(PAUSE)
        try:
            data = fetch(mf, this_m)
        except Exception as e:
            print(f"fund house {mf}: {this_m} failed ({type(e).__name__}); trying {prev}")
            data = {}
        want = [f["amfi"]["nsdl"] for f in funds if f["amfi"]["mfId"] == mf]
        if any(n not in data for n in want):
            time.sleep(PAUSE)
            try:
                older = fetch(mf, prev)
                data = {**older, **data}
            except Exception as e:
                print(f"fund house {mf}: {prev} failed ({type(e).__name__})")
        found.update({n: data[n] for n in want if n in data})

    changes, held, missing = [], [], []
    for f in funds:
        hit = found.get(f["amfi"]["nsdl"])
        if not hit:
            missing.append(f["label"]); continue
        d, ter = hit
        ter = round(ter, 2)
        old = f.get("ter")
        if old is not None and abs(ter - old) > MAX_JUMP and not accept:
            held.append(f"{f['label']}: {old:.2f}% → {ter:.2f}% (AMFI, {d:%d %b %Y})")
            continue
        if old != ter or f.get("terAsOf") != d.isoformat():
            changes.append(f"{f['label']}: {old}% → {ter:.2f}% (as of {d:%d %b %Y})")
        if not dry:
            f["ter"], f["terAsOf"] = ter, d.isoformat()

    coverage = 1 - len(missing) / len(funds) if funds else 0
    print(f"{len(funds) - len(missing)}/{len(funds)} funds found on AMFI")
    for line in changes:
        print("  changed:", line)
    for line in held:
        print("  HELD (jump over 0.30 pts, needs a person; rerun with --accept):", line)
    for name in missing:
        print("  NOT FOUND on AMFI, kept old figure:", name)
    if coverage < MIN_COVERAGE:
        sys.exit(f"only {coverage:.0%} of funds found — candidates.json left unchanged")
    if dry:
        return
    cand["terUpdatedOn"] = today.isoformat()
    fd, tmp = tempfile.mkstemp(dir=os.path.dirname(CANDIDATES), suffix=".tmp")
    with os.fdopen(fd, "w", encoding="utf-8") as fh:
        fh.write(dump_candidates(cand))
    os.replace(tmp, CANDIDATES)
    print("wrote", CANDIDATES)
    if held:
        sys.exit(2)   # written, but a person needs to look at the held changes


if __name__ == "__main__":
    main()
