#!/usr/bin/env python3
"""Union Dashboard - pulls JotForm signups into one place.
Tracks who signed up for which class, union membership (active/inactive),
Food Handler cards and MAST cards (with expiry). Python stdlib only.

Run:  python3 app.py   then open http://localhost:8080
Login: user "admin", password "changeme" (change it under Settings).
"""
import base64, csv, hashlib, hmac, html, io, json, os, re, secrets, sqlite3, threading, time, urllib.error, urllib.parse, urllib.request
from collections import Counter
from datetime import date, datetime, timedelta
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

HERE = os.path.dirname(os.path.abspath(__file__))
DB = os.environ.get("DASH_DB", os.path.join(HERE, "dashboard.db"))
HOST = os.environ.get("HOST", "127.0.0.1")   # local only by default; set HOST=0.0.0.0 to share on your network
PORT = int(os.environ.get("PORT", 8080))
API_BASES = {"us": "https://api.jotform.com", "eu": "https://eu-api.jotform.com"}
EXPIRING_DAYS = 60
DEFAULT_PASS = "changeme"

FIELDS = [  # (key, label) - what we can pull out of a form
    ("name", "Full name"), ("first_name", "First name"), ("last_name", "Last name"),
    ("email", "Email"), ("phone", "Phone"),
    ("class", "Class / session signed up for"), ("class_date", "Class date"),
    ("union_member", "Union member? (yes/no)"), ("union_local", "Union local / member #"),
    ("member_status", "Active / inactive status"),
    ("language", "Preferred language"),
    ("food_number", "Food Handler card #"), ("food_expires", "Food Handler expiration"),
    ("mast_number", "MAST card #"), ("mast_expires", "MAST expiration"),
]
# first matching question wins each field; (field, regex, optional jotform types that also match)
RULES = [
    ("email", r"e-?mail", {"control_email"}),
    ("phone", r"phone|cell|mobile", {"control_phone"}),
    ("food_expires", r"food.*(expir|\bexp\b|valid)|(expir|\bexp\b).*food", None),
    ("mast_expires", r"(mast|alcohol).*(expir|\bexp\b|valid)|(expir|\bexp\b).*(mast|alcohol)", None),
    ("food_number", r"food|handler", None),
    ("mast_number", r"\bmast\b|alcohol", None),
    ("language", r"language|idioma", None),
    ("member_status", r"active|standing|status", None),
    ("union_local", r"(local|union).*(#|\bno\b|num|\bid\b)|member.*(#|num|\bid\b)", None),
    ("union_member", r"union|member", None),
    ("class_date", r"(class|session|course|training|workshop).*(date|day|time)|(date|day|time).*(class|session|course|training|workshop)", None),
    ("class", r"class|course|training|session|workshop|sign.?up for", None),
    ("first_name", r"first.?name", None),
    ("last_name", r"last.?name|surname", None),
    ("name", r"^(full |your |member )?name\b", {"control_fullname"}),
]
SKIP_TYPES = {"control_head", "control_button", "control_text", "control_image", "control_pagebreak", "control_collapse"}
PFIELDS = ["name", "email", "phone", "language", "union_member", "union_local", "member_status",
           "food_number", "food_expires", "mast_number", "mast_expires"]

LANGUAGES = ["English", "Spanish", "Chinese (Mandarin)", "Chinese (Cantonese)", "Tagalog", "Vietnamese", "Korean", "Arabic", "Russian",
             "French", "Haitian Creole", "Portuguese", "Hindi", "Punjabi", "Japanese", "Amharic", "Somali", "Polish", "Other"]
LANG_ALIASES = {"español": "Spanish", "espanol": "Spanish", "mandarin": "Chinese (Mandarin)", "cantonese": "Chinese (Cantonese)",
                "filipino": "Tagalog", "creole": "Haitian Creole", "kreyol": "Haitian Creole", "français": "French", "tiếng việt": "Vietnamese"}

def norm_lang(s):
    """Match a typed answer to the language list; if several are given, the first is the preferred one."""
    s = re.split(r"[,;/]", s or "")[0].strip()
    if not s: return ""
    return next((l for l in LANGUAGES if l.lower() == s.lower()), LANG_ALIASES.get(s.lower(), s))

class ApiError(Exception):
    pass

# ------------------------------------------------------------------ database
def db():
    c = sqlite3.connect(DB)
    c.row_factory = sqlite3.Row
    return c

def init_db():
    new = not os.path.exists(DB)
    c = db()
    c.executescript("""
    CREATE TABLE IF NOT EXISTS settings(key TEXT PRIMARY KEY, value TEXT);
    CREATE TABLE IF NOT EXISTS forms(
      id TEXT PRIMARY KEY, title TEXT, enabled INTEGER DEFAULT 0, mapping TEXT DEFAULT '{}',
      questions TEXT DEFAULT '[]', class_from_title INTEGER DEFAULT 0, last_sync TEXT DEFAULT '', sub_count INTEGER DEFAULT 0);
    CREATE TABLE IF NOT EXISTS people(
      id INTEGER PRIMARY KEY, name TEXT NOT NULL, email TEXT DEFAULT '', phone TEXT DEFAULT '',
      language TEXT DEFAULT '', union_member INTEGER DEFAULT 0, union_local TEXT DEFAULT '', member_status TEXT DEFAULT '',
      food_number TEXT DEFAULT '', food_expires TEXT DEFAULT '', mast_number TEXT DEFAULT '', mast_expires TEXT DEFAULT '',
      notes TEXT DEFAULT '', overrides TEXT DEFAULT '[]', created TEXT, mast_checked TEXT DEFAULT '', mast_check_note TEXT DEFAULT '', food_checked TEXT DEFAULT '', food_check_note TEXT DEFAULT '');
    CREATE TABLE IF NOT EXISTS signups(
      id INTEGER PRIMARY KEY, person_id INTEGER NOT NULL, form_id TEXT, submission_id TEXT,
      class_name TEXT, class_date TEXT DEFAULT '', submitted TEXT DEFAULT '',
      UNIQUE(form_id, submission_id, class_name));
    CREATE INDEX IF NOT EXISTS si_person ON signups(person_id);
    CREATE TABLE IF NOT EXISTS alerts(id INTEGER PRIMARY KEY, person_id INTEGER, person_name TEXT, class_name TEXT, class_date TEXT DEFAULT '', form_id TEXT, detected TEXT, dismissed INTEGER DEFAULT 0);
    CREATE TABLE IF NOT EXISTS catalog(form_id TEXT, class_name TEXT, class_date TEXT DEFAULT '', PRIMARY KEY(form_id, class_name, class_date));
    CREATE TABLE IF NOT EXISTS attendance(person_id INTEGER, class_name TEXT, class_date TEXT DEFAULT '', status TEXT, updated TEXT, PRIMARY KEY(person_id, class_name, class_date));
    CREATE TABLE IF NOT EXISTS sources(person_id INTEGER, form_id TEXT, last_seen TEXT DEFAULT '', PRIMARY KEY(person_id, form_id));
    """)
    have = [r[1] for r in c.execute("PRAGMA table_info(people)")]
    for col in ("language", "mast_checked", "mast_check_note", "food_checked", "food_check_note"):
        if col not in have: c.execute(f"ALTER TABLE people ADD COLUMN {col} TEXT DEFAULT ''")
    c.commit(); c.close()
    if new:
        try: os.chmod(DB, 0o600)   # holds your JotForm API key + member data
        except OSError: pass

def get(c, key, default=""):
    r = c.execute("SELECT value FROM settings WHERE key=?", (key,)).fetchone()
    return r[0] if r else default

def put(c, key, value):
    c.execute("INSERT INTO settings(key,value) VALUES(?,?) ON CONFLICT(key) DO UPDATE SET value=excluded.value", (key, value))

def hash_pw(pw, salt=None):
    salt = salt or secrets.token_hex(8)
    return salt + "$" + hashlib.pbkdf2_hmac("sha256", pw.encode(), salt.encode(), 100_000).hex()

def check_pw(c, pw):
    stored = get(c, "password")
    if not stored:
        return hmac.compare_digest(pw.encode(), DEFAULT_PASS.encode())
    return hmac.compare_digest(hash_pw(pw, stored.split("$")[0]), stored)

# ------------------------------------------------------------------ value parsing
def flat(a):
    """Turn any JotForm answer shape (string, name dict, date dict, checkbox list...) into plain text."""
    if a is None: return ""
    if isinstance(a, str): return a.strip()
    if isinstance(a, (int, float)): return str(a)
    if isinstance(a, list): return ", ".join(x for x in (flat(i) for i in a) if x)
    if isinstance(a, dict):
        if "first" in a or "last" in a:
            return " ".join(flat(a.get(k)) for k in ("prefix", "first", "middle", "last") if a.get(k)).strip()
        if a.get("datetime"): return flat(a["datetime"])
        if "year" in a and "month" in a and "day" in a:
            try: return f"{int(a['year']):04d}-{int(a['month']):02d}-{int(a['day']):02d}" if a["year"] else ""
            except (ValueError, TypeError): pass
        if a.get("full"): return flat(a["full"])
        return " ".join(x for x in (flat(v) for v in a.values()) if x)
    return str(a)

def parse_date(s):
    s = (s or "").strip()
    if not s: return ""
    for cand in (s, s.split()[0], s.split(" at ")[0].strip()):
        for f in ("%Y-%m-%d", "%m/%d/%Y", "%m-%d-%Y", "%m/%d/%y", "%B %d, %Y", "%b %d, %Y", "%d %B %Y", "%Y/%m/%d"):
            try: return datetime.strptime(cand, f).date().isoformat()
            except ValueError: pass
    m = re.match(r"(\d{4}-\d{2}-\d{2})[ T]", s)
    return m.group(1) if m else ""

def yes(s):
    s = (s or "").strip().lower()
    if not s: return None
    if re.match(r"(no|n|false|non|not|0)\b", s): return 0
    if re.match(r"(yes|y|true|1|member|active|current)\b", s) or "union" in s or "member" in s: return 1
    return None

def norm_status(s):
    s = (s or "").strip().lower()
    if not s: return ""
    if re.search(r"inactive|lapsed|suspend|expired|not active|delinquent|^no\b|^n$", s): return "Inactive"
    if re.search(r"active|good|current|^yes\b|^y$", s): return "Active"
    return ""

MONTHS = {m: i for i, m in enumerate("jan feb mar apr may jun jul aug sep oct nov dec".split(), 1)}

def parse_class_date(text):
    """Find a date written inside a class name, e.g. 'Food Handler - Nov 12, 2026' or 'MAST 11/20'."""
    t, today = text or "", date.today()
    def mk(y, mo, d):
        try:
            if y is None:
                y = today.year
                if date(y, mo, d) < today - timedelta(days=60): y += 1
            return date(y + 2000 if y < 100 else y, mo, d).isoformat()
        except ValueError:
            return ""
    m = re.search(r"\b(\d{4})-(\d{2})-(\d{2})\b", t)
    if m: return mk(int(m[1]), int(m[2]), int(m[3]))
    m = re.search(r"\b(\d{1,2})/(\d{1,2})/(\d{2,4})\b", t)
    if m: return mk(int(m[3]), int(m[1]), int(m[2]))
    m = re.search(r"\b(jan|feb|mar|apr|may|jun|jul|aug|sep|oct|nov|dec)[a-z]*\.?\s+(\d{1,2})(?:st|nd|rd|th)?(?:,?\s+(\d{4}))?", t, re.I)
    if m: return mk(int(m[3]) if m[3] else None, MONTHS[m[1].lower()], int(m[2]))
    m = re.search(r"\b(\d{1,2})/(\d{1,2})\b", t)
    return mk(None, int(m[1]), int(m[2])) if m else ""

def detect_drops(c, form_id, old):
    """Anyone who was signed up for an upcoming class before this sync but isn't now -> alert."""
    today = date.today().isoformat()
    for pid, cn, cd in old:
        if cd and cd < today: continue
        if c.execute("SELECT 1 FROM signups WHERE person_id=? AND class_name=?", (pid, cn)).fetchone(): continue   # still in (or moved dates)
        p = c.execute("SELECT name FROM people WHERE id=?", (pid,)).fetchone()
        if not p: continue
        if c.execute("SELECT 1 FROM alerts WHERE person_id=? AND class_name=? AND class_date=? AND dismissed=0", (pid, cn, cd)).fetchone(): continue
        c.execute("INSERT INTO alerts(person_id,person_name,class_name,class_date,form_id,detected) VALUES(?,?,?,?,?,?)",
                  (pid, p["name"], cn, cd, form_id, datetime.now().strftime("%Y-%m-%d %H:%M")))

def rebuild_catalog(c, form_id, questions, mapping):
    """Class list straight from the JotForm class question's answer choices (so empty classes still show)."""
    c.execute("DELETE FROM catalog WHERE form_id=?", (form_id,))
    q = next((q for q in questions if q["qid"] == mapping.get("class")), None)
    for opt in (q.get("options", "") if q else "").split("|"):
        opt = opt.strip()
        if opt and not re.match(r"(please select|select|other|n/?a)\b", opt, re.I):
            c.execute("INSERT OR IGNORE INTO catalog(form_id,class_name,class_date) VALUES(?,?,?)", (form_id, opt, parse_class_date(opt)))

def card_status(d):
    if not d: return "Missing"
    today = date.today()
    if d < today.isoformat(): return "Expired"
    if d <= (today + timedelta(days=EXPIRING_DAYS)).isoformat(): return "Expiring"
    return "Valid"

# ------------------------------------------------------------------ mapping + ingest
def auto_map(questions, skip=()):
    mapping, used = {}, set()
    for field, rx, types in RULES:
        if field in skip: continue
        for q in questions:
            if q["qid"] in used or q.get("type") in SKIP_TYPES: continue
            text = (q.get("text") or "") + " " + (q.get("name") or "")
            if (types and q.get("type") in types) or re.search(rx, text.strip().lower()):
                mapping[field] = q["qid"]; used.add(q["qid"]); break
    return mapping

def build_update(vals):
    g = lambda k: flat(vals.get(k))
    u = {}
    name = g("name") or " ".join(x for x in (g("first_name"), g("last_name")) if x)
    if name: u["name"] = re.sub(r"\s+", " ", name)
    if g("email"): u["email"] = g("email").lower()
    if g("phone"): u["phone"] = g("phone")
    if norm_lang(g("language")): u["language"] = norm_lang(g("language"))
    um, ms = yes(g("union_member")), norm_status(g("member_status"))
    if ms:
        u["member_status"] = ms
        if um is None: um = 1
    if um is not None: u["union_member"] = um
    if g("union_local"): u["union_local"] = g("union_local")
    if g("food_number"): u["food_number"] = g("food_number")
    if g("mast_number"): u["mast_number"] = g("mast_number")
    for k in ("food_expires", "mast_expires"):
        if parse_date(g(k)): u[k] = parse_date(g(k))
    return u

def upsert_person(c, u, roster=False):
    email, name = u.get("email", ""), u.get("name", "")
    if not email and not name: return None
    row = None
    if email: row = c.execute("SELECT * FROM people WHERE lower(email)=?", (email,)).fetchone()
    if row is None and name:
        row = c.execute("SELECT * FROM people WHERE lower(name)=? AND (email='' OR ?='')", (name.lower(), email)).fetchone()
    if row is None:
        u = dict(u); u.setdefault("name", email.split("@")[0])
        cols = list(u) + ["created"]
        c.execute(f"INSERT INTO people({','.join(cols)}) VALUES({','.join('?' * len(cols))})", list(u.values()) + [datetime.now().isoformat(timespec="seconds")])
        return c.execute("SELECT last_insert_rowid()").fetchone()[0]
    locked = set(json.loads(row["overrides"] or "[]"))
    has_roster = c.execute("SELECT 1 FROM sources WHERE person_id=? AND form_id LIKE 'roster:%'", (row["id"],)).fetchone() is not None
    sets = {}
    for k, v in u.items():
        if k in locked: continue
        if has_roster and not roster and k in ("union_member", "member_status"): continue   # the union roster outranks form answers
        if k in ("food_expires", "mast_expires") and row[k] and row[k] >= v: continue   # a renewal beats an old card
        if row[k] != v: sets[k] = v
    if sets:
        c.execute(f"UPDATE people SET {','.join(k + '=?' for k in sets)} WHERE id=?", list(sets.values()) + [row["id"]])
    return row["id"]

def ingest(c, form_id, title, class_from_title, mapping, rows):
    """rows: [{sid, created, vals:{field: raw answer}}] oldest first. Signups are re-derived each time."""
    old = {(r[0], r[1], r[2]) for r in c.execute("SELECT person_id,class_name,class_date FROM signups WHERE form_id=?", (form_id,))}
    c.execute("DELETE FROM signups WHERE form_id=?", (form_id,))
    n = 0
    for r in rows:
        vals = r["vals"]
        pid = upsert_person(c, build_update(vals), roster=form_id.startswith("roster:"))
        if pid is None: continue
        n += 1
        c.execute("INSERT OR REPLACE INTO sources(person_id,form_id,last_seen) VALUES(?,?,?)", (pid, form_id, (r.get("created") or date.today().isoformat())[:10]))
        raw = vals.get("class")
        classes = [x.strip() for x in (raw if isinstance(raw, list) else [flat(raw)]) if x and str(x).strip()]
        if not classes and class_from_title: classes = [title]
        cdate = parse_date(flat(vals.get("class_date")))
        for cn in classes:
            c.execute("INSERT OR IGNORE INTO signups(person_id,form_id,submission_id,class_name,class_date,submitted) VALUES(?,?,?,?,?,?)",
                      (pid, form_id, r["sid"], cn, cdate or parse_class_date(cn), r.get("created", "")))
    detect_drops(c, form_id, old)
    return n

# ------------------------------------------------------------------ JotForm API
def api(c, path, params=None):
    key = get(c, "api_key")
    if not key: raise ApiError("Add your JotForm API key in Settings first.")
    base = os.environ.get("JOTFORM_API") or API_BASES.get(get(c, "region", "us"), API_BASES["us"])
    url = base + path + ("?" + urllib.parse.urlencode(params) if params else "")
    req = urllib.request.Request(url, headers={"APIKEY": key, "User-Agent": "union-dashboard"})
    try:
        with urllib.request.urlopen(req, timeout=30) as r:
            return json.load(r).get("content")
    except urllib.error.HTTPError as e:
        hint = "check the API key" if e.code in (401, 403) else "check the region (US/EU) and form"
        raise ApiError(f"JotForm answered {e.code} - {hint}.")
    except (urllib.error.URLError, TimeoutError, ValueError) as e:
        raise ApiError(f"Could not reach JotForm: {getattr(e, 'reason', e)}")

def refresh_forms(c):
    forms = api(c, "/user/forms", {"limit": 1000}) or []
    n = 0
    for f in forms:
        if f.get("status") not in (None, "ENABLED"): continue
        c.execute("INSERT INTO forms(id,title,sub_count) VALUES(?,?,?) ON CONFLICT(id) DO UPDATE SET title=excluded.title, sub_count=excluded.sub_count",
                  (str(f["id"]), f.get("title", f["id"]), int(f.get("count") or 0)))
        n += 1
    c.commit()
    return n

def sync_form(c, form_id):
    f = c.execute("SELECT * FROM forms WHERE id=?", (form_id,)).fetchone()
    qs = api(c, f"/form/{form_id}/questions") or {}
    questions = sorted(({"qid": str(q.get("qid", k)), "text": q.get("text", ""), "name": q.get("name", ""), "type": q.get("type", ""), "options": q["options"] if isinstance(q.get("options"), str) else ""}
                        for k, q in qs.items()), key=lambda q: int(q["qid"]) if q["qid"].isdigit() else 0)
    mapping = json.loads(f["mapping"] or "{}")
    if not mapping:
        mapping = auto_map(questions)
        cft = int(bool(re.search(r"class|course|training|sign.?up|register|workshop", f["title"], re.I)) and "class" not in mapping)
        c.execute("UPDATE forms SET class_from_title=? WHERE id=?", (cft, form_id))
    c.execute("UPDATE forms SET questions=?, mapping=? WHERE id=?", (json.dumps(questions), json.dumps(mapping), form_id))
    subs, offset = [], 0
    while True:
        batch = api(c, f"/form/{form_id}/submissions", {"limit": 1000, "offset": offset, "orderby": "created_at"}) or []
        subs += batch
        if len(batch) < 1000: break
        offset += 1000
    rows = []
    for s in sorted(subs, key=lambda s: s.get("created_at", "")):
        if s.get("status") == "DELETED": continue
        ans = s.get("answers") or {}
        rows.append({"sid": str(s["id"]), "created": s.get("created_at", ""),
                     "vals": {fld: (ans.get(qid) or {}).get("answer") for fld, qid in mapping.items() if qid}})
    cft = c.execute("SELECT class_from_title FROM forms WHERE id=?", (form_id,)).fetchone()[0]
    n = ingest(c, form_id, f["title"], cft, mapping, rows)
    rebuild_catalog(c, form_id, questions, mapping)
    c.execute("UPDATE forms SET last_sync=?, sub_count=? WHERE id=?", (datetime.now().strftime("%Y-%m-%d %H:%M"), len(rows), form_id))
    c.commit()
    return n

def sync_all(c):
    done, notes = 0, []
    for f in c.execute("SELECT id,title FROM forms WHERE enabled=1 AND id NOT LIKE 'csv:%' AND id NOT LIKE 'roster:%'").fetchall():
        done += sync_form(c, f["id"]); notes.append(f["title"])
    return done, notes

def import_csv(c, source, text, class_from_title):
    rd = csv.DictReader(io.StringIO(text))
    if not rd.fieldnames: raise ApiError("That CSV has no header row.")
    questions = [{"qid": h, "text": h, "name": h, "type": "csv"} for h in rd.fieldnames if h]
    fid = "csv:" + source
    f = c.execute("SELECT * FROM forms WHERE id=?", (fid,)).fetchone()
    mapping = json.loads(f["mapping"]) if f and f["mapping"] != "{}" else auto_map(questions)
    c.execute("INSERT INTO forms(id,title,enabled,mapping,questions,class_from_title) VALUES(?,?,1,?,?,?) "
              "ON CONFLICT(id) DO UPDATE SET mapping=excluded.mapping, questions=excluded.questions, class_from_title=excluded.class_from_title",
              (fid, source, json.dumps(mapping), json.dumps(questions), int(class_from_title)))
    rows = [{"sid": str(i), "created": r.get("Submission Date", ""), "vals": {fld: r.get(h) for fld, h in mapping.items() if h}}
            for i, r in enumerate(rd, 1)]
    n = ingest(c, fid, source, class_from_title, mapping, rows)
    c.execute("UPDATE forms SET last_sync=?, sub_count=? WHERE id=?", (datetime.now().strftime("%Y-%m-%d %H:%M"), n, fid))
    c.commit()
    return n

def sample_csv():
    t = date.today(); d = lambda n: (t + timedelta(days=n)).isoformat()
    rows = [
        ("Maria Alvarez", "maria@example.com", "555-0101", "Food Handler Class", d(12), "Yes", "Local 226 #4401", "Active", d(200), d(150)),
        ("James Okafor", "james@example.com", "555-0102", "MAST Class", d(20), "Yes", "Local 226 #4417", "Active", d(18), d(-20)),
        ("Linh Tran", "linh@example.com", "555-0103", "Food Handler Class", d(12), "No", "", "", d(-9), ""),
        ("Devon Brooks", "devon@example.com", "555-0104", "Food Handler Class", d(33), "Yes", "Local 226 #4502", "Inactive", "", ""),
        ("Rosa Delgado", "rosa@example.com", "555-0105", "MAST Class", d(20), "Yes", "Local 226 #4388", "Inactive", d(70), d(400)),
        ("Marcus Hale", "marcus@example.com", "555-0106", "MAST Class", d(20), "Yes", "Local 226 #4290", "", d(10), d(5)),
        ("Aiko Tanaka", "aiko@example.com", "555-0107", "Food Handler Class", d(33), "No", "", "", d(300), d(60)),
        ("Sofia Romano", "sofia@example.com", "555-0108", "MAST Class", d(33), "Yes", "Local 226 #4611", "Active", d(150), ""),
    ]
    out = io.StringIO(); w = csv.writer(out)
    w.writerow(["Submission Date", "Full Name", "Email", "Phone Number", "Which class are you signing up for?", "Class Date",
                "Are you a union member?", "Union local / member #", "Membership status", "Food Handler Card Expiration", "MAST Card Expiration"])
    for n, e, p, cl, cd, um, ul, st, fe, me in rows:
        w.writerow([d(-3), n, e, p, cl, cd, um, ul, st, fe, me])
    return out.getvalue()

# ------------------------------------------------------------------ card lookups (one card at a time)
# MAST: WA Liquor and Cannabis Board.  Food Handler: Tacoma-Pierce County Health Dept card verifier.
CARD_SITES = {
    "mast": dict(label="MAST permit", who="WA LCB", maxlen=9, none=r"no records? found"),
    "food": dict(label="Food Handler card", who="Tacoma-Pierce County Health Dept", maxlen=18, none=r"no valid card found|no records? found"),
}
MAST_URL = "https://licensinginfo.lcb.wa.gov/mastresults.asp"
FOOD_URL = "https://cardverify.tpchd.org/enter-details"
_lookup_lock, _lookup_last = threading.Lock(), {}
DATE_RX = r"(\d{1,2}/\d{1,2}/\d{2,4}|\d{4}-\d{2}-\d{2}|[A-Za-z]{3,9}\.? \d{1,2}, \d{4})"
EXPIRES_RX = r"expir\w*|valid (?:through|until|thru|to)"
BOILERPLATE = [r"Oops! Session expired.*?\bOK\b", r"More than one cards found!.*?SUBMIT", r"Copyright ©.*$"]

def clean_text(x):
    return re.sub(r"\s+", " ", html.unescape(re.sub(r"<[^>]+>", " ", x))).strip()

def parse_card_result(page, none_rx):
    """Read a results page. Returns {status: found|none|unreadable, name, expires, issued, text}."""
    cells = [clean_text(x) for x in re.findall(r"<t[dh][^>]*>(.*?)</t[dh]>", page, re.S | re.I)]
    text = clean_text(re.sub(r"<(script|style).*?</\1>", "", page, flags=re.S | re.I))
    for bp in BOILERPLATE: text = re.sub(bp, "", text, flags=re.S | re.I).strip()
    out = {"status": "unreadable", "name": "", "expires": "", "issued": "", "text": text[:600]}
    if re.search(none_rx, text, re.I):
        out["status"] = "none"; return out
    labels = {"name": r"^(permit holder|card holder|holder|name)\b", "expires": EXPIRES_RX, "issued": r"issue|effective"}
    for i, cell in enumerate(cells[:-1]):
        if len(cell) > 40: continue
        for key, rx in labels.items():
            if not out[key] and re.search(rx, cell, re.I):
                out[key] = parse_date(cells[i + 1]) if key != "name" else cells[i + 1]
    for key, rx in (("expires", r"(?:" + EXPIRES_RX + r")(?: date)?\s*:?\s*" + DATE_RX), ("issued", r"(?:issue\w*|effective)(?: date)?\s*:?\s*" + DATE_RX)):
        if not out[key]:
            m = re.search(rx, text, re.I)
            if m: out[key] = parse_date(m.group(1))
    if not out["name"]:
        m = re.search(r"\b(?:card holder|permit holder|holder|name)\s*:\s*([A-Za-z][A-Za-z ,.'-]{1,50}?)\s+(?=(?:expir|issue|valid|permit|card|status|date)|$)", text, re.I)
        if m: out["name"] = m[1].strip()
    if out["expires"] or out["issued"] or out["name"]: out["status"] = "found"
    return out

def lookup_card(kind, number):
    """One lookup, at most one every few seconds per site - these are public lookup pages, not bulk APIs."""
    site = CARD_SITES[kind]
    with _lookup_lock:
        wait = float(os.environ.get("CARD_MIN_INTERVAL", os.environ.get("MAST_MIN_INTERVAL", "3"))) - (time.time() - _lookup_last.get(kind, 0))
        if wait > 0: time.sleep(wait)
        try:
            if kind == "mast":
                data = urllib.parse.urlencode({"lastname": "", "date_month": "", "date_day": "", "date_year": "", "permitnumber": number, "submit1": "Find Permit"}).encode()
                req = urllib.request.Request(os.environ.get("MAST_URL", MAST_URL), data=data,
                                             headers={"User-Agent": "union-dashboard", "Referer": "https://licensinginfo.lcb.wa.gov/Mast_Search.asp"})
                with urllib.request.urlopen(req, timeout=20) as r: page = r.read().decode("utf-8", "replace")
            else:   # ASP.NET form: needs a session cookie and the anti-forgery token from the form page
                url = os.environ.get("FOOD_URL", FOOD_URL)
                op = urllib.request.build_opener(urllib.request.HTTPCookieProcessor())
                op.addheaders = [("User-Agent", "union-dashboard")]
                with op.open(url, timeout=20) as r: form = r.read().decode("utf-8", "replace")
                tag = next((t for t in re.findall(r"<input[^>]*>", form) if "__RequestVerificationToken" in t), "")
                tok = re.search(r'value="([^"]+)"', tag)
                if not tok: raise ApiError(f"The {site['who']} page changed (no form token found) - can't check automatically.")
                data = urllib.parse.urlencode({"__RequestVerificationToken": tok[1], "CardID": number, "FirstName": "", "LastName": "", "BirthDate": ""}).encode()
                with op.open(urllib.request.Request(url, data=data, headers={"Referer": url}), timeout=20) as r: page = r.read().decode("utf-8", "replace")
        except (urllib.error.URLError, TimeoutError) as e:
            raise ApiError(f"Couldn't reach the {site['who']} site: {getattr(e, 'reason', e)}")
        finally:
            _lookup_last[kind] = time.time()
    return parse_card_result(page, site["none"])

def check_card(c, pid, kind):
    site = CARD_SITES[kind]; label = site["label"]
    p = c.execute("SELECT * FROM people WHERE id=?", (pid,)).fetchone()
    number = re.sub(r"[^A-Za-z0-9]", "", p[kind + "_number"] or "")
    if not number or len(number) > site["maxlen"]:
        raise ApiError(f"Add this person's {label} number ({site['maxlen']} characters or fewer) first - {site['who']} looks cards up by number.")
    r = lookup_card(kind, number)
    now = datetime.now().strftime("%Y-%m-%d %H:%M")
    if r["status"] == "none":
        note = f"{site['who']} has no valid {label} matching number {number} (mistyped, expired, or issued by a different office)."
        msg = f"{site['who']} found no valid card with that number."
    elif r["status"] == "unreadable":
        note = f"{site['who']} answered but the page wasn't in a format I could read. It said: " + r["text"][:300]
        msg = "They answered, but I couldn't read the result - see the note on the profile."
    else:
        last = (p["name"].split() or [""])[-1].lower()
        if r["name"] and last and last not in r["name"].lower():
            note = f"{label} {number} belongs to \"{r['name']}\", which does not match {p['name']}. Not updated - check the number."
            msg = "That card is under a different name - nothing was updated."
        elif r["expires"]:
            c.execute(f"UPDATE people SET {kind}_expires=? WHERE id=?", (r["expires"], pid))
            note = f"Verified with {site['who']}: {number}, expires {r['expires']}" + (f", issued {r['issued']}." if r["issued"] else ".")
            msg = f"Verified. Expires {r['expires']}."
        else:
            note = f"{site['who']} has a record for {number}" + (f" (issued {r['issued']})" if r["issued"] else "") + " but no expiration date I could read. It said: " + r["text"][:300]
            msg = "Found the card but couldn't read an expiration date - see the note."
    c.execute(f"UPDATE people SET {kind}_checked=?, {kind}_check_note=? WHERE id=?", (now, note, pid)); c.commit()
    return msg

def check_mast(c, pid): return check_card(c, pid, "mast")
def check_food(c, pid): return check_card(c, pid, "food")

# ------------------------------------------------------------------ union roster (CSV / PDF)
ROSTER_HEADER_WORD = r"\b(name|member|local|status|e-?mail|phone|union|id|number|card)\b|#"

def pdf_to_text(raw):
    import shutil, subprocess
    if not shutil.which("pdftotext"):
        raise ApiError("Reading PDFs needs the 'pdftotext' tool (poppler). Export the roster as CSV instead, or install poppler.")
    try:
        r = subprocess.run(["pdftotext", "-layout", "-", "-"], input=raw, capture_output=True, timeout=60)
    except subprocess.TimeoutExpired:
        raise ApiError("That PDF took too long to read.")
    text = r.stdout.decode("utf-8", "replace")
    if r.returncode != 0 or not text.strip():
        raise ApiError("Couldn't read text from that PDF (scanned/image PDFs aren't supported - export a CSV instead).")
    return text

def parse_text_table(text):
    """Table text (from a PDF) -> (headers, rows). Columns are found from where the header words sit on the line."""
    cols, rows = None, []
    for line in text.replace("\f", "\n").splitlines():
        if not line.strip(): continue
        cells = [(m.start(), m.group()) for m in re.finditer(r"\S+(?: \S+)*", line)]
        if cols is None:
            hits = sum(bool(re.search(ROSTER_HEADER_WORD, t.lower())) for _, t in cells)
            if len(cells) >= 2 and hits >= 2 and not any("@" in t for _, t in cells): cols = cells
            continue
        if [t for _, t in cells] == [t for _, t in cols]: continue                      # header repeated on next page
        if re.match(r"\s*(page \d+|total\b)", line, re.I): continue
        rec = {t: "" for _, t in cols}
        for start, txt in cells:
            idx = max([i for i, (cs, _) in enumerate(cols) if cs <= start + 3] or [0])
            key = cols[idx][1]
            rec[key] = (rec[key] + " " + txt).strip()
        if any(rec.values()): rows.append(rec)
    return ([t for _, t in cols] if cols else []), rows

def roster_map(questions):
    m = auto_map(questions, skip={"union_member", "class", "class_date"})
    used = set(m.values())
    if "union_local" not in m:
        for q in questions:
            if q["qid"] not in used and re.search(r"local|member|union|\bid\b|#|card|number", q["text"].lower()):
                m["union_local"] = q["qid"]; break
    return m

def import_roster(c, source, raw):
    """Everyone on the roster becomes a union member. Returns (rows read, brand-new people)."""
    if raw[:5] == b"%PDF-":
        headers, recs = parse_text_table(pdf_to_text(raw))
        if not headers: raise ApiError("Couldn't find a header row in that PDF (e.g. Name, Member #, Status). Export a CSV instead.")
    else:
        rd = csv.DictReader(io.StringIO(raw.decode("utf-8-sig", "replace")))
        headers, recs = [x for x in (rd.fieldnames or []) if x], list(rd)
    if not recs: raise ApiError("No member rows found in that file.")
    questions = [{"qid": x, "text": x, "name": x, "type": "csv"} for x in headers]
    fid = "roster:" + source
    f = c.execute("SELECT * FROM forms WHERE id=?", (fid,)).fetchone()
    mapping = json.loads(f["mapping"]) if f and f["mapping"] != "{}" else roster_map(questions)
    if not ({"name", "first_name", "email"} & set(mapping)):
        raise ApiError("Couldn't find a Name or Email column in that roster - check the header row.")
    c.execute("INSERT INTO forms(id,title,enabled,mapping,questions) VALUES(?,?,1,?,?) "
              "ON CONFLICT(id) DO UPDATE SET mapping=excluded.mapping, questions=excluded.questions",
              (fid, source, json.dumps(mapping), json.dumps(questions)))
    before = c.execute("SELECT COUNT(*) FROM people").fetchone()[0]
    rows = [{"sid": str(i), "created": "", "vals": {**{fld: r.get(x) for fld, x in mapping.items() if x}, "union_member": "Yes"}}
            for i, r in enumerate(recs, 1)]
    n = ingest(c, fid, source, False, mapping, rows)
    c.execute("UPDATE forms SET last_sync=?, sub_count=? WHERE id=?", (datetime.now().strftime("%Y-%m-%d %H:%M"), n, fid))
    c.commit()
    return n, c.execute("SELECT COUNT(*) FROM people").fetchone()[0] - before

# ------------------------------------------------------------------ demo data
def demo_csvs(n=100):
    import random
    R = random.Random(42); t = date.today(); d = lambda k: (t + timedelta(days=k)).isoformat()
    first = ("Maria James Linh Devon Rosa Marcus Aiko Tyrell Sofia Nikolai Grace Carlos Hannah Andre Priya Omar Julie Bill Elena Tomas Keisha "
             "Dmitri Fatima Luis Naomi Raj Chloe Samuel Yuki Isabel Hector Mei Patrick Aaliyah Victor Jasmine Diego Olivia Kwame Tessa Ahmed "
             "Brianna Mateo Noor Gabriel Leila Trevor Camila Jamal Anya Felix Renee Santiago Ingrid Malik Bianca Owen").split()
    last = ("Alvarez Okafor Tran Brooks Delgado Hale Tanaka Washington Romano Petrov Mensah Mendez Weiss Dubois Nair Haddad Kim Sorensen "
            "Nguyen Patel Johnson Garcia Silva Cohen Ortiz Reyes Murphy Kowalski Bianchi Osei Yamamoto Castillo Larsen Ibrahim Jordan Fischer "
            "Morales Lindqvist Adeyemi Park Rossi Vargas Chen Baptiste Nakamura Romero Hughes Duarte").split()
    def card(have):
        if R.random() > have: return ""
        r = R.random()
        return d(R.randint(40, 700)) if r < .62 else d(R.randint(0, 30)) if r < .8 else d(-R.randint(1, 300))
    people, used = [], set()
    while len(people) < n:
        f, l = R.choice(first), R.choice(last)
        if (f, l) in used: continue
        used.add((f, l)); bar = R.random() < .45; un = R.random() < .58
        people.append(dict(name=f"{f} {l}", email=f"{f}.{l}{len(people)}@example.com".lower(), phone=f"555-{R.randint(1000, 9999)}", union=un,
                           local=R.choice(["Local 226", "Local 165"]) if un else "", num=str(4000 + len(people) * 7) if un else "",
                           status=R.choices(["Active", "Inactive", ""], [6, 3, 1])[0] if un else "",
                           food=card(.85), mast=card(.9 if bar else .1), bar=bar,
                           lang=R.choices(["English", "Spanish", "Vietnamese", "Tagalog", "Chinese (Mandarin)", "Haitian Creole", "Korean", ""], [10, 6, 1, 1, 1, 1, 1, 1])[0], signs=R.random() > .1 or not un))
    classes = [("Food Handler Class", [d(-30), d(9), d(24), d(51)]), ("MAST Class", [d(-14), d(15), d(38)]),
               ("Union Orientation", [d(-7), d(12), d(45)]), ("Sanitation Workshop", [d(21), d(60)])]
    roster, signup = io.StringIO(), io.StringIO(); rw, sw = csv.writer(roster), csv.writer(signup)
    rw.writerow(["Member Name", "Email", "Phone", "Local", "Member #", "Status"])
    sw.writerow(["Submission Date", "Full Name", "Email", "Phone Number", "Which class are you signing up for?", "Class Date",
                 "Are you a union member?", "Food Handler Card Expiration", "MAST Card Expiration", "Preferred Language"])
    for i, p in enumerate(people):
        if p["union"]: rw.writerow([p["name"], "" if i % 17 == 0 else p["email"], p["phone"], p["local"], p["num"], p["status"]])
        if not p["signs"]: continue
        pool = [c for c in classes if p["union"] or c[0] != "Union Orientation"]
        wants = R.sample(pool, R.choice([1, 1, 2]))
        if p["bar"] and classes[1] not in wants: wants[0] = classes[1]
        for cn, dates in wants:
            sw.writerow([d(-R.randint(1, 40)), p["name"], p["email"], p["phone"], cn, R.choice(dates), "Yes" if p["union"] else "No", p["food"], p["mast"], p["lang"]])
    return roster.getvalue(), signup.getvalue()

def load_demo(c, n=100):
    roster, signup = demo_csvs(n)
    import_csv(c, "Demo class signups", signup, False)
    import_roster(c, "Demo union roster", roster.encode())
    return c.execute("SELECT COUNT(*) FROM people").fetchone()[0]

# ------------------------------------------------------------------ people queries
def people_where(q):
    where, args = [], []
    today = date.today().isoformat(); soon = (date.today() + timedelta(days=EXPIRING_DAYS)).isoformat()
    if q.get("q"):
        where.append("(name LIKE ? OR email LIKE ? OR phone LIKE ? OR union_local LIKE ?)"); args += [f"%{q['q']}%"] * 4
    if q.get("language"): where.append("language=?"); args.append(q["language"])
    if q.get("union") == "yes": where.append("union_member=1")
    if q.get("union") == "no": where.append("union_member=0")
    if q.get("status") in ("Active", "Inactive"): where.append("union_member=1 AND member_status=?"); args.append(q["status"])
    if q.get("status") == "Unspecified": where.append("union_member=1 AND member_status=''")
    for col, key in (("food_expires", "food"), ("mast_expires", "mast")):
        s = q.get(key)
        if s == "missing": where.append(f"{col}=''")
        elif s == "expired": where.append(f"{col}<>'' AND {col}<?"); args.append(today)
        elif s == "expiring": where.append(f"{col}>=? AND {col}<=?"); args += [today, soon]
        elif s == "valid": where.append(f"{col}>?"); args.append(soon)
    if q.get("class"):
        sub = "id IN (SELECT person_id FROM signups WHERE class_name=?"; args.append(q["class"])
        if q.get("cdate") is not None and q.get("cdate") != "__any": sub += " AND class_date=?"; args.append(q["cdate"])
        where.append(sub + ")")
    return ("WHERE " + " AND ".join(where)) if where else "", args

def query_people(c, q):
    w, a = people_where(q)
    return c.execute(f"SELECT * FROM people {w} ORDER BY name COLLATE NOCASE", a).fetchall()

# ------------------------------------------------------------------ views
h = html.escape
CSS = """
:root{--bg:#f6f7f9;--card:#fff;--ink:#1c2230;--mute:#667085;--line:#e3e6ec;--accent:#2457d6;
--ok:#16794a;--okbg:#e2f5ea;--warn:#8a5a00;--warnbg:#fff1d0;--bad:#b42318;--badbg:#fde7e4;--none:#586174;--nonebg:#eceef3}
@media(prefers-color-scheme:dark){:root{--bg:#12151c;--card:#1b2029;--ink:#e8ebf2;--mute:#9aa4b5;--line:#2b3340;--accent:#7aa2ff;
--ok:#6fdca0;--okbg:#14301f;--warn:#ffd079;--warnbg:#3a2c0a;--bad:#ff9a8f;--badbg:#3d1a16;--none:#b3bccb;--nonebg:#252c38}}
*{box-sizing:border-box}body{margin:0;background:var(--bg);color:var(--ink);font:15px/1.45 system-ui,sans-serif}
a{color:var(--accent)}header{background:var(--card);border-bottom:1px solid var(--line);padding:0 16px;display:flex;gap:4px;align-items:center;flex-wrap:wrap}
header b{margin-right:12px}header a.nav{padding:14px 12px;text-decoration:none;color:var(--mute);border-bottom:3px solid transparent}
header a.nav.on{color:var(--ink);border-color:var(--accent)}header form{margin-left:auto}
main{max-width:1150px;margin:0 auto;padding:20px 16px 60px}h1{font-size:22px;margin:0 0 14px}h2{font-size:16px;margin:0 0 10px}
.card{background:var(--card);border:1px solid var(--line);border-radius:10px;padding:16px;margin-bottom:16px}
.tiles{display:grid;grid-template-columns:repeat(auto-fit,minmax(150px,1fr));gap:12px;margin-bottom:16px}
.tile{background:var(--card);border:1px solid var(--line);border-radius:10px;padding:12px 14px;text-decoration:none;color:var(--ink)}
.tile .n{font-size:28px;font-weight:650}.tile .l{color:var(--mute);font-size:13px}
.grid2{display:grid;grid-template-columns:repeat(auto-fit,minmax(320px,1fr));gap:16px}
table{width:100%;border-collapse:collapse}th,td{text-align:left;padding:8px 10px;border-bottom:1px solid var(--line);vertical-align:top}
th{font-size:12px;text-transform:uppercase;letter-spacing:.04em;color:var(--mute)}.scroll{overflow-x:auto}tr.click{cursor:pointer}tr.click:hover{background:var(--nonebg)}.grid4{display:grid;grid-template-columns:repeat(auto-fit,minmax(220px,1fr));gap:12px;margin-bottom:16px}.grid4 .card{margin:0}.card.alert{border-color:var(--bad)}details.cls{border-top:1px solid var(--line);padding:8px 0}details.cls summary{cursor:pointer}details.cls ul{margin:8px 0 4px;padding-left:20px}.alertrow{display:flex;gap:10px;align-items:center;flex-wrap:wrap;padding:6px 0;border-top:1px solid var(--line)}.alertrow form{margin-left:auto}.st-enrolled{background:var(--nonebg);color:var(--none)}.st-attending{background:color-mix(in srgb,var(--accent) 18%,transparent);color:var(--accent)}.st-completed{background:var(--okbg);color:var(--ok)}.st-dropped,.st-noshow{background:var(--badbg);color:var(--bad)}.st-unconfirmed{background:var(--warnbg);color:var(--warn)}table.sortable th{cursor:pointer;user-select:none;white-space:nowrap}table.sortable th:hover{color:var(--ink)}th.asc::after{content:' \\25B2'}th.desc::after{content:' \\25BC'}.stform{margin:0}.stform select{padding:4px 8px}.big{font-size:26px;font-weight:650;margin:0 0 4px}.flag{margin:4px 0}
.badge{display:inline-block;padding:1px 9px;border-radius:99px;font-size:12px;font-weight:600;white-space:nowrap}
.valid,.active{background:var(--okbg);color:var(--ok)}.expiring,.unset{background:var(--warnbg);color:var(--warn)}
.expired,.inactive{background:var(--badbg);color:var(--bad)}.missing,.nonunion{background:var(--nonebg);color:var(--none)}
.bar{display:flex;height:16px;border-radius:8px;overflow:hidden;background:var(--nonebg);margin:8px 0}
.bar i{display:block}.bar .valid{background:var(--ok)}.bar .expiring{background:#e0a100}.bar .expired{background:var(--bad)}.bar .missing{background:#8d96a8}
.legend{display:flex;gap:14px;flex-wrap:wrap;font-size:13px}.legend a{color:var(--ink);text-decoration:none}
input,select,textarea,button{font:inherit;padding:7px 10px;border:1px solid var(--line);border-radius:7px;background:var(--card);color:var(--ink)}
button,.btn{background:var(--accent);color:#fff;border:0;cursor:pointer;text-decoration:none;display:inline-block;padding:8px 14px;border-radius:7px}
button.ghost{background:transparent;color:var(--accent);border:1px solid var(--line)}button.danger{background:var(--bad);color:#fff}
.filters{display:flex;gap:8px;flex-wrap:wrap;margin-bottom:14px;align-items:end}.filters label{font-size:12px;color:var(--mute);display:block}
.msg{background:var(--okbg);color:var(--ok);padding:10px 14px;border-radius:8px;margin-bottom:14px}.warn{background:var(--warnbg);color:var(--warn);padding:10px 14px;border-radius:8px;margin-bottom:14px}
.mute{color:var(--mute)}.row{display:grid;grid-template-columns:200px 1fr;gap:8px 14px;align-items:center;max-width:720px}
@media(max-width:640px){.row{grid-template-columns:1fr}}
"""

def badge(label, cls=None):
    return f'<span class="badge {cls or label.lower().replace(" ", "")}">{h(label)}</span>'

def td(content, v):
    """A table cell that also carries the value the column sorts by."""
    return f'<td data-v="{h(str(v))}">{content}</td>'

def urank(p):
    return 3 if not p["union_member"] else {"Active": 0, "Inactive": 1}.get(p["member_status"], 2)

def plink(p):
    return f'<a href="/person/{p["id"]}" target="_blank" rel="noopener">{h(p["name"])}</a>'

def card_cell(num, d):
    s = card_status(d)
    return badge(s) + (f' <span class="mute">{h(d)}</span>' if d else "") + (f'<div class="mute">#{h(num)}</div>' if num else "")

def member_cell(p):
    if not p["union_member"]: return badge("Non-union", "nonunion")
    st = p["member_status"]
    return badge(st if st else "Status not set", st.lower() if st else "unset") + (f'<div class="mute">{h(p["union_local"])}</div>' if p["union_local"] else "")

SORT_JS = """document.addEventListener("click",e=>{const th=e.target.closest("th");if(!th)return;const t=th.closest("table.sortable");if(!t)return;
const i=[...th.parentNode.children].indexOf(th),dir=th.classList.contains("asc")?-1:1;
t.querySelectorAll("th").forEach(x=>x.classList.remove("asc","desc"));th.classList.add(dir==1?"asc":"desc");
const num=/^-?\\d+(\\.\\d+)?$/,val=r=>{const c=r.children[i];return c?(c.dataset.v!==undefined?c.dataset.v:c.textContent.trim()):""};
const rows=[...t.querySelectorAll("tr")].filter(r=>r.querySelector("td"));
rows.sort((a,b)=>{const x=val(a),y=val(b);if(x===y)return 0;if(x==="")return 1;if(y==="")return -1;
return (num.test(x)&&num.test(y)?x-y:x.localeCompare(y,undefined,{sensitivity:"base",numeric:true}))*dir});
rows.forEach(r=>r.parentNode.appendChild(r))});"""

def layout(title, body, active="", msg="", default_pw=False, alerts=0):
    nav = "".join(f'<a class="nav {"on" if k == active else ""}" href="{u}">{t}</a>'
                  for k, u, t in (("d", "/", "Dashboard" + (f' <span class="badge expired">{alerts}</span>' if alerts else "")), ("p", "/people", "People"), ("c", "/classes", "Classes"), ("s", "/settings", "Settings")))
    warn = '<div class="warn">You are still using the default password. <a href="/settings#password">Change it</a> - this page holds member information.</div>' if default_pw else ""
    flash = f'<div class="msg">{h(msg)}</div>' if msg else ""
    return (f'<!doctype html><html lang="en"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">'
            f'<title>{h(title)} - Union Dashboard</title><style>{CSS}</style></head><body><header><b>Union Dashboard</b>{nav}'
            f'<form method="post" action="/sync"><button class="ghost">Sync JotForm now</button></form></header>'
            f'<main>{warn}{flash}{body}</main><script>document.addEventListener("click",e=>{{const r=e.target.closest("tr[data-href]");if(r&&!e.target.closest("a,button,input,select"))window.open(r.dataset.href,"_blank")}})</script><script>{SORT_JS}</script></body></html>')

def bar_panel(title, kind, ppl):
    counts = Counter(card_status(p[kind + "_expires"]) for p in ppl)
    total = len(ppl) or 1
    segs = "".join(f'<i class="{k.lower()}" style="width:{counts[k] * 100 / total:.1f}%" title="{k}: {counts[k]}"></i>' for k in ("Valid", "Expiring", "Expired", "Missing") if counts[k])
    leg = "".join(f'<a href="/people?{kind}={k.lower()}">{badge(k)} <b>{counts[k]}</b></a>' for k in ("Valid", "Expiring", "Expired", "Missing"))
    return f'<div class="card"><h2>{title}</h2><div class="bar">{segs}</div><div class="legend">{leg}</div></div>'

def alerts_html(c):
    rows = c.execute("SELECT * FROM alerts WHERE dismissed=0 ORDER BY id DESC").fetchall()
    if not rows: return ""
    items = "".join(
        f'<div class="alertrow"><b><a href="/person/{r["person_id"]}" target="_blank" rel="noopener">{h(r["person_name"])}</a></b> dropped '
        f'<a href="/class?name={urllib.parse.quote(r["class_name"])}&date={r["class_date"]}">{h(r["class_name"])}</a>'
        f'<span class="mute">{" on " + h(r["class_date"]) if r["class_date"] else ""} - noticed {h(r["detected"])}</span>'
        f'<form method="post" action="/alerts/dismiss"><input type="hidden" name="id" value="{r["id"]}"><button class="ghost">Dismiss</button></form></div>' for r in rows)
    return (f'<div class="card alert"><h2>Dropped classes ({len(rows)})</h2>{items}'
            f'<form method="post" action="/alerts/dismiss" style="margin-top:8px"><input type="hidden" name="id" value="all"><button class="ghost">Dismiss all</button></form></div>')

def upcoming_html(c):
    today = date.today()
    nxt = (today.replace(day=1) + timedelta(days=32)).replace(day=1)
    end = (nxt + timedelta(days=32)).replace(day=1)
    lo, hi = today.isoformat(), end.isoformat()
    enrolled = {(r[0], r[1]): r[2] for r in c.execute(
        "SELECT class_name, class_date, COUNT(DISTINCT person_id) FROM signups WHERE class_date>=? AND class_date<? GROUP BY 1,2", (lo, hi))}
    for r in c.execute("SELECT class_name, class_date FROM catalog WHERE class_date>=? AND class_date<?", (lo, hi)):
        enrolled.setdefault((r[0], r[1]), 0)
    undated = c.execute("SELECT COUNT(*) FROM signups WHERE class_date=''").fetchone()[0]
    months, att = {}, attendance_map(c)
    for (cn, cd), n in sorted(enrolled.items(), key=lambda kv: (kv[0][1], kv[0][0])):
        months.setdefault(cd[:7], []).append((cn, cd, n))
    out = ""
    for key, label in ((today.strftime("%Y-%m"), today.strftime("%B %Y")), (nxt.strftime("%Y-%m"), nxt.strftime("%B %Y"))):
        items = ""
        for cn, cd, n in months.get(key, []):
            ros = class_roster(c, cn, cd, att); n = sum(1 for x in ros if x["status"] != "Dropped")
            ppl = [x["p"] for x in ros if x["status"] != "Dropped"]
            lis = "".join(f'<li>{plink(p)} {('<span class=mute>[' + h(p['language']) + ']</span> ') if p['language'] else ''}{member_cell(p).split("<div")[0]} <span class="mute">food</span> {badge(card_status(p["food_expires"]))} <span class="mute">MAST</span> {badge(card_status(p["mast_expires"]))}</li>' for p in ppl)
            day = date.fromisoformat(cd).strftime("%a %b %d").replace(" 0", " ")
            items += (f'<details class="cls"><summary><b>{day}</b> - {h(cn)} - <b>{n}</b> enrolled '
                      f'<a href="/class?name={urllib.parse.quote(cn)}&date={cd}">full roster</a></summary>'
                      f'{"<ul>" + lis + "</ul>" if lis else "<p class=mute>Nobody has signed up yet.</p>"}</details>')
        out += f'<h2 style="margin-top:14px">{label}</h2>' + (items or '<p class="mute">No classes scheduled.</p>')
    note = f'<p class="mute">{undated} signup(s) have no class date, so they are not shown here. Add a class-date question to the form or put the date in the class name.</p>' if undated else ""
    return f'<div class="card"><h2>Upcoming classes <span class="mute">(click one to see who is enrolled)</span></h2>{out}{note}<p><a href="/classes">All classes</a></p></div>'

def view_dashboard(c):
    ppl = c.execute("SELECT * FROM people").fetchall()
    if not ppl:
        has_key = bool(get(c, "api_key"))
        return ('<h1>Welcome</h1><div class="card"><h2>Get your data in</h2><ol>'
                f'<li>{"Done: API key saved." if has_key else "<a href=/settings>Settings</a> - paste your JotForm API key."}</li>'
                '<li>Choose which forms are class signups / membership / card forms.</li>'
                '<li>Press <b>Sync JotForm now</b>. Fields (name, class, union, cards) are matched automatically; you can fix any match.</li></ol>'
                '<p class="mute">Union members come from a roster you upload (CSV or PDF) in <a href="/settings#roster">Settings</a>. No JotForm handy? Import a CSV export or load demo people to look around.</p></div>')
    union = [p for p in ppl if p["union_member"]]
    st = Counter(p["member_status"] or "Unspecified" for p in union)
    tile = lambda n, l, u: f'<a class="tile" href="{u}"><div class="n">{n}</div><div class="l">{l}</div></a>'
    tiles = (tile(len(ppl), "People", "/people") + tile(len(union), "Union members", "/people?union=yes") +
             tile(st["Active"], "Active members", "/people?status=Active") + tile(st["Inactive"], "Inactive members", "/people?status=Inactive") +
             tile(st["Unspecified"], "Union, status not set", "/people?status=Unspecified"))
    att = []
    for p in ppl:
        for kind, lab in (("food", "Food Handler"), ("mast", "MAST")):
            s = card_status(p[kind + "_expires"])
            if s in ("Expired", "Expiring"): att.append((p[kind + "_expires"], p, lab, s))
    att.sort(key=lambda x: x[0])
    att_rows = "".join(f'<tr class="click" data-href="/person/{p["id"]}"><td>{plink(p)}</td><td>{lab}</td><td>{badge(s)}</td><td>{h(d)}</td></tr>' for d, p, lab, s in att[:12])
    att_html = (f'<div class="scroll"><table><tr><th>Person</th><th>Card</th><th></th><th>Expires</th></tr>{att_rows}</table></div>'
                f'<p class="mute">{len(att)} total. See <a href="/people?food=expired">expired food</a>, <a href="/people?mast=expired">expired MAST</a>.</p>') if att else f'<p class="mute">Nothing expiring in the next {EXPIRING_DAYS} days.</p>'
    return (f'<h1>Dashboard</h1><div class="tiles">{tiles}</div>'
            f'<div class="grid2">{bar_panel("Food Handler cards - everyone", "food", ppl)}{bar_panel("MAST cards - everyone", "mast", ppl)}</div>'
            f'{alerts_html(c)}{upcoming_html(c)}<div class="card"><h2>Cards needing attention</h2>{att_html}</div>')

def lang_options(c, current=""):
    extra = [r[0] for r in c.execute("SELECT DISTINCT language FROM people WHERE language<>'' ORDER BY 1")]
    langs = LANGUAGES + [l for l in extra if l not in LANGUAGES]
    if current and current not in langs: langs.append(current)
    return langs

def view_people(c, q):
    ppl = query_people(c, q)
    counts = {r[0]: r[1] for r in c.execute("SELECT person_id, COUNT(*) FROM signups GROUP BY person_id")}
    sel = lambda k, opts: "".join(f'<option value="{v}" {"selected" if q.get(k) == v else ""}>{t}</option>' for v, t in opts)
    cardopts = [("", "Any"), ("valid", "Valid"), ("expiring", f"Expiring ({EXPIRING_DAYS}d)"), ("expired", "Expired"), ("missing", "Missing")]
    names = [r[0] for r in c.execute("SELECT DISTINCT class_name FROM signups ORDER BY 1")]
    clsopts = '<option value="">Any class</option>' + "".join(f'<option {"selected" if q.get("class") == n else ""}>{h(n)}</option>' for n in names)
    langopts = '<option value="">Any</option>' + "".join(f'<option {"selected" if q.get("language") == l else ""}>{h(l)}</option>' for l in lang_options(c))
    qs = urllib.parse.urlencode({k: v for k, v in q.items() if v})
    rows = "".join(
        f'<tr class="click" data-href="/person/{p["id"]}">{td(plink(p), p["name"])}{td(h(p["email"]) + '<div class="mute">' + h(p["phone"]) + '</div>', p["email"])}'
        f'{td(member_cell(p), urank(p))}{td(card_cell(p["food_number"], p["food_expires"]), p["food_expires"])}{td(card_cell(p["mast_number"], p["mast_expires"]), p["mast_expires"])}'
        f'{td(h(p["language"]) or '<span class=mute>-</span>', p["language"])}<td>{counts.get(p["id"], 0)}</td></tr>' for p in ppl)
    return (f'<h1>People <span class="mute">({len(ppl)})</span></h1><form class="filters" method="get" action="/people">'
            f'<div><label>Search</label><input name="q" value="{h(q.get("q", ""))}" placeholder="name, email, phone"></div>'
            f'<div><label>Union</label><select name="union">{sel("union", [("", "Any"), ("yes", "Union"), ("no", "Non-union")])}</select></div>'
            f'<div><label>Membership</label><select name="status">{sel("status", [("", "Any"), ("Active", "Active"), ("Inactive", "Inactive"), ("Unspecified", "Not set")])}</select></div>'
            f'<div><label>Food Handler</label><select name="food">{sel("food", cardopts)}</select></div>'
            f'<div><label>MAST</label><select name="mast">{sel("mast", cardopts)}</select></div>'
            f'<div><label>Class</label><select name="class">{clsopts}</select></div>'
            f'<div><label>Language</label><select name="language">{langopts}</select></div>'
            f'<button>Filter</button> <a class="btn ghost" style="background:none;color:var(--accent);border:1px solid var(--line)" href="/export.csv?{h(qs)}">Export CSV</a></form>'
            f'<div class="card scroll"><table class="sortable"><tr><th>Name</th><th>Contact</th><th>Union</th><th>Food Handler</th><th>MAST</th><th>Language</th><th>Classes</th></tr>{rows}</table></div>')

def view_person(c, pid):
    p = c.execute("SELECT * FROM people WHERE id=?", (pid,)).fetchone()
    if not p: return None
    locked = json.loads(p["overrides"] or "[]")
    inp = lambda k, t="text": f'<input type="{t}" name="{k}" value="{h(str(p[k] or ""))}">'
    sel = lambda k, opts: f'<select name="{k}">' + "".join(f'<option value="{v}" {"selected" if str(p[k]) == v else ""}>{t}</option>' for v, t in opts) + "</select>"
    su = c.execute("SELECT s.*, f.title ft FROM signups s LEFT JOIN forms f ON f.id=s.form_id WHERE person_id=? ORDER BY class_date DESC", (pid,)).fetchall()
    att = attendance_map(c)
    su_rows = "".join(f'<tr><td>{h(s["class_name"])}</td><td>{h(s["class_date"] or "-")}</td><td>{st_badge(att.get((pid, s["class_name"], s["class_date"])) or auto_status(s["class_date"]))}</td><td>{h(s["ft"] or "")}</td><td>{h(s["submitted"][:10])}</td></tr>' for s in su)
    have = {(s["class_name"], s["class_date"]) for s in su}
    su_rows += "".join(f'<tr><td>{h(a["class_name"])}</td><td>{h(a["class_date"] or "-")}</td><td>{st_badge("Dropped")}</td><td class=mute>noticed {h(a["detected"])}</td><td></td></tr>'
                        for a in c.execute("SELECT * FROM alerts WHERE person_id=? ORDER BY id DESC", (pid,)) if (a["class_name"], a["class_date"]) not in have)
    srcs = c.execute("SELECT s.last_seen, f.title, f.id FROM sources s LEFT JOIN forms f ON f.id=s.form_id WHERE person_id=? ORDER BY f.title", (pid,)).fetchall()
    src_rows = "".join(f'<tr><td>{h(r["title"] or r["id"])}</td><td>{"Union roster" if str(r["id"]).startswith("roster:") else "Form / import"}</td><td>{h(r["last_seen"])}</td></tr>' for r in srcs)

    def when(d):
        if not d: return "No card on file"
        n = (date.fromisoformat(d) - date.today()).days
        return f"Expires {d} ({n} days left)" if n >= 0 else f"Expired {d} ({-n} days ago)"
    def cardbox(kind, label):
        d = p[kind + "_expires"]
        site = CARD_SITES[kind]
        extra = (f'<form method="post" action="/person/{pid}/{kind}-check" style="margin-top:8px"><button class="ghost">'
                 f'Check status ({h(site["who"])})</button></form>'
                 + ("" if p[kind + "_number"] else f'<div class="mute" style="margin-top:6px">No card # on file yet. Type it into "{label} #" under Edit details below, press Save, then check.</div>')
                 + (f'<div class="mute" style="margin-top:6px">Last checked {h(p[kind + "_checked"])}: {h(p[kind + "_check_note"])}</div>' if p[kind + "_checked"] else ""))
        return (f'<div class="card"><h2>{label}</h2><p class="big">{badge(card_status(d))}</p><div>{h(when(d))}</div>'
                f'<div class="mute">{"Card #" + h(p[kind + "_number"]) if p[kind + "_number"] else "No card number"}</div>{extra}</div>')
    langbox = f'<div class="card"><h2>Preferred language</h2><p class="big">{h(p["language"]) or "<span class=mute>Not set</span>"}</p><div class="mute">Used for class and notice planning</div></div>'
    flags = []
    if p["union_member"] and not p["member_status"]: flags.append("Union member with no active/inactive status recorded.")
    for kind, label in (("food", "Food Handler"), ("mast", "MAST")):
        st = card_status(p[kind + "_expires"])
        if st in ("Expired", "Expiring"): flags.append(f"{label} card is {st.lower()}.")
    if not any(str(r["id"]).startswith("roster:") for r in srcs) and p["union_member"]: flags.append("Says union member but is not on an uploaded roster.")
    flag_html = "".join(f'<div class="flag warn">{h(f)}</div>' for f in flags)
    contact = (f'<div class="card"><h2>Contact</h2><div>{"<a href=mailto:" + h(p["email"]) + ">" + h(p["email"]) + "</a>" if p["email"] else "<span class=mute>No email</span>"}</div>'
               f'<div>{h(p["phone"]) or "<span class=mute>No phone</span>"}</div><div class="mute">First seen {h((p["created"] or "")[:10])}</div></div>')
    union = f'<div class="card"><h2>Union</h2><p class="big">{member_cell(p).split("<div")[0]}</p><div class="mute">{h(p["union_local"]) or "No local / member # on file"}</div></div>'
    unlock = ("<p class='mute'>Edited by hand (form syncs won't overwrite): " + ", ".join(
        f'<label><input type="checkbox" name="unlock" value="{k}"> {k}</label>' for k in locked) + " - tick to let forms update again.</p>") if locked else ""
    return (f'<h1>{h(p["name"])}</h1>{flag_html}<div class="grid4">{contact}{union}{langbox}{cardbox("food", "Food Handler card")}{cardbox("mast", "MAST card")}</div>'
            f'<div class="card"><h2>Class history ({len(su)})</h2><div class="scroll"><table><tr><th>Class</th><th>Class date</th><th>Status</th><th>Form</th><th>Signed up</th></tr>{su_rows or "<tr><td colspan=5 class=mute>No class signups</td></tr>"}</table></div></div>'
            f'<div class="card"><h2>Notes</h2><div>{h(p["notes"]) or "<span class=mute>None</span>"}</div></div>'
            f'<div class="card"><h2>Where this info came from</h2><div class="scroll"><table><tr><th>Source</th><th>Type</th><th>Last seen</th></tr>{src_rows}</table></div></div>'
            f'<div class="card"><h2>Edit details</h2><form method="post" action="/person/{pid}"><div class="row">'
            f'<label>Name</label>{inp("name")}<label>Email</label>{inp("email")}<label>Phone</label>{inp("phone")}'
            f'<label>Preferred language</label><select name="language"><option value="">Not set</option>' + "".join(f'<option {"selected" if p["language"] == l else ""}>{h(l)}</option>' for l in lang_options(c, p["language"])) + '</select>'
            f'<label>Union member</label>{sel("union_member", [("1", "Yes"), ("0", "No")])}'
            f'<label>Union local / member #</label>{inp("union_local")}'
            f'<label>Membership status</label>{sel("member_status", [("", "Not set"), ("Active", "Active"), ("Inactive", "Inactive")])}'
            f'<label>Food Handler card #</label>{inp("food_number")}<label>Food Handler expires</label>{inp("food_expires", "date")}'
            f'<label>MAST card #</label>{inp("mast_number")}<label>MAST expires</label>{inp("mast_expires", "date")}'
            f'<label>Notes</label><textarea name="notes" rows="3">{h(p["notes"])}</textarea></div>{unlock}'
            f'<p><button>Save</button></p></form></div>'
            f'<form method="post" action="/person/{pid}/delete" onsubmit="return confirm(\'Delete this person and their signups?\')"><button class="danger">Delete person</button></form>')

STATUSES = ["Enrolled", "Attending", "Completed", "No-show", "Dropped"]

def st_badge(st):
    return f'<span class="badge st-{st.lower().replace("-", "")}">{h(st)}</span>'

def attendance_map(c):
    return {(r[0], r[1], r[2]): r[3] for r in c.execute("SELECT person_id,class_name,class_date,status FROM attendance")}

def auto_status(cdate):
    """Before the class: Enrolled. Class day: Attending. After: Unconfirmed until someone marks Completed / No-show."""
    t = date.today().isoformat()
    if not cdate or cdate > t: return "Enrolled"
    return "Attending" if cdate == t else "Unconfirmed"

def class_roster(c, name, cdate, att=None):
    """Everyone tied to this class with a status. Dropped = marked by hand, or noticed missing from JotForm at a sync."""
    att = att if att is not None else attendance_map(c)
    out, seen = [], set()
    for p in query_people(c, {"class": name, "cdate": cdate}):
        seen.add(p["id"]); m = att.get((p["id"], name, cdate))
        out.append(dict(p=p, status=m or auto_status(cdate), manual=bool(m), detected=""))
    for a in c.execute("SELECT * FROM alerts WHERE class_name=? AND class_date=? ORDER BY id", (name, cdate)):
        if a["person_id"] in seen: continue
        p = c.execute("SELECT * FROM people WHERE id=?", (a["person_id"],)).fetchone()
        if p:
            seen.add(p["id"]); out.append(dict(p=p, status="Dropped", manual=False, detected=a["detected"]))
    return out

def set_status(c, pid, name, cdate, status):
    if status == "__auto":
        c.execute("DELETE FROM attendance WHERE person_id=? AND class_name=? AND class_date=?", (pid, name, cdate))
    elif status in STATUSES:
        c.execute("INSERT INTO attendance(person_id,class_name,class_date,status,updated) VALUES(?,?,?,?,?) "
                  "ON CONFLICT(person_id,class_name,class_date) DO UPDATE SET status=excluded.status, updated=excluded.updated",
                  (pid, name, cdate, status, datetime.now().strftime("%Y-%m-%d %H:%M")))
    c.commit()

def class_rows(c):
    return c.execute("""SELECT s.class_name, s.class_date, SUM(p.union_member=1) un, SUM(p.food_expires>?) fv, SUM(p.mast_expires>?) mv
        FROM (SELECT DISTINCT person_id, class_name, class_date FROM signups) s JOIN people p ON p.id=s.person_id
        GROUP BY s.class_name, s.class_date ORDER BY s.class_date DESC, s.class_name""", (date.today().isoformat(),) * 2).fetchall()

def view_classes(c):
    att, rows = attendance_map(c), ""
    for r in class_rows(c):
        ros = class_roster(c, r["class_name"], r["class_date"], att); n = Counter(x["status"] for x in ros)
        rows += (f'<tr class="click" data-href="/class?name={urllib.parse.quote(r["class_name"])}&date={r["class_date"]}"><td><a href="/class?name={urllib.parse.quote(r["class_name"])}&date={r["class_date"]}">{h(r["class_name"])}</a></td>'
                 f'{td(h(r["class_date"] or "no date"), r["class_date"])}<td>{len(ros) - n["Dropped"]}</td><td>{n["Attending"]}</td><td>{n["Completed"]}</td><td>{n["No-show"]}</td><td>{n["Dropped"]}</td>'
                 f'<td>{r["un"] or 0}</td><td>{r["fv"] or 0}</td><td>{r["mv"] or 0}</td></tr>')
    body = (f'<div class="card scroll"><table class="sortable"><tr><th>Class</th><th>Date</th><th>Signed up</th><th>Attending</th><th>Completed</th><th>No-show</th><th>Dropped</th>'
            f'<th>Union</th><th>Valid food card</th><th>Valid MAST</th></tr>{rows}</table></div>') if rows else '<p class="mute">No class signups yet.</p>'
    return "<h1>Classes</h1>" + body

def view_class(c, name, cdate):
    ros = class_roster(c, name, cdate)
    n = Counter(x["status"] for x in ros)
    summary = " ".join(f'{st_badge(st)} <b>{n[st]}</b>' for st in STATUSES + ["Unconfirmed"] if n[st])
    q = urllib.parse.quote
    rows = ""
    for x in ros:
        p = x["p"]
        if x["detected"]:
            cell = st_badge("Dropped") + f'<div class="mute">noticed missing from JotForm {h(x["detected"])}</div>'
        else:
            opts = ('<option selected disabled>Unconfirmed - mark result</option>' if x["status"] == "Unconfirmed" else "") + "".join(
                f'<option {"selected" if x["status"] == st else ""}>{st}</option>' for st in STATUSES) + ('<option value="__auto">Reset to automatic</option>' if x["manual"] else "")
            cell = (f'<form class="stform" method="post" action="/class/status"><input type="hidden" name="pid" value="{p["id"]}"><input type="hidden" name="name" value="{h(name)}">'
                    f'<input type="hidden" name="date" value="{h(cdate)}">{st_badge(x["status"])} <select name="status" onchange="this.form.submit()">{opts}</select><noscript><button>Save</button></noscript></form>')
        rows += (f'<tr>{td(plink(p), p["name"])}{td(h(p["email"]) + '<div class="mute">' + h(p["phone"]) + '</div>', p["email"])}{td(member_cell(p), urank(p))}'
                 f'{td(card_cell(p["food_number"], p["food_expires"]), p["food_expires"])}{td(card_cell(p["mast_number"], p["mast_expires"]), p["mast_expires"])}{td(cell, x["status"])}</tr>')
    pending = [x for x in ros if x["status"] in ("Unconfirmed", "Attending") and not x["manual"]]
    bulk = (f'<form class="stform" method="post" action="/class/status" style="margin:0 0 12px"><input type="hidden" name="pid" value="all"><input type="hidden" name="name" value="{h(name)}">'
            f'<input type="hidden" name="date" value="{h(cdate)}"><input type="hidden" name="status" value="Completed"><button class="ghost">Mark all {len(pending)} not-yet-marked as Completed</button></form>') if pending else ""
    qs = urllib.parse.urlencode({"class": name, "cdate": cdate})
    return (f'<h1>{h(name)} <span class="mute">{h(cdate or "no date")}</span></h1><p>{summary or "<span class=mute>Nobody yet</span>"}</p>'
            f'<p><a href="/classes">All classes</a> - <a href="/export.csv?{h(qs)}">Export roster CSV</a></p>{bulk}'
            f'<div class="card scroll"><table class="sortable"><tr><th>Name</th><th>Contact</th><th>Union</th><th>Food Handler</th><th>MAST</th><th>Class status</th></tr>{rows}</table></div>'
            f'<p class="mute">Enrolled / Attending / Unconfirmed are set automatically from the class date. Mark Completed or No-show once the class is over; mark Dropped if someone leaves. '
            f'People who disappear from JotForm are marked Dropped for you.</p>')

def view_settings(c):
    key = get(c, "api_key"); region = get(c, "region", "us")
    forms = c.execute("SELECT * FROM forms WHERE id NOT LIKE 'csv:%' AND id NOT LIKE 'roster:%' ORDER BY title").fetchall()
    rosters = c.execute("SELECT * FROM forms WHERE id LIKE 'roster:%' ORDER BY title").fetchall()
    csvs = c.execute("SELECT * FROM forms WHERE id LIKE 'csv:%' ORDER BY title").fetchall()
    frows = "".join(f'<tr><td><input type="checkbox" name="enable" value="{h(f["id"])}" {"checked" if f["enabled"] else ""}></td><td>{h(f["title"])}</td>'
                    f'<td>{f["sub_count"]}</td><td>{h(f["last_sync"] or "never")}</td><td><a href="/form/{urllib.parse.quote(f["id"])}">Match fields</a></td></tr>' for f in forms)
    forms_html = (f'<form method="post" action="/settings/forms"><div class="scroll"><table><tr><th>Use</th><th>Form</th><th>Submissions</th><th>Last sync</th><th></th></tr>{frows}</table></div>'
                  '<p><button>Save selection &amp; sync</button></p></form>') if forms else '<p class="mute">No forms loaded yet - save your key above.</p>'
    crows = "".join(f'<li><a href="/form/{urllib.parse.quote(f["id"])}">{h(f["title"])}</a> <span class="mute">({f["sub_count"]} rows, {h(f["last_sync"])})</span></li>' for f in csvs)
    keyhint = f'Saved (ends in {h(key[-4:])}). Leave blank to keep it.' if key else "Not set."
    return (f'<h1>Settings</h1><div class="card"><h2>1. Connect JotForm</h2>'
            f'<p class="mute">In JotForm: avatar menu &rarr; Settings &rarr; API &rarr; Create New Key (<b>Read Access</b> is enough). Paste it here. '
            f'The dashboard only reads; it never changes your forms.</p>'
            f'<form method="post" action="/settings/key"><p><input type="password" name="api_key" size="40" placeholder="JotForm API key" autocomplete="off"> '
            f'<select name="region"><option value="us" {"selected" if region == "us" else ""}>US (jotform.com)</option><option value="eu" {"selected" if region == "eu" else ""}>EU (eu.jotform.com)</option></select> '
            f'<button>Save &amp; load my forms</button></p><p class="mute">{keyhint}</p></form></div>'
            f'<div class="card"><h2>2. Pick forms to track</h2><p class="mute">Tick every form that has class signups, union info, or card details. Each field is matched automatically by its question text.</p>{forms_html}</div>'
            f'<div class="card" id="roster"><h2>Union member roster (CSV or PDF)</h2>'
            f'<p class="mute">Upload the union\'s member list. Everyone on it is marked as a union member, with local / member # and active or inactive when the file has those columns. The file needs a header row (Name, Member #, Status...). Matched to JotForm people by email, then by name. The roster outranks what people answer on forms. PDFs must be real text, not scans.</p>'
            f'<p><input type="file" id="rosterfile" accept=".csv,.pdf"> <input id="rsrc" placeholder="Roster name, e.g. Local 226 Nov 2026" size="28"> <button type="button" onclick="doRoster()">Upload roster</button></p>'
            f'<ul>{"".join(f"<li><a href=/form/{urllib.parse.quote(f[chr(105)+chr(100)])}>{h(f[chr(116)+chr(105)+chr(116)+chr(108)+chr(101)])}</a> <span class=mute>({f[chr(115)+chr(117)+chr(98)+chr(95)+chr(99)+chr(111)+chr(117)+chr(110)+chr(116)]} rows, {h(f[chr(108)+chr(97)+chr(115)+chr(116)+chr(95)+chr(115)+chr(121)+chr(110)+chr(99)])})</span></li>" for f in rosters)}</ul>'
            '<script>async function doRoster(){const f=document.getElementById("rosterfile").files[0];if(!f){alert("Choose a CSV or PDF first");return}'
            'const s=document.getElementById("rsrc").value.trim()||f.name.replace(/\\.(csv|pdf)$/i,"");'
            'const r=await fetch("/import/roster?source="+encodeURIComponent(s),{method:"POST",body:f});location.href=r.url||"/settings"}</script></div>'
            f'<div class="card" id="import"><h2>Or import a JotForm CSV export</h2>'
            f'<p><input type="file" id="csvfile" accept=".csv"> <input id="src" placeholder="Source name, e.g. Spring signups" size="28"> '
            f'<label><input type="checkbox" id="cft"> every row is a signup for a class named after the source</label> <button type="button" onclick="doImport()">Import</button></p>'
            f'<ul>{crows}</ul>'
            '<script>async function doImport(){const f=document.getElementById("csvfile").files[0];const s=document.getElementById("src").value.trim()||(f&&f.name.replace(/\\.csv$/i,""));'
            'if(!f){alert("Choose a CSV file first");return}const r=await fetch("/import?source="+encodeURIComponent(s)+"&cft="+(document.getElementById("cft").checked?1:0),{method:"POST",body:await f.text()});'
            'location.href=r.url||"/settings"}</script></div>'
            f'<div class="card" id="password"><h2>Password</h2><form method="post" action="/settings/password"><input type="password" name="pw" placeholder="New password (8+ characters)" autocomplete="new-password"> <button>Change password</button></form>'
            f'<p class="mute">Login name: admin. The app listens on this computer only unless you start it with HOST=0.0.0.0.</p></div>'
            f'<div class="card"><h2>Other</h2><form method="post" action="/settings/sample" style="display:inline"><button class="ghost">Load 100 demo people</button></form> '
            f'<form method="post" action="/settings/reset" style="display:inline" onsubmit="return confirm(\'Erase ALL people, signups and imported data? Your API key stays.\')"><button class="danger">Erase all data</button></form></div>')

def view_form(c, fid):
    f = c.execute("SELECT * FROM forms WHERE id=?", (fid,)).fetchone()
    if not f: return None
    qs = json.loads(f["questions"] or "[]"); mp = json.loads(f["mapping"] or "{}")
    if not qs: return None
    rows = ""
    for key, label in FIELDS:
        opts = '<option value="">- not in this form -</option>' + "".join(
            f'<option value="{h(q["qid"])}" {"selected" if mp.get(key) == q["qid"] else ""}>{h((q["text"] or q["name"])[:80])}</option>' for q in qs if q.get("type") not in SKIP_TYPES)
        rows += f'<label>{label}</label><select name="{key}">{opts}</select>'
    warn = "" if ("name" in mp or "first_name" in mp or "email" in mp) else '<div class="warn">No name or email question matched - people can\'t be created until you pick one.</div>'
    return (f'<h1>Match fields: {h(f["title"])}</h1>{warn}<div class="card"><form method="post" action="/form/{urllib.parse.quote(fid)}"><div class="row">{rows}</div>'
            f'<p><label><input type="checkbox" name="cft" {"checked" if f["class_from_title"] else ""}> Everyone who submits this form is signing up for a class named "{h(f["title"])}" (use when the form has no "which class" question)</label></p>'
            f'<p><button>Save &amp; re-sync</button> <a href="/settings">Back</a></p></form></div>')

# ------------------------------------------------------------------ http
class Handler(BaseHTTPRequestHandler):
    server_version = "UnionDash"
    def log_message(self, *a): pass

    def send(self, body, code=200, ctype="text/html; charset=utf-8", extra=None):
        b = body.encode()
        self.send_response(code); self.send_header("Content-Type", ctype); self.send_header("Content-Length", str(len(b)))
        self.send_header("Cache-Control", "no-store")
        for k, v in (extra or {}).items(): self.send_header(k, v)
        self.end_headers(); self.wfile.write(b)

    def go(self, loc, msg=""):
        if msg: loc += ("&" if "?" in loc else "?") + "msg=" + urllib.parse.quote(msg)
        self.send_response(303); self.send_header("Location", loc); self.send_header("Content-Length", "0"); self.end_headers()

    def authed(self, c):
        a = self.headers.get("Authorization", "")
        if a.startswith("Basic "):
            try:
                user, _, pw = base64.b64decode(a[6:]).decode().partition(":")
                return user == "admin" and check_pw(c, pw)
            except Exception: return False
        return False

    def do_GET(self): self.dispatch("GET")
    def do_POST(self): self.dispatch("POST")

    def dispatch(self, method):
        c = db()
        try:
            if not self.authed(c):
                return self.send("Login required", 401, extra={"WWW-Authenticate": 'Basic realm="Union Dashboard"'})
            u = urllib.parse.urlparse(self.path)
            q = {k: v[0] for k, v in urllib.parse.parse_qs(u.query, keep_blank_values=True).items()}
            body, form = "", {}
            if method == "POST":
                origin = self.headers.get("Origin")
                if origin and urllib.parse.urlparse(origin).netloc != self.headers.get("Host"):
                    return self.send("Cross-site request blocked", 403)
                self.raw = self.rfile.read(int(self.headers.get("Content-Length") or 0))
                body = self.raw.decode("utf-8-sig", "replace")
                if u.path not in ("/import", "/import/roster"): form = urllib.parse.parse_qs(body, keep_blank_values=True)
            self.route(c, method, urllib.parse.unquote(u.path), q, form, body)
        except ApiError as e:
            self.go("/settings", str(e))
        except Exception as e:
            self.send(layout("Error", f"<h1>Something went wrong</h1><p>{h(type(e).__name__)}: {h(str(e))}</p><p><a href='/'>Back</a></p>"), 500)
        finally:
            c.close()

    def route(self, c, method, path, q, form, body):
        f1 = lambda k, d="": (form.get(k) or [d])[0].strip()
        page = lambda title, b, active="": self.send(layout(title, b, active, q.get("msg", ""), not get(c, "password"), c.execute("SELECT COUNT(*) FROM alerts WHERE dismissed=0").fetchone()[0]))
        if method == "GET":
            if path == "/": return page("Dashboard", view_dashboard(c), "d")
            if path == "/people": return page("People", view_people(c, q), "p")
            if path == "/classes": return page("Classes", view_classes(c), "c")
            if path == "/class": return page("Class", view_class(c, q.get("name", ""), q.get("date", "")), "c")
            if path == "/settings": return page("Settings", view_settings(c), "s")
            m = re.fullmatch(r"/person/(\d+)", path)
            if m:
                v = view_person(c, int(m[1]))
                return page("Person", v, "p") if v else self.send("Not found", 404)
            m = re.fullmatch(r"/form/(.+)", path)
            if m:
                v = view_form(c, m[1])
                return page("Match fields", v, "s") if v else self.go("/settings", "Sync this form once first so its questions can be read.")
            if path == "/export.csv":
                out = io.StringIO(); w = csv.writer(out)
                w.writerow(["Name", "Email", "Phone", "Preferred language", "Union member", "Union local/#", "Membership status", "Food card #", "Food expires", "Food status", "MAST card #", "MAST expires", "MAST status"])
                qq = dict(q)
                if "class" in qq and "cdate" not in qq: qq["cdate"] = "__any"
                for p in query_people(c, qq):
                    w.writerow([p["name"], p["email"], p["phone"], p["language"], "Yes" if p["union_member"] else "No", p["union_local"], p["member_status"] if p["union_member"] else "",
                                p["food_number"], p["food_expires"], card_status(p["food_expires"]), p["mast_number"], p["mast_expires"], card_status(p["mast_expires"])])
                return self.send(out.getvalue(), ctype="text/csv; charset=utf-8", extra={"Content-Disposition": 'attachment; filename="people.csv"'})
            return self.send("Not found", 404)

        # ---- POST
        if path == "/sync":
            n, notes = sync_all(c)
            return self.go("/", f"Synced {len(notes)} form(s), {n} submission(s)." if notes else "No forms are selected yet - choose some in Settings.")
        if path == "/settings/key":
            key = f1("api_key")
            if key: put(c, "api_key", key)
            put(c, "region", "eu" if f1("region") == "eu" else "us"); c.commit()
            n = refresh_forms(c)
            return self.go("/settings", f"Connected. Found {n} form(s) - tick the ones to track.")
        if path == "/settings/forms":
            ids = set(form.get("enable", []))
            c.execute("UPDATE forms SET enabled=0 WHERE id NOT LIKE 'csv:%' AND id NOT LIKE 'roster:%'")
            for i in ids: c.execute("UPDATE forms SET enabled=1 WHERE id=?", (i,))
            c.commit()
            n, notes = sync_all(c)
            return self.go("/", f"Synced {len(notes)} form(s), {n} submission(s).")
        if path == "/import":
            src = re.sub(r"[^\w .-]", "", q.get("source", "")).strip() or "CSV import"
            n = import_csv(c, src, body, q.get("cft") == "1")
            return self.go("/people", f"Imported {n} row(s) from {src}.")
        if path == "/class/status":
            name, cdate, status = f1("name"), f1("date"), f1("status")
            if f1("pid") == "all":
                for x in class_roster(c, name, cdate):
                    if not x["manual"] and not x["detected"] and x["status"] in ("Unconfirmed", "Attending"): set_status(c, x["p"]["id"], name, cdate, status)
            elif f1("pid").isdigit(): set_status(c, int(f1("pid")), name, cdate, status)
            return self.go(f"/class?name={urllib.parse.quote(name)}&date={urllib.parse.quote(cdate)}")
        if path == "/alerts/dismiss":
            if f1("id") == "all": c.execute("UPDATE alerts SET dismissed=1")
            elif f1("id").isdigit(): c.execute("UPDATE alerts SET dismissed=1 WHERE id=?", (int(f1("id")),))
            c.commit(); return self.go("/")
        if path == "/import/roster":
            src = re.sub(r"[^\w .-]", "", q.get("source", "")).strip() or "Union roster"
            n, new = import_roster(c, src, self.raw)
            return self.go("/people?union=yes", f"Roster read: {n} member(s) - {new} new, {n - new} matched people already here.")
        if path == "/settings/password":
            pw = f1("pw")
            if len(pw) < 8: return self.go("/settings", "Password must be at least 8 characters.")
            put(c, "password", hash_pw(pw)); c.commit()
            return self.go("/settings", "Password changed - your browser will ask you to log in again.")
        if path == "/settings/sample":
            n = load_demo(c)
            return self.go("/", f"Loaded {n} demo people (union roster + class signups). Erase them any time in Settings.")
        if path == "/settings/reset":
            for t in ("signups", "sources", "alerts", "catalog", "attendance", "people", "forms"): c.execute(f"DELETE FROM {t}")
            c.commit(); return self.go("/settings", "All data erased.")
        m = re.fullmatch(r"/person/(\d+)/(mast|food)-check", path)
        if m:
            try: msg = check_card(c, int(m[1]), m[2])
            except ApiError as e: msg = str(e)
            return self.go(f"/person/{m[1]}", msg)
        m = re.fullmatch(r"/person/(\d+)(/delete)?", path)
        if m:
            pid = int(m[1])
            if m[2]:
                c.execute("DELETE FROM signups WHERE person_id=?", (pid,)); c.execute("DELETE FROM sources WHERE person_id=?", (pid,)); c.execute("DELETE FROM people WHERE id=?", (pid,)); c.commit()
                return self.go("/people", "Person deleted.")
            p = c.execute("SELECT * FROM people WHERE id=?", (pid,)).fetchone()
            if not p: return self.send("Not found", 404)
            locked = set(json.loads(p["overrides"] or "[]")) - set(form.get("unlock", []))
            sets = {}
            for k in PFIELDS:
                v = f1(k)
                if k == "union_member": v = 1 if v == "1" else 0
                elif k.endswith("_expires"): v = parse_date(v)
                elif k == "email": v = v.lower()
                if k == "name" and not v: continue
                if v != p[k] and not (v == "" and p[k] is None): sets[k] = v; locked.add(k)
            sets["notes"] = form.get("notes", [""])[0].strip(); sets["overrides"] = json.dumps(sorted(locked))
            c.execute(f"UPDATE people SET {','.join(k + '=?' for k in sets)} WHERE id=?", list(sets.values()) + [pid]); c.commit()
            return self.go(f"/person/{pid}", "Saved.")
        m = re.fullmatch(r"/form/(.+)", path)
        if m:
            fid = m[1]
            mp = {k: f1(k) for k, _ in FIELDS if f1(k)}
            c.execute("UPDATE forms SET mapping=?, class_from_title=? WHERE id=?", (json.dumps(mp), 1 if "cft" in form else 0, fid)); c.commit()
            if fid.startswith(("csv:", "roster:")): return self.go("/settings", "Saved. Re-upload the file to apply the new matching.")
            n = sync_form(c, fid)
            return self.go("/settings", f"Saved and re-synced ({n} submissions).")
        self.send("Not found", 404)

def main():
    init_db()
    srv = ThreadingHTTPServer((HOST, PORT), Handler)
    print(f"Union Dashboard on http://{'localhost' if HOST == '127.0.0.1' else HOST}:{PORT}   login: admin / {DEFAULT_PASS} (change in Settings)")
    try: srv.serve_forever()
    except KeyboardInterrupt: pass

if __name__ == "__main__":
    main()
