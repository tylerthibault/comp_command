"""One-time, owner-local browser bootstrap; no persistent account/password.

The launch token is conveyed through a private HTML file, not a command-line
argument or terminal output. Cookie auth is isolated on an unpredictable
localhost hostname (cookies do not otherwise distinguish TCP ports).
"""
from html import escape
from http import HTTPStatus
import os
from pathlib import Path
import secrets
import sys
import tempfile
import threading
import time
from urllib.parse import parse_qs, urlencode, urlsplit
import webbrowser

LAUNCH_SECONDS = 300
COOKIE_NAME = "compcommand_owner"


class DashboardSession:
    def __init__(self, port):
        self.authority = f"cc-{secrets.token_hex(16)}.localhost:{port}"
        self.url = f"http://{self.authority}/"
        self._token = secrets.token_urlsafe(32)
        self._cookie = secrets.token_urlsafe(32)
        self._expires = time.monotonic() + LAUNCH_SECONDS
        self._directory = None
        self._lock = threading.Lock()

    def launch_file(self):
        """Write a private meta-refresh file; never pass the token to open(1)."""
        with self._lock:
            if self._token is None or time.monotonic() > self._expires:
                raise ValueError("The one-time dashboard launch expired.")
            if self._directory is None:
                self._directory = tempfile.TemporaryDirectory(prefix="compcommand-launch-")
            path = Path(self._directory.name) / "dashboard.html"
            url = self.url + "launch?" + urlencode({"token": self._token})
            markup = ('<!doctype html><html lang="en"><head><meta charset="utf-8">'
                      '<meta name="referrer" content="no-referrer">'
                      f'<meta http-equiv="refresh" content="0;url={escape(url, quote=True)}">'
                      '<title>Opening CompCommand</title></head><body>'
                      '<p>Opening your private CompCommand dashboard…</p></body></html>')
            fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
            with os.fdopen(fd, "w", encoding="utf-8") as output:
                output.write(markup)
            return path.as_uri()

    def _cleanup(self):
        if self._directory is not None:
            try:
                self._directory.cleanup()
            except OSError:
                # Expired/used tokens are invalid even if cleanup fails.
                pass
            self._directory = None

    def close(self):
        with self._lock:
            self._token = None
            self._cookie = None
            self._cleanup()

    @staticmethod
    def _equal(a, b):
        return isinstance(a, str) and isinstance(b, str) and secrets.compare_digest(
            a.encode("utf-8"), b.encode("utf-8"))

    def consume(self, candidate):
        with self._lock:
            if time.monotonic() > self._expires:
                self._token = None
                self._cleanup()
            if not self._equal(candidate, self._token):
                return False
            self._token = None
            self._cleanup()
            return True

    def authenticated(self, handler):
        # Cookies ignore ports. Scope to this instance's random host and
        # reject ambiguous/multiple cookies instead of silently picking one.
        if handler.headers.get_all("Host", []) != [self.authority]:
            return False
        headers = handler.headers.get_all("Cookie", [])
        if len(headers) != 1 or len(headers[0]) > 8192:
            return False
        values = []
        for field in headers[0].split(";"):
            key, sep, value = field.strip().partition("=")
            if sep and key == COOKIE_NAME:
                values.append(value)
        return len(values) == 1 and self._equal(values[0], self._cookie)

    def handle_launch(self, handler):
        """Only GET, exact random authority and secret, top-level navigation.

        Local file navigation is cross-site in some browsers. That is accepted
        solely for this one token redemption, never for reads, forms or jobs.
        """
        parsed = urlsplit(handler.path)
        headers = handler.headers
        if (handler.command != "GET" or parsed.scheme or parsed.netloc or
                parsed.path != "/launch" or
                handler.client_address[0] != "127.0.0.1" or
                headers.get_all("Host", []) != [self.authority] or
                headers.get_all("Origin", []) not in ([], ["null"]) or
                headers.get_all("Sec-Fetch-Mode", []) not in ([], ["navigate"]) or
                headers.get_all("Sec-Fetch-Dest", []) not in ([], ["document"]) or
                headers.get_all("Sec-Fetch-Site", []) not in
                ([], ["none"], ["same-origin"], ["same-site"], ["cross-site"])):
            handler._error("Dashboard launch refused.", HTTPStatus.FORBIDDEN)
            return
        try:
            query = parse_qs(parsed.query, keep_blank_values=True, max_num_fields=1)
        except ValueError:
            query = {}
        token = query.get("token", [])
        if set(query) != {"token"} or len(token) != 1 or not self.consume(token[0]):
            handler._error("This one-time dashboard launch is invalid or expired.", HTTPStatus.FORBIDDEN)
            return
        # A same-site meta refresh is used instead of a redirect chain so
        # Strict cookies are included even when a local file initiated the
        # launch. No token is in the destination, and no referrer is sent.
        # Only this fixed response is exempt from the normal Basic auth.
        body = (b'<!doctype html><html lang="en"><head><meta charset="utf-8">'
                b'<meta http-equiv="refresh" content="0;url=/">'
                b'<meta name="referrer" content="no-referrer">'
                b'<title>Opening CompCommand</title></head>'
                b'<body><a href="/">Open dashboard</a></body></html>')
        handler.send_response(HTTPStatus.OK)
        handler.send_header("Content-Type", "text/html; charset=utf-8")
        handler.send_header("Cache-Control", "no-store")
        handler.send_header("Referrer-Policy", "no-referrer")
        handler.send_header("X-Content-Type-Options", "nosniff")
        handler.send_header("X-Frame-Options", "DENY")
        handler.send_header("Content-Security-Policy", "default-src 'none'; frame-ancestors 'none'; base-uri 'none'")
        handler.send_header("Set-Cookie", f"{COOKIE_NAME}={self._cookie}; Path=/; HttpOnly; SameSite=Strict")
        handler.send_header("Content-Length", str(len(body)))
        handler.send_header("Connection", "close")
        handler.end_headers()
        handler.wfile.write(body)


def open_dashboard_browser(server, open_browser=True):
    """Launch a browser, with Basic fallback only at an interactive terminal."""
    print(f"CompCommand owner dashboard: {server.url}", flush=True)
    if open_browser:
        try:
            if webbrowser.open(server.browser_session.launch_file(), new=1):
                print("Opening the dashboard with one-time local sign-in.", flush=True)
                return True
        except (OSError, ValueError, webbrowser.Error):
            pass
        print("The browser could not open automatically.", flush=True)
    if sys.stdin.isatty() and sys.stdout.isatty():
        print(f"Username: owner\nOne-session passcode: {server.owner_password}\n"
              "Enter these in the direct local browser prompt. Never share the passcode.", flush=True)
    else:
        print("Manual sign-in credentials are not printed outside a local interactive terminal.", flush=True)
    return False
