#!/usr/bin/env python3
"""CVR (contingent value right) tracker.

Searches SEC EDGAR full-text search for filings that mention a contingent value
right, works out what happened, and sends an ntfy push for:

  NEW / PROPOSED      a deal, dividend or spin-off that gives shareholders a CVR
  AMENDED             a known CVR deal's agreement was amended
  RECORD DATE         the date you must own the stock by to get the CVR
  CLOSED / TERMINATED the deal finished or was called off
  HIT / PAYMENT       a CVR milestone was achieved, or money was paid / is due
  MISSED / ENDED      a milestone was missed, or the CVR expired / was cancelled
  DEADLINE            30 and 7 days before a CVR deadline in state/cvr_deals.json

Everything shown comes from the filing. The key sentence is quoted word for word
and anything that could not be read says "not found" (never guessed). No stock
prices are fetched (owner's decision).

Standard library only. Environment variables:
  NTFY_TOPIC       ntfy topic for CVR alerts (required to send)
  SEC_USER_AGENT   "AppName email@example.com" (required by SEC)
"""
from __future__ import annotations

import argparse
import html as htmlmod
import json
import os
import re
import sys
import time
import traceback
import urllib.error
import urllib.parse
import urllib.request
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from zoneinfo import ZoneInfo

ROOT = Path(__file__).resolve().parent
STATE_DIR = ROOT / "state"
SEEN_FILE = STATE_DIR / "cvr_seen.json"
DEALS_FILE = STATE_DIR / "cvr_deals.json"
HEALTH_FILE = STATE_DIR / "cvr_health.json"
ALERT_LOG = STATE_DIR / "cvr_alerts.jsonl"

ET_TZ = ZoneInfo("America/New_York")
SEARCH = "https://efts.sec.gov/LATEST/search-index?"
PHRASES = ('"contingent value right"', '"contingent value rights"')
# Searching a base form type also returns its amendments (8-K -> 8-K/A).
DEAL_FORMS = ("8-K", "6-K", "425", "DEFA14A", "SC TO-T", "SC TO-C",
              "SC 14D9", "SC14D9C")
REPORT_FORMS = ("10-Q", "10-K", "20-F")
LOOKBACK_DAYS = 6
SEEN_KEEP_DAYS = 60
REMIND_DAYS = (30, 7)
RECENT_DAYS = 200          # older outcomes repeated in a filing are not news

NTFY_TOPIC = os.environ.get("NTFY_TOPIC", "").strip()
NTFY_SERVER = os.environ.get("NTFY_SERVER", "https://ntfy.sh").rstrip("/")
USER_AGENT = os.environ.get("SEC_USER_AGENT", "").strip()

_last_request = 0.0
_tickers: dict[int, str] | None = None


def log(msg: str) -> None:
    print(f"[{datetime.now(ET_TZ):%Y-%m-%d %H:%M:%S %Z}] {msg}", flush=True)


# --------------------------------------------------------------------------- HTTP
def sec_get(url: str, retries: int = 5) -> bytes:
    """GET from SEC with the required User-Agent, <=8 req/s, and retries.
    Full-text search sometimes answers HTTP 500, so those are retried too."""
    global _last_request
    if not USER_AGENT:
        raise SystemExit("SEC_USER_AGENT is not set (SEC requires 'Name email').")
    err = None
    for attempt in range(retries):
        wait = 0.125 - (time.monotonic() - _last_request)
        if wait > 0:
            time.sleep(wait)
        _last_request = time.monotonic()
        req = urllib.request.Request(url, headers={"User-Agent": USER_AGENT})
        try:
            with urllib.request.urlopen(req, timeout=40) as resp:
                return resp.read()
        except urllib.error.HTTPError as e:
            if e.code == 404:
                raise
            err = e
        except (urllib.error.URLError, TimeoutError, ConnectionError) as e:
            err = e
        time.sleep(2 ** attempt)
    raise RuntimeError(f"SEC request failed after {retries} tries: {url} ({err})")


def ntfy_send(title: str, message: str, priority: int = 3, tags=None,
              click: str | None = None, actions=None) -> None:
    if not NTFY_TOPIC:
        raise RuntimeError("NTFY_TOPIC is not set")
    body = {"topic": NTFY_TOPIC, "title": title, "message": message,
            "priority": priority, "tags": tags or []}
    if click:
        body["click"] = click
    if actions:
        body["actions"] = actions
    req = urllib.request.Request(NTFY_SERVER, data=json.dumps(body).encode(),
                                 headers={"Content-Type": "application/json"})
    for attempt in range(3):
        try:
            with urllib.request.urlopen(req, timeout=20) as resp:
                resp.read()
                return
        except Exception as e:  # noqa: BLE001
            # never print the request: the topic name is private
            log(f"ntfy send failed (attempt {attempt + 1}): {type(e).__name__}")
            time.sleep(2 ** attempt)
    raise RuntimeError("ntfy send failed")


def tickers() -> dict[int, str]:
    """CIK -> first listed ticker, from SEC's company_tickers.json."""
    global _tickers
    if _tickers is None:
        data = json.loads(sec_get("https://www.sec.gov/files/company_tickers.json"))
        _tickers = {}
        for v in data.values():
            _tickers.setdefault(int(v["cik_str"]), v["ticker"])
    return _tickers


# --------------------------------------------------------------------------- search
def search(start: date, end: date, forms=DEAL_FORMS + REPORT_FORMS) -> list[dict]:
    """Every filing in the date range that contains a CVR phrase, by accession."""
    out: dict[str, dict] = {}
    for phrase in PHRASES:
        for form in forms:
            got = 0
            for page in range(20):
                q = urllib.parse.urlencode({
                    "q": phrase, "forms": form, "dateRange": "custom",
                    "startdt": str(start), "enddt": str(end), "from": page * 100})
                hits = json.loads(sec_get(SEARCH + q))["hits"]
                for h in hits["hits"]:
                    acc, fn = h["_id"].split(":", 1)
                    s = h["_source"]
                    f = out.setdefault(acc, {
                        "acc": acc, "form": s["form"], "date": s["file_date"],
                        "names": s["display_names"], "items": s.get("items") or [],
                        "ciks": [int(c) for c in s["ciks"]], "docs": {}})
                    f["docs"][fn] = s.get("file_type") or ""
                got += len(hits["hits"])
                if not hits["hits"] or got >= hits["total"]["value"]:
                    break
    return sorted(out.values(), key=lambda f: (f["date"], f["acc"]))


def folder(f: dict) -> str:
    return (f"https://www.sec.gov/Archives/edgar/data/{f['ciks'][0]}/"
            f"{f['acc'].replace('-', '')}/")


def index_url(f: dict) -> str:
    return folder(f) + f"{f['acc']}-index.htm"


def watch_known(deals: dict, since: date) -> list[dict]:
    """8-Ks reporting a closing or termination by companies in open CVR deals.
    Those filings do not always repeat the words 'contingent value right'."""
    out = []
    for cik in sorted({d["cik"] for d in deals.values()
                       if d["status"] in ("announced", "proposed") and d.get("cik")}):
        r = json.loads(sec_get(f"https://data.sec.gov/submissions/CIK{cik:010d}.json"))
        rec = r["filings"]["recent"]
        for form, acc, doc, day, items in zip(
                rec["form"], rec["accessionNumber"], rec["primaryDocument"],
                rec["filingDate"], rec["items"]):
            if day < str(since):
                break
            its = items.split(",")
            if form == "8-K" and doc and ({"1.02", "2.01"} & set(its)):
                out.append({"acc": acc, "form": form, "date": day, "items": its,
                            "names": [r["name"]], "ciks": [cik], "docs": {doc: "8-K"}})
    return out


# --------------------------------------------------------------------------- text
def html_text(raw: bytes) -> str:
    t = raw.decode("utf-8", errors="ignore")
    if "<" in t[:2000] and ">" in t[:2000]:
        t = re.sub(r"(?is)<(script|style|ix:header)\b.*?</\1>", " ", t)
        # styling tags can sit inside a word or number, so they leave no space
        t = re.sub(r"(?i)</?(?:span|font|b|i|u|em|strong|a|ix:\w+)(?:\s[^>]*)?>", "", t)
        t = re.sub(r"<[^>]+>", " ", t)
    t = htmlmod.unescape(t).replace("\xa0", " ").replace("\u200b", "")
    return re.sub(r"\s+", " ", t)


def skip_doc(ftype: str) -> bool:
    """Contracts and charters: their CVR wording is definitions, not news."""
    return bool(re.match(r"EX-(2|3|4|10|101|104)\b", ftype.upper()))


def filing_text(f: dict) -> str:
    """Text of the filing's own pages and press releases (main document first)."""
    docs = [(fn, ty) for fn, ty in f["docs"].items()
            if not skip_doc(ty) and re.search(r"\.(htm|html|txt)$", fn, re.I)]
    docs.sort(key=lambda d: (d[1].upper().startswith("EX"), d[1]))
    out = []
    for fn, _ in docs[:4]:
        t = html_text(sec_get(folder(f) + fn))
        t = re.sub(r"^.{0,120}?\.htm\s+(?:EX-[\d.]+\s+)*(?:Exhibit [\d.]+\s+)?", "", t, flags=re.I)
        if re.search(r"rights agreement|merger agreement|plan of merger", t[:300], re.I) \
                and re.search(r"by and (?:among|between)|table of contents", t[:1500], re.I) \
                and not re.search(r"item \d\.\d\d|current report", t[:6000], re.I):
            continue  # the exhibit is a contract, whatever its label says
        if f["form"].startswith(("SC TO", "SC 14D9")):
            t = t[:30000]  # the offer's terms; later pages retell old, rejected bids
        out.append(t)
    return " \n ".join(out)


_ABBR = re.compile(r"\b(Inc|Corp|Co|Ltd|U\.S|No|Dr|Mr|Ms|St|Nos|Sec|vs|L\.P|N\.A|Jan|Feb|"
                   r"Aug|Sept|Sep|Oct|Nov|Dec|p\.m|a\.m|P\.M|A\.M)\.")


def sentences(t: str) -> list[str]:
    t = _ABBR.sub(lambda m: m.group(1) + "\x01", t)
    parts = re.split(r"(?<=[a-z0-9\)\]”\"’%®™])[.!?]\s+(?=[A-Z“\"(•●])|\s*[•●·]\s+|\s\n\s", t)
    return [p.replace("\x01", ".").strip() for p in parts if p and p.strip()]


CVR = re.compile(r"\bCVRs?\b|contingent value rights?", re.I)
BOILER = re.compile(r"phantom|stock appreciation|equity appreciation|performance units"
                    r"|performance shares|earn-?outs?\W{1,4}(?:and |or )?contingent value"
                    r"|enterprise value of the target|restricted payments?", re.I)
CAUTION = re.compile(r"forward-looking|uncertaint|there can be no assurance|risks? (?:that|related|and)"
                     r"|\bmay not\b|could (?:cause|give rise)|possibility that", re.I)
PUBLIC = re.compile(r"(?:stock|share|stake)holders|per share|(?:each|every) (?:\w+ ){0,5}"
                    r"shares?|holders? of (?:record|(?:\w+ ){0,4}(?:stock|shares))", re.I)
# Accounts and annual/quarterly reports retell old deals: only outcomes are news there.
ACCOUNTS = re.compile(r"condensed (?:consolidated|interim)|management.s discussion and analysis"
                      r"|interim financial (?:statements|report)|notes to (?:the )?(?:unaudited )?"
                      r"(?:condensed )?(?:pro forma |consolidated )", re.I)
ANNOUNCE = re.compile(r"(?:announces?|announced|entered into|enters? into)[^.;]{0,120}"
                      r"(?:definitive|merger agreement|business combination)", re.I)
EXHIBITS = re.compile(r"exhibit (?:number|no\.?) |SIGNATURES|cover page interactive", re.I)
MONTHS = ("January|February|March|April|May|June|July|August|September|October|"
          "November|December")
DATE_RE = re.compile(rf"\b({MONTHS})\s+(\d{{1,2}}),?\s+(\d{{4}})", re.I)


def dates_in(s: str) -> list[date]:
    out = []
    for m in DATE_RE.finditer(s):
        try:
            out.append(datetime.strptime(f"{m[1].title()} {m[2]} {m[3]}", "%B %d %Y").date())
        except ValueError:
            pass
    return out


def clip(s: str, n: int = 330) -> str:
    s = re.sub(r"\s+([,.;)”])", r"\1", re.sub(r"\s+", " ", s)).strip()
    s = re.sub(r"[.] \d{1,3}$", "", s)  # stray page or list number
    return s if len(s) <= n else s[:n].rsplit(" ", 1)[0] + " …"


def around(s: str, pos: int, n: int = 330) -> str:
    """A word-for-word piece of a long sentence around the matched words."""
    if len(s) <= n:
        return clip(s, n)
    a = max(0, pos - n // 2)
    if a:
        a = s.find(" ", a) + 1
    return ("… " if a else "") + clip(s[a:], n)


# --------------------------------------------------------------------------- outcomes
COND = re.compile(r"\b(if|whether|unless|until|assum\w+|may|might|would|could|will be|upon|"
                  r"in the event|to the extent|subject to|prior to the date|when|once|"
                  r"shall|should|expected to|must|in which|contingent)\b", re.I)
OUTCOMES = [
    ("ENDED", re.compile(r"\b(?:CVRs?|contingent value rights?)\b(?:(?!\bif\b)[^.;]){0,90}?\bexpired\b"
                         r"|\bCVR agreements?\b[^.;]{0,60}?\bterminated\b"
                         r"|no payments? (?:was|were|has been|have been) made (?:to|under|on)"
                         r"|\bCVR agreements?,? includ[^;]{0,400}?\bwill terminate", re.I)),
    ("MISSED", re.compile(r"milestones? (?:\w+ ){0,3}(?:was|were|has|have) not (?:been )?"
                          r"(?:met|achieved|satisfied)|(?:did not|failed to) (?:achieve|meet) "
                          r"(?:the|any|this) [^.;]{0,60}milestones?", re.I)),
    ("HIT", re.compile(r"milestones?\b[^.;]{0,70}?\b(?:was|were|has been|have been) "
                       r"(?:achieved|met|satisfied)\b"
                       r"|\bachieved (?:a|the|its) [^.;]{0,50}milestone\b"
                       r"|has become obligated to pay"
                       r"|\btriggered (?:a|the|an) [^.;]{0,50}payment to", re.I)),
    ("WARNING", re.compile(r"(?:more challenging|unlikely|less likely|(?:do|does|did) ?no ?t (?:currently )?"
                           r"expect|no longer expects?)(?! to receive)[^.;]{0,70}(?:milestone|payout|CVR payment)", re.I)),
    ("PAYMENT", re.compile(r"\bper CVR\b[^.;]{0,60}? will be distributed"
                           r"|distribution \((?:payable|paid) on"
                           r"|(?:was|were) (?:\w+ )?paid (?:to|during|in|on)\b", re.I)),
]


def find_outcomes(sents: list[str], filed: date, report: bool) -> list[dict]:
    """Past-tense statements that a CVR milestone was hit/missed, paid or ended."""
    found = {}
    for i, s in enumerate(sents):
        if BOILER.search(s) or CAUTION.search(s) or EXHIBITS.search(s):
            continue
        here = bool(CVR.search(s))
        near = here or (i and CVR.search(sents[i - 1])) or \
            (i + 1 < len(sents) and CVR.search(sents[i + 1]))
        if not near:
            continue
        for kind, rx in OUTCOMES:
            m = rx.search(s)
            if not m:
                continue
            if kind in ("ENDED", "PAYMENT") and not here:
                continue
            if kind not in ("ENDED", "WARNING") and COND.search(re.sub(r"will be distributed", "", s[max(0, m.start() - 160):m.end()])):
                continue
            if kind == "ENDED" and COND.search(s[max(0, m.start() - 20):m.end()]
                                               .split("includ")[0]):
                continue
            if kind == "HIT" and re.search(r"\bno other\b|\bnot\b|\bnone\b|\bno\b",
                                           s[max(0, m.start() - 40):m.end()], re.I):
                continue
            if kind == "PAYMENT" and re.search(r"\bnot paid|base purchase price|options?\b|RSU|no cash was",
                                               s[max(0, m.start() - 160):m.end()], re.I):
                continue
            lo, hi = max(0, m.start() - 260), m.end() + 260
            if kind == "PAYMENT":  # the pay date, which can be just ahead
                pd = re.search(r"(?:paid|payable|distributed)(?: to[^.;]{0,60}?)? (?:on|during[^.;]{0,30}?"
                               r"ended)(?: or about)? (\w+ \d{1,2}, \d{4})", s[m.start():], re.I)
                ds = dates_in(pd[1]) if pd else []
                ds = [d for d in ds if d <= filed + timedelta(days=60)]
            else:
                ds = [d for d in dates_in(s[lo:hi]) if d <= filed]
            when = max(ds) if ds else None
            fresh = kind == "WARNING" or (when and (filed - when).days <= RECENT_DAYS) or (
                not when and not report) or (
                not when and re.search(r"three months ended|quarter of " + str(filed.year), s))
            k = (kind, str(when))
            if k not in found:
                found[k] = {"kind": kind, "when": str(when) if when else None,
                            "fresh": bool(fresh), "quote": around(s, m.start())}
            break
    out = list(found.values())  # an undated repeat of a dated outcome is the same news
    dated = {o["kind"] for o in out if o["when"] and o["fresh"]}
    return [o for o in out if o["when"] or o["kind"] not in dated]


# --------------------------------------------------------------------------- terms
MONEY = r"(?:US|C|USD ?)?\$\s?(\d{1,3}(?:,\d{3})*(?:\.\d+)?)"
CASH_RES = [
    re.compile(MONEY + r"(?! ?(?:million|billion))(?: in| per)[^.;$]{0,60}?(?:in cash|cash|per share)", re.I),
    re.compile(r"cash (?:in an amount )?equal to " + MONEY + r"(?! ?(?:million|billion))", re.I),
    re.compile(MONEY + r"(?! ?(?:million|billion)) \([^)]{0,80}\) in cash", re.I),
]
MAX_RES = [
    re.compile(r"up to (?:an? (?:additional |aggregate (?:amount )?of )*)?" + MONEY +
               r"( ?(?:million|billion))?", re.I),
    re.compile(MONEY + r"()(?! ?(?:million|billion)) (?:in cash )?(?:per (?:share|CVR)|in cash)", re.I),
]


def terms(t: str, sents: list[str]) -> dict:
    """Cash per share, most the CVR can pay, tradability, type, key sentence."""
    out = {"cash": None, "max": None, "tradable": None, "kind": None, "quote": None, "amounts": None}
    good = [s for s in sents if CVR.search(s) and not BOILER.search(s)
            and not CAUTION.search(s)]
    issue = [s for s in good if PUBLIC.search(s) and ISSUES.search(s) and not NOT_ISSUE.search(s)] \
        or [s for s in good if PUBLIC.search(s)] or good
    key = None
    for rx in (r"\bplus\b|right to receive|entitl", r"will receive|to receive|receive",
               r"dividend|distribut|issue"):
        key = next((s for s in issue if re.search(rx, s, re.I)), None)
        if key:
            break
    key = key or (issue[0] if issue else None)
    if not key:
        return out
    m = CVR.search(key)
    out["quote"] = around(key, m.start(), 420)
    # cash: only from the words just before the CVR in the same sentence
    for s in [key] + [x for x in issue if x is not key][:6]:
        c = CVR.search(s)
        before, after = s[max(0, c.start() - 420):c.start()], s[c.end():c.end() + 420]
        if not out["cash"] and re.search(r"cash", before + after[:40], re.I):
            for rx in CASH_RES:
                ms = list(rx.finditer(before))
                if ms:
                    out["cash"] = float(ms[-1][1].replace(",", ""))
                    break
        if not out["max"]:
            for rx in MAX_RES:
                x = next((x for x in rx.finditer(after) if float(x[1].replace(",", "")) >= 0.05
                          and ((x[2] or "").strip() or float(x[1].replace(",", "")) < 1000)
                          and "par value" not in after[max(0, x.start() - 25):x.end() + 12]), None)
                if x:
                    unit = (x[2] or "").strip().lower()
                    out["max"] = f"${x[1]} {unit} in total" if unit else f"${x[1]} per CVR"
                    break
        if not out["max"] and not out.get("amounts"):
            am = [m[0].strip() for m in re.finditer(MONEY + r" (?:million|billion)", after, re.I)]
            out["amounts"] = ", ".join(dict.fromkeys(am)) or None
    blob = " ".join(good)
    if re.search(r"non-?\s?(?:transfer|trad)e?able|not (?:be )?(?:transferable|tradable)"
                 r"|not (?:be )?listed", blob, re.I):
        out["tradable"] = "No (non-tradable)"
    elif re.search(r"CVRs? (?:is|are|will be) (?:listed|traded)|freely tradable", blob, re.I):
        out["tradable"] = "Yes, per the filing"
    if re.search(r"net proceeds|gross proceeds|legacy assets|monetiz|disposition agreement|"
                 r"sale, licens", blob, re.I):
        out["kind"] = "leftover assets"
    if re.search(r"VWAP|average (?:closing )?(?:share |stock )?price", blob, re.I):
        out["kind"] = "stock price"
    if out["cash"] or not out["kind"]:
        if re.search(r"milestone|approv|net sales|revenue", blob, re.I):
            out["kind"] = "milestone"
    if not out["cash"] and re.search(r"(?:special )?dividend of|plan to issue one", blob, re.I) \
            and not re.search(r"\bmerger\b", t[:20000], re.I):
        out["kind"] = "dividend" + (f" ({out['kind']})" if out["kind"] else "")
    return out


_D = rf"((?:{MONTHS})\s+\d{{1,2}},?\s+\d{{4}})"
_RD = r"(?:\w+ ){0,3}record date"
RECORD_RES = [  # only wording that ties the date to the record date itself
    re.compile(_D + r"[^.;“\"(]{0,40}\((?:the|such date,? the)[^)“\"]{0,30}[“\"]\s*" + _RD, re.I),
    re.compile(_D + r"(?:, subject to [^,;.]{0,80},)? as the " + _RD, re.I),
    re.compile(r"record date (?:for [^.;]{0,120}? )?(?:will be|is|was|:|of|has been set (?:as|for))\s+"
               r"(?:expected to be )?(?:the close of business on )?" + _D, re.I),
    re.compile(r"of record[^.;]{0,40}? (?:as of|on|at) (?:the )?(?:close of business )?"
               r"(?:[\d:]+ [ap]\.?m\.?,? [\w ]{0,15},? )?(?:on )?" + _D, re.I),
    re.compile(r"(?:of record|record holders?)[^.;]{0,90}?(?:close of business|[ap]\.m\.,? [\w ]{0,15}time),? on "
               + _D, re.I),
    re.compile(r"outstanding (?:at|as of) the close of business on " + _D, re.I),
]
DEFINED_RD = re.compile(_D + r"[^“\"]{0,120}\((?:the|such date,? the)[^)“\"]{0,30}[“\"]\s*Record Date", re.I)


def record_date(sents: list[str], filed: date) -> tuple[date | None, str] | None:
    """A record date (today or later) for receiving the CVR. The date is only read
    from explicit wording; (None, quote) means one was announced but not readable."""
    unread = None
    for i, s in enumerate(sents):
        if BOILER.search(s) or CAUTION.search(s) or not re.search(r"of record|record date", s, re.I):
            continue
        prev = sents[i - 1] if i else ""
        if not (CVR.search(s) or (CVR.search(prev) and re.search(r"record date", s, re.I))
                or re.search(r"pre-closing distribution", s, re.I) and CVR.search(" ".join(sents[max(0, i - 4):i]))):
            continue
        if not re.search(r"distribut|dividend|receive|issue|entitled", s + prev, re.I):
            continue
        if re.search(r"entitled to vote", s, re.I):
            continue
        for rx in RECORD_RES:
            m = rx.search(s)
            if m:
                d = dates_in(m[1])
                if d and d[0] >= filed:
                    return d[0], around(s, m.start())
                break
        else:
            if re.search(r"(?:fixed|set|determined)[^.;]{0,120}record date", s, re.I) and not dates_in(
                    re.sub(r"^On .{0,20}\d{4},", "", s)):
                full = " ".join(sents[:i + 1])
                m = None
                for m in DEFINED_RD.finditer(full):
                    pass
                d = dates_in(m[1]) if m else []
                if d and d[0] >= filed:
                    return d[0], around(s, 0)
                if re.search(r"\b(?:fixed|established|has set)\b[^.;]{0,120}record date", s, re.I):
                    unread = unread or (None, around(s, 0))
    return unread


DEADLINE_RE = re.compile(
    r"(?:on or (?:prior to|before)|prior to|by|before|no later than|ending|ended|through|until|"
    r"expire[sd]? on|outside date[^.;]{0,30}?)\s+(?:and including )?(?:the close of business on )?"
    rf"((?:{MONTHS})\s+\d{{1,2}},?\s+\d{{4}})", re.I)


def deadlines(sents: list[str], filed: date) -> list[dict]:
    """Future dates in sentences about the CVR's milestones (auto-read)."""
    out = {}
    for i, s in enumerate(sents):
        if BOILER.search(s):
            continue
        if not (CVR.search(s) or (i and CVR.search(sents[i - 1]))):
            continue
        if not re.search(r"milestone|expir|approv|net sales|term of the CVR|achiev", s, re.I):
            continue
        if re.search(r"of record|record date|merger agreement may be terminated"
                     r"|\bRSUs?\b|\boptions?\b|employ|vest(?:ing|ed)?\b|outside date.{0,40}merger", s, re.I):
            continue
        for m in DEADLINE_RE.finditer(s):
            d = dates_in(m[1])
            if d and d[0] > filed + timedelta(days=20):
                out.setdefault(str(d[0]), {"date": str(d[0]), "auto": True,
                                           "what": around(s, m.start(), 220)})
    return sorted(out.values(), key=lambda x: x["date"])[:6]


# --------------------------------------------------------------------------- deals
def short_name(name: str) -> str:
    n = re.sub(r"\s*\(.*$", "", name)
    n = re.sub(r"[,.]? ?\b(Inc|Corp|Corporation|Ltd|Limited|plc|LLC|N\.?V|S\.?A|Co|Company|"
               r"Holdings?|Group|/DE/|\\DE\\).*$", "", n, flags=re.I)
    return n.strip(" ,.")


def ticker_of(f: dict, cik: int, name: str) -> str | None:
    t = tickers().get(cik)
    if not t:
        m = re.search(r"\(([A-Z][A-Z0-9.\-, ]{0,60})\)\s+\(CIK", name)
        t = m[1].split(",")[0].strip() if m else None
    if t and re.search(r"-P[A-Z]?$", t):
        return None
    return t


def named_tickers(t: str) -> list[str]:
    out = []
    for m in re.finditer(r"\((?:[^()]{0,40}?)(?:Nasdaq|NYSE|New York Stock Exchange)[^():]{0,40}:"
                         r"\s*[“\"]?([A-Z][A-Z.]{0,5})\b", t, re.I):
        if m[1].isupper() and m[1] not in out:
            out.append(m[1])
    return out


def match_deal(f: dict, t: str, deals: dict) -> str | None:
    """The saved deal this filing is about, if any."""
    live = {k: d for k, d in deals.items() if d["status"] != "terminated"}
    for k, d in live.items():
        if d.get("cik") in f["ciks"]:
            return k
    named = set(named_tickers(t))
    for k, d in live.items():
        nm = d.get("match") or short_name(d["name"])
        hit = (d.get("ticker") in named) or \
            (len(nm) >= 5 and re.search(rf"\b{re.escape(nm)}\b", t, re.I))
        if hit and (set(d.get("buyer_ciks", [])) & set(f["ciks"]) or d.get("ticker") in named):
            return k
    # the other side of a deal that was just saved (buyer and target both file)
    for k, d in live.items():
        nm = d.get("match") or short_name(d["name"])
        near = abs((date.fromisoformat(f["date"]) - date.fromisoformat(d.get("last") or d["announced"])).days) <= 5
        if near and len(nm) >= 5 and len(re.findall(rf"\b{re.escape(nm)}\b", t[:40000], re.I)) >= 3:
            return k
    return None


PROPOSAL = re.compile(r"(?:unsolicited|non-?binding)[^.;]{0,60}(?:proposal|offer|letter of intent|term sheet)"
                      r"|intend to negotiate a contingent value", re.I)
ISSUES = re.compile(r"\b(?:one|1|two|a)\)?\s*(?:\(1\)\s*)?(?:[\w-]+,?\s+){0,3}contingent value rights?\b(?! agreement)"
                    r"|(?:receive|issue|issued|distribut\w+|dividend of|entitled to|plus|and)\b[^.;]{0,80}"
                    r"contingent value rights?\b(?! agreement)|\breceive\b[^.;]{0,60}\bCVRs?\b(?! (?:Trust|Agreement))", re.I)
NOT_ISSUE = re.compile(r"under the (?:CVR|contingent value)|issuable under", re.I)
DEALISH = re.compile(r"merger agreement|definitive (?:\w+ )?agreement|tender offer|the offer\b|"
                     r"special dividend|declared a (?:dividend|distribution)|plan to issue|"
                     r"will acquire|to acquire|business combination|arrangement agreement", re.I)


def classify(f: dict, t: str, deals: dict) -> dict:
    """Work out what a filing says. Returns {events, terms, deal, why}."""
    filed = date.fromisoformat(f["date"])
    items = set(f["items"])
    sents = sentences(t)
    key = match_deal(f, t, deals)
    deal = deals.get(key) if key else None
    base = f["form"].replace("/A", "")
    res = {"deal": key, "events": [], "terms": {}, "why": "", "deadlines": []}
    clean = [s for s in sents if CVR.search(s) and not BOILER.search(s)]
    report = base in REPORT_FORMS or bool(ACCOUNTS.search(t))
    outcomes = find_outcomes(sents, filed, report)
    res["events"] += [{"type": o["kind"], **o} for o in outcomes if o["fresh"]]

    if deal and deal["status"] == "ignore":
        res["events"], res["why"] = [], "on the ignore list: " + deal.get("note", "")
        return res
    if base in REPORT_FORMS or ("1.01" not in items and "2.01" not in items and ACCOUNTS.search(t)
                                and not (base == "6-K" and ANNOUNCE.search(t[:6000]))):
        res["why"] = "periodic report: only outcomes are checked"
        return res

    # termination / closing (deal must be known, or the filing itself has the CVR)
    if "1.02" in items and "2.01" not in items and (deal or clean):
        m = re.search(r"[^.;]{0,200}\bterminated the (?:\w+ ){0,3}(?:Agreement and Plan of Merger|"
                      r"(?:Merger|Purchase|Transaction|Business Combination) Agreement)|(?:Merger|Transaction) Agreement (?:was|has been|is) "
                      r"terminated|terminat(?:ed|ion of) the Merger Agreement|notice[^.;]{0,120}"
                      r"terminat\w+ the (?:Merger|Purchase) Agreement|Merger Agreement[^.;]{0,160}\bterminated\b", t, re.I)
        if m:
            res["events"].append({"type": "TERMINATED", "quote": clip(t[max(0, m.start()):m.end() + 160])})
            return res
    if "2.01" in items and (deal or clean):
        m = re.search(r"(?:completed|consummated) (?:its|the) (?:\w+ ){0,3}(?:mergers?|acquisition|transactions?|"
                      r"business combination)[^.;]{0,140}|completion (?:on|of) [^.;]{0,200}|(?:merger|effective time)"
                      r"[^.;]{0,60} (?:was|were) (?:completed|consummated)[^.;]{0,80}", t, re.I)
        res["events"].append({"type": "CLOSED", "quote": clip(m[0]) if m else None})
    if not clean:
        res["why"] = res["why"] or "only contract boilerplate mentions CVRs"
        return res

    rd = record_date(sents, filed)
    if rd:
        res["events"].append({"type": "RECORD DATE", "when": str(rd[0]) if rd[0] else None,
                              "quote": rd[1]})

    res["terms"] = terms(t, sents)
    res["deadlines"] = deadlines(sents, filed)
    issue = [s for s in clean if ISSUES.search(s) and not CAUTION.search(s)
             and not NOT_ISSUE.search(s) and not EXHIBITS.search(s)]
    public = [s for s in issue if PUBLIC.search(s)]
    earnings = "2.02" in items and not items & {"1.01", "2.01"}
    proposal = bool(PROPOSAL.search(" ".join(issue + clean))) and not re.search(
        r"entered into (?:an? |the )?(?:\w+ ){0,4}(?:merger agreement|agreement and plan)", t, re.I)
    rejected = proposal and re.search(r"reject\w* (?:both|the|all)", t, re.I)
    if deal:
        if deal["status"] == "proposed" and not proposal and "1.01" in items and public:
            res["events"].insert(0, {"type": "NEW"})
        elif rejected and deal["status"] == "proposed":
            res["events"].insert(0, {"type": "REJECTED", "quote": around(
                t, rejected.start())})
        elif "1.01" in items and "2.01" not in items and re.search(
                r"Amendment (?:No\. ?\d+ )?to (?:the )?(?:Agreement and Plan of )?Merger", t, re.I):
            res["events"].append({"type": "AMENDED"})
        elif not res["events"]:
            res["why"] = "deal already known, nothing new found"
        return res
    if earnings:
        res["why"] = res["why"] or "earnings release: only outcomes are checked"
        return res
    if not public and "1.01" in items and re.search(r"merger agreement", t, re.I):
        m = re.search(r"Form of (?:\w+ )?(?:Contingent Value Rights?|CVR) Agreement", t)
        if m:  # the terms are only in the attached contract
            res["events"].insert(0, {"type": "NEW", "quote": m[0].strip() + " (listed as an exhibit; "
                                     "the terms are in the attached agreement)"})
            return res
    if not public:
        res["why"] = "CVR is not going to public shareholders (or unclear)"
        return res
    if items == {"9.01"} and not rd:
        res["why"] = "exhibits-only update of an older deal"
        return res
    if not DEALISH.search(t) or "CLOSED" in {e["type"] for e in res["events"]}:
        res["why"] = "" if res["events"] else "no deal language"
        return res
    if rd and "1.01" not in items and re.search(r"previously (?:announced|disclosed)", t, re.I):
        return res  # the record date is the news; the deal itself is older
    res["events"].insert(0, {"type": "PROPOSED" if proposal else "NEW"})
    return res


# --------------------------------------------------------------------------- alerts
LOOK = {  # priority, emoji tag, headline
    "NEW": (4, "new", "New CVR deal"), "PROPOSED": (3, "eyes", "CVR proposed (not a signed deal)"),
    "AMENDED": (3, "pencil2", "CVR deal amended"),
    "REJECTED": (3, "x", "CVR proposal rejected"),
    "RECORD DATE": (5, "calendar", "Own the stock by this date to get the CVR"),
    "CLOSED": (3, "white_check_mark", "Deal closed"),
    "TERMINATED": (4, "x", "Deal called off"),
    "HIT": (4, "dart", "CVR milestone achieved"),
    "PAYMENT": (4, "moneybag", "CVR payment"),
    "MISSED": (4, "no_entry", "CVR milestone missed"),
    "WARNING": (3, "warning", "Company says a CVR payout looks less likely"),
    "ENDED": (4, "end", "CVR expired or cancelled"),
}


def usd(v) -> str:
    return "not found" if v is None else f"${v:,.2f}"


def nice(d: str) -> str:
    return f"{date.fromisoformat(d):%a %b %-d, %Y}"


def build(f: dict, ev: dict, who: dict, tm: dict, dl: list[dict], known: dict | None) -> dict:
    prio, tag, head = LOOK[ev["type"]]
    title = f"CVR {ev['type']}: {who['ticker'] or who['name'][:28]}"
    if ev["type"] in ("NEW", "PROPOSED") and tm.get("cash"):
        title += f" {usd(tm['cash'])} cash + CVR"
    if ev["type"] == "RECORD DATE" and ev["when"]:
        title += f" {date.fromisoformat(ev['when']):%b %-d}"
    lines = [head, f"{who['ticker'] or 'no ticker'} · {who['name']}"]
    if who.get("others") and ev["type"] in ("NEW", "PROPOSED"):
        lines.append("Also named: " + ", ".join(who["others"]))
    if known and known.get("ticker") and known["ticker"] != who["ticker"]:
        lines.append(f"About the {known['ticker']} ({short_name(known['name'])}) CVR")
    if ev["type"] == "RECORD DATE":
        lines += [f"Record date: {nice(ev['when']) if ev['when'] else 'announced, but not read. Open the filing.'}",
                  "Buying ON the record date is usually too late: trades take 1 business "
                  "day to settle. Confirm with your broker."]
    if ev["type"] in ("NEW", "PROPOSED", "AMENDED"):
        lines += [f"Type: {tm.get('kind') or 'not found'}",
                  f"Cash per share: {usd(tm.get('cash'))}",
                  f"CVR could pay up to: {tm.get('max') or 'not found'}"
                  + (f" (amounts mentioned: {tm['amounts']})" if tm.get("amounts") and not tm.get("max") else ""),
                  f"Tradable: {tm.get('tradable') or 'not found'}"]
        lines += [f"Deadline mentioned: {nice(d['date'])}" for d in dl[:3]]
        if not dl:
            lines.append("CVR deadline: not found")
    if ev.get("when") and ev["type"] in ("HIT", "PAYMENT", "MISSED", "ENDED"):
        lines.append(f"Date in filing: {nice(ev['when'])}")
    if ev["type"] in ("CLOSED", "TERMINATED") and known:
        lines.append(f"CVR terms on file: {usd(known.get('cash'))} cash; CVR up to "
                     f"{known.get('max') or 'not found'}")
    q = ev.get("quote") or (tm.get("quote") if ev["type"] in ("NEW", "PROPOSED", "AMENDED") else None)
    if q:
        lines.append(f"Filing says: “{q}”")
    lines.append(f"{f['form']} filed {nice(f['date'])}. Always read the filing.")
    actions = [{"action": "view", "label": "Filing", "url": index_url(f)}]
    sym = who["ticker"] or (who.get("others") or [None])[0]
    if sym:
        actions.append({"action": "view", "label": "Chart",
                        "url": f"https://finance.yahoo.com/quote/{urllib.parse.quote(sym)}"})
    return {"title": title, "message": "\n".join(lines), "priority": prio,
            "tags": [tag], "click": index_url(f), "actions": actions}


def event_key(f: dict, ev: dict, dealkey: str | None) -> str:
    """One alert per real-world event, even when later filings repeat it."""
    who = dealkey or str(f["ciks"][0])
    t = ev["type"]
    if t in ("HIT", "MISSED", "ENDED", "RECORD DATE") and ev.get("when"):
        return f"{who}|{t}|{ev['when']}"
    if t == "WARNING":
        return f"{who}|{t}|{f['date'][:4]}"
    if t == "PAYMENT":
        return f"{who}|{t}|{ev.get('when') or f['date'][:7]}"
    if t in ("CLOSED", "TERMINATED", "NEW", "PROPOSED", "REJECTED", "HIT", "MISSED", "ENDED"):
        return f"{who}|{t}"
    return f"{who}|{t}|{f['acc']}"


def process(f: dict, deals: dict, done: dict, send: bool, prefix: str = "") -> list[dict]:
    t = filing_text(f)
    r = classify(f, t, deals)
    known = deals.get(r["deal"]) if r["deal"] else None
    # who is the filing about?
    cik, name = f["ciks"][0], f["names"][0]
    for c, n in zip(f["ciks"], f["names"]):
        if known and c == known.get("cik"):
            cik, name = c, n
    tick = ticker_of(f, cik, name)
    others = [x for x in named_tickers(t) if x != tick][:3]
    who = {"ticker": tick, "name": re.sub(r"\s+\(.*$", "", name).strip(), "others": others}
    if not tick and not others and not known:  # new deals need a ticker; outcomes do not
        r["events"] = [e for e in r["events"] if e["type"] in {k for k, _ in OUTCOMES}]
        r["why"] = r["why"] or "no ticker"
    sent = []
    dealkey = r["deal"]
    for ev in r["events"]:
        if ev["type"] in ("NEW", "PROPOSED", "CLOSED", "RECORD DATE") and not dealkey:
            dealkey = f"{tick or others[0]}-{f['date']}"
            deals[dealkey] = known = {
                "cik": cik, "ticker": tick, "name": who["name"], "announced": f["date"],
                "status": "proposed" if ev["type"] == "PROPOSED" else "announced",
                "cash": r["terms"].get("cash"), "max": r["terms"].get("max"),
                "kind": r["terms"].get("kind"), "tradable": r["terms"].get("tradable"),
                "others": others, "buyer_ciks": [], "deadlines": r["deadlines"],
                "source": index_url(f), "checked_by_hand": False}
        k = event_key(f, ev, dealkey)
        if known is not None:
            known["last"] = f["date"]
            if known.get("cik") not in f["ciks"] and not set(known["buyer_ciks"]) & set(f["ciks"]):
                known["buyer_ciks"].append(f["ciks"][0])
            if ev["type"] == "NEW":
                known["status"] = "announced"
            if ev["type"] in ("CLOSED", "TERMINATED"):
                known["status"] = ev["type"].lower()
        if k in done and not prefix:
            continue
        a = build(f, ev, who, r["terms"], r["deadlines"], known)
        a["title"] = prefix + a["title"]
        if send:
            ntfy_send(a["title"], a["message"], a["priority"], a["tags"], a["click"], a["actions"])
        log("ALERT " + a["title"])
        done[k] = f["date"]
        sent.append({"acc": f["acc"], "type": ev["type"], "ticker": tick, "title": a["title"],
                     "message": a["message"], "priority": a["priority"],
                     "time": datetime.now(ET_TZ).isoformat()})
    if not r["events"]:
        log(f"no alert {f['acc']} {f['form']} {who['name']}: {r['why'] or 'nothing new'}")
    return sent


def send_deadlines(deals: dict, send: bool, today: date | None = None) -> list[str]:
    today = today or datetime.now(ET_TZ).date()
    out = []
    for d in deals.values():
        if d["status"] in ("terminated", "ended"):
            continue
        for x in d.get("deadlines", []):
            left = (date.fromisoformat(x["date"]) - today).days
            due = [n for n in REMIND_DAYS if left <= n and n not in x.get("reminded", [])]
            if left < 0 or not due:
                continue
            title = f"CVR DEADLINE: {d.get('ticker') or short_name(d['name'])} in {left} day(s)"
            lines = [f"{d['name']}", f"Deadline: {nice(x['date'])}", x["what"],
                     f"Cash {usd(d.get('cash'))}; CVR up to {d.get('max') or 'not found'}",
                     "Read by the program, not checked by hand." if x.get("auto")
                     else "From the saved deal list, checked by hand.",
                     "The tracker does not know if it has been met. Check the filings."]
            acts = [{"action": "view", "label": "Filing", "url": d["source"]}]
            if send:
                ntfy_send(title, "\n".join(lines), 4, ["alarm_clock"], d["source"], acts)
            log("ALERT " + title)
            x["reminded"] = sorted(set(x.get("reminded", []) + due))
            out.append(title + "\n" + "\n".join(lines))
    return out


# --------------------------------------------------------------------------- state
def load_json(path: Path, default):
    if not path.exists():
        return default
    return json.loads(path.read_text())  # a damaged file must stop the run, not reset it


def save_json(path: Path, data) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(data, indent=1, sort_keys=True, ensure_ascii=False) + "\n")
    tmp.replace(path)


def run_once(send: bool) -> None:
    today = datetime.now(ET_TZ).date()
    state = load_json(SEEN_FILE, None)
    deals = load_json(DEALS_FILE, {})
    last = date.fromisoformat(state["last_ok"]) if state and state.get("last_ok") else today
    start = min(today, last) - timedelta(days=LOOKBACK_DAYS)  # catches up after an outage
    found = {f["acc"]: f for f in search(start, today)}
    if state is None:
        save_json(SEEN_FILE, {"seen": {a: str(today) for a in found}, "events": {},
                              "last_ok": str(today)})
        log(f"First run: recorded {len(found)} existing filings as baseline; no alerts sent.")
        return
    for f in watch_known(deals, start):
        found.setdefault(f["acc"], f)
    seen, done = state["seen"], state["events"]
    new = [f for a, f in found.items() if a not in seen]
    log(f"{len(found)} filings since {start}, {len(new)} new")
    errors = []
    for f in sorted(new, key=lambda x: (x["date"], x["acc"])):
        before = json.dumps(deals)
        ok = False
        try:
            recs = process(f, deals, done, send)
            ok = True
        except urllib.error.HTTPError as e:
            if e.code == 404:
                log(f"{f['acc']} not available yet (404); will retry")
                continue
            raise
        except RuntimeError as e:
            errors.append(str(e))
            continue
        finally:
            if not ok:  # undo, or the retry would call the deal "already known" and stay silent
                deals.clear()
                deals.update(json.loads(before))
            save_json(DEALS_FILE, deals)
            save_json(SEEN_FILE, state)
        if recs:
            with ALERT_LOG.open("a") as fh:
                for r in recs:
                    fh.write(json.dumps(r, ensure_ascii=False) + "\n")
        seen[f["acc"]] = str(today)
        save_json(SEEN_FILE, state)  # save as we go: no double alerts after a crash
    try:
        send_deadlines(deals, send)
    finally:
        save_json(DEALS_FILE, deals)
    if errors:
        raise RuntimeError(f"{len(errors)} filing(s) failed, will retry: {errors[0]}")
    cut = str(today - timedelta(days=SEEN_KEEP_DAYS))
    state["seen"] = {k: v for k, v in seen.items() if v >= cut}
    state["last_ok"] = str(today)
    save_json(SEEN_FILE, state)


def one_filing(url: str) -> dict:
    """Build a filing record from its -index.htm address (for tests)."""
    acc = re.search(r"(\d{10}-\d{2}-\d{6})", url)[1]
    page = sec_get(url).decode("utf-8", "ignore")
    form = re.search(r"<strong>Form (.*?)</strong>", page)[1].strip()
    day = re.search(r"Filing Date</div>\s*<div class=\"info\">([\d-]+)", page)[1]
    names, ciks = [], []
    for m in re.finditer(r'companyName">(.*?)\s*\((?:Subject|Filed by|Filer)\).*?CIK=(\d+)', page, re.S):
        names.append(htmlmod.unescape(m[1]).strip())
        ciks.append(int(m[2]))
    docs = {}
    for row in re.findall(r"<tr[^>]*>(.*?)</tr>", page, re.S):
        c = re.findall(r"<td[^>]*>(.*?)</td>", row, re.S)
        h = re.search(r'href="[^"]*/([^"/]+)"', c[2]) if len(c) >= 4 else None
        if h:
            docs[h[1]] = re.sub("<[^>]+>", "", c[3]).strip()
    items = re.findall(r"Item (\d\.\d\d)", page)
    return {"acc": acc, "form": form, "date": day, "names": names, "ciks": ciks,
            "items": items, "docs": docs}


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__,
                                 formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--no-send", action="store_true", help="print alerts only")
    ap.add_argument("--test-filing", metavar="INDEX_URL",
                    help="process one past filing (-index.htm URL) as a [TEST] alert")
    args = ap.parse_args()
    send = not args.no_send

    if args.test_filing:
        recs = process(one_filing(args.test_filing), {}, {}, send, prefix="[TEST] ")
        for r in recs:
            print("\n" + r["title"] + "\n" + r["message"])
        if not recs:
            print("No alert for this filing.")
        return
    if send and not NTFY_TOPIC:
        raise SystemExit("NTFY_TOPIC is not set (add the NTFY_CVR_TOPIC secret on GitHub).")

    health = load_json(HEALTH_FILE, {"fails": 0, "last_trouble_alert": None})
    try:
        run_once(send)
        health["fails"] = 0
    except Exception as e:  # noqa: BLE001
        health["fails"] = health.get("fails", 0) + 1
        log(f"run failed ({health['fails']} in a row): {e}\n{traceback.format_exc()}")
        last = health.get("last_trouble_alert")
        recent = last and datetime.now(timezone.utc) - datetime.fromisoformat(last) \
            < timedelta(hours=6)
        if health["fails"] >= 3 and not recent and send:
            try:
                ntfy_send("CVR tracker having trouble",
                          f"{health['fails']} failed checks in a row. Last error: "
                          f"{str(e)[:200]}", 3, ["warning"])
                health["last_trouble_alert"] = datetime.now(timezone.utc).isoformat()
            except Exception:  # noqa: BLE001
                pass
        save_json(HEALTH_FILE, health)
        sys.exit(1)
    save_json(HEALTH_FILE, health)


if __name__ == "__main__":
    main()
