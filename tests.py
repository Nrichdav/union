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

unittest.main()
