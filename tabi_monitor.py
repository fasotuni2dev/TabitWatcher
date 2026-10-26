#!/usr/bin/env python3
"""TabiToken + GoRouter registration monitor (API edition, hardened).

Checks /api/status on each site for the register_enabled flag. No browser,
no Turnstile, no form submission - just a lightweight HTTP probe.

Hardened against false negatives:
- Cache-busting query param on every request
- Retries once after 3s if result is "closed" (guards against stale cache)
- Logs raw register_enabled value for debugging

Statuses per site:  closed  -> register_enabled is false (confirmed twice)
                    open    -> register_enabled is true
                    unknown -> network error, invalid JSON, missing key

Notifications fire on state CHANGES only (closed -> open, open -> closed),
per site. OPEN results are double-checked with a second pass before notifying.
UNKNOWN statuses never trigger notifications and never overwrite the
last known good state.

Run once (cron / GitHub Actions):   python tabi_monitor.py
Run forever locally, every 30 min:  python tabi_monitor.py --loop

Env vars for notifications (optional):
  TELEGRAM_BOT_TOKEN + TELEGRAM_CHAT_ID   and/or   DISCORD_WEBHOOK
"""

import argparse
import asyncio
import json
import os
import time
import urllib.request
import urllib.error
from datetime import datetime, timezone

SITES = [
    {"name": "TabiToken", "slug": "tabitoken", "url": "https://tabitoken.com"},
    {"name": "kidqzz", "slug": "kidqzz", "url": "https://napi.kid1412.qzz.io"},
]

# How many models must be listed on /api/pricing to count as "live"
MODEL_THRESHOLD = 0  # notify when count > this

STATE_FILE = os.path.join(os.path.dirname(os.path.abspath(__file__)), ".monitor_state")

def log(msg):
    print(f"[{datetime.now(timezone.utc):%Y-%m-%d %H:%M:%S} UTC] {msg}", flush=True)

def notify(title, body):
    text = f"{title}\n\n{body}"
    log(f"NOTIFY: {title}")
    token = os.environ.get("TELEGRAM_BOT_TOKEN")
    chat = os.environ.get("TELEGRAM_CHAT_ID")
    if token and chat:
        try:
            payload = json.dumps({"chat_id": chat, "text": text}).encode()
            req = urllib.request.Request(
                f"https://api.telegram.org/bot{token}/sendMessage",
                data=payload, headers={"Content-Type": "application/json"},
            )
            urllib.request.urlopen(req, timeout=15).read()
            log("Telegram notification sent.")
        except Exception as e:
            log(f"Telegram notification FAILED: {e}")
    hook = os.environ.get("DISCORD_WEBHOOK")
    if hook:
        try:
            payload = json.dumps({"content": text}).encode()
            req = urllib.request.Request(hook, data=payload, headers={"Content-Type": "application/json"})
            urllib.request.urlopen(req, timeout=15).read()
            log("Discord notification sent.")
        except Exception as e:
            log(f"Discord notification FAILED: {e}")
    if not (token and chat) and not hook:
        log("(no notification channel configured - set TELEGRAM_* or DISCORD_WEBHOOK)")

def read_state():
    """Per-site last known statuses, e.g. {"tabitoken": "closed", "gorouter": "open"}.
    Legacy format (bare word) is treated as tabitoken-only for continuity."""
    try:
        with open(STATE_FILE) as f:
            raw = f.read().strip()
    except Exception:
        return {}
    if raw.startswith("{"):
        try:
            return dict(json.loads(raw))
        except Exception:
            return {}
    return {"tabitoken": raw} if raw else {}

def write_state(states):
    """Only persist states that are open or closed — never unknown."""
    clean = {k: v for k, v in states.items()
             if v in ("open", "closed", "live", "empty")}
    try:
        with open(STATE_FILE, "w") as f:
            f.write(json.dumps(clean))
    except Exception:
        pass

async def check_site(site, retry_on_closed=True):
    """Hit /api/status and classify registration status.
    
    Returns (status, detail) where status is 'open', 'closed', or 'unknown'.
    
    If result is 'closed' and retry_on_closed is True, waits 3s and checks
    again to guard against stale cache or transient false negatives.
    """
    url = f"{site['url']}/api/status"
    
    async def _single_attempt():
        def _fetch():
            # Cache-busting: add timestamp to defeat CDN/browser caching
            cache_buster = int(time.time())
            req = urllib.request.Request(
                f"{url}?_t={cache_buster}",
                headers={
                    "User-Agent": "Mozilla/5.0 (compatible; RegistrationMonitor/1.0)",
                    "Accept": "application/json",
                    "Cache-Control": "no-cache",
                    "Pragma": "no-cache",
                },
            )
            with urllib.request.urlopen(req, timeout=30) as resp:
                return json.loads(resp.read().decode())
        
        try:
            data = await asyncio.to_thread(_fetch)
            # Navigate to data.register_enabled, tolerating missing keys
            enabled = data.get("data", {}).get("register_enabled")
            
            # Log the raw value for debugging (helps catch API changes)
            log(f"{site['name']}: raw register_enabled = {enabled!r}")
            
            if enabled is True:
                return "open", "register_enabled: true"
            elif enabled is False:
                return "closed", "register_enabled: false"
            else:
                return "unknown", f"unexpected register_enabled value: {enabled!r}"
                
        except json.JSONDecodeError as e:
            return "unknown", f"invalid JSON from {url}: {e}"
        except urllib.error.HTTPError as e:
            return "unknown", f"HTTP {e.code} from {url}"
        except Exception as e:
            return "unknown", f"fetch error for {url}: {e}"
    
    # First attempt
    status, detail = await _single_attempt()
    
    # If we got "closed", wait 3s and retry once to rule out stale cache
    # or a transient server hiccup. Only confirm closed if both attempts agree.
    if status == "closed" and retry_on_closed:
        log(f"{site['name']}: got CLOSED, confirming with fresh request in 3s...")
        await asyncio.sleep(3)
        status2, detail2 = await _single_attempt()
        if status2 == "open":
            log(f"{site['name']}: retry says OPEN (first attempt was stale/cached)")
            return "open", f"register_enabled: true (confirmed on retry)"
        elif status2 == "closed":
            return "closed", detail  # Both attempts agree it's closed
        else:
            return "unknown", f"first pass closed, retry inconclusive: {detail2}"
    
    return status, detail

async def check_models(site):
    """Hit /api/pricing and count enabled models.

    Returns (status, count, names, detail) where status is
    'live' (count > threshold), 'empty' (count == 0), or 'unknown'.
    """
    url = f"{site['url']}/api/pricing"

    def _fetch():
        cache_buster = int(time.time())
        req = urllib.request.Request(
            f"{url}?_t={cache_buster}",
            headers={
                "User-Agent": "Mozilla/5.0 (compatible; RegistrationMonitor/1.0)",
                "Accept": "application/json",
                "Cache-Control": "no-cache",
                "Pragma": "no-cache",
            },
        )
        with urllib.request.urlopen(req, timeout=30) as resp:
            return json.loads(resp.read().decode())

    try:
        data = await asyncio.to_thread(_fetch)
        if data.get("success") is not True:
            return "unknown", 0, [], f"success flag not true: {data.get('success')!r}"
        models = data.get("data")
        if not isinstance(models, list):
            return "unknown", 0, [], f"'data' not a list: {type(models).__name__}"
        count = len(models)
        names = []
        for m in models[:25]:
            if isinstance(m, dict):
                names.append(str(m.get("model_name") or m.get("model")
                                 or m.get("name") or "?"))
            else:
                names.append(str(m))
        log(f"{site['name']}: /api/pricing -> {count} model(s)")
        if count > MODEL_THRESHOLD:
            return "live", count, names, f"{count} models listed"
        return "empty", count, names, "0 models listed"
    except json.JSONDecodeError as e:
        return "unknown", 0, [], f"invalid JSON from {url}: {e}"
    except urllib.error.HTTPError as e:
        return "unknown", 0, [], f"HTTP {e.code} from {url}"
    except Exception as e:
        return "unknown", 0, [], f"fetch error for {url}: {e}"

async def run_once():
    prev_all = read_state()
    
    log("Checking /api/status endpoints (cache-busted HTTP)")
    
    for site in SITES:
        try:
            status, detail = await check_site(site)
        except Exception as e:
            status, detail = "unknown", f"check error: {e}"
        
        log(f"{site['name']}: {status.upper()} - {detail}")
        prev = prev_all.get(site["slug"], None)
        
        # Double-check open results before notifying (avoid false positives)
        if status == "open":
            log(f"{site['name']}: open signal - confirming with second pass in 5s...")
            await asyncio.sleep(5)
            try:
                status2, detail2 = await check_site(site)
                log(f"{site['name']} confirmation: {status2.upper()} - {detail2}")
                if status2 != "open":
                    status = "unknown"
                    detail = f"first pass open, confirmation said {status2} ({detail2})"
            except Exception as e:
                status, detail = "unknown", f"confirmation error: {e}"
        
        # ===== FIXED NOTIFICATION LOGIC =====
        # Only notify on confirmed transitions:
        #   - prev is None (first run, state file missing): don't spam, just record
        #   - closed -> open: notify OPEN
        #   - open -> closed: notify CLOSED
        #   - unknown -> anything: never notify, never change state
        #   - same state: never notify
        
        if status == "unknown":
            # Never notify on unknown, and don't overwrite the last known good state.
            # We simply skip persistence and move on.
            log(f"{site['name']}: unknown status — no notification, keeping last known state '{prev}'.")
            continue
        
        if prev is None:
            # First run / no state file: record the current state silently.
            # This prevents spamming "open" on the very first check.
            log(f"{site['name']}: first run — recording state '{status}' without notifying.")
            prev_all[site["slug"]] = status
            continue
        
        # Real state transition check
        if status == "open" and prev != "open":
            notify(
                f"🟢 {site['name']} registration is OPEN!",
                f"{detail}\nChecked at {datetime.now(timezone.utc):%Y-%m-%d %H:%M} UTC.\n"
                f"{site['url']}/sign-up\n\n"
                f"Registration has been enabled via /api/status."
            )
        elif status == "closed" and prev == "open":
            notify(f"🔴 {site['name']} registration closed.", detail)
        else:
            log(f"{site['name']}: no notification (state {prev} -> {status}).")
        
        # Persist only known states (open/closed)
        prev_all[site["slug"]] = status

    # ------------------- models availability -------------------
    log("Checking /api/pricing model counts (cache-busted HTTP)")
    for site in SITES:
        mkey = site["slug"] + "_models"
        try:
            mstatus, count, names, mdetail = await check_models(site)
        except Exception as e:
            mstatus, count, names, mdetail = "unknown", 0, [], f"check error: {e}"

        log(f"{site['name']} models: {mstatus.upper()} - {mdetail}")
        mprev = prev_all.get(mkey, None)

        # Double-confirm "live" before notifying (avoid false positives)
        if mstatus == "live":
            log(f"{site['name']}: models live signal - confirming in 5s...")
            await asyncio.sleep(5)
            try:
                mstatus2, count2, names2, mdetail2 = await check_models(site)
                log(f"{site['name']} models confirmation: {mstatus2.upper()} - {mdetail2}")
                if mstatus2 == "live":
                    count, names, mdetail = count2, names2, mdetail2
                else:
                    mstatus = "unknown"
                    mdetail = f"first pass live ({count}), confirmation said {mstatus2}"
            except Exception as e:
                mstatus, mdetail = "unknown", f"confirmation error: {e}"

        if mstatus == "unknown":
            log(f"{site['name']}: models unknown — no notification, keeping last known state '{mprev}'.")
            continue

        if mprev is None:
            # First run: if models are ALREADY there, notify — you asked
            # to be told when models exist, and silence here would hide
            # an existing stock forever.
            log(f"{site['name']}: first models check — recording state '{mstatus}'"
                + (" (models present, notifying)." if mstatus == "live" else "."))
            prev_all[mkey] = mstatus
            if mstatus == "live":
                notify(
                    f"🧠 {site['name']} has {count} model(s) available!",
                    f"{mdetail}\n"
                    f"Models: {', '.join(names) if names else '(names unavailable)'}\n"
                    f"{site['url']}/pricing\n\n"
                    f"Checked at {datetime.now(timezone.utc):%Y-%m-%d %H:%M} UTC."
                )
            continue

        if mstatus == "live" and mprev != "live":
            notify(
                f"🧠 {site['name']} models are LIVE ({count})!",
                f"{mdetail}\n"
                f"Models: {', '.join(names) if names else '(names unavailable)'}\n"
                f"{site['url']}/pricing\n\n"
                f"Checked at {datetime.now(timezone.utc):%Y-%m-%d %H:%M} UTC."
            )
        elif mstatus == "empty" and mprev == "live":
            notify(f"🕳️ {site['name']} models back to 0.", mdetail)
        else:
            log(f"{site['name']}: no notification (models state {mprev} -> {mstatus}).")

        prev_all[mkey] = mstatus

    write_state(prev_all)
    return prev_all

async def run_loop(interval_minutes):
    while True:
        await run_once()
        log(f"Sleeping {interval_minutes} minutes...")
        await asyncio.sleep(interval_minutes * 60)

if __name__ == "__main__":
    parser = argparse.ArgumentParser(description="TabiToken + GoRouter registration monitor (API edition)")
    parser.add_argument("--loop", action="store_true", help="run forever")
    parser.add_argument("--interval", type=int, default=30, help="minutes between checks in loop mode")
    args = parser.parse_args()
    if args.loop:
        asyncio.run(run_loop(args.interval))
    else:
        asyncio.run(run_once())
