"""Barber booking DEMO: clients request a slot, the barber approves or declines.

Clients never log in. Only the barber has a login (everything under /admin).
"""
import hmac
import logging
import os
import re
import threading
import time
from collections import Counter
from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from flask import (Flask, abort, flash, redirect, render_template, request,
                   send_from_directory, session, url_for)
from werkzeug.exceptions import HTTPException
from werkzeug.middleware.proxy_fix import ProxyFix
from werkzeug.security import check_password_hash

import airtable_service as at
import security

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
log = logging.getLogger("barber")

APP_ENV = os.environ.get("APP_ENV", "development")
IS_PROD = APP_ENV == "production"

app = Flask(__name__)
app.config.update(
    SECRET_KEY=os.environ["SECRET_KEY"],            # signs the session cookie
    SESSION_COOKIE_HTTPONLY=True,                   # JavaScript cannot read it
    SESSION_COOKIE_SECURE=IS_PROD,                  # HTTPS only in production
    SESSION_COOKIE_SAMESITE="Lax",
    PERMANENT_SESSION_LIFETIME=timedelta(hours=2),  # used for the admin session
    MAX_CONTENT_LENGTH=16 * 1024,                   # 16 KB is plenty for our forms
)
if IS_PROD:
    # Render puts one proxy in front of us. Trust exactly one hop so that
    # request.remote_addr is the real client IP and request.is_secure is right.
    app.wsgi_app = ProxyFix(app.wsgi_app, x_for=1, x_proto=1, x_host=1)

security.init_app(app, IS_PROD)  # HTTPS redirect, CSRF, security headers

ADMIN_USERNAME = os.environ["ADMIN_USERNAME"]
ADMIN_PASSWORD_HASH = os.environ["ADMIN_PASSWORD_HASH"]

try:
    LOCAL_TZ = ZoneInfo("Africa/Johannesburg")
except ZoneInfoNotFoundError:  # no tz database on this machine; SAST is a fixed UTC+2
    LOCAL_TZ = timezone(timedelta(hours=2))

SERVICES = ("Haircut", "Fade", "Beard trim", "Cut and beard")  # allow list
HORIZON_DAYS = 21
ADMIN_SESSION_SECONDS = 2 * 60 * 60

NAME_RE = re.compile(r"^[A-Za-z\u00C0-\u024F][A-Za-z\u00C0-\u024F .'\-]{1,59}$")
PHONE_RE = re.compile(r"^(?:\+27|0027|27|0)([1-9]\d{8})$")
SLOT_KEY_RE = re.compile(r"^\d{8}T\d{4}Z$")
TIER_RANK = {"Regular": 0, "Returning": 1, "New": 2}

GENERIC_REFUSAL = "Sorry, we could not take this request. Please contact the shop directly."

form_limiter = security.RateLimiter(limit=10, window_seconds=60)            # request form, per IP
login_failures = security.RateLimiter(limit=5, window_seconds=15 * 60)      # failed admin logins, per IP
submission_lock = threading.Lock()   # one request submission at a time
decision_lock = threading.Lock()     # one approve/decline at a time


# ------------------------------------------------------------------ helpers
def mask_phone(phone):
    """For logs only: +27******123. We never log a full number."""
    return phone[:3] + "******" + phone[-3:] if phone else ""


def normalise_phone(raw):
    cleaned = re.sub(r"[ \-()]", "", raw or "")
    m = PHONE_RE.match(cleaned)
    return "+27" + m.group(1) if m else None


def is_locked(slot, now):
    """Regulars only until 'Opens to everyone at' passes. After that it is open to everyone."""
    return slot["visible_to"] == "Regulars only" and (slot["opens_at"] is None or slot["opens_at"] > now)


def slot_state(slot, now, requested_ids):
    status = slot["status"]
    if status == "Booked":
        return "taken"
    if status not in ("Open", "Pending"):
        return None  # Blocked (or unknown): hidden from the public
    if status == "Open" and is_locked(slot, now):
        return "locked"
    if status == "Pending" or slot["id"] in requested_ids:
        return "requested"
    return "open"


def public_slots():
    """Slots for the public pages. Contains no record IDs, names or phone numbers."""
    now = datetime.now(timezone.utc)
    horizon = now + timedelta(days=HORIZON_DAYS)
    requested_ids = {r["slot_id"] for r in at.list_requests("Pending")}
    out = []
    for s in at.list_upcoming_slots():
        if s["start"] > horizon:
            break
        state = slot_state(s, now, requested_ids)
        if state is None:
            continue
        local = s["start"].astimezone(LOCAL_TZ)
        end = s["end"].astimezone(LOCAL_TZ) if s["end"] else None
        label = {"open": "Open", "requested": "Requested", "taken": "Taken"}.get(state)
        if state == "locked":
            label = "Regulars only"
            if s["opens_at"]:
                label += " until " + s["opens_at"].astimezone(LOCAL_TZ).strftime("%a %d %b %H:%M")
        out.append({
            "key": s["key"],
            "state": state,
            "label": label,
            "requestable": s["status"] == "Open" and state in ("open", "requested", "locked"),
            "date": local.date(),
            "day_label": local.strftime("%A %d %B"),
            "time": local.strftime("%H:%M") + (end.strftime("–%H:%M") if end else ""),
        })
    return out


def group_by_day(slots):
    days = []
    for s in slots:
        if not days or days[-1]["date"] != s["date"]:
            days.append({"date": s["date"], "label": s["day_label"], "slots": []})
        days[-1]["slots"].append(s)
    return days


# ------------------------------------------------------------------ public pages
@app.get("/")
def index():
    return render_template("index.html", days=group_by_day(public_slots()))


def process_request_form(form):
    """Run the checks in order. Return an error message, or None when the request was saved."""
    name = (form.get("name") or "").strip()
    service = form.get("service") or ""
    slot_key = form.get("slot") or ""

    if not NAME_RE.match(name):
        return "Please enter your name using letters only (2 to 60 characters)."
    phone = normalise_phone(form.get("phone"))
    if not phone:
        return "Please enter a valid South African cell number, for example 082 123 4567."
    if service not in SERVICES:
        return "Please choose a service from the list."
    if not SLOT_KEY_RE.match(slot_key):
        return "Please choose a time slot."
    if form.get("consent") != "yes":
        return "Please tick the box to agree to the privacy notice."

    with submission_lock:
        client = at.find_client_by_phone(phone) or at.create_client(name, phone)
        if client["blacklisted"]:
            log.info("Blocked request from blacklisted client %s", mask_phone(phone))
            return GENERIC_REFUSAL  # never reveals why

        now = datetime.now(timezone.utc)
        slot = at.get_slot_by_key(slot_key)
        if slot is None or slot["start"] <= now or slot["status"] != "Open":
            return "Sorry, that slot is no longer available. Please pick another."
        if is_locked(slot, now) and client["tier"] != "Regular":
            return "That slot is reserved for regular clients for now. Please pick another."

        mine = [r for r in at.list_requests("Pending") if r["client_id"] == client["id"]]
        if any(r["slot_id"] == slot["id"] for r in mine):
            return "You have already requested this slot."
        if client["tier"] == "New" and mine:
            return "You already have a request waiting. Please wait for the barber to reply first."

        at.create_request(client["id"], slot["id"], service)
        log.info("New request from %s", mask_phone(phone))
    return None


@app.route("/request", methods=["GET", "POST"])
def request_form():
    values = {}
    error = None
    if request.method == "POST":
        if not form_limiter.allow(request.remote_addr or "unknown"):
            log.warning("Request form rate limit hit")
            abort(429)
        if request.form.get("website"):  # honeypot: real people never see this field
            log.info("Honeypot triggered")
            return redirect(url_for("request_received"))
        error = process_request_form(request.form)
        if error is None:
            return redirect(url_for("request_received"))  # redirect so a refresh cannot resubmit
        values = {k: request.form.get(k, "")[:80] for k in ("name", "phone", "service", "slot")}
    else:
        key = request.args.get("slot", "")
        values["slot"] = key if SLOT_KEY_RE.match(key) else ""

    slots = [s for s in public_slots() if s["requestable"]]
    return render_template("request_form.html", days=group_by_day(slots), services=SERVICES,
                           v=values, error=error), (400 if error else 200)


@app.get("/request/received")
def request_received():
    return render_template("confirmation.html")


@app.get("/privacy")
def privacy():
    return render_template("privacy.html")


@app.get("/cookies")
def cookies():
    return render_template("cookies.html")


@app.get("/robots.txt")
def robots():
    return send_from_directory(app.static_folder, "robots.txt", mimetype="text/plain")


@app.get("/healthz")
def healthz():
    return "ok"


# ------------------------------------------------------------------ admin
def admin_session_valid():
    if session.get("admin") is True and time.time() - session.get("login_at", 0) < ADMIN_SESSION_SECONDS:
        return True
    session.clear()
    return False


@app.before_request
def require_admin_login():
    """Every /admin URL needs a login, except the login page itself."""
    if request.path.startswith("/admin") and request.endpoint != "admin_login":
        if not admin_session_valid():
            return redirect(url_for("admin_login"))


@app.route("/admin/login", methods=["GET", "POST"])
def admin_login():
    if request.method == "POST":
        ip = request.remote_addr or "unknown"
        if login_failures.is_blocked(ip):
            log.warning("Admin login blocked (too many failures) from %s", ip)
            abort(429)
        username = request.form.get("username", "")[:100]
        password = request.form.get("password", "")[:200]
        # Always check both parts so a wrong username and a wrong password look the same.
        user_ok = hmac.compare_digest(username.encode(), ADMIN_USERNAME.encode())
        pass_ok = check_password_hash(ADMIN_PASSWORD_HASH, password)
        if user_ok and pass_ok:
            login_failures.clear(ip)
            # Start from an empty session so nothing from before login carries over.
            # (Flask sessions are signed cookies, so a fresh session means a fresh cookie and CSRF token.)
            session.clear()
            session["admin"] = True
            session["login_at"] = time.time()
            session.permanent = True
            log.info("Admin login OK from %s", ip)
            return redirect(url_for("admin_dashboard"))
        login_failures.record(ip)
        log.warning("Admin login failed from %s", ip)
        time.sleep(0.8)  # small delay slows down guessing
        flash("Incorrect username or password.", "error")
        return render_template("admin_login.html"), 401
    return render_template("admin_login.html")


@app.post("/admin/logout")
def admin_logout():
    session.clear()
    log.info("Admin logout")
    return redirect(url_for("admin_login"))


@app.get("/admin")
def admin_dashboard():
    pending = at.list_requests("Pending")
    slots = {s["id"]: s for s in at.list_upcoming_slots()}
    pending = [r for r in pending if r["slot_id"] in slots]
    clients = at.get_clients({r["client_id"] for r in pending})
    per_slot = Counter(r["slot_id"] for r in pending)
    rows = []
    for r in pending:
        c = clients.get(r["client_id"])
        if not c:
            continue
        local = slots[r["slot_id"]]["start"].astimezone(LOCAL_TZ)
        rows.append({
            "number": r["number"], "name": c["name"], "tier": c["tier"], "visits": c["visits"],
            "strikes": c["strikes"], "service": r["service"], "created": r["created"],
            "when": local.strftime("%A %d %B, %H:%M"), "competing": per_slot[r["slot_id"]],
        })
    rows.sort(key=lambda x: (TIER_RANK.get(x["tier"], 3), x["created"]))  # Regulars first
    return render_template("admin_dashboard.html", rows=rows)


@app.post("/admin/requests/<int:number>/approve")
def admin_approve(number):
    with decision_lock:
        req = at.get_request_by_number(number)
        if not req or req["status"] != "Pending":
            flash("That request has already been handled.", "error")
            return redirect(url_for("admin_dashboard"))
        slot = at.get_slot(req["slot_id"])
        if slot["status"] != "Open" or slot["start"] <= datetime.now(timezone.utc):
            flash("That slot is no longer open. Please decline the request.", "error")
            return redirect(url_for("admin_dashboard"))
        others = [r["id"] for r in at.list_requests("Pending")
                  if r["slot_id"] == req["slot_id"] and r["id"] != req["id"]]
        at.approve_request(req, req["client_id"], others)
    log.info("Admin approved request #%s (declined %d others)", number, len(others))
    flash("Approved. Other requests for that slot were declined.", "ok")
    return redirect(url_for("admin_dashboard"))


@app.post("/admin/requests/<int:number>/decline")
def admin_decline(number):
    with decision_lock:
        req = at.get_request_by_number(number)
        if not req or req["status"] != "Pending":
            flash("That request has already been handled.", "error")
            return redirect(url_for("admin_dashboard"))
        at.decline_request(req["id"])
    log.info("Admin declined request #%s", number)
    flash("Declined.", "ok")
    return redirect(url_for("admin_dashboard"))


@app.get("/admin/bookings")
def admin_bookings():
    booked = [s for s in at.list_upcoming_slots() if s["status"] == "Booked"]
    clients = at.get_clients({cid for s in booked for cid in s["client_ids"]})
    services = at.approved_services_by_slot()
    rows = []
    for s in booked:
        c = clients.get((s["client_ids"] or [None])[0], {})
        rows.append({
            "when": s["start"].astimezone(LOCAL_TZ).strftime("%A %d %B, %H:%M"),
            "name": c.get("name", "Unknown"), "tier": c.get("tier", ""), "phone": c.get("phone", ""),
            "service": services.get(s["id"], ""),
        })
    return render_template("admin_bookings.html", rows=rows)


@app.get("/admin/slots")
def admin_slots():
    now = datetime.now(timezone.utc)
    rows = []
    for s in at.list_upcoming_slots():
        if s["start"] > now + timedelta(days=HORIZON_DAYS):
            break
        local = s["start"].astimezone(LOCAL_TZ)
        rows.append({
            "key": s["key"], "status": s["status"], "date": local.date(),
            "day_label": local.strftime("%A %d %B"), "time": local.strftime("%H:%M"),
            "can_toggle": s["status"] in ("Open", "Blocked"),
        })
    return render_template("admin_slots.html", days=group_by_day(rows))


@app.post("/admin/slots/<key>/toggle")
def admin_toggle_slot(key):
    if not SLOT_KEY_RE.match(key):
        abort(404)
    slot = at.get_slot_by_key(key)
    if slot is None:
        abort(404)
    if slot["status"] == "Open":
        at.set_slot_status(slot["id"], "Blocked")
    elif slot["status"] == "Blocked":
        at.set_slot_status(slot["id"], "Open")
    else:
        flash("Only Open or Blocked slots can be changed.", "error")
        return redirect(url_for("admin_slots"))
    log.info("Admin toggled slot %s", key)
    return redirect(url_for("admin_slots"))


# ------------------------------------------------------------------ errors
MESSAGES = {
    400: "That request could not be understood.",
    403: "That action was not allowed. Please go back, refresh the page and try again.",
    404: "We could not find that page.",
    405: "That action is not allowed.",
    413: "That request was too large.",
    429: "Too many attempts. Please wait a few minutes and try again.",
    500: "Something went wrong on our side. Please try again later.",
}


@app.errorhandler(HTTPException)
def http_error(e):
    code = e.code or 500
    return render_template("error.html", code=code, message=MESSAGES.get(code, MESSAGES[500])), code


@app.errorhandler(Exception)
def unexpected_error(e):
    log.exception("Unhandled error")  # details go to the server log only, never to the visitor
    return render_template("error.html", code=500, message=MESSAGES[500]), 500


if __name__ == "__main__":
    # Local development only. In production gunicorn runs the app and debug stays off.
    app.run(debug=not IS_PROD, port=5000)
