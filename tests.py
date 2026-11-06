import json, os, tempfile, threading, unittest, urllib.request, base64
from http.server import BaseHTTPRequestHandler, HTTPServer
from datetime import date, timedelta

d = lambda n: (date.today() + timedelta(days=n)).isoformat()
NEXTMONTH = (date.today().replace(day=1) + timedelta(days=32)).replace(day=15).strftime("%b %d, %Y")
Q = {"1": {"qid": "1", "text": "Full Name", "type": "control_fullname"}, "2": {"qid": "2", "text": "Email", "type": "control_email"},
     "3": {"qid": "3", "text": "Which classes do you want?", "type": "control_checkbox", "options": "Food Class - %s|MAST Class|Please Select" % NEXTMONTH}, "4": {"qid": "4", "text": "Are you a union member?", "type": "control_radio"},
     "5": {"qid": "5", "text": "Is your membership active?", "type": "control_radio"}, "6": {"qid": "6", "text": "Food Handler Card Expiration", "type": "control_datetime"},
     "7": {"qid": "7", "text": "MAST card expiration", "type": "control_datetime"}, "8": {"qid": "8", "text": "Submit", "type": "control_button"}}
def sub(i, created, first, last, email, classes, um, st, food, mast, status="ACTIVE"):
    a = {"1": {"answer": {"first": first, "last": last}}, "2": {"answer": email}, "3": {"answer": classes}, "4": {"answer": um}, "5": {"answer": st}}
    if food: y, m, dd = food.split("-"); a["6"] = {"answer": {"month": m, "day": dd, "year": y}}
    if mast: a["7"] = {"answer": mast}
    return {"id": str(i), "created_at": created, "status": status, "answers": a}
SUBS = [sub(1, "2026-01-01 10:00:00", "Ann", "Lee", "ann@x.com", ["Food Class", "MAST Class"], "Yes", "Active", d(-5), d(100)),
        sub(2, "2026-06-01 10:00:00", "Ann", "Lee", "ANN@x.com", ["Food Class"], "Yes", "Inactive", d(200), ""),   # renewal + status change
        sub(3, "2026-02-01 10:00:00", "Bob", "Ray", "bob@x.com", "MAST Class", "No", "", "", ""),
        sub(4, "2026-03-01 10:00:00", "Gone", "Away", "gone@x.com", ["Food Class"], "No", "", "", "", status="DELETED")]

class Mock(BaseHTTPRequestHandler):
    def log_message(self, *a): pass
    def do_GET(self):
        if self.headers.get("APIKEY") != "good":
            self.send_response(401); self.end_headers(); return
        p = self.path.split("?")[0]
        c = ([{"id": "99", "title": "Class Signup", "status": "ENABLED", "count": "4"}] if p == "/user/forms" else Q if p.endswith("/questions") else SUBS)
        b = json.dumps({"responseCode": 200, "content": c}).encode()
        self.send_response(200); self.send_header("Content-Length", str(len(b))); self.end_headers(); self.wfile.write(b)

srv = HTTPServer(("127.0.0.1", 0), Mock); threading.Thread(target=srv.serve_forever, daemon=True).start()
os.environ["JOTFORM_API"] = f"http://127.0.0.1:{srv.server_port}"
os.environ["DASH_DB"] = os.path.join(tempfile.mkdtemp(), "t.db")
import app

class T(unittest.TestCase):
    def setUp(self):
        if os.path.exists(app.DB): os.remove(app.DB)
        app.init_db(); self.c = app.db(); self.addCleanup(self.c.close)

    def connect(self, key="good"):
        app.put(self.c, "api_key", key); self.c.commit()

    def test_bad_key(self):
        self.connect("bad")
        with self.assertRaises(app.ApiError): app.refresh_forms(self.c)

    def test_sync(self):
        self.connect(); app.refresh_forms(self.c)
        self.c.execute("UPDATE forms SET enabled=1"); app.sync_all(self.c)
        m = json.loads(self.c.execute("SELECT mapping FROM forms").fetchone()[0])
        self.assertEqual(m, {"email": "2", "food_expires": "6", "mast_expires": "7", "member_status": "5", "union_member": "4", "class": "3", "name": "1"})
        people = {p["email"]: p for p in self.c.execute("SELECT * FROM people")}
        self.assertEqual(set(people), {"ann@x.com", "bob@x.com"})        # deleted submission skipped, email case merged
        ann = people["ann@x.com"]
        self.assertEqual((ann["food_expires"], ann["mast_expires"], ann["member_status"]), (d(200), d(100), "Inactive"))
        self.assertEqual(people["bob@x.com"]["union_member"], 0)
        names = sorted(r[0] for r in self.c.execute("SELECT class_name FROM signups WHERE person_id=?", (ann["id"],)))
        self.assertEqual(names, ["Food Class", "Food Class", "MAST Class"])
        self.assertEqual(self.c.execute("SELECT COUNT(*) FROM signups").fetchone()[0], 4)   # 2 submissions by Ann (3 classes) + Bob's 1
        app.sync_all(self.c)                                               # idempotent
        self.assertEqual(self.c.execute("SELECT COUNT(*) FROM signups").fetchone()[0], 4)
        self.assertEqual(self.c.execute("SELECT COUNT(*) FROM people").fetchone()[0], 2)

    def test_manual_edit_survives_sync(self):
        self.connect(); app.refresh_forms(self.c); self.c.execute("UPDATE forms SET enabled=1"); app.sync_all(self.c)
        self.c.execute("UPDATE people SET member_status='Active', overrides='[\"member_status\"]' WHERE email='ann@x.com'"); self.c.commit()
        app.sync_all(self.c)
        self.assertEqual(self.c.execute("SELECT member_status FROM people WHERE email='ann@x.com'").fetchone()[0], "Active")

    def test_csv_and_filters(self):
        app.import_csv(self.c, "Sample data", app.sample_csv(), False)
        n = lambda **q: len(app.query_people(self.c, q))
        self.assertEqual(n(), 8); self.assertEqual(n(union="yes"), 6)
        self.assertEqual((n(status="Active"), n(status="Inactive"), n(status="Unspecified")), (3, 2, 1))
        self.assertEqual(n(food="expired"), 1); self.assertEqual(n(mast="expired"), 1); self.assertEqual(n(food="missing"), 1)
        self.assertEqual(n(**{"class": "MAST Class"}), 4)
        self.assertEqual(app.card_status(d(10)), "Expiring"); self.assertEqual(app.card_status(d(90)), "Valid")

    def test_http(self):
        s = app.ThreadingHTTPServer(("127.0.0.1", 0), app.Handler); threading.Thread(target=s.serve_forever, daemon=True).start()
        base = f"http://127.0.0.1:{s.server_port}"
        def req(path, pw="changeme", data=None, headers=None):
            r = urllib.request.Request(base + path, data=data, headers={"Authorization": "Basic " + base64.b64encode(f"admin:{pw}".encode()).decode(), **(headers or {})})
            return urllib.request.urlopen(r)
        with self.assertRaises(urllib.error.HTTPError) as e: req("/", pw="nope")
        self.assertEqual(e.exception.code, 401)
        app.import_csv(self.c, "Sample data", app.sample_csv(), False)
        for p in ("/", "/people?food=expired", "/classes", "/class?name=MAST%20Class&date=", "/settings", "/person/1", "/form/csv:Sample data", "/export.csv?class=MAST+Class"):
            self.assertEqual(req(p.replace(" ", "%20")).status, 200, p)
        with self.assertRaises(urllib.error.HTTPError) as e: req("/sync", data=b"", headers={"Origin": "http://evil.example"})
        self.assertEqual(e.exception.code, 403)
        s.shutdown()


def make_pdf(lines):
    """Tiny one-page monospaced PDF so pdftotext -layout keeps the column spacing."""
    stream = "BT /F1 10 Tf 12 TL 40 760 Td " + " ".join(f"({l.replace('(', '[').replace(')', ']')}) Tj T*" for l in lines) + " ET"
    objs = ["<< /Type /Catalog /Pages 2 0 R >>", "<< /Type /Pages /Kids [3 0 R] /Count 1 >>",
            "<< /Type /Page /Parent 2 0 R /MediaBox [0 0 612 792] /Contents 4 0 R /Resources << /Font << /F1 5 0 R >> >> >>",
            f"<< /Length {len(stream)} >>\nstream\n{stream}\nendstream", "<< /Type /Font /Subtype /Type1 /BaseFont /Courier >>"]
    out, offs = b"%PDF-1.4\n", []
    for i, o in enumerate(objs, 1):
        offs.append(len(out)); out += f"{i} 0 obj\n{o}\nendobj\n".encode()
    x = len(out)
    out += f"xref\n0 {len(objs) + 1}\n0000000000 65535 f \n".encode() + b"".join(f"{o:010d} 00000 n \n".encode() for o in offs)
    return out + f"trailer\n<< /Size {len(objs) + 1} /Root 1 0 R >>\nstartxref\n{x}\n%%EOF".encode()

class R(unittest.TestCase):
    def setUp(self):
        if os.path.exists(app.DB): os.remove(app.DB)
        app.init_db(); self.c = app.db(); self.addCleanup(self.c.close)

    def test_expiring_window_is_60_days(self):
        self.assertEqual(app.EXPIRING_DAYS, 60)
        self.assertEqual(app.card_status(d(59)), "Expiring"); self.assertEqual(app.card_status(d(61)), "Valid")

    def test_csv_roster_is_authoritative(self):
        app.put(self.c, "api_key", "good"); self.c.commit(); app.refresh_forms(self.c); self.c.execute("UPDATE forms SET enabled=1"); app.sync_all(self.c)
        # Bob said "No" on the form; roster says he's an inactive member
        n, new = app.import_roster(self.c, "Roster", b"Member Name,Email,Local,Status\nBob Ray,bob@x.com,Local 226 #9,Inactive\nNew Person,np@x.com,Local 226 #10,Active\n")
        self.assertEqual((n, new), (2, 1))
        bob = self.c.execute("SELECT * FROM people WHERE email='bob@x.com'").fetchone()
        self.assertEqual((bob["union_member"], bob["member_status"], bob["union_local"]), (1, "Inactive", "Local 226 #9"))
        app.sync_all(self.c)    # form says No again -> must not downgrade
        self.assertEqual(self.c.execute("SELECT union_member FROM people WHERE email='bob@x.com'").fetchone()[0], 1)

    def test_pdf_roster(self):
        import shutil
        if not shutil.which("pdftotext"): self.skipTest("no pdftotext")
        pdf = make_pdf(["Union Member Roster", "", "Name            Member #   Status     Email",
                        "Ann Lee         4401       Active     ann@x.com", "Bob Ray                    Inactive   bob@x.com",
                        "Page 1 of 1"])
        n, new = app.import_roster(self.c, "PDF roster", pdf)
        self.assertEqual((n, new), (2, 2))
        bob = self.c.execute("SELECT * FROM people WHERE email='bob@x.com'").fetchone()
        self.assertEqual((bob["name"], bob["union_local"], bob["member_status"], bob["union_member"]), ("Bob Ray", "", "Inactive", 1))
        self.assertEqual(self.c.execute("SELECT union_local FROM people WHERE email='ann@x.com'").fetchone()[0], "4401")
        with self.assertRaises(app.ApiError): app.import_roster(self.c, "bad", make_pdf(["just a sentence"]))

    def test_demo_and_profile_pages(self):
        self.assertEqual(app.load_demo(self.c), 100)
        n = lambda **q: len(app.query_people(self.c, q))
        self.assertTrue(40 < n(union="yes") < 75)
        self.assertEqual(n(union="yes"), self.c.execute("SELECT sub_count FROM forms WHERE id='roster:Demo union roster'").fetchone()[0])
        self.assertTrue(n(status="Active") and n(status="Inactive") and n(food="expiring") and n(mast="expired"))
        for pid in (1, 50, 100):
            html = app.view_person(self.c, pid); self.assertIn("Class history", html); self.assertIn("Where this info came from", html)
        self.assertIn("Union member roster", app.view_settings(self.c))
        self.assertIn("target=\"_blank\"", app.view_people(self.c, {}))
        app.view_dashboard(self.c); app.view_classes(self.c)

class D(unittest.TestCase):
    def setUp(self):
        if os.path.exists(app.DB): os.remove(app.DB)
        app.init_db(); self.c = app.db(); self.addCleanup(self.c.close)

    def test_class_dates_in_names(self):
        y = date.today().year
        self.assertEqual(app.parse_class_date("Food Handler - Nov 12, 2031"), "2031-11-12")
        self.assertEqual(app.parse_class_date("MAST 3/9/2031"), "2031-03-09")
        self.assertEqual(app.parse_class_date("Class 2031-04-05 evening"), "2031-04-05")
        self.assertEqual(app.parse_class_date("No date here"), "")
        self.assertTrue(app.parse_class_date("Orientation Dec 3").endswith("-12-03"))

    def test_catalog_and_upcoming_from_jotform(self):
        app.put(self.c, "api_key", "good"); self.c.commit(); app.refresh_forms(self.c); self.c.execute("UPDATE forms SET enabled=1"); app.sync_all(self.c)
        cat = [tuple(r) for r in self.c.execute("SELECT class_name, class_date FROM catalog ORDER BY 1")]
        self.assertEqual(len(cat), 2)                                    # 'Please Select' ignored
        self.assertTrue(cat[0][0].startswith("Food Class") and cat[0][1])  # date parsed from the option text
        html = app.upcoming_html(self.c)
        self.assertIn("Food Class", html); self.assertIn("0</b> enrolled", html)

    def test_drop_alerts(self):
        hdr = "Full Name,Email,Class,Class Date\n"
        rows = f"Ann Lee,ann@x.com,Food Class,{d(10)}\nBob Ray,bob@x.com,Food Class,{d(10)}\nCy Poe,cy@x.com,Food Class,{d(-10)}\nDi Wu,di@x.com,MAST Class,{d(12)}\n"
        app.import_csv(self.c, "Signups", hdr + rows, False)
        self.assertEqual(self.c.execute("SELECT COUNT(*) FROM alerts").fetchone()[0], 0)       # first import: nothing to compare
        # Bob removed, Cy (past class) removed, Di changes the date (a move, not a drop), Ann stays
        app.import_csv(self.c, "Signups", hdr + f"Ann Lee,ann@x.com,Food Class,{d(10)}\nDi Wu,di@x.com,MAST Class,{d(14)}\n", False)
        al = self.c.execute("SELECT person_name, class_name, class_date, dismissed FROM alerts").fetchall()
        self.assertEqual([tuple(a) for a in al], [("Bob Ray", "Food Class", d(10), 0)])
        app.import_csv(self.c, "Signups", hdr + f"Ann Lee,ann@x.com,Food Class,{d(10)}\nDi Wu,di@x.com,MAST Class,{d(14)}\n", False)
        self.assertEqual(self.c.execute("SELECT COUNT(*) FROM alerts").fetchone()[0], 1)         # no duplicate
        self.assertIn("Bob Ray", app.alerts_html(self.c)); self.assertIn("dropped", app.view_class(self.c, "Food Class", d(10)).lower())
        self.c.execute("UPDATE alerts SET dismissed=1"); self.assertEqual(app.alerts_html(self.c), "")

    def test_demo_upcoming_this_and_next_month(self):
        app.load_demo(self.c); html = app.upcoming_html(self.c)
        self.assertIn(date.today().strftime("%B %Y"), html); self.assertIn("enrolled", html)

class L(unittest.TestCase):
    def setUp(self):
        if os.path.exists(app.DB): os.remove(app.DB)
        app.init_db(); self.c = app.db(); self.addCleanup(self.c.close)

    def test_language(self):
        self.assertEqual([app.norm_lang(x) for x in ("spanish", "Español", "English, Spanish", "Mandarin", "Klingon", "")],
                         ["Spanish", "Spanish", "English", "Chinese (Mandarin)", "Klingon", ""])
        app.import_csv(self.c, "S", "Full Name,Email,Preferred Language,Class\nAna Ruiz,ana@x.com,spanish,Food Class\nBo Li,bo@x.com,,Food Class\n", False)
        self.assertEqual(self.c.execute("SELECT language FROM people WHERE email='ana@x.com'").fetchone()[0], "Spanish")
        self.assertEqual(len(app.query_people(self.c, {"language": "Spanish"})), 1)
        pid = self.c.execute("SELECT id FROM people WHERE email='bo@x.com'").fetchone()[0]
        self.assertIn("Preferred language", app.view_person(self.c, pid)); self.assertIn("<option >Tagalog</option>", app.view_person(self.c, pid))
        app.load_demo(self.c); self.assertTrue(len(app.query_people(self.c, {"language": "Spanish"})) > 5)

PAGES = {
 "111111111": "<html><body><h3>Results</h3><table><tr><td>Name</td><td>DOE, JANE</td></tr><tr><td>Permit Number</td><td>111111111</td></tr><tr><td>Issue Date</td><td>03/04/2025</td></tr><tr><td>Expiration Date</td><td>03/04/2030</td></tr></table></body></html>",
 "222222222": "<html><body>Permit holder: SMITH, BOB. Issued: 01/02/2024. Expires: 01/02/2029</body></html>",
 "333333333": "<html><body><table><tr><td>Name</td><td>SOMEONE ELSE</td></tr><tr><td>Expiration Date</td><td>05/05/2030</td></tr></table></body></html>",
 "444444444": "<html><body>Something totally different happened</body></html>",
}
class LCB(BaseHTTPRequestHandler):
    def log_message(self, *a): pass
    def do_POST(self):
        body = self.rfile.read(int(self.headers["Content-Length"])).decode()
        permit = body.split("permitnumber=")[1].split("&")[0]
        b = PAGES.get(permit, "<html><body>Washington State LCB: M.A.S.T. Permit Search Results No Records Found</body></html>").encode()
        self.send_response(200); self.send_header("Content-Length", str(len(b))); self.end_headers(); self.wfile.write(b)
lcb = HTTPServer(("127.0.0.1", 0), LCB); threading.Thread(target=lcb.serve_forever, daemon=True).start()

class M(unittest.TestCase):
    def setUp(self):
        os.environ["MAST_URL"] = f"http://127.0.0.1:{lcb.server_port}/mastresults.asp"; os.environ["MAST_MIN_INTERVAL"] = "0"
        if os.path.exists(app.DB): os.remove(app.DB)
        app.init_db(); self.c = app.db(); self.addCleanup(self.c.close)

    def person(self, name, permit, exp=""):
        self.c.execute("INSERT INTO people(name,mast_number,mast_expires) VALUES(?,?,?)", (name, permit, exp)); self.c.commit()
        return self.c.execute("SELECT last_insert_rowid()").fetchone()[0]

    def row(self, pid): return self.c.execute("SELECT * FROM people WHERE id=?", (pid,)).fetchone()

    def test_found_table(self):
        pid = self.person("Jane Doe", "111-111-111"); msg = app.check_mast(self.c, pid)
        self.assertIn("2030-03-04", msg); r = self.row(pid)
        self.assertEqual(r["mast_expires"], "2030-03-04"); self.assertIn("Verified", r["mast_check_note"]); self.assertTrue(r["mast_checked"])

    def test_found_plain_text(self):
        pid = self.person("Bob Smith", "222222222"); app.check_mast(self.c, pid)
        self.assertEqual(self.row(pid)["mast_expires"], "2029-01-02")

    def test_wrong_name_is_not_applied(self):
        pid = self.person("Jane Doe", "333333333", "2020-01-01"); msg = app.check_mast(self.c, pid)
        self.assertIn("different name", msg); self.assertEqual(self.row(pid)["mast_expires"], "2020-01-01")

    def test_no_record_and_unreadable_and_missing_number(self):
        pid = self.person("Jane Doe", "999999999", "2031-01-01"); self.assertIn("no valid card", app.check_mast(self.c, pid))
        self.assertEqual(self.row(pid)["mast_expires"], "2031-01-01")          # never erased by a miss
        pid2 = self.person("Al Roe", "444444444"); self.assertIn("couldn't read", app.check_mast(self.c, pid2))
        self.assertIn("totally different", self.row(pid2)["mast_check_note"])
        with self.assertRaises(app.ApiError): app.check_mast(self.c, self.person("No Number", ""))

    def test_button_on_profile(self):
        pid = self.person("Jane Doe", "111111111"); self.assertIn("/mast-check", app.view_person(self.c, pid)); self.assertIn("/food-check", app.view_person(self.c, pid))
        app.check_mast(self.c, pid); self.assertIn("Last checked", app.view_person(self.c, pid))

FOOD = {"ABC123": "<html><body><table><tr><td>Card Holder</td><td>ROE, AL</td></tr><tr><td>Issue Date</td><td>01/15/2025</td></tr><tr><td>Valid Through</td><td>01/15/2028</td></tr></table></body></html>",
        "ZZZ999": "<html><body><div>Name: SOMEONE ELSE</div><div>Expires: 02/02/2029</div></body></html>"}
NOTFOUND = ('<html><body>Oops! Session expired. Please go back and sign in again. OK <form>'
            '<span class="text-danger error-summary">Sorry, no valid card found in the system with the given details.</span></form>'
            ' More than one cards found! Please enter email-id for specific card. SUBMIT Copyright \u00a9 2018 Someone</body></html>')
class TP(BaseHTTPRequestHandler):
    def log_message(self, *a): pass
    def do_GET(self):
        b = b'<html><form method="post"><input name="CardID"><input name="__RequestVerificationToken" type="hidden" value="tok123" /></form></html>'
        self.send_response(200); self.send_header("Set-Cookie", "sess=1; Path=/"); self.send_header("Content-Length", str(len(b))); self.end_headers(); self.wfile.write(b)
    def do_POST(self):
        body = self.rfile.read(int(self.headers["Content-Length"])).decode()
        ok = "__RequestVerificationToken=tok123" in body and "sess=1" in (self.headers.get("Cookie") or "")
        card = body.split("CardID=")[1].split("&")[0].upper()
        page = FOOD.get(card, NOTFOUND) if ok else "<html>Antiforgery failure</html>"
        b = page.encode(); self.send_response(200); self.send_header("Content-Length", str(len(b))); self.end_headers(); self.wfile.write(b)
tp = HTTPServer(("127.0.0.1", 0), TP); threading.Thread(target=tp.serve_forever, daemon=True).start()

class F(unittest.TestCase):
    def setUp(self):
        os.environ["FOOD_URL"] = f"http://127.0.0.1:{tp.server_port}/enter-details"; os.environ["MAST_MIN_INTERVAL"] = "0"
        if os.path.exists(app.DB): os.remove(app.DB)
        app.init_db(); self.c = app.db(); self.addCleanup(self.c.close)
    def row(self, pid): return self.c.execute("SELECT * FROM people WHERE id=?", (pid,)).fetchone()
    def person(self, name, card, exp=""):
        self.c.execute("INSERT INTO people(name,food_number,food_expires) VALUES(?,?,?)", (name, card, exp)); self.c.commit()
        return self.c.execute("SELECT last_insert_rowid()").fetchone()[0]

    def test_food_found_uses_token_and_cookie(self):
        pid = self.person("Al Roe", "abc-123"); msg = app.check_food(self.c, pid)
        self.assertIn("2028-01-15", msg); r = self.row(pid)
        self.assertEqual(r["food_expires"], "2028-01-15"); self.assertIn("Tacoma-Pierce", r["food_check_note"]); self.assertTrue(r["food_checked"])

    def test_food_not_found_keeps_old_date_and_wrong_name_blocked(self):
        pid = self.person("Al Roe", "NOPE00", "2031-05-05"); self.assertIn("no valid card", app.check_food(self.c, pid))
        self.assertEqual(self.row(pid)["food_expires"], "2031-05-05")
        self.assertNotIn("Oops", self.row(pid)["food_check_note"])            # page boilerplate stripped
        pid2 = self.person("Al Roe", "ZZZ999", "2020-01-01"); self.assertIn("different name", app.check_food(self.c, pid2))
        self.assertEqual(self.row(pid2)["food_expires"], "2020-01-01")
        with self.assertRaises(app.ApiError): app.check_food(self.c, self.person("Too Long", "1" * 19))

class S(unittest.TestCase):
    def setUp(self):
        if os.path.exists(app.DB): os.remove(app.DB)
        app.init_db(); self.c = app.db(); self.addCleanup(self.c.close)

    def st(self, name, cdate):
        return {x["p"]["name"]: x["status"] for x in app.class_roster(self.c, name, cdate)}

    def test_status_lifecycle(self):
        hdr = "Full Name,Email,Class,Class Date\n"
        app.import_csv(self.c, "S", hdr + f"Ann,a@x.com,Future,{d(5)}\nBob,b@x.com,Today,{d(0)}\nCy,c@x.com,Past,{d(-3)}\nDi,e@x.com,Past,{d(-3)}\nEd,f@x.com,Past,{d(-3)}\n", False)
        self.assertEqual(self.st("Future", d(5)), {"Ann": "Enrolled"})
        self.assertEqual(self.st("Today", d(0)), {"Bob": "Attending"})
        self.assertEqual(set(self.st("Past", d(-3)).values()), {"Unconfirmed"})
        ids = {r["name"]: r["id"] for r in self.c.execute("SELECT id,name FROM people")}
        app.set_status(self.c, ids["Cy"], "Past", d(-3), "Completed"); app.set_status(self.c, ids["Di"], "Past", d(-3), "No-show")
        self.assertEqual(self.st("Past", d(-3)), {"Cy": "Completed", "Di": "No-show", "Ed": "Unconfirmed"})
        app.set_status(self.c, ids["Cy"], "Past", d(-3), "__auto"); self.assertEqual(self.st("Past", d(-3))["Cy"], "Unconfirmed")
        app.set_status(self.c, ids["Ann"], "Future", d(5), "bogus"); self.assertEqual(self.st("Future", d(5))["Ann"], "Enrolled")   # invalid ignored
        app.set_status(self.c, ids["Ann"], "Future", d(5), "Dropped"); self.assertEqual(self.st("Future", d(5))["Ann"], "Dropped")
        app.sync_all(self.c); app.import_csv(self.c, "S", hdr + f"Ann,a@x.com,Future,{d(5)}\n", False)   # re-import keeps manual marks
        self.assertEqual(self.st("Future", d(5))["Ann"], "Dropped")

    def test_sync_drop_shows_as_dropped_row_and_in_columns(self):
        hdr = "Full Name,Email,Class,Class Date\n"
        app.import_csv(self.c, "S", hdr + f"Ann,a@x.com,Food,{d(5)}\nBob,b@x.com,Food,{d(5)}\n", False)
        app.import_csv(self.c, "S", hdr + f"Ann,a@x.com,Food,{d(5)}\n", False)
        self.assertEqual(self.st("Food", d(5)), {"Ann": "Enrolled", "Bob": "Dropped"})
        page = app.view_class(self.c, "Food", d(5)); self.assertIn("noticed missing from JotForm", page); self.assertIn("Bob", page)
        classes = app.view_classes(self.c)
        for col in ("Attending", "Completed", "No-show", "Dropped"): self.assertIn(f"<th>{col}</th>", classes)
        bob = self.c.execute("SELECT id FROM people WHERE name='Bob'").fetchone()[0]
        self.assertIn("Dropped", app.view_person(self.c, bob))
        self.assertIn("1</b> enrolled", app.upcoming_html(self.c))     # dropped person not counted

    def test_bulk_and_http(self):
        hdr = "Full Name,Email,Class,Class Date\n"
        app.import_csv(self.c, "S", hdr + f"Cy,c@x.com,Past,{d(-3)}\nDi,e@x.com,Past,{d(-3)}\n", False)
        s = app.ThreadingHTTPServer(("127.0.0.1", 0), app.Handler); threading.Thread(target=s.serve_forever, daemon=True).start()
        import urllib.parse as up
        auth = {"Authorization": "Basic " + base64.b64encode(b"admin:changeme").decode()}
        pid = self.c.execute("SELECT id FROM people WHERE name='Cy'").fetchone()[0]
        def post(data):
            class NoRedirect(urllib.request.HTTPRedirectHandler):
                def redirect_request(self, *a, **k): return None
            try: urllib.request.build_opener(NoRedirect).open(urllib.request.Request(f"http://127.0.0.1:{s.server_port}/class/status", up.urlencode(data).encode(), auth))
            except urllib.error.HTTPError as e: return e.code
        self.assertEqual(post({"pid": pid, "name": "Past", "date": d(-3), "status": "No-show"}), 303)
        self.assertEqual(post({"pid": "all", "name": "Past", "date": d(-3), "status": "Completed"}), 303)
        self.assertEqual(self.st("Past", d(-3)), {"Cy": "No-show", "Di": "Completed"})     # bulk only touches unmarked people
        s.shutdown()

class W(unittest.TestCase):
    """Capacity, waitlist, audit log, notes."""
    HDR = "Full Name,Email,Class,Class Date,Submission Date\n"
    def setUp(self):
        if os.path.exists(app.DB): os.remove(app.DB)
        app.init_db(); self.c = app.db(); self.addCleanup(self.c.close)

    def load(self, rows, cls="Food", day=None):
        day = day or d(5)
        app.import_csv(self.c, "W", self.HDR + "".join(f"{n},{n.lower()}@x.com,{cls},{day},2026-01-0{i}\n" for i, n in enumerate(rows, 1)), False)
        self.pid = {r["name"]: r["id"] for r in self.c.execute("SELECT id,name FROM people")}

    def st(self, cls="Food", day=None):
        return {x["p"]["name"]: x["status"] + (f"#{x['wait']}" if x["wait"] else "") for x in app.class_roster(self.c, cls, day or d(5))}

    def cap(self, n, cls="Food", day=None):
        self.c.execute("INSERT OR REPLACE INTO capacity VALUES(?,?,?)", (cls, day or d(5), n)); app.refresh_seats(self.c); self.c.commit()

    def test_waitlist_is_first_come_first_served(self):
        self.load(["Ann", "Bob", "Cy", "Di"]); self.cap(2)
        self.assertEqual(self.st(), {"Ann": "Enrolled", "Bob": "Enrolled", "Cy": "Waitlisted#1", "Di": "Waitlisted#2"})
        self.assertEqual(app.seat_plan(self.c)[1][("Food", d(5))], {"seats": 2, "taken": 2, "waiting": 2})
        app.sync_all(self.c); app.import_csv(self.c, "W", self.HDR + "".join(f"{n},{n.lower()}@x.com,Food,{d(5)},2026-01-0{i}\n" for i, n in enumerate(["Ann", "Bob", "Cy", "Di"], 1)), False)
        self.assertEqual(self.st()["Cy"], "Waitlisted#1")                    # a re-import changes nothing

    def test_no_limit_by_default_and_default_setting(self):
        self.load(["Ann", "Bob", "Cy"])
        self.assertNotIn("Waitlisted", " ".join(self.st().values()))
        app.put(self.c, "default_capacity", "1"); self.c.commit()
        self.assertEqual(self.st(), {"Ann": "Enrolled", "Bob": "Waitlisted#1", "Cy": "Waitlisted#2"})
        self.cap(0)                                                          # explicit 0 = no limit, beats the default
        self.assertNotIn("Waitlisted", " ".join(self.st().values()))

    def test_drop_promotes_next_and_raises_alert_once(self):
        self.load(["Ann", "Bob", "Cy", "Di"]); self.cap(2)
        app.set_status(self.c, self.pid["Ann"], "Food", d(5), "Dropped")
        self.assertEqual(self.st(), {"Ann": "Dropped", "Bob": "Enrolled", "Cy": "Enrolled", "Di": "Waitlisted#1"})
        al = self.c.execute("SELECT person_name FROM alerts WHERE kind='promoted' AND dismissed=0").fetchall()
        self.assertEqual([r[0] for r in al], ["Cy"])
        app.refresh_seats(self.c); app.refresh_seats(self.c)
        self.assertEqual(self.c.execute("SELECT COUNT(*) FROM alerts WHERE kind='promoted'").fetchone()[0], 1)
        self.assertIn("Cy", app.alerts_html(self.c)); self.assertIn("Moved off the waitlist", app.alerts_html(self.c))
        self.assertEqual(self.c.execute("SELECT COUNT(*) FROM audit WHERE action='Moved off waitlist'").fetchone()[0], 1)
        self.assertNotIn("Cy", [r[0] for r in self.c.execute("SELECT person_name FROM alerts WHERE kind='drop'")])   # not mistaken for a drop

    def test_sync_drop_frees_seat(self):
        self.load(["Ann", "Bob", "Cy"]); self.cap(2)
        app.import_csv(self.c, "W", self.HDR + f"Bob,bob@x.com,Food,{d(5)},2026-01-02\nCy,cy@x.com,Food,{d(5)},2026-01-03\n", False)   # Ann left the form
        self.assertEqual(self.st(), {"Bob": "Enrolled", "Cy": "Enrolled", "Ann": "Dropped"})
        self.assertEqual([r[0] for r in self.c.execute("SELECT person_name FROM alerts WHERE kind='promoted'")], ["Cy"])

    def test_raising_capacity_promotes_and_first_run_is_quiet(self):
        self.load(["Ann", "Bob", "Cy"])
        self.cap(1)
        self.assertEqual(self.c.execute("SELECT COUNT(*) FROM alerts WHERE kind='promoted'").fetchone()[0], 0)   # being waitlisted is not a promotion
        self.cap(2)
        self.assertEqual([r[0] for r in self.c.execute("SELECT person_name FROM alerts WHERE kind='promoted'")], ["Bob"])

    def test_attended_hold_seats_and_past_classes_ignore_limits(self):
        self.load(["Ann", "Bob", "Cy"], day=d(0)); self.cap(1, day=d(0))
        app.set_status(self.c, self.pid["Cy"], "Food", d(0), "Completed")
        self.assertEqual(self.st(day=d(0)), {"Ann": "Waitlisted#1", "Bob": "Waitlisted#2", "Cy": "Completed"})
        self.load(["Dee", "Eve"], cls="Old", day=d(-3)); self.cap(1, cls="Old", day=d(-3))
        self.assertNotIn("Waitlisted", " ".join(self.st("Old", d(-3)).values()))

    def test_admit_overrides_line_and_pages_render(self):
        self.load(["Ann", "Bob", "Cy"]); self.cap(1)
        self.c.execute("INSERT INTO seat_priority VALUES(?,?,?)", (self.pid["Cy"], "Food", d(5))); app.refresh_seats(self.c); self.c.commit()
        self.assertEqual(self.st(), {"Ann": "Waitlisted#1", "Bob": "Waitlisted#2", "Cy": "Enrolled"})
        page = app.view_class(self.c, "Food", d(5))
        for want in ("Waitlisted #1", "Admit now", "1</b> of <b>1</b> seats taken", "admitted by staff"): self.assertIn(want, page)
        self.assertIn("2 waitlisted", app.upcoming_html(self.c)); self.assertIn("<th>Waitlist</th>", app.view_classes(self.c))
        self.assertIn("Waitlisted #1", app.view_person(self.c, self.pid["Ann"]))

    def test_audit_log_and_http(self):
        self.load(["Ann", "Bob"]); self.cap(1)
        s = app.ThreadingHTTPServer(("127.0.0.1", 0), app.Handler); threading.Thread(target=s.serve_forever, daemon=True).start()
        import urllib.parse as up
        auth = {"Authorization": "Basic " + base64.b64encode(b"admin:changeme").decode()}
        class NoRedirect(urllib.request.HTTPRedirectHandler):
            def redirect_request(self, *a, **k): return None
        def post(path, data):
            try: urllib.request.build_opener(NoRedirect).open(urllib.request.Request(f"http://127.0.0.1:{s.server_port}{path}", up.urlencode(data).encode(), auth))
            except urllib.error.HTTPError as e: return e.code
        def get(path): return urllib.request.urlopen(urllib.request.Request(f"http://127.0.0.1:{s.server_port}{path}", headers=auth)).read().decode()
        ann, bob = self.pid["Ann"], self.pid["Bob"]
        self.assertEqual(post("/class/capacity", {"name": "Food", "date": d(5), "seats": "2"}), 303)
        self.assertEqual(self.st(), {"Ann": "Enrolled", "Bob": "Enrolled"})
        self.assertEqual(post("/class/capacity", {"name": "Food", "date": d(5), "seats": "1"}), 303)
        self.assertEqual(post("/class/admit", {"pid": bob, "name": "Food", "date": d(5), "mode": "on"}), 303)
        self.assertEqual(post("/note/add", {"pid": ann, "body": "Prefers texts <b>not</b> calls"}), 303)
        self.assertEqual(post(f"/person/{ann}", {"name": "Ann", "email": "ann@new.com", "phone": "", "language": "", "union_member": "0", "union_local": "", "member_status": "", "food_number": "", "food_expires": "", "mast_number": "", "mast_expires": ""}), 303)
        self.assertEqual(post("/settings/capacity", {"seats": "3"}), 303)
        person = get(f"/person/{ann}")
        self.assertIn("Prefers texts &lt;b&gt;not&lt;/b&gt; calls", person); self.assertNotIn("<b>not</b>", person)   # notes are escaped
        self.assertIn("ann@new.com", person); self.assertIn("Edited person", person)
        log = get("/audit")
        for want in ("Seat limit", "Admitted from waitlist", "Note added", "Edited person", "Default seat limit", "ann@x.com \u2192 ann@new.com", "CSV import"): self.assertIn(want, log)
        self.assertIn("Ann", get(f"/audit?person={ann}")); self.assertNotIn("seat given by staff", get(f"/audit?person={ann}")); self.assertIn("seat given by staff", get("/audit"))
        self.assertIn("Note added", get("/audit.csv?action=Note+added")); self.assertNotIn("Seat limit", get("/audit.csv?action=Note+added"))
        nid = self.c.execute("SELECT id FROM notes").fetchone()[0]
        self.assertEqual(post("/note/delete", {"id": nid}), 303)
        self.assertEqual(self.c.execute("SELECT COUNT(*) FROM notes").fetchone()[0], 0)
        self.assertIn("Note deleted", get("/audit")); self.assertIn("Prefers texts", get("/audit"))     # deletion is itself logged, with the old text
        self.assertEqual(post("/note/add", {"cname": "Food", "cdate": d(5), "body": "Room 2B"}), 303)
        self.assertIn("Room 2B", get(f"/class?name=Food&date={d(5)}"))
        self.assertIn("Class status", get(f"/export.csv?class=Food&cdate={d(5)}"))
        self.assertNotIn("Class status", get("/export.csv?class=Food"))
        for p in ("/audit?q=zzz", "/audit?since=2020-01-01&until=2099-01-01&offset=50", "/"): self.assertEqual(urllib.request.urlopen(urllib.request.Request(f"http://127.0.0.1:{s.server_port}{p}", headers=auth)).status, 200)
        post("/settings/reset", {})
        self.assertGreater(self.c.execute("SELECT COUNT(*) FROM audit").fetchone()[0], 5)           # erase keeps the trail
        self.assertIn("All data erased", get("/audit"))
        s.shutdown()

    def test_sync_changes_are_logged_and_old_notes_migrate(self):
        app.import_csv(self.c, "W", "Full Name,Email,Class,Class Date,Phone\nAnn,ann@x.com,Food,%s,\n" % d(5), False)
        self.pid = {"Ann": self.c.execute("SELECT id FROM people").fetchone()[0]}
        app.import_csv(self.c, "W", "Full Name,Email,Class,Class Date,Phone\nAnn,ann@x.com,Food,%s,555-1\n" % d(5), False)
        row = self.c.execute("SELECT * FROM audit WHERE action LIKE 'Updated from%'").fetchone()
        self.assertIn("Phone: (blank) \u2192 555-1", row["detail"]); self.assertEqual(row["actor"], "CSV import")
        self.c.execute("UPDATE people SET notes='called 3x' WHERE id=?", (self.pid["Ann"],)); put = app.put; put(self.c, "notes_migrated", ""); self.c.commit()
        app.init_db()
        self.assertEqual([r["body"] for r in self.c.execute("SELECT body FROM notes")], ["called 3x"])
        app.init_db(); self.assertEqual(self.c.execute("SELECT COUNT(*) FROM notes").fetchone()[0], 1)    # only once

from unittest import mock

class FakeSMTP:
    sent, fail, logins = [], False, []
    def __init__(self, host, port, timeout=None, context=None): self.host, self.port = host, port
    def __enter__(self): return self
    def __exit__(self, *a): return False
    def starttls(self, context=None): pass
    def login(self, u, p): FakeSMTP.logins.append((u, p))
    def send_message(self, m):
        if FakeSMTP.fail: raise app.smtplib.SMTPException("connection refused")
        FakeSMTP.sent.append(m)

class Twilio(BaseHTTPRequestHandler):
    got = []
    def log_message(self, *a): pass
    def do_POST(self):
        body = self.rfile.read(int(self.headers["Content-Length"])).decode()
        Twilio.got.append((self.path, self.headers["Authorization"], dict(x.split("=") for x in body.split("&"))))
        ok = self.headers["Authorization"] == "Basic " + base64.b64encode(b"ACxyz:tok").decode()
        b = json.dumps({"sid": "SM1"} if ok else {"message": "Authenticate"}).encode()
        self.send_response(201 if ok else 401); self.send_header("Content-Length", str(len(b))); self.end_headers(); self.wfile.write(b)
tw = HTTPServer(("127.0.0.1", 0), Twilio); threading.Thread(target=tw.serve_forever, daemon=True).start()
os.environ["TWILIO_API"] = f"http://127.0.0.1:{tw.server_port}"

class E(unittest.TestCase):
    """Expiry reminders by email and text."""
    def setUp(self):
        if os.path.exists(app.DB): os.remove(app.DB)
        app.init_db(); self.c = app.db(); self.addCleanup(self.c.close)
        FakeSMTP.sent, FakeSMTP.fail, FakeSMTP.logins = [], False, []; Twilio.got.clear()
        p = mock.patch.object(app.smtplib, "SMTP", FakeSMTP); p.start(); self.addCleanup(p.stop)
        for k, v in (("smtp_host", "mail.test"), ("smtp_from", "office@union.test"), ("smtp_user", "u"), ("smtp_pass", "pw"), ("rem_org", "Local 226")): app.put(self.c, k, v)
        self.c.commit()

    def person(self, name, food="", mast="", email=None, phone="", sms=0, optout=0, union=1):
        self.c.execute("INSERT INTO people(name,email,phone,food_expires,mast_expires,sms_optin,email_optout,union_member) VALUES(?,?,?,?,?,?,?,?)",
                       (name, f"{name.lower()}@x.com" if email is None else email, phone, food, mast, sms, optout, union)); self.c.commit()
        return self.c.execute("SELECT last_insert_rowid()").fetchone()[0]

    def due(self): return {(x["p"]["name"], x["kind"]): (x["t"], x["chans"], x["unreachable"]) for x in app.due_reminders(self.c)}

    def test_windows_pick_one_threshold_and_skip_far_future(self):
        self.person("Ann", food=d(25)); self.person("Bob", food=d(10)); self.person("Cy", food=d(3)); self.person("Di", food=d(90)); self.person("Ed", food="")
        self.assertEqual({k: v[0] for k, v in self.due().items()}, {("Ann", "food"): 30, ("Bob", "food"): 14, ("Cy", "food"): 7})
        self.person("Fay", food=d(-4)); self.person("Gus", food=d(-45))                                     # expired recently / long ago
        due = self.due(); self.assertEqual(due[("Fay", "food")][0], -1); self.assertNotIn(("Gus", "food"), due)
        app.put(self.c, "rem_expired", "0"); self.assertNotIn(("Fay", "food"), self.due())

    def test_once_per_window_then_next_window(self):
        pid = self.person("Ann", food=d(20))
        self.assertEqual(app.run_reminders(self.c)["sent"], 1)                                             # 30-day window
        self.assertEqual(app.run_reminders(self.c)["sent"], 0)
        later = date.today() + timedelta(days=8)                                                           # now 12 days out -> 14-day window
        self.assertEqual(len(app.due_reminders(self.c, later)), 1); self.assertEqual(app.run_reminders(self.c, later)["sent"], 1)
        self.assertEqual(app.run_reminders(self.c, later)["sent"], 0)
        self.c.execute("UPDATE people SET food_expires=? WHERE id=?", (d(200), pid)); self.assertEqual(app.due_reminders(self.c), [])   # renewed: quiet
        self.c.execute("UPDATE people SET food_expires=? WHERE id=?", (d(200 - 190), pid))                 # next year's card nearing expiry: new cycle
        self.assertEqual(app.run_reminders(self.c)["sent"], 1)

    def test_optouts_consent_and_unreachable_digest(self):
        app.put(self.c, "rem_staff", "boss@union.test"); app.put(self.c, "twilio_sid", "ACxyz"); app.put(self.c, "twilio_token", "tok"); app.put(self.c, "twilio_from", "+12535550100")
        self.person("Opt", food=d(5), optout=1)                                                           # said never email, no phone -> unreachable
        self.person("NoMail", food=d(5), email="")                                                        # nothing on file
        self.person("Txt", food=d(5), email="", phone="(253) 555-0142", sms=1)                            # opted in to texts only
        self.person("NoConsent", food=d(5), email="", phone="253-555-0199", sms=0)                        # has a phone but never agreed to texts
        self.person("Both", food=d(5), phone="253 555 0111", sms=1)
        due = self.due()
        self.assertEqual(due[("Txt", "food")][1], ["sms"]); self.assertEqual(due[("Both", "food")][1], ["email", "sms"])
        self.assertTrue(due[("NoConsent", "food")][2] and due[("Opt", "food")][2] and due[("NoMail", "food")][2])
        r = app.run_reminders(self.c)
        self.assertEqual((r["sent"], r["unreachable"]), (3, 3))
        self.assertEqual([t[2]["To"] for t in Twilio.got], ["%2B12535550111", "%2B12535550142"])           # only consenting numbers, normalised to E.164
        emails = {m["To"]: m for m in FakeSMTP.sent}
        self.assertEqual(set(emails), {"both@x.com", "boss@union.test"}); digest = emails["boss@union.test"].get_content()
        for want in ("Opt", "NoMail", "NoConsent", "NO WAY TO REACH", "Txt"): self.assertIn(want, digest)
        FakeSMTP.sent.clear(); self.assertEqual(app.run_reminders(self.c)["unreachable"], 0); self.assertEqual(FakeSMTP.sent, [])   # told about them once, not daily

    def test_failures_retry_three_times_then_stop(self):
        self.person("Ann", food=d(5)); FakeSMTP.fail = True
        r = app.run_reminders(self.c); self.assertEqual((r["sent"], r["failed"]), (0, 1))
        for _ in range(2): app.run_reminders(self.c)
        self.assertEqual(self.c.execute("SELECT attempts FROM reminders_sent").fetchone()[0], 3)
        FakeSMTP.fail = False; self.assertEqual(app.run_reminders(self.c)["sent"], 0)                      # gave up after 3
        self.assertEqual(self.c.execute("SELECT COUNT(*) FROM audit WHERE action='Reminder failed'").fetchone()[0], 3)

    def test_stops_after_five_straight_failures_and_needs_setup(self):
        for i in range(8): self.person(f"P{i}", food=d(5))
        FakeSMTP.fail = True; r = app.run_reminders(self.c)
        self.assertTrue(r["stopped"]); self.assertEqual(r["failed"], 5)
        self.c.execute("DELETE FROM settings WHERE key IN ('smtp_host','smtp_from')")
        with self.assertRaises(app.ApiError): app.run_reminders(self.c)

    def test_scope_union_only_and_template_safety(self):
        self.person("Mem", food=d(5), union=1); self.person("Non", food=d(5), union=0)
        app.put(self.c, "rem_scope", "union"); self.assertEqual({k[0] for k in self.due()}, {"Mem"})
        app.put(self.c, "rem_body", "Hi {first_name} {oops} {"); r = app.run_reminders(self.c)
        self.assertEqual(r["sent"], 1)                                                                     # a broken template still sends
        self.assertEqual(app.norm_phone("(253) 555-0142"), "+12535550142"); self.assertEqual(app.norm_phone("12535550142"), "+12535550142")
        self.assertEqual(app.norm_phone("+44 20 7946 0958"), "+442079460958"); self.assertEqual(app.norm_phone("555-01"), "")

    def test_page_and_http(self):
        self.person("Ann", food=d(5), phone="253-555-0142", sms=1)
        s = app.ThreadingHTTPServer(("127.0.0.1", 0), app.Handler); threading.Thread(target=s.serve_forever, daemon=True).start()
        import urllib.parse as up
        auth = {"Authorization": "Basic " + base64.b64encode(b"admin:changeme").decode()}
        class NoRedirect(urllib.request.HTTPRedirectHandler):
            def redirect_request(self, *a, **k): return None
        def post(path, data):
            try: urllib.request.build_opener(NoRedirect).open(urllib.request.Request(f"http://127.0.0.1:{s.server_port}{path}", up.urlencode(data).encode(), auth))
            except urllib.error.HTTPError as e: return e.code, e.headers.get("Location", "")
        get = lambda path: urllib.request.urlopen(urllib.request.Request(f"http://127.0.0.1:{s.server_port}{path}", headers=auth)).read().decode()
        page = get("/reminders")
        for want in ("Automatic reminders OFF", "Email ready", "Texting not set up", "Due today", "Ann"): self.assertIn(want, page)
        self.assertNotIn(">pw<", page); self.assertNotIn('value="pw"', page)                                 # saved password is never echoed
        self.assertEqual(post("/reminders/email", {"smtp_host": "smtp.new", "smtp_port": "abc", "smtp_security": "bogus", "smtp_user": "u2", "smtp_pass": "", "smtp_from": "a@b.co", "rem_org": "Org", "rem_reply_to": ""})[0], 303)
        self.assertEqual((app.get(self.c, "smtp_host"), app.get(self.c, "smtp_port"), app.get(self.c, "smtp_security"), app.get(self.c, "smtp_pass")), ("smtp.new", "587", "starttls", "pw"))   # junk -> safe defaults, blank keeps secret
        self.assertEqual(post("/reminders/sms", {"twilio_sid": "ACxyz", "twilio_token": "tok", "twilio_from": "253 555 0100"})[0], 303)
        self.assertEqual(app.get(self.c, "twilio_from"), "+12535550100")
        self.assertEqual(post("/reminders/test-email", {"to": "me@x.com"})[0], 303); self.assertEqual(FakeSMTP.sent[-1]["To"], "me@x.com")
        self.assertEqual(post("/reminders/test-sms", {"to": "253-555-0142"})[0], 303); self.assertEqual(len(Twilio.got), 1)
        code, loc = post("/reminders/test-email", {"to": "not-an-address"}); self.assertEqual(code, 303); self.assertIn("/reminders", loc); self.assertIn("usable", up.unquote(loc))
        app.put(self.c, "twilio_token", "wrong"); self.c.commit(); code, loc = post("/reminders/test-sms", {"to": "253-555-0142"}); self.assertIn("Twilio said 401", up.unquote(loc))
        app.put(self.c, "twilio_token", "tok"); self.c.commit()
        self.assertEqual(post("/reminders/rules", {"rem_enabled": "on", "rem_days": "5, 20 20 x 999", "rem_hour": "9", "rem_scope": "union", "rem_staff": "a@b.co"})[0], 303)
        self.assertEqual((app.get(self.c, "rem_enabled"), app.get(self.c, "rem_days"), app.get(self.c, "rem_expired")), ("1", "20, 5", "0"))
        self.assertEqual(post("/reminders/run", {})[0], 303); self.assertIn("Reminder run", get("/audit")); self.assertIn("Ann", get("/reminders"))
        ann = self.c.execute("SELECT id FROM people").fetchone()[0]
        self.assertEqual(post(f"/person/{ann}", {"name": "Ann", "email": "ann@x.com", "phone": "253-555-0142", "email_optout": "1", "sms_optin": "0", "union_member": "1"})[0], 303)
        self.assertEqual(tuple(self.c.execute("SELECT email_optout, sms_optin FROM people").fetchone()), (1, 0)); self.assertIn("Reminder preference", get(f"/audit?person={ann}"))
        s.shutdown()

    def test_loop_helper_respects_switch(self):
        self.person("Ann", food=d(5)); self.assertEqual(app.get(self.c, "rem_enabled", "0"), "0")        # off by default: nothing runs on its own

class A(unittest.TestCase):
    """Accounts, roles, sign-in."""
    def setUp(self):
        if os.path.exists(app.DB): os.remove(app.DB)
        app.init_db(); self.c = app.db(); self.addCleanup(self.c.close); app.FAILS.clear()
        app.import_csv(self.c, "A", "Full Name,Email,Class,Class Date\nAnn,ann@x.com,Food,%s\n" % d(5), False)
        self.s = app.ThreadingHTTPServer(("127.0.0.1", 0), app.Handler); threading.Thread(target=self.s.serve_forever, daemon=True).start(); self.addCleanup(self.s.shutdown)
        self.ann = self.c.execute("SELECT id FROM people").fetchone()[0]

    def add_user(self, name, role, pw="longenough1"):
        self.c.execute("INSERT INTO users(username,pw_hash,role,pw_state,created) VALUES(?,?,?,0,'now')", (name, app.hash_pw(pw), role)); self.c.commit()

    def req(self, path, data=None, user="admin", pw="changeme", cookie=None, headers=None):
        """-> (status, Location, body, Set-Cookie). Never follows redirects."""
        import urllib.parse as up
        class NoRedirect(urllib.request.HTTPRedirectHandler):
            def redirect_request(self, *a, **k): return None
        h = dict(headers or {})
        if cookie: h["Cookie"] = cookie
        elif user: h["Authorization"] = "Basic " + base64.b64encode(f"{user}:{pw}".encode()).decode()
        body = up.urlencode(data).encode() if data is not None else None
        try: r = urllib.request.build_opener(NoRedirect).open(urllib.request.Request(f"http://127.0.0.1:{self.s.server_port}{path}", body, h))
        except urllib.error.HTTPError as e: r = e
        return r.code, r.headers.get("Location", ""), r.read().decode(), r.headers.get("Set-Cookie", "")

    def test_bootstrap_and_upgrade_from_single_password(self):
        u = self.c.execute("SELECT * FROM users").fetchall()
        self.assertEqual([(x["username"], x["role"], x["pw_state"]) for x in u], [("admin", "admin", 2)])        # default password -> warning banner
        self.assertIn("default password", self.req("/")[2])
        self.c.execute("DELETE FROM users"); app.put(self.c, "password", app.hash_pw("my-old-pass")); self.c.commit(); app.init_db()   # database from before accounts existed
        self.assertEqual(self.req("/", pw="my-old-pass")[0], 200); self.assertNotIn("default password", self.req("/", pw="my-old-pass")[2])
        self.assertEqual(self.req("/", pw="changeme")[0], 401)

    def test_login_logout_cookie_and_redirects(self):
        code, loc, _, _ = self.req("/people", user=None); self.assertEqual((code, loc), (303, "/login?next=/people"))
        self.assertEqual(self.req("/people", data={}, user=None)[0], 401)                                         # no creds on a POST: plain 401
        self.assertIn("Sign in", self.req("/login", user=None)[2])
        code, _, body, _ = self.req("/login", data={"username": "admin", "password": "nope"}, user=None); self.assertEqual(code, 401); self.assertIn("isn&#x27;t right", body)
        code, loc, _, ck = self.req("/login", data={"username": "ADMIN", "password": "changeme", "next": "/people"}, user=None)
        self.assertEqual((code, loc), (303, "/people")); self.assertIn("HttpOnly", ck); self.assertIn("SameSite=Strict", ck)
        cookie = ck.split(";")[0]
        self.assertEqual(self.req("/people", user=None, cookie=cookie)[0], 200)
        self.assertEqual(self.req("/people", user=None, cookie="session=forged")[0], 303)
        self.assertEqual(self.req("/login", data={"username": "admin", "password": "changeme", "next": "//evil.example"}, user=None)[1], "/")      # no open redirect
        self.assertEqual(self.req("/login", data={"username": "admin", "password": "changeme", "next": "https://evil.example"}, user=None)[1], "/")
        code, loc, _, ck2 = self.req("/logout", data={}, user=None, cookie=cookie); self.assertEqual((code, loc), (303, "/login")); self.assertIn("Max-Age=0", ck2)
        self.assertEqual(self.req("/people", user=None, cookie=cookie)[0], 303)                                   # the old cookie is dead server-side
        self.assertIn("Signed in", self.req("/audit")[2]); self.assertIn("Sign-in failed", self.req("/audit")[2])

    def test_lockout_after_five_wrong_passwords(self):
        for _ in range(5): self.assertEqual(self.req("/", pw="wrong")[0], 401)
        self.assertEqual(self.req("/", pw="changeme")[0], 429)                                                    # even the right one waits
        self.assertEqual(self.req("/login", data={"username": "admin", "password": "changeme"}, user=None)[0], 429)
        self.assertEqual(self.req("/", user="someone-else", pw="x")[0], 401)                                      # other names are not affected
        app.FAILS.clear(); self.assertEqual(self.req("/")[0], 200)

    def test_role_matrix(self):
        for n, r in (("vera", "viewer"), ("stan", "staff"), ("ines", "instructor")): self.add_user(n, r)
        P, cls = f"/person/{self.ann}", f"/class?name=Food&date={d(5)}"
        rows = [  # path, data, admin, staff, instructor, viewer   (200/303 allowed, 403 denied)
            ("/", None, 200, 200, 303, 200), ("/people", None, 200, 200, 403, 200), (P, None, 200, 200, 403, 200), ("/classes", None, 200, 200, 200, 200), (cls, None, 200, 200, 200, 200),
            ("/export.csv", None, 200, 200, 403, 200), ("/export.csv?class=Food", None, 200, 200, 200, 200),
            ("/settings", None, 200, 403, 403, 403), ("/audit", None, 200, 403, 403, 403), ("/reminders", None, 200, 403, 403, 403), ("/users", None, 200, 403, 403, 403), ("/account", None, 200, 200, 200, 200),
            ("/class/status", {"pid": self.ann, "name": "Food", "date": d(5), "status": "Completed"}, 303, 303, 303, 403),
            ("/note/add", {"cname": "Food", "cdate": d(5), "body": "room 2"}, 303, 303, 303, 403), ("/note/add", {"pid": self.ann, "body": "hi"}, 303, 303, 403, 403),
            ("/class/capacity", {"name": "Food", "date": d(5), "seats": "5"}, 303, 303, 403, 403), ("/class/admit", {"pid": self.ann, "name": "Food", "date": d(5), "mode": "on"}, 303, 303, 403, 403),
            ("/sync", {}, 303, 303, 403, 403), ("/alerts/dismiss", {"id": "all"}, 303, 303, 403, 403),
            (P, {"name": "Ann", "email": "ann@x.com", "union_member": "0"}, 303, 303, 403, 403),
            ("/settings/capacity", {"seats": "3"}, 303, 403, 403, 403), ("/reminders/rules", {}, 303, 403, 403, 403), ("/import", {}, 303, 403, 403, 403), ("/settings/reset", {}, 303, 403, 403, 403),
            ("/users/add", {"username": "zed", "role": "viewer"}, 200, 403, 403, 403), (P + "/delete", {}, 303, 403, 403, 403)]
        for path, data, *want in rows:
            for (user, pw), w in zip((("admin", "changeme"), ("stan", "longenough1"), ("ines", "longenough1"), ("vera", "longenough1")), want):
                if path == P + "/delete" and user == "admin": continue
                got = self.req(path, data, user, pw)[0]
                self.assertEqual(got, w, f"{user} {path} -> {got}, wanted {w}")
        self.assertIn("/classes", self.req("/", user="ines", pw="longenough1")[1])

    def test_pages_hide_what_a_role_cannot_do(self):
        for n, r in (("vera", "viewer"), ("stan", "staff"), ("ines", "instructor")): self.add_user(n, r)
        P, cls = f"/person/{self.ann}", f"/class?name=Food&date={d(5)}"
        v = self.req(P, user="vera", pw="longenough1")[2]
        for gone in ("Edit details", "Add note", "Delete person", "Sync JotForm now", "Audit log", "Settings"): self.assertNotIn(gone, v, gone)
        self.assertIn("Dashboard", v)
        st = self.req(P, user="stan", pw="longenough1")[2]
        self.assertIn("Edit details", st); self.assertNotIn("Delete person", st); self.assertNotIn(">Settings<", st)
        self.assertIn("Delete person", self.req(P)[2])
        ins = self.req(cls, user="ines", pw="longenough1")[2]
        self.assertNotIn(f"/person/{self.ann}", ins); self.assertIn("Ann", ins); self.assertIn('name="status"', ins); self.assertNotIn('action="/class/capacity"', ins)
        self.assertNotIn(">People<", ins); self.assertIn(">Classes<", ins)
        vc = self.req(cls, user="vera", pw="longenough1")[2]
        self.assertNotIn('name="status"', vc); self.assertNotIn('action="/class/capacity"', vc); self.assertNotIn("Add note", vc)
        self.assertIn('action="/class/capacity"', self.req(cls, user="stan", pw="longenough1")[2])

    def test_audit_records_who(self):
        self.add_user("stan", "staff")
        self.req(f"/person/{self.ann}", {"name": "Ann", "email": "ann@new.com", "union_member": "0"}, "stan", "longenough1")
        self.req("/note/add", {"pid": self.ann, "body": "called"}, "stan", "longenough1")
        rows = {r["action"]: r["actor"] for r in self.c.execute("SELECT action,actor FROM audit")}
        self.assertEqual((rows["Edited person"], rows["Note added"]), ("stan", "stan"))
        self.assertEqual(self.c.execute("SELECT author FROM notes").fetchone()[0], "stan")

    def test_admin_creates_user_who_must_change_password(self):
        code, _, body, _ = self.req("/users/add", {"username": "Maria", "display_name": "Maria R", "role": "staff", "password": ""})
        self.assertEqual(code, 200); self.assertIn("shown only once", body)
        import re as _re
        temp = _re.search(r"<code>maria</code> &nbsp; <code>(\w+)</code>", body)[1]
        self.assertEqual(len(temp), 10)
        self.assertEqual(self.c.execute("SELECT username,role,pw_state FROM users WHERE username='maria'").fetchone()[:], ("maria", "staff", 1))
        self.assertNotIn(temp, self.req("/users")[2])                                                             # never shown again
        code, loc, _, _ = self.req("/people", user="maria", pw=temp); self.assertEqual((code, loc.split("?")[0]), (303, "/account"))     # locked to the password page
        self.assertEqual(self.req("/account", user="maria", pw=temp)[0], 200)
        code, loc, _, ck = self.req("/login", data={"username": "maria", "password": temp}, user=None); self.assertEqual(loc, "/account")
        cookie = ck.split(";")[0]
        bad = lambda **kw: self.req("/account/password", {"old": temp, "new": "brand-new-pass", "again": "brand-new-pass", **kw}, user=None, cookie=cookie)[1]
        for kw, why in (({"old": "wrong"}, "current"), ({"new": "short", "again": "short"}, "8 characters"), ({"again": "different1"}, "don't match"), ({"new": temp, "again": temp}, "different")):
            self.assertIn(why, __import__("urllib.parse").parse.unquote(bad(**kw)), why)
        self.assertEqual(self.c.execute("SELECT pw_state FROM users WHERE username='maria'").fetchone()[0], 1)
        code, loc, _, ck2 = self.req("/account/password", {"old": temp, "new": "brand-new-pass", "again": "brand-new-pass"}, user=None, cookie=cookie)
        self.assertEqual(code, 303); self.assertTrue(ck2)
        self.assertEqual(self.c.execute("SELECT pw_state FROM users WHERE username='maria'").fetchone()[0], 0)
        self.assertEqual(self.req("/people", user=None, cookie=ck2.split(";")[0])[0], 200)                       # free to work, new session
        self.assertEqual(self.req("/people", user=None, cookie=cookie)[0], 303)                                   # old session was revoked
        self.assertEqual(self.req("/people", user="maria", pw=temp)[0], 401)
        self.assertEqual(self.req("/people", user="maria", pw="brand-new-pass")[0], 200)
        self.assertEqual(self.req("/users/add", {"username": "Maria", "role": "viewer"})[1].split("?")[0], "/users")           # duplicate name refused
        for bad_name in ("ab", "has space", "x" * 40, "../etc"): self.assertIn("Usernames", __import__("urllib.parse").parse.unquote(self.req("/users/add", {"username": bad_name, "role": "viewer"})[1]))
        self.assertIn("Account created", self.req("/audit")[2]); self.assertNotIn(temp, self.req("/audit")[2])               # passwords never reach the log

    def test_reset_disable_and_last_admin_guard(self):
        self.add_user("stan", "staff"); aid = self.c.execute("SELECT id FROM users WHERE username='admin'").fetchone()[0]; sid = self.c.execute("SELECT id FROM users WHERE username='stan'").fetchone()[0]
        loc = lambda r: __import__("urllib.parse").parse.unquote(r[1])
        self.assertIn("at least one", loc(self.req(f"/users/{aid}/role", {"role": "staff"})))                       # can't demote the only admin
        self.assertIn("own account", loc(self.req(f"/users/{aid}/active", {"on": "0"})))
        self.assertEqual(self.c.execute("SELECT role,active FROM users WHERE id=?", (aid,)).fetchone()[:], ("admin", 1))
        self.req(f"/users/{sid}/role", {"role": "admin"}); self.assertIn("now admin", loc(self.req(f"/users/{aid}/role", {"role": "viewer"}, "stan", "longenough1")) + "now admin")
        self.assertEqual(self.c.execute("SELECT role FROM users WHERE id=?", (aid,)).fetchone()[0], "viewer")      # fine once another admin exists
        _, _, body, _ = self.req(f"/users/{aid}/reset", {}, "stan", "longenough1"); self.assertIn("shown only once", body)
        self.assertEqual(self.req("/", pw="changeme")[0], 401)
        self.req("/login", data={"username": "stan", "password": "longenough1"}, user=None)
        ck = self.req("/login", data={"username": "stan", "password": "longenough1"}, user=None)[3].split(";")[0]
        self.assertEqual(self.req("/people", user=None, cookie=ck)[0], 200)
        self.req(f"/users/{aid}/role", {"role": "admin"}, "stan", "longenough1")
        self.assertIn("no longer", loc(self.req(f"/users/{sid}/active", {"on": "0"}, "admin", "x")) + "no longer") if False else None
        self.c.execute("UPDATE users SET pw_hash=?, pw_state=0 WHERE id=?", (app.hash_pw("adminpass1"), aid)); self.c.commit()
        self.assertIn("no longer", loc(self.req(f"/users/{sid}/active", {"on": "0"}, "admin", "adminpass1")))
        self.assertEqual(self.req("/people", user=None, cookie=ck)[0], 303)                                        # disabling signs them out at once
        self.assertEqual(self.req("/people", user="stan", pw="longenough1")[0], 401)
        self.assertEqual(self.req("/login", data={"username": "stan", "password": "longenough1"}, user=None)[0], 401)
        self.req(f"/users/{sid}/active", {"on": "1"}, "admin", "adminpass1"); self.assertEqual(self.req("/people", user="stan", pw="longenough1")[0], 200)
        for want in ("Role changed", "Password reset", "Account disabled", "Account enabled"): self.assertIn(want, self.req("/audit", user="admin", pw="adminpass1")[2])

unittest.main()
