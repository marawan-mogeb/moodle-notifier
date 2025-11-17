#!/usr/bin/env python3
"""
moodle_notifier.py

Moodle -> Telegram notifier:
- Loads config from .env / environment variables
- Handles standard Moodle login and common CAS/SSO flows
- Polls dashboard for activity/notifications using multiple selectors
- Sends notifications to a Telegram chat
- Persistent last-seen state, retries, logging, graceful shutdown
"""
import os
import time
import signal
import json
import hashlib
import html
import requests
from pathlib import Path
from dotenv import load_dotenv
from bs4 import BeautifulSoup
from datetime import datetime
from urllib.parse import urljoin, urlparse

# --- Load .env ---
load_dotenv()

# === CONFIGURATION (env / defaults) ===
MOODLE_BASE = os.getenv("MOODLE_BASE", "").strip()
MOODLE_USER = os.getenv("MOODLE_USER", "").strip()
MOODLE_PASS = os.getenv("MOODLE_PASS", "").strip()
TELEGRAM_TOKEN = os.getenv("TELEGRAM_TOKEN", "").strip()
TELEGRAM_CHAT_ID = os.getenv("TELEGRAM_CHAT_ID", "").strip()
CHECK_INTERVAL = max(30, int(os.getenv("CHECK_INTERVAL", "60")))
DEBUG_DUMP = os.getenv("MOODLEBOT_DEBUG", "").lower() in ("1", "true", "yes")

# normalize MOODLE_BASE: ensure scheme and remove trailing login path if present
if MOODLE_BASE:
    parsed = urlparse(MOODLE_BASE)
    if not parsed.scheme:
        MOODLE_BASE = "https://" + MOODLE_BASE
    if MOODLE_BASE.lower().endswith("/login/index.php"):
        MOODLE_BASE = MOODLE_BASE[: -len("/login/index.php")]
    MOODLE_BASE = MOODLE_BASE.rstrip("/")

LOGIN_URL = urljoin(MOODLE_BASE + "/", "login/index.php")
DASHBOARD_URL = urljoin(MOODLE_BASE + "/", "my/")

# Files & paths
BASE_DIR = Path(__file__).parent.resolve()
STATE_FILE = BASE_DIR / "last_seen.txt"
LOG_FILE = BASE_DIR / "moodlebot.log"

# HTTP session
session = requests.Session()
session.headers.update({"User-Agent": "moodlebot/1.0"})

# graceful shutdown flag
stop_requested = False


def _signal_handler(sig, frame):
    global stop_requested
    stop_requested = True


signal.signal(signal.SIGINT, _signal_handler)
signal.signal(signal.SIGTERM, _signal_handler)


# === Utilities ===
def log(msg):
    ts = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    line = f"[{ts}] {msg}"
    print(line)
    try:
        with open(LOG_FILE, "a", encoding="utf-8") as f:
            f.write(line + "\n")
    except Exception:
        pass


def safe_get(url, retries=3, delay=5, timeout=15):
    """GET with retries and logging."""
    for i in range(retries):
        try:
            r = session.get(url, timeout=timeout, allow_redirects=True)
            r.raise_for_status()
            return r
        except Exception as e:
            log(f"⚠️ GET {url} attempt {i+1}/{retries} failed: {e}")
            if i + 1 < retries:
                time.sleep(delay)
    log(f"❌ Giving up on GET {url}")
    return None


def load_last_seen():
    try:
        if STATE_FILE.exists():
            return STATE_FILE.read_text(encoding="utf-8").strip()
    except Exception as e:
        log(f"⚠️ load_last_seen error: {e}")
    return None


def save_last_seen(text):
    try:
        STATE_FILE.write_text(str(text), encoding="utf-8")
    except Exception as e:
        log(f"⚠️ save_last_seen error: {e}")


def validate_config():
    errors = []
    if not MOODLE_BASE:
        errors.append("MOODLE_BASE is required and must be site root (e.g. https://moodle.example.edu)")
    if not MOODLE_USER or not MOODLE_PASS:
        errors.append("MOODLE_USER and MOODLE_PASS are required")
    if not TELEGRAM_TOKEN or not TELEGRAM_CHAT_ID:
        errors.append("TELEGRAM_TOKEN and TELEGRAM_CHAT_ID are required")
    if errors:
        for e in errors:
            log(f"❌ Configuration error: {e}")
        return False
    return True


def make_notification_id(notif):
    """Return stable string id for notification dict."""
    nid = notif.get("id")
    if nid:
        return str(nid)
    s = "|".join([notif.get("message", ""), notif.get("time", ""), notif.get("link", "")])
    return hashlib.sha256(s.encode("utf-8")).hexdigest()


# === Login (Moodle + common SSO) ===
def login(timeout=20):
    """Attempt standard Moodle login; on SSO redirect try login_cas."""
    log("🔐 Logging in to Moodle...")
    try:
        r = session.get(LOGIN_URL, timeout=timeout, allow_redirects=True)
        r.raise_for_status()
    except Exception as e:
        log(f"❌ Failed to fetch login page: {e}")
        return False

    if LOGIN_URL.lower() not in r.url.lower():
        if any(tok in r.url.lower() for tok in ("cas/login", "/sso/", "/idp/", "oauth", "saml", "auth")):
            log(f"🔁 Detected SSO redirect: {r.url}")
            return login_cas(r.url, timeout=timeout)

    soup = BeautifulSoup(r.text, "html.parser")
    form = soup.find("form")
    if not form:
        dash = safe_get(DASHBOARD_URL)
        if dash and ("logout" in dash.text.lower() or MOODLE_USER.lower() in dash.text.lower()):
            log("✅ Already logged in.")
            return True
        log("⚠️ No login form found and not logged in.")
        return False

    action = form.get("action") or r.url
    action = urljoin(r.url, action)

    data = {}
    for inp in form.find_all("input"):
        name = inp.get("name")
        if not name:
            continue
        data[name] = inp.get("value", "")

    placed_user = False
    for key in ("username", "user", "email", "login"):
        if key in data:
            data[key] = MOODLE_USER
            placed_user = True
            break
    if not placed_user:
        data["username"] = MOODLE_USER

    placed_pass = False
    for key in ("password", "pass", "pw"):
        if key in data:
            data[key] = MOODLE_PASS
            placed_pass = True
            break
    if not placed_pass:
        data["password"] = MOODLE_PASS

    try:
        resp = session.post(action, data=data, timeout=timeout, allow_redirects=True)
        resp.raise_for_status()
    except Exception as e:
        log(f"❌ Login POST failed: {e}")
        return False

    dash = safe_get(DASHBOARD_URL)
    if dash and ("logout" in dash.text.lower() or MOODLE_USER.lower() in dash.text.lower()):
        log("✅ Logged in successfully.")
        if DEBUG_DUMP:
            try:
                with open(BASE_DIR / "dashboard_debug.html", "w", encoding="utf-8") as f:
                    f.write(dash.text)
                log("🧾 Saved dashboard_debug.html (DEBUG_MODE)")
            except Exception as e:
                log(f"⚠️ Unable to save debug HTML: {e}")
        return True

    if any(tok in resp.url.lower() for tok in ("cas/login", "/sso/", "/idp/", "oauth", "saml", "auth")):
        return login_cas(resp.url, timeout=timeout)

    log("❌ Login appears unsuccessful (dashboard check).")
    return False


def login_cas(cas_url, timeout=20):
    """Handle common CAS/SSO forms by posting username/password to discovered form."""
    log("🔐 Attempting CAS/SSO login flow...")
    try:
        r = session.get(cas_url, timeout=timeout, allow_redirects=True)
        r.raise_for_status()
    except Exception as e:
        log(f"❌ Failed to fetch CAS page: {e}")
        return False

    soup = BeautifulSoup(r.text, "html.parser")
    form = soup.find("form")
    if not form:
        log("❌ No form found on CAS page.")
        return False

    action = form.get("action") or r.url
    action = urljoin(r.url, action)

    data = {}
    for inp in form.find_all("input"):
        name = inp.get("name")
        if not name:
            continue
        data[name] = inp.get("value", "")

    placed = False
    for key in ("username", "user", "email", "login"):
        if key in data:
            data[key] = MOODLE_USER
            placed = True
            break
    if not placed:
        data["username"] = MOODLE_USER

    pplaced = False
    for key in ("password", "pass", "pw"):
        if key in data:
            data[key] = MOODLE_PASS
            pplaced = True
            break
    if not pplaced:
        data["password"] = MOODLE_PASS

    try:
        post = session.post(action, data=data, timeout=timeout, allow_redirects=True)
        post.raise_for_status()
    except Exception as e:
        log(f"❌ CAS POST failed: {e}")
        return False

    dash = safe_get(DASHBOARD_URL)
    if dash and ("logout" in dash.text.lower() or MOODLE_USER.lower() in dash.text.lower()):
        log("✅ CAS/SSO authentication successful.")
        return True

    if "ticket=" in post.url.lower() or MOODLE_BASE in post.url:
        dash2 = safe_get(DASHBOARD_URL)
        if dash2 and ("logout" in dash2.text.lower() or MOODLE_USER.lower() in dash2.text.lower()):
            log("✅ CAS login successful after redirect.")
            return True

    log("❌ CAS login unsuccessful.")
    return False


# Ensure logged-in helper
def ensure_logged_in(timeout=10):
    """Verify session is authenticated; attempt re-login if not."""
    try:
        res = safe_get(DASHBOARD_URL, retries=1, timeout=timeout)
        if res and ("logout" in res.text.lower() or MOODLE_USER.lower() in res.text.lower()):
            return True
    except Exception as e:
        log(f"⚠️ ensure_logged_in check exception: {e}")

    log("🔁 Session not authenticated — attempting re-login...")
    return login(timeout=timeout)


# === Notification extraction ===
def extract_notifications(html_text):
    """
    Enhanced extraction:
    - Moodle notifications area
    - Recent activities
    - Timeline (upcoming deadlines)
    - Calendar / assignments / announcements
    """
    soup = BeautifulSoup(html_text, "html.parser")
    notifs = []

    # === 1) Moodle notifications area ===
    for div in soup.select("div.content-item-container.notification.unread, li.notification.unread"):
        msg = div.select_one(".notification-message, .message, .description")
        t = div.select_one(".timestamp, .time, .date")
        a = div.select_one("a[href]")
        nid = div.get("data-id") or div.get("id")
        notifs.append({
            "id": nid,
            "message": msg.get_text(" ", strip=True) if msg else div.get_text(" ", strip=True)[:200],
            "time": t.get_text(" ", strip=True) if t else "",
            "link": a["href"] if a and a.has_attr("href") else None
        })

    # === 2) Timeline block (upcoming deadlines / due assignments) ===
    for item in soup.select(".block_timeline .event, .block_timeline .list-group-item"):
        title = item.select_one(".event-name, .event-name-container, a")
        date = item.select_one(".event-date, .date, .time")
        a = item.select_one("a[href]")
        if title:
            full_link = urljoin(MOODLE_BASE + "/", a["href"]) if a and a.has_attr("href") else None
            nid = hashlib.sha256((title.get_text(strip=True) + "|" + (full_link or "")).encode("utf-8")).hexdigest()
            notifs.append({
                "id": nid,
                "message": f"🕒 Upcoming: {title.get_text(strip=True)}",
                "time": date.get_text(" ", strip=True) if date else "",
                "link": full_link
            })

    # === 3) Recent activity / new items in courses ===
    for li in soup.select(".block_recent_activity li, .block_recent_activity a[href], .activityinstance a[href]"):
        a = li if li.name == "a" else li.select_one("a[href]")
        if not a:
            continue
        title = a.get_text(" ", strip=True)
        href = a["href"]
        if not title or not href:
            continue
        full = href if href.startswith("http") else urljoin(MOODLE_BASE + "/", href)
        nid = hashlib.sha256((title + "|" + full).encode("utf-8")).hexdigest()
        notifs.append({
            "id": nid,
            "message": f"📘 {title}",
            "time": "",
            "link": full
        })

    # === 4) Calendar events ===
    for e in soup.select(".block_calendar_upcoming .event, .block_calendar_upcoming a[href]"):
        a = e if e.name == "a" else e.select_one("a[href]")
        if not a:
            continue
        title = a.get_text(" ", strip=True)
        href = a["href"]
        full = href if href.startswith("http") else urljoin(MOODLE_BASE + "/", href)
        date = e.select_one(".date, .time, .eventdate")
        nid = hashlib.sha256((title + "|" + full).encode("utf-8")).hexdigest()
        notifs.append({
            "id": nid,
            "message": f"📅 Event: {title}",
            "time": date.get_text(" ", strip=True) if date else "",
            "link": full
        })

    # === 5) Deduplicate by ID ===
    seen = set()
    filtered = []
    for n in notifs:
        nid = make_notification_id(n)
        if nid not in seen:
            seen.add(nid)
            filtered.append(n)

    return filtered


def get_latest_activity():
    res = safe_get(DASHBOARD_URL)
    if not res:
        return None
    notifs = extract_notifications(res.text)
    if not notifs:
        return None
    return notifs[0]


# === Telegram sending ===
def send_notification_obj(notif, retries=3):
    """Send a notification dict to Telegram. Returns True on success."""
    parts = []
    if notif.get("message"):
        parts.append(html.escape(notif["message"]))
    if notif.get("time"):
        parts.append(f"<i>{html.escape(notif['time'])}</i>")
    if notif.get("link"):
        parts.append(f"🔗 {html.escape(notif['link'])}")
    text = " \n".join(parts) if parts else "(no content)"

    url = f"https://api.telegram.org/bot{TELEGRAM_TOKEN}/sendMessage"
    payload = {"chat_id": TELEGRAM_CHAT_ID, "text": f"📢 Moodle update:\n{text}", "parse_mode": "HTML"}

    if hasattr(send_notification_obj, "last_sent"):
        elapsed = time.time() - send_notification_obj.last_sent
        if elapsed < 1.5:
            time.sleep(1.5 - elapsed)

    for i in range(retries):
        try:
            r = requests.post(url, data=payload, timeout=10)
            try:
                j = r.json()
            except Exception:
                j = {}
            if r.status_code == 200 and j.get("ok"):
                send_notification_obj.last_sent = time.time()
                log("✅ Telegram notification sent.")
                return True
            if r.status_code == 429:
                retry_after = j.get("parameters", {}).get("retry_after", 30)
                log(f"⚠️ Telegram rate limited, sleeping {retry_after}s")
                time.sleep(retry_after)
                continue
            log(f"⚠️ Telegram attempt {i+1} failed: status={r.status_code} body={r.text}")
        except Exception as e:
            log(f"⚠️ Telegram attempt {i+1} exception: {e}")
        time.sleep(2 ** i)
    return False


# === Main loop ===
def main():
    if not validate_config():
        log("❌ Invalid configuration. Fix .env and restart.")
        return

    if not login():
        log("❌ Login failed. Exiting.")
        return

    last_seen = load_last_seen()
    log(f"🔁 Starting monitor (last_seen={last_seen!r})")

    consecutive_errors = 0
    max_consecutive_errors = 6

    while not stop_requested:
        try:
            if not ensure_logged_in():
                log("🔄 Re-login failed, will retry after delay.")
                consecutive_errors += 1
                if consecutive_errors >= max_consecutive_errors:
                    log("❌ Too many consecutive login errors, exiting.")
                    break
                time.sleep(30)
                continue

            latest = get_latest_activity()
            if latest:
                nid = make_notification_id(latest)
                if nid != last_seen:
                    log(f"🆕 New activity: {latest.get('message')[:120]}")
                    ok = send_notification_obj(latest)
                    if ok:
                        save_last_seen(nid)
                        last_seen = nid
                        consecutive_errors = 0
                    else:
                        consecutive_errors += 1
                        log(f"⚠️ Failed to send notification ({consecutive_errors}/{max_consecutive_errors})")
                else:
                    log("ℹ️ No new updates.")
                    consecutive_errors = 0
            else:
                log("⚠️ No notifications found on dashboard.")
                consecutive_errors += 1

            if consecutive_errors >= max_consecutive_errors:
                log("❌ Too many consecutive errors, exiting.")
                break

        except Exception as e:
            log(f"❌ Error in main loop: {e}")
            consecutive_errors += 1
            if consecutive_errors >= max_consecutive_errors:
                log("❌ Too many consecutive errors, exiting.")
                break

        for _ in range(CHECK_INTERVAL):
            if stop_requested:
                break
            time.sleep(1)

    log("🛑 Shutdown requested, exiting.")


if __name__ == "__main__":
    log("🚀 Moodle Notifier Agent starting...")
    main()