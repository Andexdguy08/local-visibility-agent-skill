#!/usr/bin/env python3
"""lvp: local visibility prospecting. Find well-reviewed local businesses that DON'T show up when people
nearby search, get their owner's contact from their own website, verify it, and write a cold sequence whose
opening line is built from their own measured searches. Never sends email.

Stdlib only (Python 3.10+). Needs TREG_TOKEN or a logged-in `treg` CLI. ANTHROPIC_API_KEY optional.

  lvp.py init     --project DIR --vertical medspa
  lvp.py source   --project DIR --metros "Austin, Texas; Tampa, Florida" [--pages 3]
  lvp.py import   --project DIR --csv FILE           (columns: name, website, address[, city])
  lvp.py rank     --project DIR [--workers 12] [--limit N]
  lvp.py contacts --project DIR [--workers 8] [--limit N]
  lvp.py verify   --project DIR [--limit N]
  lvp.py emails   --project DIR [--sender NAME]      -> DIR/out/emails.csv, DIR/out/leads.csv
  lvp.py maps     --project DIR                      -> DIR/out/maps/<domain>.html
  lvp.py report   --project DIR
  lvp.py run      --project DIR --metros "..."       (source -> rank -> contacts -> verify -> emails -> maps -> report)

Every stage is idempotent and resumable: re-running skips finished rows and retries errored ones.
"""
from __future__ import annotations
import argparse, csv, hashlib, html, json, math, os, re, shutil, sqlite3, subprocess, sys, threading, time
import urllib.error, urllib.parse, urllib.request
from concurrent.futures import ThreadPoolExecutor
from html.parser import HTMLParser

HERE = os.path.dirname(os.path.abspath(__file__))
VERTICALS = os.path.join(os.path.dirname(HERE), "verticals")
MAPS_ENDPOINT = "litescrape.google.serp.maps"          # $0.00015 per successful call
VERIFY_ENDPOINT = "treg.people.email.verify"           # ~$0.0015 per email
UA = "Mozilla/5.0 (Macintosh; Intel Mac OS X 14_0) AppleWebKit/605.1.15 (KHTML, like Gecko) Version/17.0 Safari/605.1.15"


# ═════════════════════════ storage ═════════════════════════
SCHEMA = """
CREATE TABLE IF NOT EXISTS places (
  domain TEXT PRIMARY KEY, place_id TEXT, name TEXT, website TEXT, address TEXT, city TEXT, lat REAL, lon REAL,
  rating REAL, reviews INTEGER, source TEXT, created_at TEXT DEFAULT (datetime('now')));
CREATE TABLE IF NOT EXISTS ranks (
  domain TEXT PRIMARY KEY, status TEXT, misses INTEGER, checks TEXT, error TEXT, checked_at TEXT);
CREATE TABLE IF NOT EXISTS contacts (
  domain TEXT PRIMARY KEY, tier TEXT, email TEXT, first_name TEXT, last_name TEXT, title TEXT, people_source TEXT,
  emails TEXT, pages TEXT, why TEXT, verify TEXT, checked_at TEXT);
CREATE TABLE IF NOT EXISTS calls (id INTEGER PRIMARY KEY, at TEXT DEFAULT (datetime('now')), endpoint TEXT, status INTEGER, cost_usd REAL, error TEXT);
"""


def connect(project: str) -> sqlite3.Connection:
    con = sqlite3.connect(os.path.join(project, "lvp.db"), timeout=30, check_same_thread=False)
    con.row_factory = sqlite3.Row
    con.executescript(SCHEMA)
    return con


_DB_LOCK = threading.Lock()


def write(con, sql, args=()):
    with _DB_LOCK:
        con.execute(sql, args); con.commit()


def load_config(project: str) -> dict:
    return json.load(open(os.path.join(project, "vertical.json")))


def now() -> str:
    return time.strftime("%Y-%m-%d %H:%M:%S", time.gmtime())


# ═════════════════════════ treg ═════════════════════════
class ApiError(RuntimeError): pass


CAPPED = threading.Event()        # first 429 (daily cap) -> stop starting new work; re-run the stage after the reset


def treg_call(endpoint: str, *, query: dict | None = None, body: dict | None = None, con=None) -> dict:
    """HTTP with TREG_TOKEN, else the `treg` CLI. Raises ApiError on any refusal (a refusal is never 'not found')."""
    tok = os.environ.get("TREG_TOKEN")
    status, cost, err, data = 200, 0.0, None, None
    if tok:
        url = f"https://treg.to/call/{endpoint}" + ("?" + urllib.parse.urlencode(query) if query else "")
        req = urllib.request.Request(url, method="POST" if body is not None else "GET",
                                     data=json.dumps(body).encode() if body is not None else None,
                                     headers={"X-Treg-Token": tok, "content-type": "application/json", "user-agent": "lvp/1.0",
                                              "X-Treg-Route-Max-Cost": "0.02"})
        try:
            with urllib.request.urlopen(req, timeout=180) as r:
                cost = int(r.headers.get("x-treg-cost-micro") or 0) / 1e6
                data = json.loads(r.read().decode())
        except urllib.error.HTTPError as e:
            status = e.code; err = f"{e.code}: {e.read().decode(errors='replace')[:200]}"
        except Exception as e:
            status = 0; err = str(e)[:200]
    else:
        if not shutil.which("treg"): raise SystemExit("need TREG_TOKEN or the treg CLI (https://treg.to)")
        cmd = ["treg", "call", endpoint]
        for k, v in (query or {}).items(): cmd += ["-p", f"{k}={v}"]
        if body is not None: cmd += ["--data", json.dumps(body)]
        p = subprocess.run(cmd, capture_output=True, text=True, timeout=240)
        out = p.stdout + "\n" + p.stderr
        m = re.search(r"charged \$([0-9.]+)", out); cost = float(m.group(1)) if m else 0.0
        m = re.search(r"HTTP (\d{3})", out)
        if m and m.group(1) != "200": status = int(m.group(1))
        i = out.find("{")
        try: data = json.JSONDecoder().raw_decode(out[i:])[0] if i >= 0 else None
        except ValueError: data = None
        if p.returncode != 0 or data is None or (isinstance(data, dict) and data.get("detail") and status != 200):
            status = status if status != 200 else 500
            err = f"{status}: {(data or {}).get('detail') if isinstance(data, dict) else out[:200]}"
    if con is not None:
        write(con, "INSERT INTO calls(endpoint,status,cost_usd,error) VALUES(?,?,?,?)", (endpoint, status, cost, err))
    if err:
        if status == 429 or "daily usage limit" in err: CAPPED.set()
        raise ApiError(err)
    return data


def maps(con, **params) -> dict:
    return treg_call(MAPS_ENDPOINT, query={"type": "search", **params}, con=con) or {}


# ═════════════════════════ geometry + helpers ═════════════════════════
def offset(lat: float, lon: float, bearing_deg: float, km: float) -> tuple[float, float]:
    b = math.radians(bearing_deg)
    return (round(lat + km * math.cos(b) / 111.32, 6), round(lon + km * math.sin(b) / (111.32 * math.cos(math.radians(lat))), 6))


def host(url: str | None) -> str:
    return re.sub(r"^www\.", "", re.sub(r"^https?://", "", (url or "").lower()).split("/")[0].split(":")[0])


def norm(s: str | None) -> str:
    return re.sub(r"[^a-z0-9]", "", (s or "").lower())


SUFFIX = re.compile(r"\s*(\||\u2013|\u2014| - |- | -|,|:|•|·|\().*$")


def short_name(t: str) -> str:
    t = SUFFIX.sub("", re.sub(r"[\u00ae\u2122\u00a9]", "", t or "").strip()).strip()
    if len(t) > 40: t = t[:40].rsplit(" ", 1)[0]
    return re.sub(r"\s*(&|\+|and|of|the|-)$", "", t, flags=re.I).strip()      # never end on a dangling '&' / 'and'


def distance_phrase(km: float) -> str:
    mi = km / 1.609
    return {1.0: "a mile", 1.5: "a mile and a half", 2.0: "two miles", 3.0: "three miles"}.get(round(mi * 2) / 2, f"about {mi:.0f} miles")


# ═════════════════════════ 1. source ═════════════════════════
def _place_row(x: dict, city: str, source: str) -> dict | None:
    g = x.get("gps_coordinates") or {}
    d = host(x.get("website"))
    if not d or g.get("latitude") is None: return None          # no website = no contact path for this skill
    return {"domain": d, "place_id": x.get("place_id"), "name": x.get("title"), "website": x.get("website"), "address": x.get("address"),
            "city": city, "lat": g["latitude"], "lon": g["longitude"], "rating": float(x.get("rating") or 0),
            "reviews": int(x.get("reviews") or 0), "source": source}


def save_place(con, p: dict) -> bool:
    with _DB_LOCK:
        cur = con.execute("""INSERT OR IGNORE INTO places(domain,place_id,name,website,address,city,lat,lon,rating,reviews,source)
                             VALUES(:domain,:place_id,:name,:website,:address,:city,:lat,:lon,:rating,:reviews,:source)""", p)
        con.commit()
        return cur.rowcount == 1


def cmd_source(project: str, metros: list[str], pages: int = 3) -> dict:
    cfg, con = load_config(project), connect(project)
    out = {"new": 0, "seen": 0, "calls": 0}
    for metro in metros:
        for kw in cfg["source_keywords"]:
            for page in range(pages):
                if CAPPED.is_set(): return {**out, "stopped": "treg daily cap"}
                try:
                    d = maps(con, q=f"{kw} in {metro}", start=page * 20); out["calls"] += 1
                except ApiError as e:
                    out.setdefault("errors", []).append(str(e)[:80]); break
                lr = d.get("local_results") or []
                for x in lr:
                    types = " ".join(x.get("type") or []) if isinstance(x.get("type"), list) else str(x.get("type") or "")
                    if cfg.get("place_type_must_match") and not re.search(cfg["place_type_must_match"], types + " " + (x.get("title") or ""), re.I):
                        continue
                    p = _place_row(x, metro, f"maps:{kw}")
                    if p: out["new" if save_place(con, p) else "seen"] += 1
                if len(lr) < 20: break
    return out


def cmd_import(project: str, path: str) -> dict:
    con = connect(project); out = {"new": 0, "seen": 0, "no_website": 0}
    for r in csv.DictReader(open(path)):
        d = host(r.get("website"))
        if not d: out["no_website"] += 1; continue
        p = {"domain": d, "place_id": None, "name": r.get("name"), "website": r.get("website"), "address": r.get("address"),
             "city": r.get("city") or "", "lat": None, "lon": None, "rating": None, "reviews": None, "source": "import"}
        out["new" if save_place(con, p) else "seen"] += 1
    return out


# ═════════════════════════ 2. rank ═════════════════════════
def geocode(con, p: dict) -> dict | None:
    """Places imported from a CSV have no pin: one Maps lookup by name + address. Must be THIS business."""
    d = maps(con, q=f"{p['name']} {p.get('address') or p.get('city') or ''}".strip())
    cands = [d["place_results"]] if d.get("place_results") else (d.get("local_results") or [])
    pick = [c for c in cands if host(c.get("website")) == p["domain"]] or [c for c in cands if norm(c.get("title")) == norm(p["name"])] \
        or (cands if len(cands) == 1 else [])
    for c in pick:
        g = c.get("gps_coordinates") or {}
        if g.get("latitude") is not None:
            return {"place_id": c.get("place_id"), "lat": g["latitude"], "lon": g["longitude"],
                    "rating": float(c.get("rating") or 0), "reviews": int(c.get("reviews") or 0)}
    return None


def rank_at(con, cfg: dict, p: dict, kw: str, lat: float, lon: float) -> dict:
    try:
        d = maps(con, q=kw, lat=lat, lon=lon, z=cfg["zoom"])
    except ApiError as e:
        return {"kw": kw, "error": str(e)[:120]}
    lr = d.get("local_results") or []
    rank = next((i + 1 for i, x in enumerate(lr) if (p.get("place_id") and x.get("place_id") == p["place_id"]) or host(x.get("website")) == p["domain"]), None)
    return {"kw": kw, "rank": rank, "of": len(lr),
            "top": [{"title": x.get("title"), "rating": x.get("rating"), "reviews": x.get("reviews")} for x in lr[:cfg["top"]]]}


def judge(cfg: dict, checks: list[dict]) -> tuple[str, int]:
    misses = sum(1 for c in checks if not c.get("error") and (not c.get("rank") or c["rank"] > cfg["top"]))
    if any(c.get("error") for c in checks): return "error", misses
    return ("not_showing_up" if misses >= cfg["misses_to_qualify"] else "showing_up"), misses


def rank_one(con, cfg: dict, p: dict) -> dict:
    if CAPPED.is_set(): return {"domain": p["domain"], "status": "error", "error": "skipped: treg daily cap"}
    try:
        if p.get("lat") is None:
            g = geocode(con, p)
            if not g: return {"domain": p["domain"], "status": "geocode_failed"}
            write(con, "UPDATE places SET place_id=?, lat=?, lon=?, rating=?, reviews=? WHERE domain=?",
                  (g["place_id"], g["lat"], g["lon"], g["rating"], g["reviews"], p["domain"]))
            p = {**p, **g}
        if (p["rating"] or 0) < cfg["min_rating"] or (p["reviews"] or 0) < cfg["min_reviews"]:
            return {"domain": p["domain"], "status": "below_floor"}
        checks = []
        for label, deg in cfg["points"]:
            la, lo = offset(p["lat"], p["lon"], deg, cfg["radius_km"])
            for kw in cfg["rank_keywords"]:
                checks.append({**rank_at(con, cfg, p, kw, la, lo), "point": label})
        status, misses = judge(cfg, checks)
        return {"domain": p["domain"], "status": status, "misses": misses, "checks": checks}
    except ApiError as e:
        return {"domain": p["domain"], "status": "error", "error": str(e)[:200]}


def cmd_rank(project: str, workers: int = 12, limit: int | None = None) -> dict:
    cfg, con = load_config(project), connect(project)
    rows = [dict(r) for r in con.execute("""SELECT p.* FROM places p WHERE NOT EXISTS
               (SELECT 1 FROM ranks r WHERE r.domain=p.domain AND r.status != 'error') ORDER BY p.reviews DESC""")][: limit or None]
    counts: dict[str, int] = {}
    with ThreadPoolExecutor(workers) as ex:
        for r in ex.map(lambda p: rank_one(con, cfg, p), rows):
            write(con, """INSERT INTO ranks(domain,status,misses,checks,error,checked_at) VALUES(?,?,?,?,?,?) ON CONFLICT(domain) DO UPDATE SET
                          status=excluded.status, misses=excluded.misses, checks=excluded.checks, error=excluded.error, checked_at=excluded.checked_at""",
                  (r["domain"], r["status"], r.get("misses"), json.dumps(r.get("checks")) if r.get("checks") else None, r.get("error"), now()))
            counts[r["status"]] = counts.get(r["status"], 0) + 1
    return {"checked": len(rows), **counts, **({"stopped": "treg daily cap reached; re-run after the reset"} if CAPPED.is_set() else {})}


# ═════════════════════════ 3. contacts ═════════════════════════
EMAIL = re.compile(r"[A-Za-z0-9._%+'-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,24}")
JUNK_EMAIL = re.compile(r"\.(png|jpe?g|gif|webp|svg|css|js)$|@(sentry|wixpress|example|domain|email|yourdomain|sentry-next)\.|^(u|e)00|"
                        r"@\dx\.|@company\.com$|@mysite\.com$|@godaddy\.com$|@latofonts\.com$|noreply|no-reply|donotreply|privacy@|abuse@|"
                        r"webmaster@|wordpress@|user@|name@|you@", re.I)
NOT_FRONT_DESK = re.compile(r"^(jobs|careers|hr|hiring|recruit\w*|billing|accounts?|invoices?|marketing|press|media|pr|partners?|vendors?|legal)@", re.I)
GENERIC = re.compile(r"^(info|hello|hi|contact|frontdesk|front\.desk|front|desk|office|admin|team|appointments?|book(ing)?s?|reception|"
                     r"concierge|care|support|help|inquiries|enquiries|questions|schedule|scheduling|mail|general)@", re.I)
PERSONAL_MAILBOX = {"gmail.com", "yahoo.com", "icloud.com", "me.com", "outlook.com", "hotmail.com", "aol.com", "live.com", "msn.com"}
PAGE_HINT = re.compile(r"about|team|meet|staff|provider|our-story|founder|owner|contact|who-we-are|doctor|leadership", re.I)


class _Page(HTMLParser):
    def __init__(self):
        super().__init__(); self.links, self.text, self.mailto, self._skip = [], [], [], 0
    def handle_starttag(self, tag, attrs):
        a = dict(attrs)
        if tag in ("script", "style", "noscript", "svg"): self._skip += 1
        if tag == "a" and a.get("href"):
            (self.mailto.append(urllib.parse.unquote(a["href"][7:].split("?")[0])) if a["href"].lower().startswith("mailto:") else self.links.append(a["href"]))
        if a.get("data-cfemail"): self.mailto.append(cf_decode(a["data-cfemail"]))
    def handle_endtag(self, tag):
        if tag in ("script", "style", "noscript", "svg") and self._skip: self._skip -= 1
    def handle_data(self, d):
        if not self._skip and d.strip(): self.text.append(d.strip())


def cf_decode(h: str) -> str:
    try:
        k = int(h[:2], 16); return "".join(chr(int(h[i:i + 2], 16) ^ k) for i in range(2, len(h), 2))
    except ValueError:
        return ""


def clean_emails(raw: list[str]) -> list[str]:
    out = []
    for e in raw:
        e = re.sub(r"^(%20|mailto:)+", "", urllib.parse.unquote(html.unescape(e)).strip().strip(".,;:'\"<>()[]").lower())
        m = EMAIL.search(e)
        if not m: continue
        e = m.group(0).lower().replace("@www.", "@")
        if JUNK_EMAIL.search(e) or NOT_FRONT_DESK.match(e) or e in out: continue
        out.append(e)
    return out


def http_get(url: str, insecure: bool = False):
    import ssl
    ctx = ssl._create_unverified_context() if insecure else None
    req = urllib.request.Request(url, headers={"user-agent": UA, "accept": "text/html,*/*"})
    with urllib.request.urlopen(req, timeout=12, context=ctx) as r:
        return r.geturl(), r.read(2_000_000).decode(r.headers.get_content_charset() or "utf-8", errors="replace")


def fetch_site(url: str, get=None, max_pages: int = 5) -> dict:
    """Homepage + up to 4 same-host About/Team/Contact pages. A bad TLS cert is retried insecurely (read-only public page)."""
    def g(u):
        if get: return get(u)
        try: return http_get(u)
        except Exception as e:
            if "CERTIFICATE" in str(e).upper(): return http_get(u, insecure=True)
            raise
    try:
        base, body = g(url)
    except Exception as e:
        return {"ok": False, "error": str(e)[:120]}
    h = host(base); todo, seen, pages, emails, texts = [(base, body)], {base.rstrip("/")}, [], [], []
    while todo and len(pages) < max_pages:
        u, b = todo.pop(0); p = _Page()
        try: p.feed(b)
        except Exception: pass
        pages.append(u); emails += p.mailto + EMAIL.findall(" ".join(p.text)) + EMAIL.findall(b)
        texts.append(f"[{urllib.parse.urlparse(u).path or '/'}]\n" + "\n".join(p.text)[:6000])
        if len(pages) == 1:
            for link in p.links:
                v = urllib.parse.urljoin(base, link).split("#")[0].rstrip("/")
                if host(v) != h or v in seen or not PAGE_HINT.search(urllib.parse.urlparse(v).path): continue
                seen.add(v)
                if len(seen) > max_pages: break
                try: todo.append(g(v))
                except Exception: pass
    return {"ok": True, "host": h, "pages": pages, "emails": clean_emails(emails), "text": "\n\n".join(texts)[:16000]}


OWNER_WORDS = r"owner|co-?owner|founder|co-?founder|ceo|president|principal|proprietor|medical director"
MANAGER_WORDS = r"practice manager|office manager|spa manager|clinic manager|general manager|operations manager"
NAME = r"(?:Dr\.? +)?([A-Z][a-z]+(?:[-'][A-Z][a-z]+)?) +([A-Z][a-z]+(?:[-'][A-Z][a-z]+)?)"   # first + last on ONE line


NAME_LINE = re.compile(r"^(?:Dr\.? +)?([A-Z][a-z]+(?:[-'][A-Z][a-z]+)?)((?: +(?:[A-Z][a-z]+|St|De|La|Le|Van|Von|Mc[A-Z][a-z]+|O'[A-Z][a-z]+)"
                       r"(?:[-'][A-Z][a-z]+)?){1,3})(?: *,.{0,40})?$")


def heuristic_people(text: str) -> dict:
    """No-LLM fallback: 'Jane Doe, Owner' / 'Founder Jane Doe' / 'founded by Jane Doe'. Lower yield, never invents."""
    stop = {"our", "the", "meet", "about", "book", "contact", "welcome", "call", "visit", "schedule"}
    def find(words):
        w = r"(?i:" + words + r")"                      # role words any case; the NAME itself must be Capitalised
        for pat in (NAME + r"[^\n.]{0,40}?\b" + w + r"\b", r"\b" + w + r"\b[^\n.]{0,25}?" + NAME, r"(?i:founded|owned|led) by\s+" + NAME):
            for m in re.finditer(pat, text):
                if m.group(1).lower() not in stop and m.group(2).lower() not in stop:
                    return {"first": m.group(1), "last": m.group(2), "title": ""}
        return None
    lines = [l.strip() for l in text.splitlines() if l.strip()]
    def find_card(words):
        """Team-card layout: 'Dana Van Holt, FNP' on one line, 'Founder/Co-Owner' on the next (or the one after)."""
        for i, l in enumerate(lines):
            m = NAME_LINE.match(l)
            if not m or m.group(1).lower() in stop: continue
            if any(re.search(r"(?i)\b(" + words + r")\b", x) for x in lines[i + 1:i + 3]):
                return {"first": m.group(1), "last": m.group(2).strip(), "title": lines[i + 1][:60]}
        return None
    return {"owner": find(OWNER_WORDS) or find_card(OWNER_WORDS), "manager": find(MANAGER_WORDS) or find_card(MANAGER_WORDS)}


def llm_people(company: str, text: str, noun: str, ask=None) -> dict | None:
    key = os.environ.get("ANTHROPIC_API_KEY")
    if not key and not ask: return None
    prompt = (f"These are pages from the website of a {noun} called {json.dumps(company)}. Find the OWNER or FOUNDER "
              "(also: 'founded by', 'owner', CEO, a medical director who owns it) and a PRACTICE / OFFICE MANAGER if one is named. "
              "Use ONLY names written in the text. If unsure who owns it, owner is null. Reply with ONLY JSON: "
              '{"owner": {"first": "", "last": "", "title": ""} or null, "manager": {"first": "", "last": "", "title": ""} or null}'
              "\n\nPAGES:\n" + text[:14000])
    try:
        if ask: txt = ask(prompt)
        else:
            req = urllib.request.Request("https://api.anthropic.com/v1/messages", method="POST",
                                         data=json.dumps({"model": os.environ.get("LVP_MODEL", "claude-haiku-4-5"), "max_tokens": 200,
                                                          "messages": [{"role": "user", "content": prompt}]}).encode(),
                                         headers={"x-api-key": key, "anthropic-version": "2023-06-01", "content-type": "application/json"})
            with urllib.request.urlopen(req, timeout=60) as r:
                txt = json.loads(r.read().decode())["content"][0]["text"]
        d = json.loads(txt[txt.find("{"): txt.rfind("}") + 1])
    except Exception:
        return {"owner": None, "manager": None}
    fix = lambda p: ({k: (p.get(k) or "").strip() for k in ("first", "last", "title")} if isinstance(p, dict) and (p.get("first") or "").strip() else None)
    return {"owner": fix(d.get("owner")), "manager": fix(d.get("manager"))}


def read_people(company: str, text: str, noun: str, ask=None) -> tuple[dict, str]:
    people, src = llm_people(company, text, noun, ask), "llm"
    if people is None: people, src = heuristic_people(text), "heuristic"
    for k, p in list(people.items()):                        # the name must literally be on the page
        if p and p["first"].lower() not in text.lower(): people[k] = None
    return people, src


def is_persons(email: str, p: dict | None, site_host: str) -> bool:
    if not p: return False
    local, dom = email.split("@")
    f, l = re.sub(r"[^a-z]", "", p["first"].lower()), re.sub(r"[^a-z]", "", (p.get("last") or "").lower())
    if not f: return False
    loc = re.sub(r"[^a-z]", "", local)
    if dom == site_host or dom.endswith("." + site_host):
        forms = {f, f + l, l + f} | ({f[0] + l, f + l[:1]} if l else set())
        return loc in forms or bool(l and loc.startswith(f) and l[:3] in loc)
    if dom not in PERSONAL_MAILBOX: return False
    return (len(f) >= 3 and loc.startswith(f)) or bool(l and (f + l in loc or (len(l) >= 4 and loc.startswith(f[0] + l))))


def pick(emails: list[str], people: dict, site_host: str) -> dict:
    """Contact order: owner's own email > owner named + front-desk inbox > manager > none (skip)."""
    owner, mgr = people.get("owner"), people.get("manager")
    on_site = [e for e in emails if e.split("@")[1] == site_host or e.split("@")[1].endswith("." + site_host)]
    stem = norm(site_host.split(".")[0])
    biz_mailbox = [e for e in emails if e.split("@")[1] in PERSONAL_MAILBOX and stem and stem in norm(e.split("@")[0])]
    generic = [e for e in on_site if GENERIC.match(e)] + biz_mailbox
    pref = lambda xs: sorted(xs, key=lambda e: (not e.startswith(("info@", "hello@", "contact@")), e))
    for e in emails:
        if is_persons(e, owner, site_host): return {"tier": "owner_personal", "email": e, "person": owner}
    if owner and generic: return {"tier": "owner_at_generic", "email": pref(generic)[0], "person": owner}
    for e in emails:
        if is_persons(e, mgr, site_host): return {"tier": "manager", "email": e, "person": mgr}
    if mgr and generic: return {"tier": "manager", "email": pref(generic)[0], "person": mgr}
    return {"tier": "none", "email": None, "person": owner or mgr,
            "why": "no owner or manager named" if not (owner or mgr) else "named, but no usable email on the site"}


def contact_one(cfg: dict, p: dict, get=None, ask=None) -> dict:
    s = fetch_site(p["website"] or f"https://{p['domain']}", get=get)
    if not s["ok"]: return {"domain": p["domain"], "tier": "unreachable", "why": s["error"]}
    people, src = read_people(p["name"], s["text"], cfg.get("business_noun", "business"), ask=ask)
    return {"domain": p["domain"], **pick(s["emails"], people, s["host"]), "people_source": src, "emails": s["emails"], "pages": s["pages"]}


def cmd_contacts(project: str, workers: int = 8, limit: int | None = None) -> dict:
    cfg, con = load_config(project), connect(project)
    rows = [dict(r) for r in con.execute("""SELECT p.* FROM places p JOIN ranks r ON r.domain=p.domain WHERE r.status='not_showing_up'
               AND NOT EXISTS (SELECT 1 FROM contacts c WHERE c.domain=p.domain) ORDER BY p.reviews DESC""")][: limit or None]
    counts: dict[str, int] = {}
    def safe(p):
        try: return contact_one(cfg, p)
        except Exception as e: return {"domain": p["domain"], "tier": "error", "why": str(e)[:200]}
    with ThreadPoolExecutor(workers) as ex:
        for r in ex.map(safe, rows):
            per = r.get("person") or {}
            write(con, """INSERT INTO contacts(domain,tier,email,first_name,last_name,title,people_source,emails,pages,why,checked_at)
                          VALUES(?,?,?,?,?,?,?,?,?,?,?) ON CONFLICT(domain) DO UPDATE SET tier=excluded.tier, email=excluded.email,
                          first_name=excluded.first_name, last_name=excluded.last_name, title=excluded.title, people_source=excluded.people_source,
                          emails=excluded.emails, pages=excluded.pages, why=excluded.why, checked_at=excluded.checked_at""",
                  (r["domain"], r["tier"], r.get("email"), per.get("first"), per.get("last"), per.get("title"), r.get("people_source"),
                   json.dumps(r.get("emails") or []), json.dumps(r.get("pages") or []), r.get("why"), now()))
            counts[r["tier"]] = counts.get(r["tier"], 0) + 1
    return {"checked": len(rows), **counts}


# ═════════════════════════ 4. verify ═════════════════════════
USABLE = ("owner_personal", "owner_at_generic", "manager")
GOOD = {"valid", "ok", "safe", "deliverable"}
RISKY = {"valid-risky", "catch_all", "accept_all", "risky"}


def verdict(resp: dict | None, email: str = "") -> str:
    st = str(((resp or {}).get("output") or resp or {}).get("status") or "unknown").lower()
    reason = str(((resp or {}).get("raw") or {}).get("reasonCode") or "")
    # A Google/Microsoft *identity* check asks whether a person's account exists. info@/hello@ is often a group or
    # alias: it fails that check yet receives mail (Reacher calls the same address catch-all). Not dead; uncertain.
    if st == "invalid" and reason.startswith("invalid_identity") and GENERIC.match(email or ""):
        return "risky"
    return "valid" if st in GOOD else "risky" if st in RISKY else "invalid" if st == "invalid" else "unknown"


def cmd_verify(project: str, limit: int | None = None) -> dict:
    """Every address, including ones printed on the business's own site (some are dead), is verified before it's usable."""
    cfg, con = load_config(project), connect(project)
    rows = con.execute(f"SELECT domain, email FROM contacts WHERE tier IN ({','.join('?' * len(USABLE))}) AND verify IS NULL",
                       USABLE).fetchall()[: limit or None]
    out: dict[str, int] = {}
    for r in rows:
        if CAPPED.is_set(): out["stopped"] = "treg daily cap"; break
        try: v = verdict(treg_call(VERIFY_ENDPOINT, body={"email": r["email"]}, con=con), r["email"])
        except ApiError: continue
        write(con, "UPDATE contacts SET verify=? WHERE domain=?", (v, r["domain"]))
        out[v] = out.get(v, 0) + 1
    return out


def sendable_sql(cfg: dict) -> str:
    ok = ["'valid'"] + (["'risky'"] if cfg.get("accept_risky_email", False) else [])
    return f"c.tier IN ({','.join(repr(t) for t in USABLE)}) AND c.verify IN ({','.join(ok)})"


# ═════════════════════════ 5. emails ═════════════════════════
def opener_facts(cfg: dict, p: dict, rank_row: dict) -> dict | None:
    """The ONE search that makes the sharpest TRUE line: outside the top N there; prefer where those ahead have the fewest reviews."""
    top = cfg["top"]
    checks = json.loads(rank_row["checks"]) if isinstance(rank_row.get("checks"), str) else (rank_row.get("checks") or [])
    miss = [c for c in checks if not c.get("error") and (not c.get("rank") or c["rank"] > top) and len(c.get("top") or []) == top]
    if not miss: return None
    mine = int(p["reviews"] or 0)
    fewer_of = lambda c: sum(1 for t in c["top"] if int(t.get("reviews") or 0) < mine)
    c = sorted(miss, key=lambda c: (-fewer_of(c), -(c.get("rank") or 99)))[0]
    fewer, n = fewer_of(c), f"{mine:,}"
    rating = f"{float(p['rating']):.1f}".rstrip("0").rstrip(".")
    contrast = {top: f"You have {n} reviews at {rating} stars, more than any of them.",
                top - 1: f"You have {n} reviews at {rating} stars, more than two of the three."}.get(
                fewer, f"Reviews aren't the problem: you're at {rating} stars with {n}.") if top == 3 else \
               (f"You have {n} reviews at {rating} stars, more than any of them." if fewer == top else f"Reviews aren't the problem: you're at {rating} stars with {n}.")
    n_miss = sum(1 for x in checks if not x.get("error") and (not x.get("rank") or x["rank"] > top))
    names = [short_name(t["title"]) for t in c["top"]]
    return {"v_keyword": c["kw"], "v_where": f"{distance_phrase(cfg['radius_km'])} {c['point']} of",
            "v_rivals": names[0] if len(names) == 1 else ", ".join(names[:-1]) + " and " + names[-1], "v_contrast": contrast,
            "v_rank": f"#{c['rank']}" if c.get("rank") else "not in the top 20", "v_misses": f"{n_miss} of {len(checks)}",
            "v_searches": str(len(checks)), "v_reviews": n, "v_rating": rating}


SPIN = re.compile(r"\{([^{}]*\|[^{}]*)\}")


def spin(t: str, seed: str) -> str:
    i = 0
    while True:
        m = SPIN.search(t)
        if not m: return t
        opts = m.group(1).split("|")
        k = int(hashlib.sha1(f"{seed}:{i}".encode()).hexdigest(), 16) % len(opts); i += 1
        t = t[:m.start()] + opts[k] + t[m.end():]


def render(tpl: str, ctx: dict, seed: str) -> str:
    return spin(re.sub(r"\{\{(\w+)\}\}", lambda m: str(ctx.get(m.group(1), m.group(0))), tpl), seed)


LINT_SPAM = re.compile(r"\b(free|guarantee|act now|limited time|no obligation|100%|click here|risk[- ]free|revolutionary|game[- ]chang|"
                       r"cutting[- ]edge|unlock|skyrocket|i hope this email finds you|i wanted to reach out|quick question)\b", re.I)


def lint(step: dict, rendered_body: str, rendered_subject: str) -> list[str]:
    issues = []
    if len(rendered_body.split()) > 130: issues.append(f"E{step['step']} {len(rendered_body.split())} words")
    if step["step"] == 1 and re.search(r"https?://|calendly|cal\.com", rendered_body, re.I): issues.append("E1 has a link")
    if "!" in rendered_body: issues.append("exclamation mark")
    if step["step"] < 4 and "?" not in rendered_body: issues.append(f"E{step['step']} asks no question")
    for m in LINT_SPAM.finditer(rendered_body + " " + rendered_subject): issues.append(f"spam phrase '{m.group(0)}'")
    if re.search(r"\{\{\w+\}\}", rendered_body + rendered_subject): issues.append("unfilled variable")
    return issues


def cmd_emails(project: str, sender: str = "{{sender_first_name}}") -> dict:
    cfg, con = load_config(project), connect(project)
    os.makedirs(os.path.join(project, "out"), exist_ok=True)
    rows = con.execute(f"""SELECT p.*, c.tier, c.email, c.first_name, c.last_name, c.title, c.verify, r.checks, r.misses
                           FROM places p JOIN contacts c ON c.domain=p.domain JOIN ranks r ON r.domain=p.domain
                           WHERE r.status='not_showing_up' AND {sendable_sql(cfg)} ORDER BY p.city, p.reviews DESC""").fetchall()
    n, bad = 0, []
    with open(os.path.join(project, "out", "emails.csv"), "w", newline="") as fe, open(os.path.join(project, "out", "leads.csv"), "w", newline="") as fl:
        we, wl = csv.writer(fe), csv.writer(fl)
        we.writerow(["email", "step", "delay_days", "thread", "subject", "body"])
        wl.writerow(["email", "first_name", "last_name", "title", "company", "domain", "city", "rating", "reviews", "misses", "contact_type", "verify"]
                    + ["v_keyword", "v_where", "v_rivals", "v_contrast", "v_rank", "v_misses"])
        for r in rows:
            r = dict(r); f = opener_facts(cfg, r, r)
            if not f: continue
            ctx = {"first_name": (r["first_name"] or "").strip().title() or "there", "company": short_name(r["name"]),
                   "sender_first_name": sender, "noun": cfg.get("business_noun", "business"), **f}
            for st in cfg["sequence"]:
                subj = render(st["subject"], ctx, f"{r['email']}:s{st['step']}"); body = render(st["body"], ctx, f"{r['email']}:{st['step']}")
                # {{sender_first_name}} is left for the sending tool to fill per mailbox; every other variable must be filled
                issues = lint(st, body.replace("{{sender_first_name}}", "Sender"), subj)
                if issues: bad.append((r["email"], issues))
                we.writerow([r["email"], st["step"], st["delay_days"], st["thread"], subj, body])
            wl.writerow([r["email"], ctx["first_name"], r["last_name"], r["title"], ctx["company"], r["domain"], r["city"], r["rating"], r["reviews"],
                         r["misses"], r["tier"], r["verify"]] + [f[k] for k in ("v_keyword", "v_where", "v_rivals", "v_contrast", "v_rank", "v_misses")])
            n += 1
    return {"leads": n, "files": ["out/leads.csv", "out/emails.csv"], "lint_issues": bad[:10]}


# ═════════════════════════ 6. maps ═════════════════════════
def render_map(cfg: dict, p: dict, rank_row: dict) -> str:
    checks = json.loads(rank_row["checks"]) if isinstance(rank_row["checks"], str) else rank_row["checks"]
    by = {}
    for c in checks: by.setdefault(c["point"], {})[c["kw"]] = c
    esc, top = html.escape, cfg["top"]
    badge = lambda r: (f"#{r}", "#1f8f4e") if r and r <= top else ((f"#{r}", "#c77700") if r else ("20+", "#c0392b"))
    W = H = 520; R = 190; cx, cy = W / 2, H / 2; name = short_name(p["name"])
    svg = [f'<svg viewBox="0 0 {W} {H}" width="100%" style="max-width:{W}px" xmlns="http://www.w3.org/2000/svg" font-family="-apple-system,Segoe UI,Arial">',
           f'<circle cx="{cx}" cy="{cy}" r="{R}" fill="none" stroke="#ccd" stroke-dasharray="4 6"/>',
           f'<circle cx="{cx}" cy="{cy}" r="10" fill="#2d5bd7"/><text x="{cx}" y="{cy + 28}" text-anchor="middle" font-size="13" font-weight="600">{esc(name)}</text>']
    kws = cfg["rank_keywords"]
    for label, deg in cfg["points"]:
        a = math.radians(deg); px, py = cx + R * math.sin(a), cy - R * math.cos(a)
        svg.append(f'<circle cx="{px:.0f}" cy="{py:.0f}" r="5" fill="#556"/>')
        for i, kw in enumerate(kws):
            t, col = badge((by.get(label, {}).get(kw) or {}).get("rank")); bx = px - 33 * len(kws) + 4 + i * 66; by_ = py + (14 if deg % 360 < 60 or deg % 360 > 300 else -46)
            svg.append(f'<rect x="{bx:.0f}" y="{by_:.0f}" width="60" height="32" rx="6" fill="{col}"/><text x="{bx + 30:.0f}" y="{by_ + 13:.0f}" text-anchor="middle" font-size="9" fill="#fff">{esc(kw)}</text>'
                       f'<text x="{bx + 30:.0f}" y="{by_ + 27:.0f}" text-anchor="middle" font-size="13" font-weight="700" fill="#fff">{t}</text>')
    svg.append("</svg>")
    rows = []
    for label, deg in cfg["points"]:
        la, lo = offset(p["lat"], p["lon"], deg, cfg["radius_km"])
        for kw in kws:
            c = by.get(label, {}).get(kw) or {}; t, col = badge(c.get("rank"))
            url = f"https://www.google.com/maps/search/{urllib.parse.quote(kw)}/@{la},{lo},{cfg['zoom']}z"
            lis = "".join(f"<li>{esc(short_name(x['title']))} <span class=m>{x.get('rating') or ''}\u2605 \u00b7 {x.get('reviews') or 0} reviews</span></li>" for x in c.get("top") or [])
            rows.append(f"<tr><td>{label}</td><td>\u201c{esc(kw)}\u201d</td><td><b style='color:{col}'>{t}</b></td><td><ol>{lis}</ol></td><td><a href='{url}'>check it</a></td></tr>")
    misses = sum(1 for c in checks if not c.get("rank") or c["rank"] > top)
    return f"""<!doctype html><html><head><meta charset=utf-8><meta name=viewport content="width=device-width,initial-scale=1"><title>{esc(name)}: local search map</title>
<style>body{{font:15px/1.5 -apple-system,Segoe UI,Arial,sans-serif;color:#223;max-width:760px;margin:32px auto;padding:0 20px}}h1{{font-size:22px;margin:0 0 4px}}
.sub{{color:#667;margin:0 0 20px}}table{{border-collapse:collapse;width:100%;margin-top:18px}}td,th{{border-bottom:1px solid #eee;padding:8px 6px;vertical-align:top;text-align:left;font-size:14px}}
ol{{margin:0;padding-left:18px}}.m{{color:#889;font-size:12px}}</style></head><body>
<h1>{esc(name)}: where you show up nearby</h1><p class=sub>{p['rating']}\u2605 with {p['reviews']} reviews. Outside the top {top} in <b>{misses} of {len(checks)}</b> searches made
{distance_phrase(cfg['radius_km'])} from you. Checked {esc((rank_row.get('checked_at') or '')[:10])}.</p>{''.join(svg)}
<table><tr><th>From</th><th>Search</th><th>You</th><th>Shown first</th><th></th></tr>{''.join(rows)}</table>
<p class=m>Google Maps results depend on where the searcher is standing. Each \u201ccheck it\u201d link opens the same search centred on the same spot. We re-run these searches the same way to measure change.</p></body></html>"""


def cmd_maps(project: str) -> dict:
    cfg, con = load_config(project), connect(project)
    d = os.path.join(project, "out", "maps"); os.makedirs(d, exist_ok=True); n = 0
    for r in con.execute(f"""SELECT p.*, r.checks, r.checked_at FROM places p JOIN ranks r ON r.domain=p.domain JOIN contacts c ON c.domain=p.domain
                             WHERE r.status='not_showing_up' AND {sendable_sql(cfg)}"""):
        open(os.path.join(d, f"{r['domain']}.html"), "w").write(render_map(cfg, dict(r), dict(r))); n += 1
    return {"maps": n, "dir": "out/maps"}


# ═════════════════════════ report ═════════════════════════
def cmd_report(project: str) -> dict:
    cfg, con = load_config(project), connect(project)
    q = lambda s, a=(): [tuple(x) for x in con.execute(s, a)]
    return {"places": con.execute("SELECT COUNT(*) FROM places").fetchone()[0],
            "ranks": dict(q("SELECT status, COUNT(*) FROM ranks GROUP BY 1")),
            "contacts": dict(q("SELECT tier, COUNT(*) FROM contacts GROUP BY 1")),
            "verify": dict(q("SELECT COALESCE(verify,'pending'), COUNT(*) FROM contacts WHERE tier IN ('owner_personal','owner_at_generic','manager') GROUP BY 1")),
            "sendable": con.execute(f"SELECT COUNT(*) FROM contacts c JOIN ranks r ON r.domain=c.domain WHERE r.status='not_showing_up' AND {sendable_sql(cfg)}").fetchone()[0],
            "spend_usd": round(con.execute("SELECT COALESCE(SUM(cost_usd),0) FROM calls").fetchone()[0], 4),
            "refused_calls": con.execute("SELECT COUNT(*) FROM calls WHERE status != 200").fetchone()[0]}


def cmd_init(project: str, vertical: str) -> dict:
    os.makedirs(project, exist_ok=True)
    src = vertical if os.path.exists(vertical) else os.path.join(VERTICALS, f"{vertical}.json")
    if not os.path.exists(src): raise SystemExit(f"no vertical config {src}; copy verticals/_template.json")
    dst = os.path.join(project, "vertical.json")
    if not os.path.exists(dst): shutil.copy(src, dst)
    connect(project).close()
    return {"project": project, "config": dst, "db": os.path.join(project, "lvp.db")}


def main(argv=None):
    ap = argparse.ArgumentParser(prog="lvp"); ap.add_argument("cmd")
    ap.add_argument("--project", required=True); ap.add_argument("--vertical"); ap.add_argument("--metros"); ap.add_argument("--pages", type=int, default=3)
    ap.add_argument("--csv"); ap.add_argument("--workers", type=int); ap.add_argument("--limit", type=int); ap.add_argument("--sender", default="{{sender_first_name}}")
    a = ap.parse_args(argv)
    metros = [m.strip() for m in (a.metros or "").split(";") if m.strip()]
    steps = {"init": lambda: cmd_init(a.project, a.vertical or "medspa"),
             "source": lambda: cmd_source(a.project, metros, a.pages), "import": lambda: cmd_import(a.project, a.csv),
             "rank": lambda: cmd_rank(a.project, a.workers or 12, a.limit), "contacts": lambda: cmd_contacts(a.project, a.workers or 8, a.limit),
             "verify": lambda: cmd_verify(a.project, a.limit), "emails": lambda: cmd_emails(a.project, a.sender),
             "maps": lambda: cmd_maps(a.project), "report": lambda: cmd_report(a.project)}
    if a.cmd == "run":
        for s in (["source"] if metros else []) + (["import"] if a.csv else []) + ["rank", "contacts", "verify", "emails", "maps", "report"]:
            print(s, json.dumps(steps[s]()), flush=True)
            if CAPPED.is_set(): print("stopped: treg daily cap reached. Re-run the same command after the reset; finished work is kept."); return
        return
    if a.cmd not in steps: ap.error(f"unknown command {a.cmd}")
    print(json.dumps(steps[a.cmd](), indent=2))


if __name__ == "__main__":
    main()
