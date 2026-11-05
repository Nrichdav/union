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

Open http://localhost:8080 and log in with user `admin`, password `changeme`.
**Change the password under Settings first.**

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
- **Classes** shows rosters and lets you mark attendance, singly or in bulk. It also exports a roster CSV.
- **Settings** covers the API key, forms, imports, password and data reset.

Cards can be checked against the public lookups for WA MAST (LCB) and Food Handler (Tacoma-Pierce County Health Department).

## Tests

```bash
python3 tests.py
```

The tests run against a mock JotForm API, so no real key is needed.

## Data and security

All data lives in `dashboard.db` (SQLite) next to `app.py`. It holds your API key and member information, and it is excluded from git via `.gitignore`. Don't commit it. The password is hashed, and access is protected by HTTP Basic login.
