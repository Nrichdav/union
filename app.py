#!/usr/bin/env python3
"""Union Dashboard - pulls JotForm signups into one place.
Tracks who signed up for which class, union membership (active/inactive),
Food Handler cards and MAST cards (with expiry). Python stdlib only.

Run:  python3 app.py   then open http://localhost:8080
Login: user "admin", password "changeme" (change it under your account, then add other users under Settings > Accounts).
"""
import base64, csv, hashlib, hmac, html, io, json, os, re, secrets, smtplib, sqlite3, ssl, threading, time, urllib.error, urllib.parse, urllib.request
from email.message import EmailMessage
from email.utils import formatdate, make_msgid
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
    CREATE TABLE IF NOT EXISTS capacity(class_name TEXT, class_date TEXT DEFAULT '', seats INTEGER, PRIMARY KEY(class_name, class_date));
    CREATE TABLE IF NOT EXISTS seat_priority(person_id INTEGER, class_name TEXT, class_date TEXT DEFAULT '', PRIMARY KEY(person_id, class_name, class_date));
    CREATE TABLE IF NOT EXISTS seat_state(person_id INTEGER, class_name TEXT, class_date TEXT DEFAULT '', waitlisted INTEGER, PRIMARY KEY(person_id, class_name, class_date));
    CREATE TABLE IF NOT EXISTS audit(id INTEGER PRIMARY KEY, ts TEXT, actor TEXT, action TEXT, detail TEXT DEFAULT '', person_id INTEGER, person_name TEXT DEFAULT '', class_name TEXT DEFAULT '', class_date TEXT DEFAULT '');
    CREATE INDEX IF NOT EXISTS audit_person ON audit(person_id);
    CREATE TABLE IF NOT EXISTS reminders_sent(id INTEGER PRIMARY KEY, person_id INTEGER, kind TEXT, expires TEXT, threshold INTEGER, channel TEXT,
      status TEXT, attempts INTEGER DEFAULT 0, ts TEXT, to_addr TEXT DEFAULT '', error TEXT DEFAULT '', UNIQUE(person_id, kind, expires, threshold, channel));
    CREATE TABLE IF NOT EXISTS users(id INTEGER PRIMARY KEY, username TEXT UNIQUE COLLATE NOCASE, display_name TEXT DEFAULT '', pw_hash TEXT, role TEXT DEFAULT 'viewer',
      active INTEGER DEFAULT 1, pw_state INTEGER DEFAULT 0, created TEXT, last_login TEXT DEFAULT '');
    CREATE TABLE IF NOT EXISTS sessions(token_hash TEXT PRIMARY KEY, user_id INTEGER, created TEXT, expires TEXT);
    CREATE TABLE IF NOT EXISTS notes(id INTEGER PRIMARY KEY, person_id INTEGER, class_name TEXT DEFAULT '', class_date TEXT DEFAULT '', ts TEXT, author TEXT, body TEXT);
    CREATE INDEX IF NOT EXISTS notes_person ON notes(person_id);
    """)
    have = [r[1] for r in c.execute("PRAGMA table_info(people)")]
    for col in ("language", "mast_checked", "mast_check_note", "food_checked", "food_check_note"):
        if col not in have: c.execute(f"ALTER TABLE people ADD COLUMN {col} TEXT DEFAULT ''")
    for col, ddl in (("email_optout", "INTEGER DEFAULT 0"), ("sms_optin", "INTEGER DEFAULT 0")):
        if col not in have: c.execute(f"ALTER TABLE people ADD COLUMN {col} {ddl}")
    if "kind" not in [r[1] for r in c.execute("PRAGMA table_info(alerts)")]:
        c.execute("ALTER TABLE alerts ADD COLUMN kind TEXT DEFAULT 'drop'")
    if not c.execute("SELECT 1 FROM users").fetchone():   # first run, or an upgrade from the single-password version
        old = get(c, "password")
        c.execute("INSERT INTO users(username,display_name,pw_hash,role,pw_state,created) VALUES('admin','Administrator',?,'admin',?,?)",
                  (old or hash_pw(DEFAULT_PASS), 0 if old else 2, now_str()))
    if get(c, "notes_migrated") != "1":   # the old single "notes" box becomes the first entry in the new note history
        for r in c.execute("SELECT id, notes, created FROM people WHERE notes IS NOT NULL AND notes<>''").fetchall():
            c.execute("INSERT INTO notes(person_id,ts,author,body) VALUES(?,?,?,?)", (r["id"], (r["created"] or "")[:16].replace("T", " ") or now_str(), "earlier notes", r["notes"]))
        put(c, "notes_migrated", "1")
    c.commit(); c.close()
    if new:
        try: os.chmod(DB, 0o600)   # holds your JotForm API key + member data
        except OSError: pass

def get(c, key, default=""):
    r = c.execute("SELECT value FROM settings WHERE key=?", (key,)).fetchone()
    return r[0] if r else default

def put(c, key, value):
    c.execute("INSERT INTO settings(key,value) VALUES(?,?) ON CONFLICT(key) DO UPDATE SET value=excluded.value", (key, value))

def now_str():
    return datetime.now().strftime("%Y-%m-%d %H:%M")

def log(c, action, detail="", pid=None, cname="", cdate="", actor=None):
    """Append one line to the audit log. Does not commit - the caller's commit covers it."""
    name, actor = "", actor or (me()["username"] if me() else "admin")
    if pid:
        r = c.execute("SELECT name FROM people WHERE id=?", (pid,)).fetchone()
        name = r[0] if r else ""
    c.execute("INSERT INTO audit(ts,actor,action,detail,person_id,person_name,class_name,class_date) VALUES(?,?,?,?,?,?,?,?)",
              (now_str(), actor, action, detail, pid or None, name, cname, cdate))

def hash_pw(pw, salt=None):
    salt = salt or secrets.token_hex(8)
    return salt + "$" + hashlib.pbkdf2_hmac("sha256", pw.encode(), salt.encode(), 100_000).hex()

def verify_pw(stored, pw):
    return hmac.compare_digest(hash_pw(pw, stored.split("$")[0]), stored)

# ------------------------------------------------------------------ accounts, roles, sign-in
ROLES = {   # role -> (what it can do, plain-English description)
    "admin": ({"view", "classes", "attend", "edit", "admin"}, "Everything, including settings, reminders, accounts and the audit log."),
    "staff": ({"view", "classes", "attend", "edit"}, "Day-to-day work: edit people, attendance, notes, seat limits, sync. No settings, accounts or audit log."),
    "instructor": ({"classes", "attend"}, "Classes only: see rosters and mark attendance and class notes."),
    "viewer": ({"view", "classes"}, "Look but don't touch: dashboard, people and classes, read-only."),
}
CTX = threading.local()          # the signed-in user for the request this thread is serving
MAX_FAILS, LOCK_SECONDS, SESSION_DAYS = 5, 300, 14
FAILS = {}                       # (ip, username) -> times of recent wrong passwords
DUMMY_HASH = hash_pw("not-a-real-password")

def me():
    return getattr(CTX, "user", None)

def can(cap):
    """No signed-in user means code is being called directly (tests, scripts): allow."""
    u = me()
    return True if u is None else cap in ROLES.get(u["role"], (set(),))[0]

def authenticate(c, username, pw, ip="-"):
    """-> (user row or None, locked out?). Five wrong passwords in five minutes lock that name+address for a while."""
    key, now = (ip, (username or "").lower()), time.time()
    recent = [t for t in FAILS.get(key, []) if now - t < LOCK_SECONDS]
    if len(recent) >= MAX_FAILS: return None, True
    row = c.execute("SELECT * FROM users WHERE username=? AND active=1", (username or "",)).fetchone()
    if row and verify_pw(row["pw_hash"], pw or "") : FAILS.pop(key, None); return row, False
    if not row: verify_pw(DUMMY_HASH, pw or "")          # same work whether or not the name exists
    FAILS[key] = recent + [now]
    return None, False

def new_session(c, uid):
    tok = secrets.token_urlsafe(32)
    c.execute("DELETE FROM sessions WHERE expires<?", (now_str(),))
    c.execute("INSERT INTO sessions(token_hash,user_id,created,expires) VALUES(?,?,?,?)",
              (hashlib.sha256(tok.encode()).hexdigest(), uid, now_str(), (datetime.now() + timedelta(days=SESSION_DAYS)).strftime("%Y-%m-%d %H:%M")))
    c.execute("UPDATE users SET last_login=? WHERE id=?", (now_str(), uid))
    return tok

def session_user(c, tok):
    if not tok: return None
    return c.execute("SELECT u.* FROM sessions s JOIN users u ON u.id=s.user_id WHERE s.token_hash=? AND s.expires>=? AND u.active=1",
                     (hashlib.sha256(tok.encode()).hexdigest(), now_str())).fetchone()

def valid_username(u): return bool(re.fullmatch(r"[a-z0-9][a-z0-9._-]{2,31}", u or ""))

def temp_password():
    return "".join(secrets.choice("abcdefghjkmnpqrstuvwxyz23456789") for _ in range(10))

def active_admins(c): return c.execute("SELECT COUNT(*) FROM users WHERE role='admin' AND active=1").fetchone()[0]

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
        if c.execute("SELECT 1 FROM alerts WHERE person_id=? AND class_name=? AND class_date=? AND dismissed=0 AND kind='drop'", (pid, cn, cd)).fetchone(): continue
        c.execute("INSERT INTO alerts(person_id,person_name,class_name,class_date,form_id,detected,kind) VALUES(?,?,?,?,?,?,'drop')",
                  (pid, p["name"], cn, cd, form_id, now_str()))
        log(c, "Dropped class", "no longer in the form's submissions", pid, cn, cd, actor=source_name(form_id))

def source_name(form_id):
    return "CSV import" if form_id.startswith("csv:") else "Roster import" if form_id.startswith("roster:") else "JotForm sync"

# ------------------------------------------------------------------ capacity + waitlist
# Seats are worked out from the signups every time (first come, first served by signup time), so a re-sync can never
# leave the waitlist out of step. Only the "Admit" override and the capacity numbers are stored.
def seat_plan(c):
    """-> (wait, info, seated). wait: {(pid,class,date): position}; info: {(class,date): seats/taken/waiting}; seated: set of keys."""
    today = date.today().isoformat()
    default = int(get(c, "default_capacity", "0") or 0)
    caps = {(r[0], r[1]): r[2] for r in c.execute("SELECT class_name,class_date,seats FROM capacity")}
    att = attendance_map(c)
    admitted = {tuple(r) for r in c.execute("SELECT person_id,class_name,class_date FROM seat_priority")}
    groups = {}
    for r in c.execute("SELECT person_id,class_name,class_date,MIN(submitted) sub,MIN(id) sid FROM signups GROUP BY person_id,class_name,class_date"):
        groups.setdefault((r[1], r[2]), []).append(r)
    wait, info, seated = {}, {}, set()
    for (cn, cd), rows in groups.items():
        seats = caps.get((cn, cd), default)
        if seats <= 0 or (cd and cd < today): continue          # no limit, or the class is over
        sure, queue = [], []
        for pid, _, _, sub_, sid in rows:
            st = att.get((pid, cn, cd))
            if st == "Dropped": continue
            held = st in ("Attending", "Completed", "No-show") or (pid, cn, cd) in admitted
            (sure if held else queue).append((sub_ or "", sid, pid))
        queue.sort()
        free = max(0, seats - len(sure))
        seated |= {(pid, cn, cd) for _, _, pid in sure + queue[:free]}
        for i, (_, _, pid) in enumerate(queue[free:], 1): wait[(pid, cn, cd)] = i
        info[(cn, cd)] = dict(seats=seats, taken=len(sure) + min(free, len(queue)), waiting=max(0, len(queue) - free))
    return wait, info, seated

def refresh_seats(c):
    """Remember who is seated/waiting; anyone who was waiting and now has a seat gets a 'moved off the waitlist' alert."""
    wait, info, seated = seat_plan(c)
    new = {k: 0 for k in seated}; new.update({k: 1 for k in wait})
    old = {(r[0], r[1], r[2]): r[3] for r in c.execute("SELECT person_id,class_name,class_date,waitlisted FROM seat_state")}
    for (pid, cn, cd), was in old.items():
        if was != 1 or new.get((pid, cn, cd)) != 0: continue
        p = c.execute("SELECT name FROM people WHERE id=?", (pid,)).fetchone()
        if not p: continue
        c.execute("INSERT INTO alerts(person_id,person_name,class_name,class_date,detected,kind) VALUES(?,?,?,?,?,'promoted')", (pid, p["name"], cn, cd, now_str()))
        log(c, "Moved off waitlist", "a seat opened up - needs to be told", pid, cn, cd, actor="system")
    c.execute("DELETE FROM seat_state")
    c.executemany("INSERT INTO seat_state(person_id,class_name,class_date,waitlisted) VALUES(?,?,?,?)", [(k[0], k[1], k[2], w) for k, w in new.items()])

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

FIELD_LABELS = {**dict(FIELDS), "name": "Name", "food_number": "Food Handler card #", "food_expires": "Food Handler expires",
                "mast_number": "MAST card #", "mast_expires": "MAST expires", "union_member": "Union member", "member_status": "Membership status"}

def change_text(old, sets):
    """'Email: a@x.com -> b@x.com; MAST expires: (blank) -> 2027-01-01'"""
    def show(k, v):
        if k == "union_member": return "Yes" if v else "No"
        return str(v)[:60] if v not in (None, "") else "(blank)"
    return "; ".join(f"{FIELD_LABELS.get(k, k)}: {show(k, old[k])} \u2192 {show(k, v)}" for k, v in sets.items())

def upsert_person(c, u, roster=False, actor=None):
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
        log(c, "Updated from " + (actor or "import"), change_text(row, sets), row["id"], actor=actor)
    return row["id"]

def ingest(c, form_id, title, class_from_title, mapping, rows):
    """rows: [{sid, created, vals:{field: raw answer}}] oldest first. Signups are re-derived each time."""
    old = {(r[0], r[1], r[2]) for r in c.execute("SELECT person_id,class_name,class_date FROM signups WHERE form_id=?", (form_id,))}
    c.execute("DELETE FROM signups WHERE form_id=?", (form_id,))
    n = 0
    for r in rows:
        vals = r["vals"]
        pid = upsert_person(c, build_update(vals), roster=form_id.startswith("roster:"), actor=source_name(form_id))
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
    refresh_seats(c)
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
    c.execute("UPDATE forms SET last_sync=?, sub_count=? WHERE id=?", (now_str(), len(rows), form_id))
    log(c, "Synced form", f"{f['title']}: {len(rows)} submission(s), {n} people", actor="JotForm sync")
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
    c.execute("UPDATE forms SET last_sync=?, sub_count=? WHERE id=?", (now_str(), n, fid))
    log(c, "Imported CSV", f"{source}: {n} row(s)", actor="CSV import")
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
    c.execute(f"UPDATE people SET {kind}_checked=?, {kind}_check_note=? WHERE id=?", (now, note, pid))
    log(c, "Card check", f"{label}: {msg}", pid); c.commit()
    return msg

def check_mast(c, pid): return check_card(c, pid, "mast")
def check_food(c, pid): return check_card(c, pid, "food")

# ------------------------------------------------------------------ expiry reminders (email + text)
REM_DEFAULTS = {
    "rem_days": "30,14,7", "rem_expired": "1", "rem_hour": "8", "rem_scope": "all", "rem_enabled": "0",
    "smtp_port": "587", "smtp_security": "starttls",
    "rem_subject": "Your {card} {when_short}",
    "rem_body": "Hi {first_name},\n\nOur records show your {card} {when}.\n\nIf you have already renewed, please send us the new expiration date (or card number) so we can update your file.\n\nThank you,\n{org}",
    "rem_sms": "{org}: your {card} {when}. Already renewed? Let the office know so we can update your file.",
    "rem_footer": "You are getting this because the union office keeps track of your card dates. To stop these messages, tell the office.",
    "rem_org": "Union Office",
}
EMAIL_RX = r"[^@\s]+@[^@\s]+\.[^@\s]+"

def rget(c, key):
    return get(c, key, REM_DEFAULTS.get(key, ""))

def parse_days(text):
    """'30, 14, 7' -> [7, 14, 30] (days before expiry at which to remind)."""
    return sorted({int(x) for x in re.findall(r"\d+", text or "") if 0 < int(x) <= 365})

def norm_phone(raw):
    """-> '+15551234567' or '' when it doesn't look like a real number (US numbers may be typed any way)."""
    raw = (raw or "").strip()
    digits = re.sub(r"\D", "", raw)
    if raw.startswith("+") and 8 <= len(digits) <= 15: return "+" + digits
    if len(digits) == 10: return "+1" + digits
    if len(digits) == 11 and digits[0] == "1": return "+" + digits
    return ""

def email_ready(c): return bool(rget(c, "smtp_host") and rget(c, "smtp_from"))
def sms_ready(c): return bool(rget(c, "twilio_sid") and rget(c, "twilio_token") and rget(c, "twilio_from"))

def send_email(c, to, subject, body, footer=True):
    if not email_ready(c): raise ApiError("Email isn't set up yet - fill in the email connection on the Reminders page.")
    if not re.fullmatch(EMAIL_RX, to or ""): raise ApiError(f"'{to}' isn't a usable email address.")
    m = EmailMessage()
    sender = rget(c, "smtp_from")
    m["From"] = f'{rget(c, "rem_org")} <{sender}>' if "<" not in sender else sender
    m["To"] = to; m["Subject"] = subject.replace("\n", " ")[:200]
    m["Date"] = formatdate(localtime=True); m["Message-ID"] = make_msgid(domain=(re.search(r"@([^>\s]+)", sender) or [0, "localhost"])[1])   # not the machine name: looking that up can stall for seconds
    if rget(c, "rem_reply_to"): m["Reply-To"] = rget(c, "rem_reply_to")
    m.set_content(body + (("\n\n--\n" + rget(c, "rem_footer")) if footer and rget(c, "rem_footer") else ""))
    host, port, sec = rget(c, "smtp_host"), int(rget(c, "smtp_port") or 587), rget(c, "smtp_security")
    try:
        if sec == "ssl": cx = smtplib.SMTP_SSL(host, port, timeout=20, context=ssl.create_default_context())
        else:
            cx = smtplib.SMTP(host, port, timeout=20)
        with cx:
            if sec == "starttls": cx.starttls(context=ssl.create_default_context())
            if rget(c, "smtp_user"): cx.login(rget(c, "smtp_user"), rget(c, "smtp_pass"))
            cx.send_message(m)
    except smtplib.SMTPAuthenticationError:
        raise ApiError("The mail server refused the username/password (Gmail and Outlook need an app password, not your normal one).")
    except (smtplib.SMTPException, OSError) as e:
        raise ApiError(f"Couldn't send the email: {getattr(e, 'strerror', None) or e}")

def send_sms(c, to, body):
    if not sms_ready(c): raise ApiError("Texting isn't set up yet - fill in the Twilio details on the Reminders page.")
    num = norm_phone(to)
    if not num: raise ApiError(f"'{to}' isn't a usable phone number.")
    sid = rget(c, "twilio_sid")
    base = os.environ.get("TWILIO_API", "https://api.twilio.com")
    data = urllib.parse.urlencode({"To": num, "From": rget(c, "twilio_from"), "Body": body[:1500]}).encode()
    req = urllib.request.Request(f"{base}/2010-04-01/Accounts/{sid}/Messages.json", data=data, headers={
        "Authorization": "Basic " + base64.b64encode(f"{sid}:{rget(c, 'twilio_token')}".encode()).decode(), "User-Agent": "union-dashboard"})
    try:
        with urllib.request.urlopen(req, timeout=20) as r: r.read()
    except urllib.error.HTTPError as e:
        try: msg = json.load(e).get("message", "")
        except Exception: msg = ""
        raise ApiError(f"Twilio said {e.code}: {msg or 'check the account SID, token and From number'}")
    except (urllib.error.URLError, TimeoutError) as e:
        raise ApiError(f"Couldn't reach Twilio: {getattr(e, 'reason', e)}")

class _Safe(dict):
    def __missing__(self, k): return "{" + k + "}"

def fill(template, **kw):
    try: return template.format_map(_Safe(**kw))
    except (ValueError, IndexError, AttributeError): return template      # a stray brace in the template shouldn't stop a send

def reminder_text(c, p, kind, exp, days, short_sms=False):
    label = {"food": "Food Handler card", "mast": "MAST card"}[kind]
    if days < 0: when, short = f"expired on {exp} ({-days} day{'s' if days != -1 else ''} ago)", f"expired on {exp}"
    elif days == 0: when, short = f"expires today ({exp})", "expires today"
    else: when, short = f"expires on {exp} (in {days} day{'s' if days != 1 else ''})", f"expires {exp}"
    kw = dict(first_name=(p["name"].split() or ["there"])[0], name=p["name"], card=label, date=exp, days=days, when=when, when_short=short, org=rget(c, "rem_org"))
    return fill(rget(c, "rem_subject"), **kw), fill(rget(c, "rem_body"), **kw), fill(rget(c, "rem_sms"), **kw)

def due_reminders(c, today=None):
    """Every card that has reached a reminder window, with the channels it can still go out on."""
    today = today or date.today()
    days_list, scope = parse_days(rget(c, "rem_days")), rget(c, "rem_scope")
    want_expired = rget(c, "rem_expired") == "1"
    done = {(r[0], r[1], r[2], r[3], r[4]): (r[5], r[6]) for r in c.execute("SELECT person_id,kind,expires,threshold,channel,status,attempts FROM reminders_sent")}
    out = []
    for p in c.execute("SELECT * FROM people ORDER BY name COLLATE NOCASE"):
        if scope == "union" and not p["union_member"]: continue
        for kind in ("food", "mast"):
            exp = p[kind + "_expires"]
            if not exp: continue
            try: days = (date.fromisoformat(exp) - today).days
            except ValueError: continue
            if days >= 0: t = next((x for x in days_list if days <= x), None)
            else: t = -1 if want_expired and -days <= 30 else None
            if t is None: continue
            chans = []
            email_ok = bool(re.fullmatch(EMAIL_RX, p["email"] or "")) and not p["email_optout"]
            sms_ok = bool(p["sms_optin"]) and bool(norm_phone(p["phone"]))
            for ch, ok, ready in (("email", email_ok, email_ready(c)), ("sms", sms_ok, sms_ready(c))):
                prev = done.get((p["id"], kind, exp, t, ch))
                if prev and (prev[0] in ("sent", "skipped") or prev[1] >= 3): continue
                if ok and ready: chans.append(ch)
            if chans:
                out.append(dict(p=p, kind=kind, exp=exp, days=days, t=t, chans=chans, unreachable=False))
            elif not email_ok and not sms_ok and not any(done.get((p["id"], kind, exp, t, ch)) for ch in ("email", "sms", "none")):
                out.append(dict(p=p, kind=kind, exp=exp, days=days, t=t, chans=[], unreachable=True))   # nobody to tell: staff must reach out
    return out

def _record(c, it, ch, status, to="", error=""):
    c.execute("INSERT INTO reminders_sent(person_id,kind,expires,threshold,channel,status,attempts,ts,to_addr,error) VALUES(?,?,?,?,?,?,?,?,?,?) "
              "ON CONFLICT(person_id,kind,expires,threshold,channel) DO UPDATE SET status=excluded.status, attempts=attempts+?, ts=excluded.ts, to_addr=excluded.to_addr, error=excluded.error",
              (it["p"]["id"], it["kind"], it["exp"], it["t"], ch, status, 0 if status == "sent" else 1, now_str(), to, error, 0 if status == "sent" else 1))

def run_reminders(c, today=None):
    """Send everything that is due. Safe to run twice: each (person, card, expiry date, window, channel) goes out once."""
    today = today or date.today()
    if not (email_ready(c) or sms_ready(c)): raise ApiError("Set up email or texting first (Reminders page) - nothing was sent.")
    sent, failed, unreachable, stop = [], [], [], False
    streak = 0
    for it in due_reminders(c, today):
        p = it["p"]
        if it["unreachable"]:
            _record(c, it, "none", "skipped"); unreachable.append(it); continue
        subj, body, sms = reminder_text(c, p, it["kind"], it["exp"], it["days"])
        for ch in it["chans"]:
            if stop: break
            to = p["email"] if ch == "email" else norm_phone(p["phone"])
            try:
                send_email(c, to, subj, body) if ch == "email" else send_sms(c, to, sms)
                _record(c, it, ch, "sent", to); sent.append((it, ch)); streak = 0
                log(c, "Reminder sent", f"{CARD_SITES[it['kind']]['label']} expiring {it['exp']}: {ch} to {to}", p["id"], actor="reminders")
            except ApiError as e:
                _record(c, it, ch, "failed", to, str(e)); failed.append((it, ch, str(e))); streak += 1
                log(c, "Reminder failed", f"{CARD_SITES[it['kind']]['label']} {ch} to {to}: {e}", p["id"], actor="reminders")
                if streak >= 5: stop = True      # something is wrong with the connection - don't hammer it
        c.commit()
    digest = None
    staff = [x for x in re.split(r"[,;\s]+", rget(c, "rem_staff")) if re.fullmatch(EMAIL_RX, x)]
    if staff and email_ready(c) and (sent or failed or unreachable):
        lines = [f"Card reminders for {today.isoformat()}", "", f"Sent: {len(sent)}   Failed: {len(failed)}   Could not be reached: {len(unreachable)}", ""]
        if sent: lines += ["SENT"] + [f"  {it['p']['name']} - {CARD_SITES[it['kind']]['label']} {'expires' if it['days'] >= 0 else 'expired'} {it['exp']} ({ch})" for it, ch in sent] + [""]
        if failed: lines += ["FAILED (will retry on the next run, up to 3 tries)"] + [f"  {it['p']['name']} - {ch}: {e}" for it, ch, e in failed] + [""]
        if unreachable: lines += ["NO WAY TO REACH THESE PEOPLE - please contact them yourself"] + [f"  {it['p']['name']} - {CARD_SITES[it['kind']]['label']} {'expires' if it['days'] >= 0 else 'expired'} {it['exp']}" for it in unreachable]
        digest = 0
        for addr in staff:
            try: send_email(c, addr, f"Card reminders: {len(sent)} sent, {len(unreachable)} need a personal contact", "\n".join(lines), footer=False); digest += 1
            except ApiError as e: log(c, "Reminder digest failed", f"{addr}: {e}", actor="reminders")
    summary = f"{len(sent)} sent, {len(failed)} failed, {len(unreachable)} with no contact method" + (" - stopped early after repeated failures" if stop else "")
    if sent or failed or unreachable: log(c, "Reminder run", summary, actor="reminders")
    put(c, "rem_last_run", today.isoformat()); put(c, "rem_last_result", summary); c.commit()
    return dict(sent=len(sent), failed=len(failed), unreachable=len(unreachable), stopped=stop, summary=summary, digest=digest)

def reminder_loop():
    """Background thread: once a day, at or after the chosen hour, send whatever is due."""
    while True:
        time.sleep(float(os.environ.get("REMINDER_POLL", 900)))
        try:
            c = db()
            try:
                if rget(c, "rem_enabled") == "1" and get(c, "rem_last_run") != date.today().isoformat() and datetime.now().hour >= int(rget(c, "rem_hour") or 8):
                    run_reminders(c)
            finally:
                c.close()
        except Exception as e:
            print("reminder run failed:", e)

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
    c.execute("UPDATE forms SET last_sync=?, sub_count=? WHERE id=?", (now_str(), n, fid))
    log(c, "Imported roster", f"{source}: {n} member(s)", actor="Roster import")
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
        where.append("(name LIKE ? OR email LIKE ? OR phone LIKE ? OR union_local LIKE ? OR id IN (SELECT person_id FROM notes WHERE body LIKE ?))"); args += [f"%{q['q']}%"] * 5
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
:root{--bg:#f4f5f8;--card:#fff;--ink:#16202f;--mute:#5f6b7e;--line:#e4e7ee;--accent:#3454d1;--accent2:#2742b0;--hover:#f0f3fa;
--ok:#0f7a4a;--okbg:#dff5e8;--warn:#8a5600;--warnbg:#fff0c9;--bad:#b3261e;--badbg:#fde4e1;--none:#4a5568;--nonebg:#eceff4;
--shadow:0 1px 2px rgba(16,24,40,.05),0 1px 3px rgba(16,24,40,.06);--r:12px}
@media(prefers-color-scheme:dark){:root{--bg:#0e1118;--card:#171c26;--ink:#eef1f7;--mute:#a0abbd;--line:#29313f;--accent:#8aa9ff;--accent2:#a9c0ff;--hover:#1e2532;
--ok:#6fdca0;--okbg:#12301f;--warn:#ffd079;--warnbg:#3a2c0a;--bad:#ff9a8f;--badbg:#3d1a16;--none:#b8c1d0;--nonebg:#252c38;--shadow:0 1px 2px rgba(0,0,0,.4)}}
*{box-sizing:border-box}
body{margin:0;background:var(--bg);color:var(--ink);font:16px/1.55 Inter,system-ui,-apple-system,"Segoe UI",sans-serif;-webkit-font-smoothing:antialiased}
a{color:var(--accent);text-decoration-thickness:1px;text-underline-offset:2px}a:hover{color:var(--accent2)}
header{background:var(--card);border-bottom:1px solid var(--line);padding:0 24px;display:flex;gap:6px;align-items:center;flex-wrap:wrap;position:sticky;top:0;z-index:10;box-shadow:var(--shadow)}
header b{margin-right:20px;font-size:17px;letter-spacing:-.01em}
header a.nav{padding:16px 14px;text-decoration:none;color:var(--mute);font-weight:500;border-bottom:3px solid transparent;margin-bottom:-1px}
header a.nav:hover{color:var(--ink)}header a.nav.on{color:var(--accent);border-color:var(--accent);font-weight:600}header form{margin:0}
main{max-width:1200px;margin:0 auto;padding:32px 24px 80px}
h1{font-size:28px;font-weight:700;letter-spacing:-.02em;margin:0 0 22px}h2{font-size:18px;font-weight:650;letter-spacing:-.01em;margin:0 0 14px}
.card{background:var(--card);border:1px solid var(--line);border-radius:var(--r);padding:22px;margin-bottom:22px;box-shadow:var(--shadow)}
.tiles{display:grid;grid-template-columns:repeat(auto-fit,minmax(170px,1fr));gap:16px;margin-bottom:22px}
.tile{background:var(--card);border:1px solid var(--line);border-radius:var(--r);padding:18px 20px;text-decoration:none;color:var(--ink);box-shadow:var(--shadow);transition:transform .12s,border-color .12s}
.tile:hover{transform:translateY(-2px);border-color:var(--accent);color:var(--ink)}
.tile .n{font-size:36px;font-weight:700;line-height:1.1;letter-spacing:-.02em}.tile .l{color:var(--mute);font-size:14px;margin-top:4px}
.grid2{display:grid;grid-template-columns:repeat(auto-fit,minmax(340px,1fr));gap:22px}.grid2 .card{margin-bottom:0}.grid2{margin-bottom:22px}
.grid4{display:grid;grid-template-columns:repeat(auto-fit,minmax(230px,1fr));gap:16px;margin-bottom:22px}.grid4 .card{margin:0}
table{width:100%;border-collapse:collapse}
th,td{text-align:left;padding:12px 14px;border-bottom:1px solid var(--line);vertical-align:middle}
tr:last-child td{border-bottom:0}
th{font-size:12px;font-weight:600;text-transform:uppercase;letter-spacing:.06em;color:var(--mute);background:var(--bg);position:sticky;top:0}
th:first-child{border-radius:8px 0 0 8px}th:last-child{border-radius:0 8px 8px 0}
.scroll{overflow-x:auto}tr.click{cursor:pointer}tr.click:hover,tbody tr:hover td{background:var(--hover)}
.card.alert{border-color:var(--bad);border-left-width:4px}
details.cls{border-top:1px solid var(--line);padding:12px 0}details.cls summary{cursor:pointer;padding:2px 0}details.cls summary:hover{color:var(--accent)}details.cls ul{margin:10px 0 4px;padding-left:22px;line-height:2}
.alertrow{display:flex;gap:12px;align-items:center;flex-wrap:wrap;padding:10px 0;border-top:1px solid var(--line)}.alertrow form{margin-left:auto}
.st-enrolled{background:var(--nonebg);color:var(--none)}.st-attending{background:color-mix(in srgb,var(--accent) 16%,transparent);color:var(--accent)}
.st-completed{background:var(--okbg);color:var(--ok)}.st-dropped,.st-noshow{background:var(--badbg);color:var(--bad)}.st-unconfirmed{background:var(--warnbg);color:var(--warn)}
table.sortable th{cursor:pointer;user-select:none;white-space:nowrap}table.sortable th:hover{color:var(--ink)}th.asc::after{content:' \\25B2';font-size:10px}th.desc::after{content:' \\25BC';font-size:10px}
.st-waitlisted{background:var(--warnbg);color:var(--warn)}
.card.notice{border-color:var(--ok);border-left-width:4px}
.note{border-top:1px solid var(--line);padding:12px 0;display:flex;gap:14px;align-items:flex-start;flex-wrap:wrap}.note>div:nth-child(2){flex:1 1 320px;white-space:pre-wrap}.note form{margin-left:auto}
.inline{display:flex;gap:10px;align-items:center;flex-wrap:wrap;margin:0 0 12px}.inline input[type=number]{width:120px}
td.detail{max-width:520px;overflow-wrap:anywhere}
.stform{margin:0}.stform select{padding:6px 10px}.big{font-size:30px;font-weight:700;margin:0 0 4px}.flag{margin:6px 0}
.badge{display:inline-block;padding:3px 11px;border-radius:99px;font-size:13px;font-weight:600;line-height:1.3;white-space:nowrap}
.valid,.active{background:var(--okbg);color:var(--ok)}.expiring,.unset{background:var(--warnbg);color:var(--warn)}
.expired,.inactive{background:var(--badbg);color:var(--bad)}.missing,.nonunion{background:var(--nonebg);color:var(--none)}
.bar{display:flex;height:14px;border-radius:99px;overflow:hidden;background:var(--nonebg);margin:12px 0 16px;gap:2px}
.bar i{display:block}.bar .valid{background:var(--ok)}.bar .expiring{background:#e0a100}.bar .expired{background:var(--bad)}.bar .missing{background:#8d96a8}
.legend{display:flex;gap:18px;flex-wrap:wrap;font-size:14px}.legend a{color:var(--ink);text-decoration:none}.legend a:hover{opacity:.75}
input,select,textarea,button{font:inherit;padding:9px 12px;border:1px solid var(--line);border-radius:8px;background:var(--card);color:var(--ink);transition:border-color .12s,box-shadow .12s}
input:focus,select:focus,textarea:focus{outline:0;border-color:var(--accent);box-shadow:0 0 0 3px color-mix(in srgb,var(--accent) 22%,transparent)}
button,.btn{background:var(--accent);color:#fff;border:0;cursor:pointer;text-decoration:none;display:inline-block;padding:10px 18px;border-radius:8px;font-weight:600;transition:background .12s}
@media(prefers-color-scheme:dark){button,.btn{color:#0e1118}}
button:hover,.btn:hover{background:var(--accent2);color:#fff}
button.ghost{background:transparent;color:var(--accent);border:1px solid var(--line)}button.ghost:hover{background:var(--hover);color:var(--accent)}
a.btn.ghost{background:transparent;color:var(--accent);border:1px solid var(--line)}a.btn.ghost:hover{background:var(--hover);color:var(--accent)}
button.danger{background:var(--bad);color:#fff}
.filters{display:flex;gap:12px;flex-wrap:wrap;margin-bottom:20px;align-items:end;background:var(--card);border:1px solid var(--line);border-radius:var(--r);padding:16px;box-shadow:var(--shadow)}
.filters label{font-size:13px;font-weight:500;color:var(--mute);display:block;margin-bottom:4px}
.msg{background:var(--okbg);color:var(--ok);padding:12px 16px;border-radius:10px;margin-bottom:18px;font-weight:500}
.warn{background:var(--warnbg);color:var(--warn);padding:12px 16px;border-radius:10px;margin-bottom:18px}
.mute{color:var(--mute)}.row{display:grid;grid-template-columns:220px 1fr;gap:12px 18px;align-items:center;max-width:760px;margin-bottom:6px}
@media(max-width:640px){.row{grid-template-columns:1fr}header{padding:0 12px}main{padding:20px 14px 60px}h1{font-size:24px}th,td{padding:10px}}
"""

def badge(label, cls=None):
    return f'<span class="badge {cls or label.lower().replace(" ", "")}">{h(label)}</span>'

def td(content, v):
    """A table cell that also carries the value the column sorts by."""
    return f'<td data-v="{h(str(v))}">{content}</td>'

def urank(p):
    return 3 if not p["union_member"] else {"Active": 0, "Inactive": 1}.get(p["member_status"], 2)

def plink(p):
    if not can("view"): return h(p["name"])                  # instructors see names on a roster but not full profiles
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
    items = (("d", "/", "Dashboard" + (f' <span class="badge expired">{alerts}</span>' if alerts else ""), "view"), ("p", "/people", "People", "view"), ("c", "/classes", "Classes", "classes"),
             ("r", "/reminders", "Reminders", "admin"), ("a", "/audit", "Audit log", "admin"), ("s", "/settings", "Settings", "admin"))
    if me() and not can("view"): items = (("c", "/classes", "Classes", "classes"),)       # instructors start at their classes
    nav = "".join(f'<a class="nav {"on" if k == active else ""}" href="{u}">{t}</a>' for k, u, t, cap in items if can(cap))
    u = me()
    who = (f'<span class="mute" style="margin-left:auto;font-size:14px"><a href="/account">{h(u["username"])}</a> ({h(u["role"])})</span>'
           f'<form method="post" action="/logout" style="margin-left:10px"><button class="ghost">Sign out</button></form>') if u else ""
    sync = '<form method="post" action="/sync" style="margin-left:%s"><button class="ghost">Sync JotForm now</button></form>' % ("10px" if u else "auto") if can("edit") else ""
    warn = '<div class="warn">You are still using the default password. <a href="/account">Change it</a> - this page holds member information.</div>' if default_pw else ""
    flash = f'<div class="msg">{h(msg)}</div>' if msg else ""
    return (f'<!doctype html><html lang="en"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">'
            f'<title>{h(title)} - Union Dashboard</title><style>{CSS}</style></head><body><header><b>Union Dashboard</b>{nav}{who}{sync}</header>'
            f'<main>{warn}{flash}{body}</main><script>document.addEventListener("click",e=>{{const r=e.target.closest("tr[data-href]");if(r&&!e.target.closest("a,button,input,select"))window.open(r.dataset.href,"_blank")}})</script><script>{SORT_JS}</script></body></html>')

def bar_panel(title, kind, ppl):
    counts = Counter(card_status(p[kind + "_expires"]) for p in ppl)
    total = len(ppl) or 1
    segs = "".join(f'<i class="{k.lower()}" style="width:{counts[k] * 100 / total:.1f}%" title="{k}: {counts[k]}"></i>' for k in ("Valid", "Expiring", "Expired", "Missing") if counts[k])
    leg = "".join(f'<a href="/people?{kind}={k.lower()}">{badge(k)} <b>{counts[k]}</b></a>' for k in ("Valid", "Expiring", "Expired", "Missing"))
    return f'<div class="card"><h2>{title}</h2><div class="bar">{segs}</div><div class="legend">{leg}</div></div>'

def alerts_html(c):
    promo = c.execute("SELECT * FROM alerts WHERE dismissed=0 AND kind='promoted' ORDER BY id DESC").fetchall()
    promo_html = ""
    if promo:
        pitems = "".join(
            f'<div class="alertrow"><b><a href="/person/{r["person_id"]}" target="_blank" rel="noopener">{h(r["person_name"])}</a></b> now has a seat in '
            f'<a href="/class?name={urllib.parse.quote(r["class_name"])}&date={r["class_date"]}">{h(r["class_name"])}</a>'
            f'<span class="mute">{" on " + h(r["class_date"]) if r["class_date"] else ""} - moved up {h(r["detected"])}</span>'
            + (f'<form method="post" action="/alerts/dismiss"><input type="hidden" name="id" value="{r["id"]}"><button class="ghost">Told them</button></form>' if can("edit") else "") + '</div>' for r in promo)
        promo_html = (f'<div class="card notice"><h2>Moved off the waitlist ({len(promo)})</h2><p class="mute">A seat opened up. Let these people know, then press "Told them".</p>{pitems}'
                      + (f'<form method="post" action="/alerts/dismiss" style="margin-top:8px"><input type="hidden" name="id" value="all"><input type="hidden" name="kind" value="promoted"><button class="ghost">Told everyone</button></form>' if can("edit") else "") + '</div>')
    rows = c.execute("SELECT * FROM alerts WHERE dismissed=0 AND kind='drop' ORDER BY id DESC").fetchall()
    if not rows: return promo_html
    items = "".join(
        f'<div class="alertrow"><b><a href="/person/{r["person_id"]}" target="_blank" rel="noopener">{h(r["person_name"])}</a></b> dropped '
        f'<a href="/class?name={urllib.parse.quote(r["class_name"])}&date={r["class_date"]}">{h(r["class_name"])}</a>'
        f'<span class="mute">{" on " + h(r["class_date"]) if r["class_date"] else ""} - noticed {h(r["detected"])}</span>'
        + (f'<form method="post" action="/alerts/dismiss"><input type="hidden" name="id" value="{r["id"]}"><button class="ghost">Dismiss</button></form>' if can("edit") else "") + '</div>' for r in rows)
    return (promo_html + f'<div class="card alert"><h2>Dropped classes ({len(rows)})</h2>{items}'
            + (f'<form method="post" action="/alerts/dismiss" style="margin-top:8px"><input type="hidden" name="id" value="all"><input type="hidden" name="kind" value="drop"><button class="ghost">Dismiss all</button></form>' if can("edit") else "") + '</div>')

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
    months, att, plan = {}, attendance_map(c), seat_plan(c)
    for (cn, cd), n in sorted(enrolled.items(), key=lambda kv: (kv[0][1], kv[0][0])):
        months.setdefault(cd[:7], []).append((cn, cd, n))
    out = ""
    for key, label in ((today.strftime("%Y-%m"), today.strftime("%B %Y")), (nxt.strftime("%Y-%m"), nxt.strftime("%B %Y"))):
        items = ""
        for cn, cd, n in months.get(key, []):
            ros = class_roster(c, cn, cd, att, plan); n = sum(1 for x in ros if x["status"] not in ("Dropped", "Waitlisted"))
            ppl = [x["p"] for x in ros if x["status"] not in ("Dropped", "Waitlisted")]
            line = plan[1].get((cn, cd))
            seats = (f' of {line["seats"]} seats' + (f' - <span class="badge st-waitlisted">{line["waiting"]} waitlisted</span>' if line["waiting"] else "")) if line else ""
            wl = sorted((x for x in ros if x["status"] == "Waitlisted"), key=lambda x: x["wait"])
            lis = "".join(f'<li>{plink(p)} {('<span class=mute>[' + h(p['language']) + ']</span> ') if p['language'] else ''}{member_cell(p).split("<div")[0]} <span class="mute">food</span> {badge(card_status(p["food_expires"]))} <span class="mute">MAST</span> {badge(card_status(p["mast_expires"]))}</li>' for p in ppl)
            day = date.fromisoformat(cd).strftime("%a %b %d").replace(" 0", " ")
            items += (f'<details class="cls"><summary><b>{day}</b> - {h(cn)} - <b>{n}</b> enrolled{seats} '
                      f'<a href="/class?name={urllib.parse.quote(cn)}&date={cd}">full roster</a></summary>'
                      f'{"<ul>" + lis + "</ul>" if lis else "<p class=mute>Nobody has signed up yet.</p>"}'
                      + (f'<p class="mute">Waitlist: ' + ", ".join(f'{x["wait"]}. {plink(x["p"])}' for x in wl) + '</p>' if wl else "") + '</details>')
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
    wait = seat_plan(c)[0]
    wst = lambda s: st_badge("Waitlisted", f'Waitlisted #{wait[(pid, s["class_name"], s["class_date"])]}') if (pid, s["class_name"], s["class_date"]) in wait else st_badge(att.get((pid, s["class_name"], s["class_date"])) or auto_status(s["class_date"]))
    su_rows = "".join(f'<tr><td>{h(s["class_name"])}</td><td>{h(s["class_date"] or "-")}</td><td>{wst(s)}</td><td>{h(s["ft"] or "")}</td><td>{h(s["submitted"][:10])}</td></tr>' for s in su)
    have = {(s["class_name"], s["class_date"]) for s in su}
    su_rows += "".join(f'<tr><td>{h(a["class_name"])}</td><td>{h(a["class_date"] or "-")}</td><td>{st_badge("Dropped")}</td><td class=mute>noticed {h(a["detected"])}</td><td></td></tr>'
                        for a in c.execute("SELECT * FROM alerts WHERE person_id=? AND kind='drop' ORDER BY id DESC", (pid,)) if (a["class_name"], a["class_date"]) not in have)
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
                 + ("" if p[kind + "_number"] or not can("edit") else f'<div class="mute" style="margin-top:6px">No card # on file yet. Type it into "{label} #" under Edit details below, press Save, then check.</div>')
                 + (f'<div class="mute" style="margin-top:6px">Last checked {h(p[kind + "_checked"])}: {h(p[kind + "_check_note"])}</div>' if p[kind + "_checked"] else ""))
        return (f'<div class="card"><h2>{label}</h2><p class="big">{badge(card_status(d))}</p><div>{h(when(d))}</div>'
                f'<div class="mute">{"Card #" + h(p[kind + "_number"]) if p[kind + "_number"] else "No card number"}</div>{extra if can("edit") else ""}</div>')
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
            + notes_card(c.execute("SELECT * FROM notes WHERE person_id=? ORDER BY id DESC", (pid,)).fetchall(), f'<input type="hidden" name="pid" value="{pid}">', editable=can("edit")) +
            f'<div class="card"><h2>History{f' <span class="mute">(<a href="/audit?person={pid}">everything</a>)</span>' if can("admin") else ""}</h2><div class="scroll"><table><tr><th>When</th><th>Who</th><th>What</th><th>Class</th><th>Details</th></tr>'
            f'{audit_rows(c, c.execute("SELECT * FROM audit WHERE person_id=? ORDER BY id DESC LIMIT 12", (pid,)).fetchall(), False) or "<tr><td colspan=5 class=mute>Nothing logged yet.</td></tr>"}</table></div></div>'
            f'<div class="card"><h2>Where this info came from</h2><div class="scroll"><table><tr><th>Source</th><th>Type</th><th>Last seen</th></tr>{src_rows}</table></div></div>'
            + (f'<div class="card"><h2>Edit details</h2><form method="post" action="/person/{pid}"><div class="row">'
            f'<label>Name</label>{inp("name")}<label>Email</label>{inp("email")}<label>Phone</label>{inp("phone")}'
            f'<label>Preferred language</label><select name="language"><option value="">Not set</option>' + "".join(f'<option {"selected" if p["language"] == l else ""}>{h(l)}</option>' for l in lang_options(c, p["language"])) + '</select>'
            f'<label>Union member</label>{sel("union_member", [("1", "Yes"), ("0", "No")])}'
            f'<label>Union local / member #</label>{inp("union_local")}'
            f'<label>Membership status</label>{sel("member_status", [("", "Not set"), ("Active", "Active"), ("Inactive", "Inactive")])}'
            f'<label>Food Handler card #</label>{inp("food_number")}<label>Food Handler expires</label>{inp("food_expires", "date")}'
            f'<label>MAST card #</label>{inp("mast_number")}<label>MAST expires</label>{inp("mast_expires", "date")}'
            f'<label>Email reminders</label><select name="email_optout"><option value="0" {"selected" if not p["email_optout"] else ""}>Yes - card reminders OK</option><option value="1" {"selected" if p["email_optout"] else ""}>No - never email</option></select>'
            f'<label>Text reminders</label><select name="sms_optin"><option value="0" {"selected" if not p["sms_optin"] else ""}>No - has not agreed to texts</option><option value="1" {"selected" if p["sms_optin"] else ""}>Yes - agreed to texts</option></select>'
            f'</div>{unlock}'
            f'<p><button>Save</button></p></form></div>' if can("edit") else "") + (f'<form method="post" action="/person/{pid}/delete" onsubmit="return confirm(\'Delete this person and their signups?\')"><button class="danger">Delete person</button></form>' if can("admin") else ""))

def notes_card(rows, hidden, title="Notes", editable=True):
    items = "".join(
        f'<div class="note"><div class="mute">{h(r["ts"])}<br>{h(r["author"])}</div><div>{h(r["body"])}</div>'
        + (f'<form method="post" action="/note/delete" onsubmit="return confirm(\'Delete this note? It stays in the audit log.\')"><input type="hidden" name="id" value="{r["id"]}"><button class="ghost">Delete</button></form>' if editable and can("edit") else "") + '</div>' for r in rows)
    form = (f'<form method="post" action="/note/add">{hidden}'
            f'<textarea name="body" rows="2" style="width:100%" placeholder="Add a note - who you spoke to, what they need, anything the next person should know" required></textarea>'
            f'<p><button>Add note</button></p></form>') if editable else ""
    return f'<div class="card"><h2>{title} ({len(rows)})</h2>{form}{items or "<p class=mute>No notes yet.</p>"}</div>'

def audit_where(q):
    where, args = [], []
    if q.get("q"):
        where.append("(detail LIKE ? OR person_name LIKE ? OR class_name LIKE ? OR action LIKE ?)"); args += [f"%{q['q']}%"] * 4
    if q.get("action"): where.append("action=?"); args.append(q["action"])
    if q.get("actor"): where.append("actor=?"); args.append(q["actor"])
    if q.get("person", "").isdigit(): where.append("person_id=?"); args.append(int(q["person"]))
    if q.get("class"): where.append("class_name=?"); args.append(q["class"])
    if q.get("cdate") is not None and q.get("class"): where.append("class_date=?"); args.append(q["cdate"])
    if q.get("since"): where.append("ts>=?"); args.append(q["since"])
    if q.get("until"): where.append("ts<?"); args.append(q["until"] + " 99")      # through the end of that day
    return ("WHERE " + " AND ".join(where)) if where else "", args

def audit_rows(c, rows, show_person=True):
    ids = {r[0] for r in c.execute("SELECT id FROM people")}
    out = ""
    for r in rows:
        who = (f'<a href="/person/{r["person_id"]}">{h(r["person_name"])}</a>' if r["person_id"] in ids else h(r["person_name"])) if r["person_id"] or r["person_name"] else '<span class="mute">-</span>'
        cls = (f'<a href="/class?name={urllib.parse.quote(r["class_name"])}&date={urllib.parse.quote(r["class_date"])}">{h(r["class_name"])}</a>'
               f'<div class="mute">{h(r["class_date"])}</div>') if r["class_name"] else '<span class="mute">-</span>'
        out += (f'<tr><td style="white-space:nowrap">{h(r["ts"])}</td><td>{h(r["actor"])}</td><td><b>{h(r["action"])}</b></td>'
                + (f'<td>{who}</td>' if show_person else "") + f'<td>{cls}</td><td class="detail">{h(r["detail"])}</td></tr>')
    return out

def view_audit(c, q):
    PAGE = 100
    w, a = audit_where(q)
    off = int(q["offset"]) if q.get("offset", "").isdigit() else 0
    total = c.execute(f"SELECT COUNT(*) FROM audit {w}", a).fetchone()[0]
    rows = c.execute(f"SELECT * FROM audit {w} ORDER BY id DESC LIMIT {PAGE} OFFSET {off}", a).fetchall()
    kinds = [r[0] for r in c.execute("SELECT DISTINCT action FROM audit ORDER BY 1")]
    actors = [r[0] for r in c.execute("SELECT DISTINCT actor FROM audit ORDER BY 1")]
    opt = lambda key, vals: '<option value="">Any</option>' + "".join(f'<option {"selected" if q.get(key) == v else ""}>{h(v)}</option>' for v in vals)
    keep = {k: v for k, v in q.items() if v and k not in ("offset", "msg")}
    link = lambda o, t: f'<a href="/audit?{h(urllib.parse.urlencode({**keep, "offset": o}))}">{t}</a>'
    pager = " ".join(x for x in (link(max(0, off - PAGE), "&larr; Newer") if off else "", link(off + PAGE, "Older &rarr;") if off + PAGE < total else "") if x)
    hidden = "".join(f'<input type="hidden" name="{k}" value="{h(q[k])}">' for k in ("person", "class", "cdate") if q.get(k))
    scope = ""
    if q.get("person", "").isdigit():
        pp = c.execute("SELECT name FROM people WHERE id=?", (int(q["person"]),)).fetchone()
        scope = f'<p class="mute">Showing history for {h(pp[0]) if pp else "person #" + h(q["person"])}. <a href="/audit">Show everyone</a></p>'
    elif q.get("class"):
        scope = f'<p class="mute">Showing history for {h(q["class"])} {h(q.get("cdate", ""))}. <a href="/audit">Show everything</a></p>'
    return (f'<h1>Audit log <span class="mute">({total})</span></h1>{scope}<form class="filters" method="get" action="/audit">{hidden}'
            f'<div><label>Search</label><input name="q" value="{h(q.get("q", ""))}" placeholder="name, class, detail"></div>'
            f'<div><label>What</label><select name="action">{opt("action", kinds)}</select></div>'
            f'<div><label>Who</label><select name="actor">{opt("actor", actors)}</select></div>'
            f'<div><label>From</label><input type="date" name="since" value="{h(q.get("since", ""))}"></div>'
            f'<div><label>To</label><input type="date" name="until" value="{h(q.get("until", ""))}"></div>'
            f'<button>Filter</button> <a class="btn ghost" href="/audit.csv?{h(urllib.parse.urlencode(keep))}">Export CSV</a></form>'
            f'<div class="card scroll"><table><tr><th>When</th><th>Who</th><th>What</th><th>Person</th><th>Class</th><th>Details</th></tr>'
            f'{audit_rows(c, rows) or "<tr><td colspan=6 class=mute>Nothing logged yet.</td></tr>"}</table></div><p>{pager}</p>'
            f'<p class="mute">Every change made here or by a sync is recorded and cannot be edited or deleted from the app. "admin" is you; the other names are automatic imports.</p>')

STATUSES = ["Enrolled", "Attending", "Completed", "No-show", "Dropped"]

def st_badge(st, label=None):
    return f'<span class="badge st-{st.lower().replace("-", "")}">{h(label or st)}</span>'

def attendance_map(c):
    return {(r[0], r[1], r[2]): r[3] for r in c.execute("SELECT person_id,class_name,class_date,status FROM attendance")}

def auto_status(cdate):
    """Before the class: Enrolled. Class day: Attending. After: Unconfirmed until someone marks Completed / No-show."""
    t = date.today().isoformat()
    if not cdate or cdate > t: return "Enrolled"
    return "Attending" if cdate == t else "Unconfirmed"

def class_roster(c, name, cdate, att=None, plan=None):
    """Everyone tied to this class with a status. Dropped = marked by hand, or noticed missing from JotForm at a sync.
    Waitlisted = signed up after the class filled (see seat_plan); "wait" is their place in line."""
    att = att if att is not None else attendance_map(c)
    wait = (plan or seat_plan(c))[0]
    out, seen = [], set()
    for p in query_people(c, {"class": name, "cdate": cdate}):
        seen.add(p["id"]); m = att.get((p["id"], name, cdate)); pos = wait.get((p["id"], name, cdate))
        out.append(dict(p=p, status="Waitlisted" if pos else m or auto_status(cdate), manual=bool(m), detected="", wait=pos or 0))
    for a in c.execute("SELECT * FROM alerts WHERE class_name=? AND class_date=? AND kind='drop' ORDER BY id", (name, cdate)):
        if a["person_id"] in seen: continue
        p = c.execute("SELECT * FROM people WHERE id=?", (a["person_id"],)).fetchone()
        if p:
            seen.add(p["id"]); out.append(dict(p=p, status="Dropped", manual=False, detected=a["detected"], wait=0))
    return out

def set_status(c, pid, name, cdate, status, quiet=False):
    old = c.execute("SELECT status FROM attendance WHERE person_id=? AND class_name=? AND class_date=?", (pid, name, cdate)).fetchone()
    old = old[0] if old else "automatic"
    if status != "__auto" and status not in STATUSES: return
    if not quiet: log(c, "Attendance", f"{old} \u2192 {'automatic' if status == '__auto' else status}", pid, name, cdate)
    if status == "__auto":
        c.execute("DELETE FROM attendance WHERE person_id=? AND class_name=? AND class_date=?", (pid, name, cdate))
    elif status in STATUSES:
        c.execute("INSERT INTO attendance(person_id,class_name,class_date,status,updated) VALUES(?,?,?,?,?) "
                  "ON CONFLICT(person_id,class_name,class_date) DO UPDATE SET status=excluded.status, updated=excluded.updated",
                  (pid, name, cdate, status, now_str()))
    if not quiet: refresh_seats(c); c.commit()

def class_rows(c):
    return c.execute("""SELECT s.class_name, s.class_date, SUM(p.union_member=1) un, SUM(p.food_expires>?) fv, SUM(p.mast_expires>?) mv
        FROM (SELECT DISTINCT person_id, class_name, class_date FROM signups) s JOIN people p ON p.id=s.person_id
        GROUP BY s.class_name, s.class_date ORDER BY s.class_date DESC, s.class_name""", (date.today().isoformat(),) * 2).fetchall()

def view_classes(c):
    att, rows, plan = attendance_map(c), "", seat_plan(c)
    for r in class_rows(c):
        ros = class_roster(c, r["class_name"], r["class_date"], att, plan); n = Counter(x["status"] for x in ros)
        line = plan[1].get((r["class_name"], r["class_date"]))
        rows += (f'<tr class="click" data-href="/class?name={urllib.parse.quote(r["class_name"])}&date={r["class_date"]}"><td><a href="/class?name={urllib.parse.quote(r["class_name"])}&date={r["class_date"]}">{h(r["class_name"])}</a></td>'
                 f'{td(h(r["class_date"] or "no date"), r["class_date"])}<td>{len(ros) - n["Dropped"] - n["Waitlisted"]}</td>{td(f'{line["taken"]} / {line["seats"]}' if line else '<span class=mute>-</span>', line["seats"] - line["taken"] if line else 9999)}<td>{n["Waitlisted"] or ""}</td><td>{n["Attending"]}</td><td>{n["Completed"]}</td><td>{n["No-show"]}</td><td>{n["Dropped"]}</td>'
                 f'<td>{r["un"] or 0}</td><td>{r["fv"] or 0}</td><td>{r["mv"] or 0}</td></tr>')
    body = (f'<div class="card scroll"><table class="sortable"><tr><th>Class</th><th>Date</th><th>Enrolled</th><th>Seats used</th><th>Waitlist</th><th>Attending</th><th>Completed</th><th>No-show</th><th>Dropped</th>'
            f'<th>Union</th><th>Valid food card</th><th>Valid MAST</th></tr>{rows}</table></div>') if rows else '<p class="mute">No class signups yet.</p>'
    return "<h1>Classes</h1>" + body

def view_class(c, name, cdate):
    plan = seat_plan(c)
    ros = class_roster(c, name, cdate, plan=plan)
    ros.sort(key=lambda x: x["wait"])                                       # waitlist last, in line order
    n = Counter(x["status"] for x in ros)
    summary = " ".join(f'{st_badge(st)} <b>{n[st]}</b>' for st in STATUSES + ["Unconfirmed", "Waitlisted"] if n[st])
    q = urllib.parse.quote
    admitted = {r[0] for r in c.execute("SELECT person_id FROM seat_priority WHERE class_name=? AND class_date=?", (name, cdate))}
    hid = f'<input type="hidden" name="name" value="{h(name)}"><input type="hidden" name="date" value="{h(cdate)}">'
    rows = ""
    for x in ros:
        p = x["p"]
        if x["detected"]:
            cell = st_badge("Dropped") + f'<div class="mute">noticed missing from JotForm {h(x["detected"])}</div>'
        else:
            waiting = x["status"] == "Waitlisted"
            opts = ('<option selected disabled>Unconfirmed - mark result</option>' if x["status"] == "Unconfirmed" else '<option selected disabled>Waitlisted - change</option>' if waiting else "") + "".join(
                f'<option {"selected" if x["status"] == st else ""}>{st}</option>' for st in STATUSES if not (waiting and st == "Enrolled")) + ('<option value="__auto">Reset to automatic</option>' if x["manual"] else "")
            label = f'Waitlisted #{x["wait"]}' if waiting else None
            if not can("attend"): cell = st_badge(x["status"], label)
            else: cell = (f'<form class="stform" method="post" action="/class/status"><input type="hidden" name="pid" value="{p["id"]}">{hid}'
                    f'{st_badge(x["status"], label)} <select name="status" onchange="this.form.submit()">{opts}</select><noscript><button>Save</button></noscript></form>')
            if not can("edit"): pass
            elif waiting:
                cell += f'<form class="stform" method="post" action="/class/admit" style="margin-top:6px"><input type="hidden" name="pid" value="{p["id"]}">{hid}<input type="hidden" name="mode" value="on"><button class="ghost">Admit now</button></form>'
            elif p["id"] in admitted:
                cell += (f'<form class="stform" method="post" action="/class/admit" style="margin-top:6px"><input type="hidden" name="pid" value="{p["id"]}">{hid}<input type="hidden" name="mode" value="off">'
                         f'<span class="mute">admitted by staff</span> <button class="ghost">Undo</button></form>')
        rows += (f'<tr>{td(plink(p), p["name"])}{td(h(p["email"]) + '<div class="mute">' + h(p["phone"]) + '</div>', p["email"])}{td(member_cell(p), urank(p))}'
                 f'{td(card_cell(p["food_number"], p["food_expires"]), p["food_expires"])}{td(card_cell(p["mast_number"], p["mast_expires"]), p["mast_expires"])}{td(cell, x["status"])}</tr>')
    pending = [x for x in ros if x["status"] in ("Unconfirmed", "Attending") and not x["manual"]]
    bulk = (f'<form class="stform" method="post" action="/class/status" style="margin:0 0 12px"><input type="hidden" name="pid" value="all"><input type="hidden" name="name" value="{h(name)}">'
            f'<input type="hidden" name="date" value="{h(cdate)}"><input type="hidden" name="status" value="Completed"><button class="ghost">Mark all {len(pending)} not-yet-marked as Completed</button></form>') if pending and can("attend") else ""
    qs = urllib.parse.urlencode({"class": name, "cdate": cdate})
    cap = c.execute("SELECT seats FROM capacity WHERE class_name=? AND class_date=?", (name, cdate)).fetchone()
    default = int(get(c, "default_capacity", "0") or 0)
    line = plan[1].get((name, cdate))
    seatline = (f'<p><b>{line["taken"]}</b> of <b>{line["seats"]}</b> seats taken' + (f' - <b>{line["waiting"]}</b> on the waitlist' if line["waiting"] else "") + "</p>") if line else ""
    capform = ("" if not can("edit") else f'<form class="inline" method="post" action="/class/capacity">{hid}<label for="seats">Seats</label>'
               f'<input type="number" id="seats" name="seats" min="0" max="9999" value="{cap[0] if cap else ""}" placeholder="{default or "no limit"}"> <button class="ghost">Save</button>'
               f'<span class="mute">Blank = the default ({default or "no limit"}). 0 = no limit. Signups past the limit join a waitlist, first come first served.</span></form>')
    nts = c.execute("SELECT * FROM notes WHERE person_id=0 AND class_name=? AND class_date=? ORDER BY id DESC", (name, cdate)).fetchall()
    return (f'<h1>{h(name)} <span class="mute">{h(cdate or "no date")}</span></h1>{seatline}<p>{summary or "<span class=mute>Nobody yet</span>"}</p>{capform}'
            f'<p><a href="/classes">All classes</a> - <a href="/export.csv?{h(qs)}">Export roster CSV</a> - {f' - <a href="/audit?class={q(name)}&cdate={q(cdate)}">History</a>' if can("admin") else ""}</p>{bulk}'
            f'<div class="card scroll"><table class="sortable"><tr><th>Name</th><th>Contact</th><th>Union</th><th>Food Handler</th><th>MAST</th><th>Class status</th></tr>{rows}</table></div>'
            f'<p class="mute">Enrolled / Attending / Unconfirmed are set automatically from the class date. Mark Completed or No-show once the class is over; mark Dropped if someone leaves. '
            f'People who disappear from JotForm are marked Dropped for you. When a seat opens, the next person on the waitlist moves up and appears on the dashboard so you can tell them.</p>'
            + notes_card(nts, f'<input type="hidden" name="cname" value="{h(name)}"><input type="hidden" name="cdate" value="{h(cdate)}">', "Class notes", editable=can("attend")))

def view_reminders(c):
    g = lambda k: h(rget(c, k))
    sel = lambda k, opts: f'<select name="{k}">' + "".join(f'<option value="{v}" {"selected" if rget(c, k) == v else ""}>{t}</option>' for v, t in opts) + "</select>"
    secret = lambda k: (f'Saved (ends in {h(rget(c, k)[-3:])}). Leave blank to keep it.' if rget(c, k) else "Not set.")
    state = lambda ok, on, off: f'<span class="badge {"valid" if ok else "missing"}">{on if ok else off}</span>'
    due = due_reminders(c)
    sendable = [x for x in due if x["chans"]]
    rows = "".join(
        f'<tr><td>{plink(x["p"])}</td><td>{"Food Handler" if x["kind"] == "food" else "MAST"}</td><td>{h(x["exp"])} <span class="mute">({"expired " + str(-x["days"]) + "d ago" if x["days"] < 0 else str(x["days"]) + "d left"})</span></td>'
        f'<td>{" ".join(badge(ch.upper(), "valid") for ch in x["chans"]) if x["chans"] else badge("No contact info", "missing")}</td></tr>' for x in due[:200])
    hist = "".join(
        f'<tr><td style="white-space:nowrap">{h(r["ts"])}</td><td>{plink(r)}</td><td>{"Food Handler" if r["kind"] == "food" else "MAST"} {h(r["expires"])}</td><td>{h(r["channel"])}</td>'
        f'<td>{badge(r["status"].title(), {"sent": "valid", "failed": "expired"}.get(r["status"], "missing"))}</td><td class="detail">{h(r["to_addr"])} {h(r["error"])}</td></tr>'
        for r in c.execute("SELECT r.*, p.name name FROM reminders_sent r JOIN people p ON p.id=r.person_id ORDER BY r.id DESC LIMIT 60"))
    last = get(c, "rem_last_run")
    return (f'<h1>Reminders</h1>'
            f'<p>{state(rget(c, "rem_enabled") == "1", "Automatic reminders ON", "Automatic reminders OFF")} {state(email_ready(c), "Email ready", "Email not set up")} {state(sms_ready(c), "Texting ready", "Texting not set up")} '
            f'<span class="mute">{("Last run " + h(last) + ": " + h(get(c, "rem_last_result"))) if last else "Hasn\'t run yet."}</span></p>'
            f'<div class="card"><h2>1. Email</h2><p class="mute">Use your own mailbox. Gmail: server smtp.gmail.com, port 587, STARTTLS, and an <b>app password</b> (Google Account &rarr; Security &rarr; App passwords). Outlook/Office 365: smtp.office365.com, 587.</p>'
            f'<form method="post" action="/reminders/email"><div class="row"><label>Mail server</label><input name="smtp_host" value="{g("smtp_host")}" placeholder="smtp.gmail.com">'
            f'<label>Port</label><input name="smtp_port" value="{g("smtp_port")}"><label>Security</label>{sel("smtp_security", [("starttls", "STARTTLS (usually port 587)"), ("ssl", "SSL (usually port 465)"), ("none", "None (not recommended)")])}'
            f'<label>Username</label><input name="smtp_user" value="{g("smtp_user")}" autocomplete="off"><label>Password</label><div><input type="password" name="smtp_pass" autocomplete="new-password"><div class="mute">{secret("smtp_pass")}</div></div>'
            f'<label>Send from (address)</label><input name="smtp_from" value="{g("smtp_from")}" placeholder="office@yourunion.org"><label>Name shown to members</label><input name="rem_org" value="{g("rem_org")}">'
            f'<label>Replies go to (optional)</label><input name="rem_reply_to" value="{g("rem_reply_to")}"></div><p><button>Save email settings</button></p></form>'
            f'<form method="post" action="/reminders/test-email" class="inline"><input type="email" name="to" placeholder="send a test to..." required> <button class="ghost">Send test email</button></form></div>'
            f'<div class="card"><h2>2. Text messages <span class="mute">(optional)</span></h2><p class="mute">Texts go through a Twilio account (twilio.com - a phone number costs about $1/month plus about a cent per text). Copy the Account SID, Auth Token and your Twilio number from the Twilio console. '
            f'Only people marked <b>opted in to texts</b> on their profile are ever texted.</p>'
            f'<form method="post" action="/reminders/sms"><div class="row"><label>Account SID</label><input name="twilio_sid" value="{g("twilio_sid")}" autocomplete="off" placeholder="AC..."><label>Auth token</label><div><input type="password" name="twilio_token" autocomplete="new-password"><div class="mute">{secret("twilio_token")}</div></div>'
            f'<label>Your Twilio number</label><input name="twilio_from" value="{g("twilio_from")}" placeholder="+12535550100"></div><p><button>Save text settings</button></p></form>'
            f'<form method="post" action="/reminders/test-sms" class="inline"><input name="to" placeholder="send a test to (your cell)" required> <button class="ghost">Send test text</button></form></div>'
            f'<div class="card"><h2>3. When to remind</h2><form method="post" action="/reminders/rules"><div class="row">'
            f'<label>Automatic reminders</label><label><input type="checkbox" name="rem_enabled" {"checked" if rget(c, "rem_enabled") == "1" else ""}> Send them every day by themselves</label>'
            f'<label>Remind this many days before</label><input name="rem_days" value="{g("rem_days")}"><label>After it expires</label><label><input type="checkbox" name="rem_expired" {"checked" if rget(c, "rem_expired") == "1" else ""}> One "it expired" notice (within 30 days)</label>'
            f'<label>Send at or after</label><input type="number" name="rem_hour" min="0" max="23" value="{g("rem_hour")}" style="width:90px"><label>Who gets reminders</label>{sel("rem_scope", [("all", "Everyone with a card on file"), ("union", "Union members only")])}'
            f'<label>Staff summary email to</label><input name="rem_staff" value="{g("rem_staff")}" placeholder="you@union.org, boss@union.org"></div>'
            f'<p class="mute">Each card gets one message per window (for example 30, 14 and 7 days before). Someone whose card is already 5 days from expiring only gets the 7-day message. Renewing a card (new date) starts the cycle fresh. The staff summary lists who was contacted and anyone with <b>no email or texting consent</b> that you need to reach yourself.</p>'
            f'<p><button>Save rules</button></p></form></div>'
            f'<div class="card"><h2>4. Wording</h2><form method="post" action="/reminders/text"><p class="mute">You can use: {{first_name}} {{name}} {{card}} {{date}} {{days}} {{when}} {{when_short}} {{org}}</p>'
            f'<p><label class="mute">Email subject</label><br><input name="rem_subject" value="{g("rem_subject")}" style="width:100%"></p>'
            f'<p><label class="mute">Email body</label><br><textarea name="rem_body" rows="8" style="width:100%">{g("rem_body")}</textarea></p>'
            f'<p><label class="mute">Text message (keep it short)</label><br><textarea name="rem_sms" rows="3" style="width:100%">{g("rem_sms")}</textarea></p>'
            f'<p><label class="mute">Footer on every email</label><br><textarea name="rem_footer" rows="2" style="width:100%">{g("rem_footer")}</textarea></p>'
            f'<p><button>Save wording</button> <span class="mute">Preview below uses the real people, so you can check before anything is sent.</span></p></form></div>'
            f'<div class="card"><h2>5. Due today <span class="mute">({len(sendable)} ready to send, {len(due) - len(sendable)} not)</span></h2>'
            + (f'<div class="scroll"><table><tr><th>Person</th><th>Card</th><th>Expires</th><th>Will go by</th></tr>{rows}</table></div>' if due else '<p class="mute">Nothing is due right now.</p>')
            + (f'<form method="post" action="/reminders/run" onsubmit="return confirm(\'Send {len(sendable)} reminder(s) now? This cannot be undone.\')" style="margin-top:12px"><button>Send {len(sendable)} reminder(s) now</button></form>' if sendable else "")
            + f'</div><div class="card"><h2>Recent reminders</h2><div class="scroll"><table><tr><th>When</th><th>Person</th><th>Card</th><th>Via</th><th>Result</th><th>To / error</th></tr>'
            f'{hist or "<tr><td colspan=6 class=mute>None sent yet.</td></tr>"}</table></div></div>')

def login_page(msg="", nxt="/"):
    return (f'<!doctype html><html lang="en"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1"><title>Sign in - Union Dashboard</title><style>{CSS}'
            f'.login{{max-width:380px;margin:12vh auto}}.login input{{width:100%;margin-bottom:14px}}.login button{{width:100%}}</style></head><body><main class="login"><div class="card">'
            f'<h1 style="font-size:24px">Union Dashboard</h1>' + (f'<div class="warn">{h(msg)}</div>' if msg else "") +
            f'<form method="post" action="/login"><input type="hidden" name="next" value="{h(nxt)}"><label class="mute">Username</label><input name="username" autofocus autocomplete="username" required>'
            f'<label class="mute">Password</label><input type="password" name="password" autocomplete="current-password" required><button>Sign in</button></form>'
            f'<p class="mute" style="margin-bottom:0">Forgot your password? Ask an administrator to reset it.</p></div></main></body></html>')

def view_account(c):
    u = me()
    if u is None: return "<h1>Account</h1><p>Not signed in.</p>"
    force = '<div class="warn">Please choose a new password before you continue.</div>' if u["pw_state"] == 1 else ""
    return (f'<h1>Your account</h1>{force}<div class="card"><p><b>{h(u["username"])}</b> {badge(u["role"].title(), "active")}</p><p class="mute">{h(ROLES[u["role"]][1])}</p></div>'
            f'<div class="card"><h2>Change password</h2><form method="post" action="/account/password"><div class="row">'
            f'<label>Current password</label><input type="password" name="old" autocomplete="current-password" required>'
            f'<label>New password</label><input type="password" name="new" autocomplete="new-password" minlength="8" required>'
            f'<label>New password again</label><input type="password" name="again" autocomplete="new-password" minlength="8" required></div>'
            f'<p><button>Change password</button></p></form><p class="mute">At least 8 characters. Changing it signs you out everywhere else.</p></div>')

def view_users(c, secret=None):
    me_id = me()["id"] if me() else 0
    roles = lambda cur: "".join(f'<option value="{r}" {"selected" if r == cur else ""}>{r.title()}</option>' for r in ROLES)
    rows = ""
    for u in c.execute("SELECT * FROM users ORDER BY active DESC, username"):
        mine = u["id"] == me_id
        rows += (f'<tr><td><b>{h(u["username"])}</b>{" <span class=mute>(you)</span>" if mine else ""}<div class="mute">{h(u["display_name"])}</div></td>'
                 f'<td><form class="stform" method="post" action="/users/{u["id"]}/role"><select name="role" onchange="this.form.submit()">{roles(u["role"])}</select><noscript><button>Save</button></noscript></form></td>'
                 f'<td>{badge("Active", "valid") if u["active"] else badge("Disabled", "missing")}{" " + badge("Must change password", "expiring") if u["pw_state"] == 1 and u["active"] else ""}</td>'
                 f'<td class="mute">{h(u["last_login"] or "never")}</td><td style="white-space:nowrap">'
                 f'<form class="stform" style="display:inline" method="post" action="/users/{u["id"]}/reset" onsubmit="return confirm(\'Give {h(u["username"])} a new temporary password? Their old one stops working.\')"><button class="ghost">Reset password</button></form> '
                 + ("" if mine else f'<form class="stform" style="display:inline" method="post" action="/users/{u["id"]}/active"><input type="hidden" name="on" value="{0 if u["active"] else 1}"><button class="ghost">{"Disable" if u["active"] else "Enable"}</button></form>')
                 + '</td></tr>')
    secret_html = (f'<div class="card notice"><h2>Sign-in details for {h(secret[0])}</h2><p>Give them this username and temporary password. <b>It is shown only once.</b> They will be asked to choose their own at first sign-in.</p>'
                   f'<p style="font-size:20px"><code>{h(secret[0])}</code> &nbsp; <code>{h(secret[1])}</code></p></div>') if secret else ""
    legend = "".join(f'<li><b>{r.title()}</b> - {h(d)}</li>' for r, (_, d) in ROLES.items())
    return (f'<h1>Accounts</h1>{secret_html}<div class="card scroll"><table><tr><th>Person</th><th>Role</th><th>Status</th><th>Last sign-in</th><th></th></tr>{rows}</table></div>'
            f'<div class="card"><h2>Add someone</h2><form method="post" action="/users/add"><div class="row"><label>Username</label><input name="username" placeholder="jsmith" required pattern="[A-Za-z0-9][A-Za-z0-9._\\-]{{2,31}}">'
            f'<label>Name (optional)</label><input name="display_name"><label>Role</label><select name="role">{roles("staff")}</select>'
            f'<label>Temporary password</label><input name="password" placeholder="leave blank to make one up" autocomplete="off"></div><p><button>Create account</button></p></form></div>'
            f'<div class="card"><h2>What each role can do</h2><ul>{legend}</ul><p class="mute">Disabled accounts keep their history in the audit log but can no longer sign in.</p></div>')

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
            f'<div class="card" id="capacity"><h2>Class size limit</h2><p class="mute">The number of seats every class gets unless you set one on its own page. Once a class is full, new signups go on a waitlist in the order they signed up, and move up automatically when someone drops. 0 means no limit.</p>'
            f'<form method="post" action="/settings/capacity" class="inline"><input type="number" name="seats" min="0" max="9999" value="{int(get(c, "default_capacity", "0") or 0)}"> <button>Save</button></form></div>'
            f'<div class="card" id="password"><h2>People and passwords</h2><p><a href="/users">Accounts</a> - add staff, instructors and viewers, reset passwords. <a href="/account">Change my password</a>.</p>'
            f'<p class="mute">The app listens on this computer only unless you start it with HOST=0.0.0.0.</p></div>'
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
def needed_cap(method, path, q, form):
    """Which permission a request needs. Anything not listed is administrator-only."""
    if method == "GET":
        if path == "/": return None                               # the route sends instructors on to their classes
        if path == "/people" or re.fullmatch(r"/person/\d+", path): return "view"
        if path in ("/classes", "/class"): return "classes"
        if path == "/export.csv": return "classes" if q.get("class") else "view"
        if path == "/account": return None
        return "admin"
    if path in ("/account/password", "/logout"): return None
    if path == "/class/status": return "attend"
    if path == "/note/add": return "edit" if (form.get("pid") or [""])[0].isdigit() else "attend"
    if path in ("/class/capacity", "/class/admit", "/alerts/dismiss", "/sync", "/note/delete") or re.fullmatch(r"/person/\d+(/(mast|food)-check)?", path): return "edit"
    return "admin"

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

    def identify(self, c):
        """-> (user or None, locked out?). Basic auth (scripts) or the browser's session cookie."""
        a = self.headers.get("Authorization", "")
        if a.startswith("Basic "):
            try:
                user, _, pw = base64.b64decode(a[6:]).decode().partition(":")
            except Exception: return None, False
            return authenticate(c, user, pw, self.client_address[0])
        m = re.search(r"(?:^|;\s*)session=([\w-]+)", self.headers.get("Cookie", ""))
        return (session_user(c, m[1]) if m else None), False

    def cookie(self, tok, age):
        return {"Set-Cookie": f"session={tok}; Path=/; HttpOnly; SameSite=Strict; Max-Age={age}"}

    def do_GET(self): self.dispatch("GET")
    def do_POST(self): self.dispatch("POST")

    def dispatch(self, method):
        c = db()
        CTX.user = None
        try:
            u = urllib.parse.urlparse(self.path)
            q = {k: v[0] for k, v in urllib.parse.parse_qs(u.query, keep_blank_values=True).items()}
            body, form = "", {}
            if method == "POST":
                origin = self.headers.get("Origin")
                if origin and urllib.parse.urlparse(origin).netloc != self.headers.get("Host"):
                    return self.send("Cross-site request blocked", 403)
                n = int(self.headers.get("Content-Length") or 0)
                if n > 50_000_000: return self.send("Too large", 413)
                self.raw = self.rfile.read(n)
                body = self.raw.decode("utf-8-sig", "replace")
                if u.path not in ("/import", "/import/roster"): form = urllib.parse.parse_qs(body, keep_blank_values=True)
            path = urllib.parse.unquote(u.path)
            if path == "/login": return self.login(c, method, q, form)
            user, locked = self.identify(c)
            if locked: return self.send("Too many wrong passwords. Wait a few minutes and try again.", 429, extra={"Retry-After": str(LOCK_SECONDS)})
            if user is None:
                if self.headers.get("Authorization"): return self.send("Login required", 401, extra={"WWW-Authenticate": 'Basic realm="Union Dashboard"'})
                return self.go("/login?next=" + urllib.parse.quote(self.path)) if method == "GET" else self.send("Login required", 401)
            CTX.user = user
            if path == "/logout" and method == "POST":
                m = re.search(r"session=([\w-]+)", self.headers.get("Cookie", ""))
                if m: c.execute("DELETE FROM sessions WHERE token_hash=?", (hashlib.sha256(m[1].encode()).hexdigest(),)); c.commit()
                self.send_response(303); self.send_header("Location", "/login"); self.send_header("Content-Length", "0")
                for k, v in self.cookie("", 0).items(): self.send_header(k, v)
                return self.end_headers()
            if user["pw_state"] == 1 and path not in ("/account", "/account/password"):
                return self.go("/account", "Please choose your own password first.")
            self.route(c, method, path, q, form, body)
        except ApiError as e:
            self.go("/reminders" if self.path.startswith("/reminders") else "/settings", str(e))
        except Exception as e:
            self.send(layout("Error", f"<h1>Something went wrong</h1><p>{h(type(e).__name__)}: {h(str(e))}</p><p><a href='/'>Back</a></p>"), 500)
        finally:
            CTX.user = None
            c.close()

    def login(self, c, method, q, form):
        nxt = (form.get("next") or q.get("next") or ["/"])[0] if method == "POST" else q.get("next", "/")
        if not nxt.startswith("/") or nxt.startswith("//") or nxt.startswith("/login"): nxt = "/"
        if method == "GET": return self.send(login_page("", nxt))
        name, pw = (form.get("username") or [""])[0].strip(), (form.get("password") or [""])[0]
        user, locked = authenticate(c, name, pw, self.client_address[0])
        if locked: return self.send(login_page("Too many wrong passwords. Wait a few minutes and try again.", nxt), 429)
        if user is None:
            log(c, "Sign-in failed", f"username \"{name[:40]}\"", actor="(not signed in)"); c.commit()
            return self.send(login_page("That username or password isn't right.", nxt), 401)
        tok = new_session(c, user["id"]); log(c, "Signed in", "", actor=user["username"]); c.commit()
        self.send_response(303); self.send_header("Location", "/account" if user["pw_state"] == 1 else nxt); self.send_header("Content-Length", "0")
        for k, v in self.cookie(tok, SESSION_DAYS * 86400).items(): self.send_header(k, v)
        self.end_headers()

    def deny(self):
        u = me()
        self.send(layout("Not allowed", f"<h1>Not allowed</h1><p>Your account ({h(u['username'])}, {h(u['role'])}) can't do that. Ask an administrator if you need more access.</p><p><a href='/'>Back</a></p>"), 403)

    def route(self, c, method, path, q, form, body):
        f1 = lambda k, d="": (form.get(k) or [d])[0].strip()
        page = lambda title, b, active="": self.send(layout(title, b, active, q.get("msg", ""), me()["pw_state"] == 2, c.execute("SELECT COUNT(*) FROM alerts WHERE dismissed=0").fetchone()[0] if can("view") else 0))
        need = needed_cap(method, path, q, form)
        if need and not can(need): return self.deny()
        if method == "GET":
            if path == "/" and not can("view"): return self.go("/classes")
            if path == "/account": return page("Account", view_account(c), "")
            if path == "/users": return page("Accounts", view_users(c), "s")
            if path == "/": return page("Dashboard", view_dashboard(c), "d")
            if path == "/people": return page("People", view_people(c, q), "p")
            if path == "/classes": return page("Classes", view_classes(c), "c")
            if path == "/class": return page("Class", view_class(c, q.get("name", ""), q.get("date", "")), "c")
            if path == "/settings": return page("Settings", view_settings(c), "s")
            if path == "/reminders": return page("Reminders", view_reminders(c), "r")
            if path == "/audit": return page("Audit log", view_audit(c, q), "a")
            if path == "/audit.csv":
                w, a = audit_where(q); out = io.StringIO(); wr = csv.writer(out)
                wr.writerow(["When", "Who", "What", "Person", "Class", "Class date", "Details"])
                for r in c.execute(f"SELECT * FROM audit {w} ORDER BY id DESC LIMIT 100000", a): wr.writerow([r["ts"], r["actor"], r["action"], r["person_name"], r["class_name"], r["class_date"], r["detail"]])
                return self.send(out.getvalue(), ctype="text/csv; charset=utf-8", extra={"Content-Disposition": 'attachment; filename="audit-log.csv"'})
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
                roster = {x["p"]["id"]: x["status"] for x in class_roster(c, q["class"], q["cdate"])} if q.get("class") and q.get("cdate") is not None and q["cdate"] != "__any" else None
                w.writerow(["Name", "Email", "Phone", "Preferred language", "Union member", "Union local/#", "Membership status", "Food card #", "Food expires", "Food status", "MAST card #", "MAST expires", "MAST status"] + (["Class status"] if roster is not None else []))
                qq = dict(q)
                if "class" in qq and "cdate" not in qq: qq["cdate"] = "__any"
                for p in query_people(c, qq):
                    w.writerow([p["name"], p["email"], p["phone"], p["language"], "Yes" if p["union_member"] else "No", p["union_local"], p["member_status"] if p["union_member"] else "",
                                p["food_number"], p["food_expires"], card_status(p["food_expires"]), p["mast_number"], p["mast_expires"], card_status(p["mast_expires"])] + ([roster.get(p["id"], "")] if roster is not None else []))
                return self.send(out.getvalue(), ctype="text/csv; charset=utf-8", extra={"Content-Disposition": 'attachment; filename="people.csv"'})
            return self.send("Not found", 404)

        # ---- POST
        if path == "/sync":
            n, notes = sync_all(c)
            return self.go("/", f"Synced {len(notes)} form(s), {n} submission(s)." if notes else "No forms are selected yet - choose some in Settings.")
        if path == "/settings/key":
            key = f1("api_key")
            if key: put(c, "api_key", key); log(c, "JotForm key saved", "key replaced (not shown here)")
            put(c, "region", "eu" if f1("region") == "eu" else "us"); c.commit()
            n = refresh_forms(c)
            return self.go("/settings", f"Connected. Found {n} form(s) - tick the ones to track.")
        if path == "/settings/forms":
            ids = set(form.get("enable", []))
            c.execute("UPDATE forms SET enabled=0 WHERE id NOT LIKE 'csv:%' AND id NOT LIKE 'roster:%'")
            for i in ids: c.execute("UPDATE forms SET enabled=1 WHERE id=?", (i,))
            log(c, "Forms chosen", f"{len(ids)} form(s) selected for sync")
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
                done = [x["p"]["id"] for x in class_roster(c, name, cdate) if not x["manual"] and not x["detected"] and x["status"] in ("Unconfirmed", "Attending")] if status in STATUSES else []
                for pid_ in done: set_status(c, pid_, name, cdate, status, quiet=True)
                if done: log(c, "Attendance (bulk)", f"{len(done)} people marked {status}", None, name, cdate)
                refresh_seats(c); c.commit()
            elif f1("pid").isdigit(): set_status(c, int(f1("pid")), name, cdate, status)
            return self.go(f"/class?name={urllib.parse.quote(name)}&date={urllib.parse.quote(cdate)}")
        if path == "/class/capacity":
            name, cdate = f1("name"), f1("date")
            old = c.execute("SELECT seats FROM capacity WHERE class_name=? AND class_date=?", (name, cdate)).fetchone()
            if f1("seats").isdigit():
                c.execute("INSERT INTO capacity(class_name,class_date,seats) VALUES(?,?,?) ON CONFLICT(class_name,class_date) DO UPDATE SET seats=excluded.seats", (name, cdate, int(f1("seats"))))
                new = f1("seats")
            else:
                c.execute("DELETE FROM capacity WHERE class_name=? AND class_date=?", (name, cdate)); new = "default"
            log(c, "Seat limit", f"{old[0] if old else 'default'} \u2192 {new}", None, name, cdate)
            refresh_seats(c); c.commit()
            return self.go(f"/class?name={urllib.parse.quote(name)}&date={urllib.parse.quote(cdate)}", "Seat limit saved.")
        if path == "/class/admit":
            name, cdate, on = f1("name"), f1("date"), f1("mode") == "on"
            if f1("pid").isdigit():
                pid_ = int(f1("pid"))
                if on:
                    c.execute("INSERT OR IGNORE INTO seat_priority(person_id,class_name,class_date) VALUES(?,?,?)", (pid_, name, cdate))
                    c.execute("UPDATE seat_state SET waitlisted=0 WHERE person_id=? AND class_name=? AND class_date=?", (pid_, name, cdate))   # staff did this - no "tell them" alert
                else:
                    c.execute("DELETE FROM seat_priority WHERE person_id=? AND class_name=? AND class_date=?", (pid_, name, cdate))
                log(c, "Admitted from waitlist" if on else "Admit undone", "seat given by staff, ahead of the line" if on else "back in line by signup time", pid_, name, cdate)
                refresh_seats(c); c.commit()
            return self.go(f"/class?name={urllib.parse.quote(name)}&date={urllib.parse.quote(cdate)}")
        if path == "/settings/capacity":
            old = get(c, "default_capacity", "0"); new = str(int(f1("seats"))) if f1("seats").isdigit() else "0"
            put(c, "default_capacity", new); log(c, "Default seat limit", f"{old} \u2192 {new}"); refresh_seats(c); c.commit()
            return self.go("/settings", "Default class size saved." if new != "0" else "Classes now have no seat limit by default.")
        if path == "/note/add":
            body_ = form.get("body", [""])[0].strip()
            pid_ = int(f1("pid")) if f1("pid").isdigit() else 0
            cn, cd = (f1("cname"), f1("cdate")) if not pid_ else ("", "")
            back = f"/person/{pid_}" if pid_ else f"/class?name={urllib.parse.quote(cn)}&date={urllib.parse.quote(cd)}"
            if not body_ or (not pid_ and not cn): return self.go(back, "Type something first.")
            c.execute("INSERT INTO notes(person_id,class_name,class_date,ts,author,body) VALUES(?,?,?,?,?,?)", (pid_, cn, cd, now_str(), me()["username"] if me() else "admin", body_))
            log(c, "Note added", body_[:300], pid_ or None, cn, cd); c.commit()
            return self.go(back, "Note added.")
        if path == "/note/delete":
            n_ = c.execute("SELECT * FROM notes WHERE id=?", (int(f1("id")) if f1("id").isdigit() else -1,)).fetchone()
            if not n_: return self.go("/", "That note is already gone.")
            c.execute("DELETE FROM notes WHERE id=?", (n_["id"],))
            log(c, "Note deleted", f"was: {n_['body'][:300]}", n_["person_id"] or None, n_["class_name"], n_["class_date"]); c.commit()
            return self.go(f"/person/{n_['person_id']}" if n_["person_id"] else f"/class?name={urllib.parse.quote(n_['class_name'])}&date={urllib.parse.quote(n_['class_date'])}", "Note deleted.")
        if path.startswith("/reminders/"):
            act = path.split("/")[2]
            keys = {"email": ("smtp_host", "smtp_port", "smtp_security", "smtp_user", "smtp_from", "rem_org", "rem_reply_to"),
                    "sms": ("twilio_sid", "twilio_from"), "text": ("rem_subject", "rem_body", "rem_sms", "rem_footer")}
            secrets_ = {"email": ("smtp_pass",), "sms": ("twilio_token",)}
            if act in keys:
                for k in keys[act]:
                    v = form.get(k, [""])[0].strip()
                    if k == "smtp_port" and not v.isdigit(): v = "587"
                    if k == "smtp_security" and v not in ("starttls", "ssl", "none"): v = "starttls"
                    if k == "twilio_from" and v: v = norm_phone(v) or v
                    put(c, k, v)
                for k in secrets_.get(act, ()):
                    if f1(k): put(c, k, f1(k))
                log(c, "Reminder settings", {"email": "email connection", "sms": "text connection", "text": "message wording"}[act] + " saved"); c.commit()
                return self.go("/reminders", "Saved.")
            if act == "rules":
                days = parse_days(f1("rem_days")) or parse_days(REM_DEFAULTS["rem_days"])
                put(c, "rem_enabled", "1" if "rem_enabled" in form else "0"); put(c, "rem_expired", "1" if "rem_expired" in form else "0")
                put(c, "rem_days", ", ".join(map(str, reversed(days)))); put(c, "rem_hour", str(min(23, int(f1("rem_hour")))) if f1("rem_hour").isdigit() else "8")
                put(c, "rem_scope", "union" if f1("rem_scope") == "union" else "all"); put(c, "rem_staff", f1("rem_staff"))
                log(c, "Reminder settings", f"automatic {'ON' if 'rem_enabled' in form else 'OFF'}; days before: {', '.join(map(str, days))}"); c.commit()
                return self.go("/reminders", "Saved." + ("" if "rem_enabled" not in form or (email_ready(c) or sms_ready(c)) else " Automatic reminders are on, but email or texting still needs setting up."))
            if act == "test-email":
                send_email(c, f1("to"), "Test from Union Dashboard", "If you can read this, email reminders are working.\n\n" + rget(c, "rem_org"))
                log(c, "Test email sent", f1("to")); c.commit(); return self.go("/reminders", f"Test email sent to {f1('to')}.")
            if act == "test-sms":
                send_sms(c, f1("to"), f"{rget(c, 'rem_org')}: test message - texting reminders are working.")
                log(c, "Test text sent", f1("to")); c.commit(); return self.go("/reminders", f"Test text sent to {f1('to')}.")
            if act == "run":
                r = run_reminders(c)
                return self.go("/reminders", "Done: " + r["summary"] + ".")
            return self.send("Not found", 404)
        if path == "/alerts/dismiss":
            if f1("id") == "all" and f1("kind") in ("drop", "promoted"): c.execute("UPDATE alerts SET dismissed=1 WHERE kind=?", (f1("kind"),))
            elif f1("id") == "all": c.execute("UPDATE alerts SET dismissed=1")
            elif f1("id").isdigit(): c.execute("UPDATE alerts SET dismissed=1 WHERE id=?", (int(f1("id")),))
            c.commit(); return self.go("/")
        if path == "/import/roster":
            src = re.sub(r"[^\w .-]", "", q.get("source", "")).strip() or "Union roster"
            n, new = import_roster(c, src, self.raw)
            return self.go("/people?union=yes", f"Roster read: {n} member(s) - {new} new, {n - new} matched people already here.")
        if path == "/account/password":
            u = me(); old, new, again = (form.get("old") or [""])[0], (form.get("new") or [""])[0], (form.get("again") or [""])[0]
            if not verify_pw(u["pw_hash"], old): return self.go("/account", "Your current password isn't right.")
            if len(new) < 8: return self.go("/account", "The new password must be at least 8 characters.")
            if new != again: return self.go("/account", "The two new passwords don't match.")
            if new == old or new.lower() in (DEFAULT_PASS, u["username"].lower()): return self.go("/account", "Pick something different and harder to guess.")
            c.execute("UPDATE users SET pw_hash=?, pw_state=0 WHERE id=?", (hash_pw(new), u["id"]))
            c.execute("DELETE FROM sessions WHERE user_id=?", (u["id"],))      # signs out every browser...
            log(c, "Password changed", "own password"); tok = new_session(c, u["id"]); c.commit()      # ...then this one gets a fresh session
            self.send_response(303); self.send_header("Location", "/account?msg=" + urllib.parse.quote("Password changed.")); self.send_header("Content-Length", "0")
            for k, v in self.cookie(tok, SESSION_DAYS * 86400).items(): self.send_header(k, v)
            return self.end_headers()
        if path == "/users/add":
            name, role = f1("username").lower(), f1("role")
            if not valid_username(name): return self.go("/users", "Usernames are 3-32 letters, numbers, dots, dashes or underscores.")
            if role not in ROLES: return self.go("/users", "Pick a role.")
            if c.execute("SELECT 1 FROM users WHERE username=?", (name,)).fetchone(): return self.go("/users", f"There is already an account called {name}.")
            pw = (form.get("password") or [""])[0] or temp_password()
            if len(pw) < 8: return self.go("/users", "The temporary password must be at least 8 characters.")
            c.execute("INSERT INTO users(username,display_name,pw_hash,role,pw_state,created) VALUES(?,?,?,?,1,?)", (name, f1("display_name"), hash_pw(pw), role, now_str()))
            log(c, "Account created", f"{name} as {role}"); c.commit()
            return self.send(layout("Accounts", view_users(c, (name, pw)), "s"))
        m = re.fullmatch(r"/users/(\d+)/(role|reset|active)", path)
        if m:
            u = c.execute("SELECT * FROM users WHERE id=?", (int(m[1]),)).fetchone()
            if not u: return self.go("/users", "No such account.")
            if m[2] == "role":
                role = f1("role")
                if role not in ROLES: return self.go("/users", "Pick a role.")
                if u["role"] == "admin" and role != "admin" and u["active"] and active_admins(c) <= 1: return self.go("/users", "There must always be at least one active administrator.")
                c.execute("UPDATE users SET role=? WHERE id=?", (role, u["id"])); log(c, "Role changed", f"{u['username']}: {u['role']} \u2192 {role}"); c.commit()
                return self.go("/users", f"{u['username']} is now {role}.")
            if m[2] == "reset":
                pw = temp_password()
                c.execute("UPDATE users SET pw_hash=?, pw_state=1 WHERE id=?", (hash_pw(pw), u["id"])); c.execute("DELETE FROM sessions WHERE user_id=?", (u["id"],))
                log(c, "Password reset", u["username"]); c.commit()
                return self.send(layout("Accounts", view_users(c, (u["username"], pw)), "s"))
            on = f1("on") == "1"
            if u["id"] == me()["id"]: return self.go("/users", "You can't disable your own account.")
            if not on and u["role"] == "admin" and u["active"] and active_admins(c) <= 1: return self.go("/users", "There must always be at least one active administrator.")
            c.execute("UPDATE users SET active=? WHERE id=?", (1 if on else 0, u["id"]))
            if not on: c.execute("DELETE FROM sessions WHERE user_id=?", (u["id"],))
            log(c, "Account enabled" if on else "Account disabled", u["username"]); c.commit()
            return self.go("/users", f"{u['username']} {'can sign in again' if on else 'can no longer sign in'}.")
        if path == "/settings/sample":
            n = load_demo(c); log(c, "Demo data loaded", f"{n} people"); c.commit()
            return self.go("/", f"Loaded {n} demo people (union roster + class signups). Erase them any time in Settings.")
        if path == "/settings/reset":
            had = c.execute("SELECT COUNT(*) FROM people").fetchone()[0]
            for t in ("signups", "sources", "alerts", "catalog", "attendance", "people", "forms", "notes", "seat_state", "seat_priority"): c.execute(f"DELETE FROM {t}")
            log(c, "All data erased", f"{had} people removed; the audit log and seat limits are kept")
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
                log(c, "Person deleted", "profile, signups and notes removed", pid)
                for t in ("notes", "seat_state", "seat_priority"): c.execute(f"DELETE FROM {t} WHERE person_id=?", (pid,))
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
            prefs = {k: (1 if f1(k) == "1" else 0) for k in ("email_optout", "sms_optin") if k in form and (1 if f1(k) == "1" else 0) != (p[k] or 0)}
            if prefs:
                log(c, "Reminder preference", "; ".join(f"{'Email reminders' if k == 'email_optout' else 'Text reminders'}: {('never email' if v else 'OK') if k == 'email_optout' else ('agreed to texts' if v else 'no texts')}" for k, v in prefs.items()), pid)
                sets.update(prefs)
            released = set(json.loads(p["overrides"] or "[]")) & set(form.get("unlock", []))
            if {k: v for k, v in sets.items() if k in PFIELDS}: log(c, "Edited person", change_text(p, {k: v for k, v in sets.items() if k in PFIELDS}), pid)
            if released: log(c, "Unlocked fields", "forms may update again: " + ", ".join(sorted(released)), pid)
            sets["overrides"] = json.dumps(sorted(locked))
            c.execute(f"UPDATE people SET {','.join(k + '=?' for k in sets)} WHERE id=?", list(sets.values()) + [pid]); c.commit()
            return self.go(f"/person/{pid}", "Saved.")
        m = re.fullmatch(r"/form/(.+)", path)
        if m:
            fid = m[1]
            mp = {k: f1(k) for k, _ in FIELDS if f1(k)}
            c.execute("UPDATE forms SET mapping=?, class_from_title=? WHERE id=?", (json.dumps(mp), 1 if "cft" in form else 0, fid))
            log(c, "Field matching changed", fid); c.commit()
            if fid.startswith(("csv:", "roster:")): return self.go("/settings", "Saved. Re-upload the file to apply the new matching.")
            n = sync_form(c, fid)
            return self.go("/settings", f"Saved and re-synced ({n} submissions).")
        self.send("Not found", 404)

def main():
    init_db()
    threading.Thread(target=reminder_loop, daemon=True).start()
    srv = ThreadingHTTPServer((HOST, PORT), Handler)
    print(f"Union Dashboard on http://{'localhost' if HOST == '127.0.0.1' else HOST}:{PORT}   login: admin / {DEFAULT_PASS} (change in Settings)")
    try: srv.serve_forever()
    except KeyboardInterrupt: pass

if __name__ == "__main__":
    main()
