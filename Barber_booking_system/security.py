"""Hand-written security helpers: HTTPS redirect, CSRF, security headers, rate limiting.

Everything here is plain Python so you can read and learn from it.
"""
import hmac
import logging
import secrets
import threading
import time
from collections import deque

from flask import abort, redirect, request, session

log = logging.getLogger("barber.security")

# ---------------------------------------------------------------- CSRF
# A random token is kept in the signed session cookie and also embedded in every
# form. A malicious site cannot read our cookie or our pages, so it cannot send
# a matching token. On every POST we check that the two match.
CSRF_FIELD = "csrf_token"


def get_csrf_token():
    token = session.get("_csrf")
    if not token:
        token = secrets.token_urlsafe(32)
        session["_csrf"] = token
    return token


def _verify_csrf():
    sent = request.form.get(CSRF_FIELD, "")
    expected = session.get("_csrf", "")
    # compare_digest takes the same time however many characters match, so an
    # attacker cannot guess the token one character at a time. It needs bytes
    # because str input must be ASCII only.
    if not sent or not expected or not hmac.compare_digest(sent.encode(), expected.encode()):
        log.warning("CSRF check failed on %s", request.path)
        abort(403)


# ---------------------------------------------------------------- Rate limiting
class RateLimiter:
    """Allow at most `limit` events per `window` seconds for each key (e.g. an IP).

    This lives in this process's memory. That is fine for a demo on one server.
    A multi server setup would need shared storage (for example Redis), because
    each server would otherwise keep its own separate counts.
    """

    def __init__(self, limit, window_seconds):
        self.limit = limit
        self.window = window_seconds
        self._hits = {}
        self._lock = threading.Lock()

    def _recent(self, key, now):
        hits = self._hits.get(key)
        if hits is None:
            return None
        while hits and hits[0] <= now - self.window:
            hits.popleft()
        if not hits:
            del self._hits[key]
            return None
        return hits

    def allow(self, key):
        """Record one event. Return False if the key is over its limit."""
        now = time.monotonic()
        with self._lock:
            hits = self._recent(key, now)
            if hits is not None and len(hits) >= self.limit:
                return False
            self._hits.setdefault(key, deque()).append(now)
            return True

    def is_blocked(self, key):
        """True if the key has already used up its limit (records nothing)."""
        with self._lock:
            hits = self._recent(key, time.monotonic())
            return hits is not None and len(hits) >= self.limit

    def record(self, key):
        with self._lock:
            self._hits.setdefault(key, deque()).append(time.monotonic())

    def clear(self, key):
        with self._lock:
            self._hits.pop(key, None)


# ---------------------------------------------------------------- Headers
# No inline scripts or styles anywhere, so the policy can be very strict.
CSP = "; ".join([
    "default-src 'none'",
    "script-src 'self'",
    "style-src 'self'",
    "img-src 'self'",
    "font-src 'self'",
    "connect-src 'self'",
    "form-action 'self'",
    "base-uri 'none'",
    "frame-ancestors 'none'",
])


def init_app(app, is_prod):
    """Register the security hooks. Call once, before other before_request hooks."""
    app.jinja_env.globals["csrf_token"] = get_csrf_token

    @app.before_request
    def force_https():
        # ProxyFix (see app.py) makes request.is_secure reflect Render's proxy.
        # /healthz is exempt so Render's health check never gets redirected.
        if is_prod and not request.is_secure and request.path != "/healthz":
            return redirect(request.url.replace("http://", "https://", 1), code=301)

    @app.before_request
    def csrf_protect():
        if request.method in ("POST", "PUT", "PATCH", "DELETE"):
            _verify_csrf()

    @app.after_request
    def add_security_headers(response):
        h = response.headers
        h["Content-Security-Policy"] = CSP
        h["X-Frame-Options"] = "DENY"
        h["X-Content-Type-Options"] = "nosniff"
        # Full URL for same-site links, only the origin for cross-origin ones.
        h["Referrer-Policy"] = "strict-origin-when-cross-origin"
        h["Permissions-Policy"] = "camera=(), microphone=(), geolocation=()"
        if is_prod:
            h["Strict-Transport-Security"] = "max-age=31536000; includeSubDomains"
        if not request.path.startswith("/static/"):
            h["Cache-Control"] = "no-store"  # pages hold CSRF tokens and admin data
        if request.path.startswith("/admin"):
            h["X-Robots-Tag"] = "noindex, nofollow"
        return response
