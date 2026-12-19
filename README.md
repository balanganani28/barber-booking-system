# Barber booking DEMO (request and approve)

Clients see free slots and *request* one. The barber reviews each request (with the client's loyalty tier) and approves or declines. Clients never log in; only the barber does.

Stack: Python 3.11, Flask, Jinja2, plain HTML/CSS/JS, pyairtable, gunicorn. Nothing else. CSRF protection, security headers and rate limiting are written by hand in `security.py` so you can read them.

## Files

| File | What it does |
|---|---|
| `app.py` | Routes, validation, admin dashboard, error pages |
| `airtable_service.py` | Every Airtable call lives here |
| `security.py` | CSRF, security headers, HTTPS redirect, rate limiter |
| `make_secrets.py` | Prints a password hash and a secret key |
| `templates/`, `static/` | HTML, CSS, one tiny JS file, `robots.txt` |
| `render.yaml`, `requirements.txt` | Deployment |

## Run it on your computer

1. Create an Airtable personal access token with scopes `data.records:read` and `data.records:write`, limited to your base. Note the base ID (starts with `app`).
2. Create a virtual environment and install:
   ```
   python -m venv .venv
   source .venv/bin/activate        # Windows: .venv\Scripts\activate
   pip install -r requirements.txt
   ```
3. Run `python make_secrets.py`. It asks for an admin password and prints `ADMIN_PASSWORD_HASH` and `SECRET_KEY`.
4. Copy `.env.example` to `.env` and fill it in. Put the hash in **single quotes** (it contains `$`). Keep `APP_ENV=development`.
5. This app deliberately has no dotenv library, so load the file into your shell yourself:
   ```
   set -a; source .env; set +a      # macOS / Linux / Git Bash
   python app.py
   ```
   Windows PowerShell: set each one by hand, e.g. `$env:SECRET_KEY="..."`, then `python app.py`.
6. Open http://127.0.0.1:5000 . The barber login is at http://127.0.0.1:5000/admin/login .

Slots are created by your separate script. This app only reads them, blocks/reopens them, and books them.

## Deploy on Render (free tier)

1. Push this folder to a GitHub repository. Check that `.env` is **not** in it.
2. In Render choose **New > Blueprint** (it reads `render.yaml`), or **New > Web Service** with build command `pip install -r requirements.txt` and start command `gunicorn app:app --workers 1 --threads 4 --bind 0.0.0.0:$PORT`.
3. Set these environment variables in the Render dashboard:

   | Variable | Value |
   |---|---|
   | `AIRTABLE_TOKEN` | your Airtable token |
   | `AIRTABLE_BASE_ID` | your base ID |
   | `SECRET_KEY` | from `make_secrets.py` |
   | `ADMIN_USERNAME` | a username you choose |
   | `ADMIN_PASSWORD_HASH` | from `make_secrets.py` |
   | `APP_ENV` | `production` |
   | `PYTHON_VERSION` | `3.11.9` |

4. Deploy, then open your `https://....onrender.com` address and work through the testing checklist.

The free tier sleeps when idle, so the first visit after a quiet period can take 30 to 60 seconds. In production the app redirects HTTP to HTTPS, marks the session cookie Secure and sends HSTS.

We use **one worker** so the in-memory rate limiter sees every request. With several servers you would need shared storage (such as Redis) for the limiter.

## Cookies

Only one strictly necessary cookie (`session`) is used, so a footer notice is enough. **If anyone ever adds analytics, advertising or any other non-essential cookie, the footer notice must become an opt-in banner** (nothing set until the visitor agrees), and `/cookies` must be updated.

## Privacy (POPIA)

`/privacy` is a **template**. Fill in the shop name and Information Officer, confirm where data is stored, and have it reviewed before real use. Delete client records that have been inactive for 12 months.

## Known limits of the demo

- Clients are identified only by phone number (no login), so someone could type another person's number. That is why the barber approves every request.
- Airtable has no transactions, so an approval is several calls in a row.
- Pages read from Airtable on each visit; Airtable allows about 5 requests per second per base.
