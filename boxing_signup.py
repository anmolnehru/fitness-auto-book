#!/usr/bin/env python3
"""
Auto-signup for Wednesday 5 PM boxing class on PlusOne Flex.

Runs entirely on this Mac (Chromium via Playwright). Typical flow:
  1. python3 boxing_signup.py --set-credentials  # one-time: store PlusOne user/pass (Keychain)
  2. python3 boxing_signup.py --discover          # dump page structure (auto-logs-in)
  3. python3 boxing_signup.py --sniff   [DATE]    # capture backend API calls -> debug/api-calls.json
  4. python3 boxing_signup.py --check   [DATE]    # API-only: report the target Boxing session
  5. python3 boxing_signup.py --signup  [DATE]    # API-only auto-signup (the scheduler uses this)

--signup is the durable JSON-API path (browser-free): it mints an access token
from the stored refresh token, finds the *Boxing session for the target date,
and POSTs the enrollment. If the refresh token has died it re-seeds via a one-off
browser login automatically. Seed it initially with:
  python3 boxing_signup.py --api-bootstrap        # browser-login once; seed the refresh token

Other: --dry-run (browser DOM walk), --signup-browser (legacy DOM signup),
--sniff/--discover (debugging).

DATE is optional (YYYY-MM-DD) to target a specific class day; default is the
class ~2 weeks out (SIGNUP_LEAD_DAYS).

Login is automated: PlusOne uses a username/password form (Optum), and the script
fills it from stored credentials whenever the saved session has expired. Session
state is kept in ~/.boxing-signup/chromium-data/ so re-logins are infrequent.
Credentials are stored in the macOS login Keychain (service 'boxing-signup'),
encrypted at rest by the OS — never in a plaintext file. Set them with
--set-credentials; env vars BOXING_USERNAME / BOXING_PASSWORD override if present.

Browser engine: defaults to Playwright's bundled Chromium. To reuse an installed
browser instead, set BOXING_CHANNEL=msedge or BOXING_CHANNEL=chrome.

The --export-cookies / --import-cookies commands remain for moving a session to
another machine (e.g. a devserver), but aren't needed for the local Mac flow.
"""

import asyncio
import json
import sys
from datetime import datetime, timedelta
from pathlib import Path

from playwright.async_api import async_playwright

# --- Configuration ---
# PlusOne fitness center program ID (which gym's schedule to open).
#   Bellevue = 243AC0A553C7E498   BUR101 = 5DEF341254FE3236
#   FRE115   = C91B446348D71038   MPK19  = 80E69BADD64E8E8D
PROG_ID = "243AC0A553C7E498"  # Fitness Center Bellevue
SIGNUP_URL = (
    f"https://flex.plusone.com/FitnessClass/FitnessClassSignUp"
    f"?progID={PROG_ID}#/fitness-class-signup"
)
CLASS_NAME = "boxing"
CLASS_TIME = "5:00 PM"
CLASS_DAY_OF_WEEK = 2  # Wednesday (Monday=0)

# Backend JSON API (durable path — see debug/api-calls.json from --sniff).
API_BASE = "https://flex.plusone.com"
OAUTH_CLIENT_ID = "flex-angular"  # POST /TOKEN client_id
API_CLIENT_ID = 41  # clientid query param
API_PROGRAM_ID = 1310  # programid for Bellevue (== PROG_ID hex 243AC0A553C7E498)
# The exact class name as it appears in the API (className field).
API_CLASS_NAME = "*Boxing"

# How many days ahead the signup window opens. The scheduler aims for the class
# this many days out (snapped to the class's weekday).
SIGNUP_LEAD_DAYS = 14

# Schedule-page DOM hooks (from --discover of the Bellevue schedule).
WEEK_HEADING_SEL = "h3.info-heading"  # e.g. "Jun 23 - Jun 27, 2026"
NEXT_WEEK_SEL = ".arrows .bi-chevron-right"  # next-week arrow
PREV_WEEK_SEL = ".arrows .bi-chevron-left"  # previous-week arrow
# A class card. data-test-class-session reads e.g. "*Boxing" or "(Full) *Boxing".
# "*Boxing" as a substring does NOT match "*Cardio Kickboxing", so this is safe.
BOXING_SESSION_SEL = '[data-test-class-session*="*Boxing"]'

# Chromium profile (the old "browser-data" was a Firefox profile — different
# engine, so we use a separate dir to avoid mixing profile formats).
BROWSER_DATA_DIR = Path.home() / ".boxing-signup" / "chromium-data"
COOKIES_FILE = Path.home() / ".boxing-signup" / "cookies.json"
DEBUG_DIR = Path.home() / ".boxing-signup" / "debug"
CREDENTIALS_FILE = Path.home() / ".boxing-signup" / "credentials.json"
# The OAuth refresh token rotates every ~2 min, so it lives in a 0600 file
# (not the Keychain) to avoid constant Keychain-write prompts. It's ephemeral.
REFRESH_TOKEN_FILE = Path.home() / ".boxing-signup" / "refresh-token"

# Login form selectors (Optum/PlusOne ASP.NET WebForms login page).
LOGIN_USERNAME_SEL = "#INPUT_username"
LOGIN_PASSWORD_SEL = "#INPUT_password"
LOGIN_REMEMBER_SEL = "#uiRememberMeCheckBox"
LOGIN_SUBMIT_SEL = "#uiLoginButton"

# Which Chromium-family browser to drive:
#   None      -> Playwright's bundled Chromium (no separate install needed)
#   "msedge"  -> your installed Microsoft Edge
#   "chrome"  -> your installed Google Chrome
# Override at runtime with:  BOXING_CHANNEL=msedge python3 boxing_signup.py ...
import os

BROWSER_CHANNEL = os.environ.get("BOXING_CHANNEL") or None


async def launch(p, *, headless: bool):
    """Launch a Chromium-family persistent context with our profile."""
    BROWSER_DATA_DIR.mkdir(parents=True, exist_ok=True)
    kwargs = {"headless": headless}
    if BROWSER_CHANNEL:
        kwargs["channel"] = BROWSER_CHANNEL
    return await p.chromium.launch_persistent_context(str(BROWSER_DATA_DIR), **kwargs)


def log(msg: str) -> None:
    pt_now = datetime.now()
    print(f"[{pt_now.strftime('%Y-%m-%d %H:%M:%S PT')}] {msg}", flush=True)


def target_class_date(override: str = None) -> datetime:
    """The class date to sign up for.

    With no override, picks the class-weekday on/after (today + SIGNUP_LEAD_DAYS),
    i.e. the newly-opened class ~2 weeks out. Pass 'YYYY-MM-DD' to force a date.
    """
    if override:
        return datetime.strptime(override, "%Y-%m-%d")
    d = datetime.now() + timedelta(days=SIGNUP_LEAD_DAYS)
    while d.weekday() != CLASS_DAY_OF_WEEK:
        d += timedelta(days=1)
    return d.replace(hour=0, minute=0, second=0, microsecond=0)


def parse_week_heading(text: str):
    """Parse 'Jun 23 - Jun 27, 2026' -> (start_date, end_date). Returns None on failure."""
    import re

    m = re.search(
        r"([A-Za-z]{3,})\s+(\d{1,2})\s*[-–]\s*([A-Za-z]{3,})\s+(\d{1,2}),\s*(\d{4})",
        text,
    )
    if not m:
        return None
    smon, sday, emon, eday, year = m.groups()
    year = int(year)
    try:
        end = datetime.strptime(f"{emon} {eday} {year}", "%b %d %Y")
        start = datetime.strptime(f"{smon} {sday} {year}", "%b %d %Y")
    except ValueError:
        return None
    # Handle a week spanning a year boundary (e.g. "Dec 30 - Jan 03, 2027").
    if start > end:
        start = start.replace(year=year - 1)
    return start, end


async def save_debug(page, label: str = "debug") -> Path:
    """Save screenshot for debugging."""
    DEBUG_DIR.mkdir(parents=True, exist_ok=True)
    ts = datetime.now().strftime("%Y%m%d_%H%M%S")
    path = DEBUG_DIR / f"{label}_{ts}.png"
    await page.screenshot(path=str(path), full_page=True)
    log(f"Screenshot saved: {path}")
    return path


# Secrets live in the macOS login Keychain (encrypted at rest by the OS,
# unlocked only inside your login session, never written to a readable file).
KEYCHAIN_SERVICE = "boxing-signup"
KEYCHAIN_ACCOUNT = "plusone"  # username/password blob
KEYCHAIN_REFRESH_ACCOUNT = "refresh-token"  # rotating OAuth refresh token


def keychain_set(account: str, secret: str) -> None:
    """Store a secret string under (KEYCHAIN_SERVICE, account) in the login Keychain.

    Delete-then-add (rather than -U) avoids the "change access permissions"
    prompt macOS shows when updating an existing item's ACL. -A grants the
    item to all apps so reads never prompt either (fine for a personal Mac).
    """
    import subprocess

    subprocess.run(
        ["security", "delete-generic-password", "-s", KEYCHAIN_SERVICE, "-a", account],
        capture_output=True,
        text=True,
    )  # best-effort; ignore "not found"
    subprocess.run(
        [
            "security",
            "add-generic-password",
            "-s",
            KEYCHAIN_SERVICE,
            "-a",
            account,
            "-w",
            secret,
            "-A",
        ],
        check=True,
        capture_output=True,
        text=True,
    )


def keychain_get(account: str):
    """Return the secret string for (KEYCHAIN_SERVICE, account), or None."""
    import subprocess

    try:
        return subprocess.run(
            [
                "security",
                "find-generic-password",
                "-s",
                KEYCHAIN_SERVICE,
                "-a",
                account,
                "-w",
            ],
            check=True,
            capture_output=True,
            text=True,
        ).stdout.strip()
    except Exception:
        return None


def keychain_store(username: str, password: str) -> None:
    """Store {username,password} as one JSON secret in the login Keychain."""
    keychain_set(
        KEYCHAIN_ACCOUNT, json.dumps({"username": username, "password": password})
    )


def keychain_load():
    """Return (username, password) from the Keychain, or (None, None)."""
    out = keychain_get(KEYCHAIN_ACCOUNT)
    if not out:
        return None, None
    try:
        d = json.loads(out)
        return d.get("username"), d.get("password")
    except Exception:
        return None, None


def save_refresh_token(token: str) -> None:
    """Persist the (rotating) OAuth refresh token to a 0600 file."""
    if not token:
        return
    REFRESH_TOKEN_FILE.parent.mkdir(parents=True, exist_ok=True)
    REFRESH_TOKEN_FILE.write_text(token)
    REFRESH_TOKEN_FILE.chmod(0o600)


def load_refresh_token():
    """Return the stored OAuth refresh token, or None."""
    try:
        return REFRESH_TOKEN_FILE.read_text().strip() or None
    except Exception:
        return None


# ---------------------------------------------------------------------------
# Backend JSON API client (browser-free). Auth = OAuth refresh-token grant:
# the access_token lives ~2 min and the refresh_token ROTATES on every call,
# so we persist the new refresh_token immediately after each mint.
# ---------------------------------------------------------------------------
def _http(method: str, url: str, headers=None, data=None, timeout=30):
    """Minimal stdlib HTTP. Returns (status, body_text). data: bytes or None."""
    import urllib.request
    import urllib.error

    req = urllib.request.Request(url, data=data, method=method, headers=headers or {})
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            return r.status, r.read().decode("utf-8", "replace")
    except urllib.error.HTTPError as e:
        return e.code, e.read().decode("utf-8", "replace")


# A realistic browser UA + Origin/Referer — the /api/* gateway 404s default
# python-urllib requests.
BROWSER_UA = (
    "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/126.0.0.0 Safari/537.36"
)


def api_headers(access_token=None, json_body=False):
    """Browser-like headers for /api/* calls."""
    h = {
        "User-Agent": BROWSER_UA,
        "Accept": "application/json, text/plain, */*",
        "Origin": API_BASE,
        "Referer": SIGNUP_URL,
    }
    if access_token:
        h["Authorization"] = f"Bearer {access_token}"
    if json_body:
        h["Content-Type"] = "application/json"
    return h


def api_mint_access_token():
    """Exchange the stored refresh token for a fresh access token.

    Returns (access_token, user_id) or (None, None). Persists the rotated
    refresh token back to the Keychain.
    """
    import urllib.parse

    rt = load_refresh_token()
    if not rt:
        log("No stored refresh token — run --api-bootstrap (browser) first.")
        return None, None
    body = urllib.parse.urlencode(
        {
            "refresh_token": rt,
            "grant_type": "refresh_token",
            "client_id": OAUTH_CLIENT_ID,
        }
    ).encode()
    status, text = _http(
        "POST",
        f"{API_BASE}/TOKEN",
        headers={
            "Content-Type": "application/x-www-form-urlencoded",
            "User-Agent": BROWSER_UA,
            "Origin": API_BASE,
            "Referer": SIGNUP_URL,
        },
        data=body,
    )
    if status != 200:
        log(f"ERROR: /TOKEN returned {status}: {text[:200]}")
        return None, None
    d = json.loads(text)
    if d.get("refresh_token"):
        save_refresh_token(d["refresh_token"])  # rotate
    return d.get("access_token"), d.get("userID") or d.get("userId")


def api_get_sessions(access_token, user_id, target_date):
    """GET the week's class sessions covering target_date. Returns list (maybe empty)."""
    import urllib.parse

    # Wide UTC window that definitely covers the local target day (avoids DST math).
    start = (target_date - timedelta(days=1)).strftime("%Y-%m-%dT00:00:00.000Z")
    end = (target_date + timedelta(days=2)).strftime("%Y-%m-%dT00:00:00.000Z")
    q = urllib.parse.urlencode(
        {
            "userid": user_id,
            "clientid": API_CLIENT_ID,
            "programid": API_PROGRAM_ID,
            "utcStartDate": start,
            "utcEndDate": end,
        }
    )
    status, text = _http(
        "GET",
        f"{API_BASE}/api/FitnessClassSessions?{q}",
        headers=api_headers(access_token),
    )
    if status != 200:
        log(f"ERROR: FitnessClassSessions returned {status}: {text[:200]}")
        return []
    try:
        return json.loads(text)
    except Exception:
        return []


def find_boxing_session(sessions, target_date):
    """From a sessions list, return the *Boxing session dict on target_date, or None."""
    day = target_date.strftime("%Y-%m-%d")
    for s in sessions:
        name = (s.get("className") or "").strip()
        starts = s.get("startDateTime") or ""
        # className is "*Boxing" (not "*Cardio Kickboxing"); match the start date.
        if name == API_CLASS_NAME and starts.startswith(day):
            return s
    return None


async def api_bootstrap() -> None:
    """Browser-login once and seed the Keychain with an OAuth refresh token, so
    subsequent runs can use the pure-API path with no browser."""
    import re

    async with async_playwright() as p:
        browser = await launch(p, headless=True)
        page = browser.pages[0] if browser.pages else await browser.new_page()
        calls, pending = attach_api_recorder(page)
        log("Authenticating in a browser to obtain a refresh token...")
        if not await goto_authenticated(page):
            log("ERROR: browser auth failed.")
            await browser.close()
            sys.exit(1)
        await page.wait_for_timeout(3000)

        def js_dump(kind):
            return (
                f"() => {{ const o={{}}; for (let i=0;i<{kind}.length;i++)"
                f"{{const k={kind}.key(i); o[k]={kind}.getItem(k);}} return o; }}"
            )

        try:
            ls = await page.evaluate(js_dump("localStorage"))
        except Exception:
            ls = {}
        try:
            ss = await page.evaluate(js_dump("sessionStorage"))
        except Exception:
            ss = {}
        try:
            cookies = await browser.cookies()
        except Exception:
            cookies = []

        if pending:
            await asyncio.gather(*pending, return_exceptions=True)
        await browser.close()

    candidates = []

    def add(tok):
        if tok and tok not in candidates:
            candidates.append(tok)

    # 1) Freshest source: the refresh_token returned by the most recent /TOKEN call.
    token_responses = []
    for c in calls:
        if c["url"].rstrip("/").endswith("/TOKEN"):
            try:
                token_responses.append(json.loads(c.get("response_sample", "")))
            except Exception:
                pass
    for d in reversed(token_responses):  # most recent first
        add(d.get("refresh_token"))

    # 2) Fallback: hex-ish tokens in storage / cookies (broadened pattern).
    blobs = (
        list((ls or {}).values())
        + list((ss or {}).values())
        + [ck.get("value", "") for ck in (cookies or [])]
    )
    for v in blobs:
        for m in re.findall(r"[0-9a-fA-F]{24,64}", v or ""):
            add(m)

    # Persist a debug dump so the exact location can be pinned if auto-detect fails.
    DEBUG_DIR.mkdir(parents=True, exist_ok=True)
    (DEBUG_DIR / "auth-storage.json").write_text(
        json.dumps(
            {
                "localStorage": ls,
                "sessionStorage": ss,
                "cookies": [
                    {"name": ck.get("name"), "value": ck.get("value")}
                    for ck in (cookies or [])
                ],
                "token_call_count": len(token_responses),
            },
            indent=2,
        )
    )

    if not candidates:
        log("ERROR: no refresh-token candidates found.")
        log(f"Wrote {DEBUG_DIR / 'auth-storage.json'} — share it so I can pin the key.")
        sys.exit(1)

    # Save each candidate and test against /TOKEN; keep the first that works.
    for c in candidates:
        save_refresh_token(c)
        at, uid = api_mint_access_token()
        if at:
            log(f"Refresh token seeded and verified (userID {uid}). API path ready.")
            return
    log(f"ERROR: none of {len(candidates)} candidate token(s) worked against /TOKEN.")
    log(f"See {DEBUG_DIR / 'auth-storage.json'} to pin the exact field.")
    sys.exit(1)


def api_check(override_date: str = None) -> None:
    """Pure-API read: mint a token and report the target week's Boxing session."""
    target = target_class_date(override_date)
    log(f"[API] Checking Boxing on {target:%A %Y-%m-%d} via the JSON API...")
    at, uid = api_mint_access_token()
    if not at:
        sys.exit(1)
    sessions = api_get_sessions(at, uid, target)
    log(f"Fetched {len(sessions)} session(s) for the week.")
    s = find_boxing_session(sessions, target)
    if not s:
        log("No *Boxing session found on the target date. Boxing-ish entries seen:")
        for x in sessions:
            nm = x.get("className") or ""
            if "box" in nm.lower():
                log(
                    f"  {x.get('startDateTime')} {nm} (id {x.get('fitnessClassSessionID')})"
                )
        return
    signed = s.get("fitnessClassSessionSignupID", 0)
    log(f"FOUND: {s.get('className')} {s.get('startDateTime')} — {s.get('instructor')}")
    log(f"  fitnessClassSessionID = {s.get('fitnessClassSessionID')}")
    log(f"  already signed up = {('YES (signupID %s)' % signed) if signed else 'no'}")
    log(
        f"  sessionStatusMessage = {s.get('sessionStatusMessage')}  signUpWindow = {s.get('signUpWindow')}"
    )


def api_enroll(access_token, user_id, session_id):
    """POST an enrollment. Returns (status, parsed_json_or_text)."""
    body = json.dumps({"userId": user_id, "fitnessClassSessionId": session_id}).encode()
    status, text = _http(
        "POST",
        f"{API_BASE}/api/FitnessClassSessions",
        headers=api_headers(access_token, json_body=True),
        data=body,
    )
    try:
        return status, json.loads(text)
    except Exception:
        return status, text


async def api_signup(override_date: str = None) -> int:
    """Pure-API signup for the target Wednesday Boxing class. Returns exit code.

    Self-healing: if the refresh token is dead, re-seeds it via a browser
    login (works in an interactive/login session) and retries.
    """
    target = target_class_date(override_date)
    log(f"[API] Signing up for {CLASS_NAME} on {target:%A %Y-%m-%d} at {CLASS_TIME}...")

    at, uid = api_mint_access_token()
    if not at:
        log("Refresh token missing/expired — re-seeding via browser login...")
        await api_bootstrap()  # exits on failure
        at, uid = api_mint_access_token()
        if not at:
            log("ERROR: still no access token after re-bootstrap.")
            return 1

    sessions = api_get_sessions(at, uid, target)
    s = find_boxing_session(sessions, target)
    if not s:
        log(
            f"No *Boxing session published for {target:%b %d} yet "
            f"({len(sessions)} sessions seen). Nothing to do."
        )
        return 2

    sid = s.get("fitnessClassSessionID")
    if s.get("fitnessClassSessionSignupID"):
        log(f"Already signed up (signupID {s['fitnessClassSessionSignupID']}). Done.")
        return 0

    status, resp = api_enroll(at, uid, sid)
    if status in (200, 201):
        signup_id = (
            (resp or {}).get("fitnessClassSessionSignupId")
            if isinstance(resp, dict)
            else None
        )
        log(
            f"SUCCESS: signed up for {s.get('className')} {s.get('startDateTime')} "
            f"(session {sid}, signupID {signup_id})."
        )
        return 0
    log(f"ERROR: enroll returned {status}: {str(resp)[:300]}")
    return 1


def load_credentials():
    """(username, password) from: env vars -> Keychain -> legacy plaintext file."""
    u = os.environ.get("BOXING_USERNAME")
    pw = os.environ.get("BOXING_PASSWORD")
    if u and pw:
        return u, pw
    u, pw = keychain_load()
    if u and pw:
        return u, pw
    # Legacy fallback: warn loudly and suggest migrating off plaintext.
    if CREDENTIALS_FILE.exists():
        log(
            f"WARNING: reading plaintext {CREDENTIALS_FILE} — run --set-credentials to migrate to Keychain."
        )
        try:
            d = json.loads(CREDENTIALS_FILE.read_text())
            return d.get("username"), d.get("password")
        except Exception as e:
            log(f"WARNING: could not parse {CREDENTIALS_FILE}: {e}")
    return None, None


def set_credentials() -> None:
    """Interactively store PlusOne credentials in the macOS Keychain."""
    import getpass

    username = input("PlusOne username/email: ").strip()
    password = getpass.getpass("PlusOne password (hidden): ")
    if not username or not password:
        log("ERROR: username and password are both required.")
        sys.exit(1)
    try:
        keychain_store(username, password)
    except Exception as e:
        log(f"ERROR: could not write to Keychain: {e}")
        sys.exit(1)
    log(f"Stored credentials in the macOS Keychain (service '{KEYCHAIN_SERVICE}').")
    # Remove any legacy plaintext credentials file so the secret isn't left on disk.
    if CREDENTIALS_FILE.exists():
        try:
            CREDENTIALS_FILE.unlink()
            log(f"Removed legacy plaintext file {CREDENTIALS_FILE}.")
        except Exception as e:
            log(f"WARNING: could not remove {CREDENTIALS_FILE}: {e}")


async def is_login_page(page) -> bool:
    """True if the current page is the Optum/PlusOne login form."""
    return await page.query_selector(LOGIN_USERNAME_SEL) is not None


async def do_login(page) -> bool:
    """Fill and submit the login form using stored credentials. Returns True on apparent success."""
    username, password = load_credentials()
    if not username or not password:
        log("ERROR: no credentials. Run: python3 boxing_signup.py --set-credentials")
        return False

    log("Login page detected — authenticating with stored credentials...")
    await page.fill(LOGIN_USERNAME_SEL, username)
    await page.fill(LOGIN_PASSWORD_SEL, password)
    # "Remember me" => longer-lived session, fewer re-logins for the scheduler.
    try:
        await page.check(LOGIN_REMEMBER_SEL)
    except Exception:
        pass
    await page.click(LOGIN_SUBMIT_SEL)
    try:
        await page.wait_for_load_state("networkidle", timeout=30000)
    except Exception:
        pass
    await page.wait_for_timeout(2000)

    if await is_login_page(page):
        # Still on the login form => bad credentials or bot-detection block.
        log(
            "ERROR: still on login page after submit (bad credentials or bot-detection?)."
        )
        await save_debug(page, "login-failed")
        return False
    log("Login succeeded.")
    return True


async def goto_authenticated(page) -> bool:
    """Navigate to the signup page, auto-logging-in if redirected to the login form.

    Returns True when we end up on an authenticated PlusOne page, False otherwise.
    """
    await page.goto(SIGNUP_URL, wait_until="networkidle", timeout=30000)
    await page.wait_for_timeout(2000)
    if await is_login_page(page):
        if not await do_login(page):
            return False
        # After login, go to the signup page again.
        await page.goto(SIGNUP_URL, wait_until="networkidle", timeout=30000)
        await page.wait_for_timeout(2000)
        if await is_login_page(page):
            log("ERROR: redirected back to login after authenticating.")
            return False
    return True


async def login_interactive() -> None:
    """One-time interactive login to establish and save SSO session."""
    BROWSER_DATA_DIR.mkdir(parents=True, exist_ok=True)
    log("Launching browser for interactive SSO login...")
    log("A browser window will open — complete SSO there.")

    async with async_playwright() as p:
        browser = await launch(p, headless=False)
        page = browser.pages[0] if browser.pages else await browser.new_page()
        await page.goto(SIGNUP_URL)

        log("Complete SSO login in the browser window.")
        log("Once you can see the class signup page, press Enter here...")
        await asyncio.get_event_loop().run_in_executor(None, input)

        await save_debug(page, "post-login")

        # Auto-export cookies so they can be transferred to devserver
        cookies = await browser.cookies()
        COOKIES_FILE.parent.mkdir(parents=True, exist_ok=True)
        COOKIES_FILE.write_text(json.dumps(cookies, indent=2))
        log(f"Cookies exported to {COOKIES_FILE}")

        await browser.close()
        log(
            "Session saved to the local profile. You can now run --discover / --signup."
        )


async def export_cookies() -> None:
    """Export cookies from saved browser session to a portable JSON file."""
    if not BROWSER_DATA_DIR.exists():
        log("ERROR: No saved session. Run with --login first.")
        sys.exit(1)

    async with async_playwright() as p:
        browser = await launch(p, headless=True)
        cookies = await browser.cookies()
        await browser.close()

    COOKIES_FILE.parent.mkdir(parents=True, exist_ok=True)
    COOKIES_FILE.write_text(json.dumps(cookies, indent=2))
    log(f"Exported {len(cookies)} cookies to {COOKIES_FILE}")
    log(f"Copy to devserver: scp {COOKIES_FILE} devserver:~/boxing-signup/cookies.json")


async def import_cookies(cookie_path: str) -> None:
    """Import cookies from a JSON file into a fresh browser profile."""
    src = Path(cookie_path)
    if not src.exists():
        log(f"ERROR: Cookie file not found: {src}")
        sys.exit(1)

    cookies = json.loads(src.read_text())
    log(f"Loaded {len(cookies)} cookies from {src}")

    # Create fresh browser profile and inject cookies
    BROWSER_DATA_DIR.mkdir(parents=True, exist_ok=True)
    async with async_playwright() as p:
        browser = await launch(p, headless=True)
        await browser.add_cookies(cookies)

        # Verify by navigating to the site
        page = browser.pages[0] if browser.pages else await browser.new_page()
        log("Verifying session by loading signup page...")
        await page.goto(SIGNUP_URL, wait_until="networkidle", timeout=30000)
        await page.wait_for_timeout(2000)

        current_url = page.url
        if "plusone.com" not in current_url.lower():
            log(f"WARNING: Redirected to {current_url} — cookies may be expired.")
            await save_debug(page, "import-failed")
        else:
            log("Session verified — page loaded successfully.")
            await save_debug(page, "import-ok")

        await browser.close()
    log("Cookies imported. You can now run --discover and --signup on this machine.")


async def discover() -> None:
    """Screenshot the page and dump its structure for selector tuning."""
    async with async_playwright() as p:
        browser = await launch(p, headless=True)
        page = browser.pages[0] if browser.pages else await browser.new_page()

        log("Navigating to signup page (auto-login if needed)...")
        if not await goto_authenticated(page):
            log("ERROR: could not reach an authenticated signup page.")
            await save_debug(page, "discover-auth-failed")
            await browser.close()
            sys.exit(1)

        # This is an Angular SPA — give the schedule time to render, then settle.
        log("Waiting for the class schedule to render...")
        try:
            await page.wait_for_load_state("networkidle", timeout=20000)
        except Exception:
            pass
        await page.wait_for_timeout(6000)

        await save_debug(page, "discover")

        # Dump page HTML (post-render DOM)
        html = await page.content()
        (DEBUG_DIR / "page.html").write_text(html)
        log(f"Full HTML saved: {DEBUG_DIR / 'page.html'}")

        print("\n=== CURRENT URL ===")
        print(" ", page.url)

        # Interactive elements (rendered DOM, includes role=button / clickable divs)
        print(
            "\n=== CLICKABLE ELEMENTS (button / a / role=button / [ng-click] / [onclick]) ==="
        )
        clickable = await page.query_selector_all(
            "button, a, [role=button], [ng-click], [onclick], input[type=button], input[type=submit]"
        )
        for el in clickable:
            text = (await el.text_content() or "").strip().replace("\n", " ")[:80]
            tag = (await el.evaluate("e => e.tagName")).lower()
            cls = (await el.get_attribute("class") or "")[:60]
            ngclick = await el.get_attribute("ng-click") or ""
            if text or ngclick:
                print(f"  <{tag}> '{text}' class='{cls}' ng-click='{ngclick}'")

        # Elements that look like signup/booking actions
        print("\n=== SIGNUP-LIKE ELEMENTS ===")
        for kw in [
            "sign up",
            "signup",
            "reserve",
            "book",
            "register",
            "enroll",
            "waitlist",
            "join",
        ]:
            for el in await page.query_selector_all(f"text=/{kw}/i"):
                text = (await el.text_content() or "").strip().replace("\n", " ")[:80]
                tag = (await el.evaluate("e => e.tagName")).lower()
                if text:
                    print(f"  [{kw}] <{tag}> '{text}'")

        # Elements matching the class name
        print(f"\n=== ELEMENTS CONTAINING '{CLASS_NAME}' ===")
        for m in await page.query_selector_all(f"text=/{CLASS_NAME}/i"):
            text = (await m.text_content() or "").strip().replace("\n", " ")[:120]
            tag = (await m.evaluate("e => e.tagName")).lower()
            print(f"  <{tag}> {text}")

        # Visible text of the page, line by line — shows the schedule layout
        print("\n=== VISIBLE TEXT (first 120 non-empty lines) ===")
        body_text = await page.inner_text("body")
        lines = [ln.strip() for ln in body_text.splitlines() if ln.strip()]
        for ln in lines[:120]:
            print(f"  {ln}")

        await browser.close()
        log("Discovery complete. Review the output + screenshot above.")


async def first_visible(page, selector):
    """Return the first visible element matching selector (the page renders hidden
    desktop/mobile duplicates), or None."""
    for el in await page.query_selector_all(selector):
        try:
            if await el.is_visible():
                return el
        except Exception:
            continue
    return None


async def navigate_to_week(page, target_date) -> bool:
    """Click week arrows until the visible week range contains target_date."""
    for _ in range(12):
        heading_el = await first_visible(
            page, WEEK_HEADING_SEL
        ) or await page.query_selector(WEEK_HEADING_SEL)
        heading = (await heading_el.text_content() or "").strip() if heading_el else ""
        rng = parse_week_heading(heading)
        if not rng:
            log(f"ERROR: could not parse week heading: '{heading}'")
            return False
        start, end = rng
        log(f"  Week shown: {heading}")
        if start.date() <= target_date.date() <= end.date():
            return True
        sel = NEXT_WEEK_SEL if target_date.date() > end.date() else PREV_WEEK_SEL
        arrow = await first_visible(page, sel)
        if not arrow:
            log(f"ERROR: week-navigation arrow not found/visible ({sel}).")
            return False
        await arrow.click()
        await page.wait_for_timeout(1500)
    log("ERROR: gave up navigating to the target week.")
    return False


async def signup(dry_run: bool = False, override_date: str = None) -> None:
    """Sign up for the Wednesday 5 PM boxing class ~2 weeks out (or override_date)."""
    target_date = target_class_date(override_date)
    mode = "DRY-RUN" if dry_run else "LIVE"
    log(
        f"[{mode}] Target: {CLASS_NAME} on {target_date.strftime('%A, %B %d, %Y')} at {CLASS_TIME}"
    )

    async with async_playwright() as p:
        browser = await launch(p, headless=True)
        page = browser.pages[0] if browser.pages else await browser.new_page()
        # Always record API traffic — the first real signup captures the
        # enrollment POST we need for the pure-API path.
        calls, pending = attach_api_recorder(page)

        try:
            log("Navigating to signup page (auto-login if needed)...")
            if not await goto_authenticated(page):
                log("ERROR: could not authenticate. Check credentials / bot-detection.")
                await save_debug(page, "auth-failed")
                sys.exit(1)

            # Let the Angular schedule render.
            try:
                await page.wait_for_selector(WEEK_HEADING_SEL, timeout=20000)
            except Exception:
                pass
            await page.wait_for_timeout(2000)

            # STEP 1: navigate the calendar to the target week.
            log("Navigating calendar to the target week...")
            if not await navigate_to_week(page, target_date):
                await save_debug(page, "week-nav-failed")
                sys.exit(1)

            # STEP 2: locate the Boxing class entry for that week.
            entry = await first_visible(
                page, BOXING_SESSION_SEL
            ) or await page.query_selector(BOXING_SESSION_SEL)
            if not entry:
                log(f"ERROR: no Boxing class found for week of {target_date:%b %d}.")
                await save_debug(page, "no-boxing")
                sys.exit(1)
            label = (await entry.get_attribute("data-test-class-session") or "").strip()
            log(f"Found Boxing entry: '{label}'")
            if "Full" in label:
                log("NOTE: class shows (Full) — will attempt the wait-list if offered.")

            # STEP 3: open the class detail view.
            await entry.scroll_into_view_if_needed()
            await entry.click()
            await page.wait_for_timeout(2500)
            await save_debug(page, "class-detail")

            if dry_run:
                # Dump the detail view so the final signup control can be wired.
                log("DRY-RUN: dumping class-detail controls (no signup click).")
                print("\n=== DETAIL BUTTONS / CLICKABLES ===")
                for el in await page.query_selector_all(
                    "button, a, [role=button], [ng-click], "
                    "input[type=button], input[type=submit]"
                ):
                    text = (
                        (await el.text_content() or "").strip().replace("\n", " ")[:80]
                    )
                    tag = (await el.evaluate("e => e.tagName")).lower()
                    ng = await el.get_attribute("ng-click") or ""
                    dt = await el.get_attribute("data-test") or ""
                    if text or ng or dt:
                        print(f"  <{tag}> '{text}' ng-click='{ng}' data-test='{dt}'")
                print("\n=== DETAIL VISIBLE TEXT ===")
                detail_text = await page.inner_text("body")
                for ln in [l.strip() for l in detail_text.splitlines() if l.strip()][
                    :80
                ]:
                    print(f"  {ln}")
                # Reveal where the SPA keeps its auth (refresh_token / access_token)
                # so we can mint API tokens headlessly.
                await dump_browser_storage(page)
                await write_calls(calls, pending, "dryrun-api-calls.json")
                await browser.close()
                log(
                    "DRY-RUN complete — paste the DETAIL output to wire the final click."
                )
                return

            # STEP 4: click the signup / wait-list control in the detail view.
            signup_btn = await page.query_selector(
                'button:has-text("Sign up"), button:has-text("Sign Up"), '
                'button:has-text("Register"), button:has-text("Reserve"), '
                'button:has-text("Join wait"), button:has-text("Waitlist"), '
                'a:has-text("Sign up"), a:has-text("Join wait")'
            )
            if not signup_btn:
                log("ERROR: no signup/waitlist button found. Re-run with --dry-run.")
                await save_debug(page, "no-signup-btn")
                sys.exit(1)
            btn_text = (await signup_btn.text_content() or "").strip()
            log(f"Clicking: [{btn_text}]")
            await signup_btn.click()
            await page.wait_for_timeout(3000)
            await save_debug(page, "after-signup")

            # Some flows pop a confirmation dialog.
            confirm = await page.query_selector(
                'button:has-text("Confirm"), button:has-text("Yes"), '
                'button:has-text("OK")'
            )
            if confirm:
                t = (await confirm.text_content() or "").strip()
                log(f"Confirming: [{t}]")
                await confirm.click()
                await page.wait_for_timeout(3000)
                await save_debug(page, "after-confirm")

            body = (await page.inner_text("body")).lower()
            ok_markers = [
                "you're signed up",
                "you are signed up",
                "added to your schedule",
                "successfully",
                "wait list",
                "waitlist",
                "confirmed",
            ]
            if any(k in body for k in ok_markers):
                log("SUCCESS: signup appears confirmed.")
            else:
                log("Clicked signup but couldn't auto-confirm — check the screenshot.")

            # Persist captured traffic — this run's enrollment POST powers the
            # future pure-API path.
            await write_calls(calls, pending, "signup-api-calls.json")

        except Exception as e:
            log(f"ERROR: {e}")
            await save_debug(page, "error")
            raise
        finally:
            try:
                await browser.close()
            except Exception:
                pass


def attach_api_recorder(page):
    """Record backend XHR/fetch/JSON traffic on `page`. Returns (calls, pending)."""
    calls = []
    pending = []

    async def record(resp):
        try:
            req = resp.request
            ctype = ""
            try:
                ctype = (await resp.header_value("content-type")) or ""
            except Exception:
                pass
            url = resp.url
            is_api = (
                req.resource_type in ("xhr", "fetch")
                or "/api/" in url.lower()
                or url.rstrip("/").endswith("/TOKEN")
                or "json" in ctype.lower()
            )
            if not is_api:
                return
            entry = {
                "method": req.method,
                "url": url,
                "status": resp.status,
                "content_type": ctype,
                "resource_type": req.resource_type,
                "request_headers": dict(await req.all_headers()),
                "request_post": (req.post_data or "")[:4000],
            }
            if "json" in ctype.lower():
                try:
                    entry["response_sample"] = (await resp.text())[:8000]
                except Exception:
                    pass
            calls.append(entry)
        except Exception:
            pass

    page.on("response", lambda r: pending.append(asyncio.create_task(record(r))))
    return calls, pending


async def write_calls(calls, pending, filename: str) -> None:
    """Flush pending body reads and persist captured calls to debug/<filename>."""
    if pending:
        await asyncio.gather(*pending, return_exceptions=True)
    DEBUG_DIR.mkdir(parents=True, exist_ok=True)
    out = DEBUG_DIR / filename
    out.write_text(json.dumps(calls, indent=2))
    log(f"Captured {len(calls)} API call(s) -> {out}")
    print("\n=== API CALLS (method / status / url) ===")
    for c in calls:
        print(f"  {c['method']:4} {c['status']} {c['url']}")


async def dump_browser_storage(page) -> None:
    """Print localStorage/sessionStorage (to locate refresh_token / access_token)."""
    for kind in ("localStorage", "sessionStorage"):
        try:
            data = await page.evaluate(
                f"() => {{ const o={{}}; for (let i=0;i<{kind}.length;i++)"
                f"{{const k={kind}.key(i); o[k]={kind}.getItem(k);}} return o; }}"
            )
        except Exception:
            data = {}
        print(f"\n=== {kind} ===")
        for k, v in (data or {}).items():
            v = v or ""
            print(f"  {k} = {v[:300]}")


async def sniff(override_date: str = None) -> None:
    """Capture the backend XHR/fetch API calls the SPA makes, to enable a
    browser-free (curl-based) implementation later. Writes debug/api-calls.json."""
    target_date = target_class_date(override_date)
    log(f"Sniffing API calls (target week of {target_date:%b %d})...")

    async with async_playwright() as p:
        browser = await launch(p, headless=True)
        page = browser.pages[0] if browser.pages else await browser.new_page()
        calls, pending = attach_api_recorder(page)

        log("Navigating + authenticating (capturing traffic)...")
        if not await goto_authenticated(page):
            log("ERROR: could not authenticate.")
            await browser.close()
            sys.exit(1)
        try:
            await page.wait_for_selector(WEEK_HEADING_SEL, timeout=20000)
        except Exception:
            pass
        await page.wait_for_timeout(2000)

        # Navigate to the target week (captures the schedule fetch / week-change API).
        await navigate_to_week(page, target_date)
        await page.wait_for_timeout(1500)

        # Open the boxing class detail (captures the class-detail / availability API).
        entry = await first_visible(
            page, BOXING_SESSION_SEL
        ) or await page.query_selector(BOXING_SESSION_SEL)
        if entry:
            try:
                await entry.scroll_into_view_if_needed()
                await entry.click()
                await page.wait_for_timeout(2500)
            except Exception:
                pass

        await dump_browser_storage(page)
        await write_calls(calls, pending, "api-calls.json")
        await browser.close()
    log("Full details (payloads + response samples) saved to api-calls.json.")


async def main() -> None:
    if len(sys.argv) < 2 or sys.argv[1] in ("--help", "-h"):
        print(__doc__)
        sys.exit(0)

    cmd = sys.argv[1]
    if cmd == "--set-credentials":
        set_credentials()
    elif cmd == "--login":
        await login_interactive()
    elif cmd == "--export-cookies":
        await export_cookies()
    elif cmd == "--import-cookies":
        if len(sys.argv) < 3:
            print("Usage: boxing_signup.py --import-cookies <path-to-cookies.json>")
            sys.exit(1)
        await import_cookies(sys.argv[2])
    elif cmd == "--discover":
        await discover()
    elif cmd == "--sniff":
        date_arg = sys.argv[2] if len(sys.argv) > 2 else None
        await sniff(override_date=date_arg)
    elif cmd == "--api-bootstrap":
        await api_bootstrap()
    elif cmd == "--check":
        api_check(sys.argv[2] if len(sys.argv) > 2 else None)
    elif cmd == "--signup":
        # Pure-API signup (the scheduler uses this). Optional date: --signup 2026-07-08
        date_arg = sys.argv[2] if len(sys.argv) > 2 else None
        sys.exit(await api_signup(override_date=date_arg))
    elif cmd == "--signup-browser":
        # Legacy browser/DOM signup (fallback if the API ever changes).
        date_arg = sys.argv[2] if len(sys.argv) > 2 else None
        await signup(dry_run=False, override_date=date_arg)
    elif cmd == "--dry-run":
        # Navigate + open the class detail, but do NOT click signup.
        date_arg = sys.argv[2] if len(sys.argv) > 2 else None
        await signup(dry_run=True, override_date=date_arg)
    else:
        print(f"Unknown command: {cmd}")
        print("Use --help for usage.")
        sys.exit(1)


if __name__ == "__main__":
    asyncio.run(main())
