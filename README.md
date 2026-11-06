# Union Dashboard

A small web dashboard that pulls JotForm signups into one place. It tracks:

- who signed up for which class, and when
- union membership (active / inactive)
- Food Handler and MAST cards, with expiration dates and expiring-soon alerts
- class attendance (completed / no-show)

Python standard library only. There is nothing to install.

## Run

```bash
python3 app.py
```

Open http://localhost:8080 and sign in with user `admin`, password `changeme`.
**Change the password first** (your name at the top right, then *Change password*), then add everyone else under *Settings → Accounts*.

| Environment variable | Default | Purpose |
|---|---|---|
| `HOST` | `127.0.0.1` | Local only by default. Set `0.0.0.0` to share on your network. |
| `PORT` | `8080` | Port to listen on. |
| `DASH_DB` | `./dashboard.db` | SQLite database path. |

## Getting data in

1. **JotForm sync.** In Settings, paste your JotForm API key (US or EU), tick the forms to track, and click *Sync JotForm now*. Form questions are matched to fields (name, email, class, card numbers, expirations and so on) automatically. You can correct the matching per form.
2. **CSV or PDF import.** Upload a signup export or a union roster. A sample CSV is available in the app.
3. **Demo data.** *Load 100 demo people* in Settings fills the dashboard so you can try it out. Erase it any time.

## Pages

- **Dashboard** has totals, expiring/expired card alerts and upcoming classes.
- **People** is searchable and filterable, with a detail page per person.
- **Classes** shows rosters and lets you mark attendance, singly or in bulk. It also exports a roster CSV. Each class can have a **seat limit**: signups past it join a waitlist in signup order and move up automatically when someone drops (the dashboard then tells you to let them know). *Admit now* lets staff seat someone ahead of the line. Set a default limit in Settings.
- **Reminders** emails (and optionally texts) people before their Food Handler / MAST card expires. Connect your own mailbox (SMTP) and, for texts, a Twilio account, all inside the page. Pick the days before expiry (default 30, 14, 7), edit the wording, preview exactly who would be contacted, and turn on the daily automatic run. Each card gets one message per window, texts go only to people marked as opted in, and a staff summary lists anyone you have to reach yourself. Off until you turn it on.
- **Audit log** records who changed what and when (edits, attendance, seat limits, notes, imports, syncs, reminders, sign-ins) and exports to CSV. It cannot be edited from the app.
- **Notes** are a dated history on each person and each class (not a single text box).
- **Accounts** (administrators only): four roles. *Administrator* does everything. *Staff* does day-to-day work but not settings, accounts, reminders setup or the audit log. *Instructor* sees class rosters and marks attendance. *Viewer* is read-only. New and reset accounts get a one-time temporary password and must choose their own at first sign-in. Five wrong passwords lock that name for five minutes.
- **Settings** covers the API key, forms, imports and data reset.

Cards can be checked against the public lookups for WA MAST (LCB) and Food Handler (Tacoma-Pierce County Health Department).

## Tests

```bash
python3 tests.py
```

The tests run against a mock JotForm API, a fake mail server and a fake Twilio, so no real key or account is needed.

## Data and security

All data lives in `dashboard.db` (SQLite) next to `app.py`. It holds your API key and member information, and it is excluded from git via `.gitignore`. Don't commit it. Passwords are hashed, and sign-in uses a login page with a session cookie (HttpOnly, SameSite=Strict); scripts may also use HTTP Basic. The mail password and Twilio token are stored in the same database file, so keep it private. The app speaks plain HTTP, so only expose it beyond your own computer (`HOST=0.0.0.0`) on a network you trust or behind HTTPS.
