# fitness-auto-book

Automatically books a recurring fitness class on **PlusOne Flex**
(`flex.plusone.com`, the Optum-run corporate gym platform) before it fills up.

It was built to grab a specific weekly slot — the **Wednesday 5 PM boxing class at
the Bellevue fitness center** — but every interesting bit (which class, which gym,
how far ahead to book) is a constant at the top of `boxing_signup.py`.

---

## How it works (the short version)

The booking site is an Angular single-page app backed by a JSON API. Rather than
click buttons in a browser on a schedule (slow, fragile, breaks on every UI
tweak), the tool talks to that **backend API directly**:

1. **Auth** — `POST /TOKEN` with an OAuth *refresh-token* grant returns a
   short-lived (~2 minute) `access_token` used as `Authorization: Bearer …`.
   The refresh token **rotates on every call**, so the new one is saved each time.
2. **Find the class** — `GET /api/FitnessClassSessions?...&utcStartDate&utcEndDate`
   returns the week's sessions. The tool matches the class by name and date and
   reads `fitnessClassSessionSignupID` (non-zero ⇒ already booked).
3. **Enroll** — `POST /api/FitnessClassSessions` with
   `{"userId": …, "fitnessClassSessionId": …}` → `201 Created`.

A **launchd** job runs the tool every **Wednesday at 6 PM** and books the class
**two weeks out**. The whole run is browser-free.

### Security
- Your PlusOne **password** is stored in the **macOS Keychain** (encrypted at
  rest), never in a file.
- The **rotating refresh token** lives in a `0600` file under `~/.boxing-signup/`
  (it churns every couple of minutes, which would spam Keychain-permission
  prompts — and it's short-lived anyway).
- Nothing sensitive lives in this repo.

### Browser fallback
A browser (Playwright/Chromium) is used **only** as a fallback to re-seed the
refresh token if it ever dies (`--api-bootstrap`). Everything else is plain HTTPS.

---

## Usage

```bash
./setup.sh                                   # create .venv, install Playwright

python3 boxing_signup.py --set-credentials   # store PlusOne user/pass in the Keychain
python3 boxing_signup.py --api-bootstrap     # one browser login → seed the refresh token
python3 boxing_signup.py --check             # API-only: show the target class + status
python3 boxing_signup.py --signup            # API-only: book it (idempotent)
```

`--check` / `--signup` take an optional `YYYY-MM-DD` to target a specific date;
the default is the class ~2 weeks out (`SIGNUP_LEAD_DAYS`).

Configure the target at the top of `boxing_signup.py`: `PROG_ID` (gym),
`CLASS_NAME` / `API_CLASS_NAME`, `CLASS_DAY_OF_WEEK`, `SIGNUP_LEAD_DAYS`.

### Scheduling (macOS)
`com.anmolmohanty.boxing-signup.plist` is a LaunchAgent that runs `--signup`
every Wednesday at 18:00. Install it with:

```bash
cp com.anmolmohanty.boxing-signup.plist ~/Library/LaunchAgents/
launchctl bootstrap gui/$(id -u) ~/Library/LaunchAgents/com.anmolmohanty.boxing-signup.plist
```

Logs land in `~/.boxing-signup/debug/cron.log`.

---

## The journey (how this got to the API approach)

This started as a naive browser bot and evolved, by necessity, into a clean API
client. The detours are the interesting part:

1. **"Just drive a browser."** The first version used Playwright (Firefox) to log
   in and click through the signup. Assumption: corporate SSO login.

2. **It wasn't SSO.** The login is a plain Optum **username/password** form —
   with a `__ncforminfo` field, i.e. **NuData bot-detection**. So aggressive
   headless logins risk getting flagged; a persistent profile + "remember me"
   keeps logins rare.

3. **The browser wouldn't even launch in the automation environment.** Chromium
   and Firefox both died with `mach_port_rendezvous: Permission denied` — the
   sandbox couldn't give a browser a Mach bootstrap port. Lesson: browser steps
   have to run in a real user session. (Switched Firefox → bundled Chromium along
   the way, and pointed it at a fresh profile since the old one was incompatible.)

4. **Credentials, done right.** Moved from a plaintext JSON file → macOS Keychain.

5. **The page is an SPA — DOM automation is fragile.** The schedule, the week
   navigation, the class cards, the signup button are all client-rendered Angular.
   Scripting clicks meant chasing `data-test-*` hooks and hidden mobile/desktop
   duplicate elements. Workable, but brittle.

6. **Pivot to the backend API.** Sniffing the SPA's own XHR traffic revealed a
   clean JSON API: a `/TOKEN` OAuth endpoint and `/api/FitnessClassSessions` for
   both reading the schedule (with a date range — no week-by-week clicking!) and
   reading enrollment status. Durable and fast.

7. **Two API gotchas:**
   - The `access_token` lasts ~2 minutes and the **refresh token rotates every
     call** — so it must be persisted on every mint. Storing it in the Keychain
     caused a permission prompt on every rotation, so it moved to a `0600` file.
   - `/api/*` returns `404 Resource not found` to a default `python-urllib`
     client — it needs a **real browser User-Agent + `Origin`/`Referer`**.
     (`/TOKEN` doesn't care.)

8. **The last missing piece: the enrollment POST.** There was no open, un-booked
   class to capture it from live, so the endpoint was recovered by reading the
   app's own JavaScript bundle:
   `.post("/api/FitnessClassSessions", {userId, fitnessClassSessionId})`.
   A trial signup confirmed it returns `201` with a `fitnessClassSessionSignupId`.

9. **Schedule it.** A launchd LaunchAgent runs the API signup weekly.

Net result: a tiny, dependency-light tool (stdlib `urllib` for the hot path,
Playwright only for the occasional token re-seed) that books a class in a couple
of HTTPS calls.

---

## Caveats
- Classes appear to be **published only when their signup window opens**. If the
  two-weeks-out class isn't published yet at the scheduled time, `--signup`
  no-ops (exit code 2) — tune the LaunchAgent's hour to match your gym's window.
- launchd fires only when the Mac is awake (or at next wake).
- macOS only (Keychain + launchd). The API client itself is portable.
