import hmac
import os
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, urlparse

import requests
from bs4 import BeautifulSoup

# --- CONFIG (set these in Render -> Environment Variables) ---
CALENDAR_URL = "https://testcisia.it/calendario.php?tolc=cents&l=gb&lingua=inglese"
BOOKING_URL = "https://testcisia.it/studenti_tolc/index_tolc.php"
NTFY_TOPIC = os.environ.get("NTFY_TOPIC", "").strip()
CHECK_KEY = os.environ.get("CHECK_KEY", "").strip()  # optional secret for /check and /test

CLOSED_WORDS = (
    "not longer available",
    "no longer available",
    "not available",
    "unavailable",
    "not bookable",
    "not yet",
    "not open",
    "not active",
    "non prenotabile",
    "non più disponibile",
    "non disponibile",
    "non attivo",
    "non aperto",
    "non aperte",
    "posti esauriti",
    "esauriti",
    "esaurito",
    "fully booked",
    "sold out",
    "exhausted",
    "closed",
    "chiuso",
    "chiusa",
    "scaduto",
    "expired",
    "soon",
)

OPEN_WORDS = (
    "bookable",
    "available",
    "registrations open",
    "open",
    "prenotabile",
    "disponibile",
    "disponibili",
    "iscrizioni aperte",
    "aperto",
    "aperte",
)

HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
        "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
    )
}

_lock = threading.Lock()
_state = {"seen_open": set(), "consecutive_errors": 0}


def push(
    title: str,
    body: str,
    priority: str = "high",
    click_url: str = BOOKING_URL,
    with_actions: bool = False,
) -> tuple[bool, str]:
    if not NTFY_TOPIC:
        msg = "NTFY_TOPIC env var not set"
        print(f"[warn] {msg}; skipping push.")
        return False, msg
    if any(ch in NTFY_TOPIC for ch in ("/", " ", '"', "'")):
        msg = "NTFY_TOPIC looks invalid (remove quotes, spaces, or https://ntfy.sh/ prefix)"
        print(f"[warn] {msg}")
        return False, msg

    headers = {
        "Title": title,
        "Priority": priority,
        "Tags": "rotating_light" if priority == "urgent" else "warning",
        "Click": click_url,
    }
    if with_actions:
        headers["Actions"] = (
            f"view, Book Now, {BOOKING_URL}; view, View Calendar, {CALENDAR_URL}"
        )
    try:
        resp = requests.post(
            f"https://ntfy.sh/{NTFY_TOPIC}",
            data=body.encode("utf-8"),
            headers=headers,
            timeout=10,
        )
        detail = f"HTTP {resp.status_code}"
        if not resp.ok:
            detail += f" - {resp.text.strip()[:200]}"
        print(f"[ntfy] {detail}")
        return resp.ok, detail
    except Exception as exc:
        print(f"[ntfy error] {exc}")
        return False, str(exc)


def is_row_open(cols: list[str], row_text: str) -> bool:
    if len(cols) >= 8:
        seats_col = cols[5].strip()
        state_col = cols[6].strip().lower()
        if any(word in state_col for word in CLOSED_WORDS):
            return False
        is_zero = seats_col.isdigit() and int(seats_col) == 0
        no_seats = (
            seats_col.lower() in ("", "n/a")
            or is_zero
            or set(seats_col) <= set("-–— ")
        )
        if no_seats:
            if is_zero:
                return False
            return any(word in state_col for word in OPEN_WORDS)
        return True
    lower = row_text.lower()
    return not any(word in lower for word in CLOSED_WORDS)


def check_open_home_seats() -> tuple[list[str], int]:
    resp = requests.get(CALENDAR_URL, headers=HEADERS, timeout=15)
    resp.raise_for_status()
    soup = BeautifulSoup(resp.text, "html.parser")
    open_hits = []
    home_row_count = 0

    for row in soup.select("table tr"):
        cols = [c.get_text(" ", strip=True) for c in row.find_all("td")]
        if len(cols) < 5:
            continue
        row_text = " | ".join(cols)
        upper = row_text.upper()
        if "CENT@HOME" not in upper and "CENT@CASA" not in upper:
            continue
        home_row_count += 1
        if is_row_open(cols, row_text):
            open_hits.append(row_text)

    return open_hits, home_row_count


def run_single_check() -> tuple[int, str]:
    if not _lock.acquire(blocking=False):
        return 200, "skipped: previous check still running"
    try:
        open_hits, home_row_count = check_open_home_seats()
        if home_row_count == 0:
            _state["consecutive_errors"] += 1
            if _state["consecutive_errors"] == 5:
                push(
                    "Watcher Needs Check",
                    "Parsed 0 CENT@HOME rows 5 times in a row. CISIA may have changed HTML or blocked the cloud IP.",
                    priority="high",
                    click_url=CALENDAR_URL,
                )
            return 500, f"warn: 0 remote rows (streak={_state['consecutive_errors']})"

        _state["consecutive_errors"] = 0
        current_set = set(open_hits)
        brand_new = current_set - _state["seen_open"]

        if brand_new:
            msg = "\n\n".join(brand_new)
            push(
                "CENT@HOME SEAT OPEN!",
                msg,
                priority="urgent",
                click_url=BOOKING_URL,
                with_actions=True,
            )

        _state["seen_open"] = current_set
        return 200, f"ok: {home_row_count} remote rows, {len(current_set)} open"
    except Exception as exc:
        _state["consecutive_errors"] += 1
        if _state["consecutive_errors"] == 5:
            push(
                "Watcher Error",
                f"5 straight errors on cloud server: {exc}",
                priority="high",
                click_url=CALENDAR_URL,
            )
        return 500, f"error: {exc}"
    finally:
        _lock.release()


class Handler(BaseHTTPRequestHandler):
    def _send(self, code: int, text: str) -> None:
        data = text.encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", "text/plain; charset=utf-8")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def _is_authorized(self, parsed) -> bool:
        if not CHECK_KEY:
            return True
        given = parse_qs(parsed.query).get("key", [""])[0]
        return hmac.compare_digest(given, CHECK_KEY)

    def do_GET(self) -> None:
        parsed = urlparse(self.path)
        if parsed.path in ("/", "/health"):
            self._send(200, "alive")
            return
        if parsed.path == "/test":
            if not self._is_authorized(parsed):
                self._send(403, "forbidden")
                return
            ok, detail = push(
                "Test Alert - CEnT-S Watcher",
                "If your phone buzzed loudly and tapping Book Now opens CISIA login, everything works!",
                priority="urgent",
                click_url=BOOKING_URL,
                with_actions=True,
            )
            self._send(200 if ok else 500, f"ntfy test {'ok' if ok else 'failed'}: {detail}")
            return
        if parsed.path == "/check":
            if not self._is_authorized(parsed):
                self._send(403, "forbidden")
                return
            code, msg = run_single_check()
            self._send(code, msg)
            return
        self._send(404, "not found")


if __name__ == "__main__":
    port = int(os.environ.get("PORT", "10000"))
    print(f"CEnT-S check server listening on port {port}...")
    ThreadingHTTPServer(("0.0.0.0", port), Handler).serve_forever()
