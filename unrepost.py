#!/usr/bin/env python3
"""
Remove all TikTok reposts except the N most recent.

How it works (hybrid, fast):
  - A browser window is used ONLY for login and so TikTok's own JS signs requests.
  - Reposts are listed by replaying TikTok's internal repost-list API (no scrolling).
  - The first removal is done by clicking the UI while recording the request TikTok
    sends; every other removal replays that API call with a different video id.
  - If an API call fails, that item falls back to clicking the UI.

Login is saved in ./browser-profile so you only log in once.

Usage:
  python unrepost.py --dry-run          # list what would be removed, change nothing
  python unrepost.py                    # remove all but the 10 newest reposts
  python unrepost.py --keep 20 --limit 50
"""
import argparse
import json
import random
import re
import sys
import time
import os
from pathlib import Path
from urllib.parse import urlsplit, urlunsplit, parse_qsl, urlencode

try:
    from playwright.sync_api import sync_playwright, TimeoutError as PWTimeout
except ImportError:
    # Started with the system Python: re-run with the venv next to this script.
    _venv_py = Path(__file__).resolve().parent / ".venv" / "bin" / "python"
    if _venv_py.exists() and Path(sys.prefix).resolve() != _venv_py.parent.parent.resolve():
        os.execv(str(_venv_py), [str(_venv_py), *sys.argv])
    sys.exit("Playwright isn't installed. Run: ~/tiktok-unrepost/.venv/bin/pip install playwright")

HERE = Path(__file__).resolve().parent
PROFILE_DIR = HERE / "browser-profile"
DONE_FILE = HERE / "removed.json"
DEBUG_DIR = HERE / "debug"
LOG_FILE = HERE / "run.log"


class _Tee:
    """Copy everything printed (including errors) into run.log."""
    def __init__(self, stream, fh):
        self.stream, self.fh = stream, fh

    def write(self, s):
        self.stream.write(s)
        self.fh.write(s)
        self.fh.flush()

    def flush(self):
        self.stream.flush()

    def __getattr__(self, name):
        return getattr(self.stream, name)


_log_fh = open(LOG_FILE, "w", buffering=1)
sys.stdout = _Tee(sys.stdout, _log_fh)
sys.stderr = _Tee(sys.stderr, _log_fh)

REMOVE_REPOST = re.compile(r"^\s*remove repost\s*$", re.I)
# Params TikTok's JS adds per-request; strip them so the page re-signs our replays.
SIGNATURE_PARAMS = {"X-Bogus", "X-Gnarly", "_signature", "msToken"}
# Headers the browser sets itself / won't let us set.
SKIP_HEADERS = {"cookie", "host", "content-length", "user-agent", "referer", "origin",
                "accept-encoding", "connection"}

# XHR helper run inside the page so TikTok's request hooks sign it.
XHR_JS = """
async ({url, method, headers, body}) => new Promise((resolve) => {
  const x = new XMLHttpRequest();
  x.open(method, url, true);
  x.withCredentials = true;
  for (const [k, v] of Object.entries(headers || {})) { try { x.setRequestHeader(k, v); } catch (e) {} }
  x.onload = () => resolve({status: x.status, text: x.responseText});
  x.onerror = () => resolve({status: 0, text: ''});
  x.send(body || null);
})
"""


def log(msg):
    print(time.strftime("[%H:%M:%S] "), msg, flush=True)


def load_done():
    return set(json.loads(DONE_FILE.read_text())) if DONE_FILE.exists() else set()


def save_done(done):
    DONE_FILE.write_text(json.dumps(sorted(done), indent=2))


def strip_sig(url):
    parts = urlsplit(url)
    q = [(k, v) for k, v in parse_qsl(parts.query, keep_blank_values=True) if k not in SIGNATURE_PARAMS]
    return urlunsplit(parts._replace(query=urlencode(q)))


def set_params(url, **kw):
    parts = urlsplit(url)
    q = dict(parse_qsl(parts.query, keep_blank_values=True))
    q.update({k: str(v) for k, v in kw.items()})
    return urlunsplit(parts._replace(query=urlencode(q)))


def xhr(page, url, method="GET", headers=None, body=None):
    r = page.evaluate(XHR_JS, {"url": url, "method": method, "headers": headers or {}, "body": body})
    try:
        data = json.loads(r["text"]) if r["text"] else {}
    except ValueError:
        data = {}
    return r["status"], data


def api_ok(status, data):
    if status != 200:
        return False
    code = data.get("status_code", data.get("statusCode", 0))
    return code == 0


# ---------------------------------------------------------------- login

def is_logged_in(context):
    return any(c["name"] == "sessionid" and c["value"] for c in context.cookies("https://www.tiktok.com"))


def launch_browser(p, headless):
    opts = dict(viewport={"width": 1280, "height": 900},
                args=["--disable-blink-features=AutomationControlled"])
    if not headless:
        return p.chromium.launch_persistent_context(str(PROFILE_DIR), headless=False, **opts)
    # channel="chromium" uses Chromium's new headless mode (a real browser without a window),
    # not the stripped-down headless shell. Also drop the "HeadlessChrome" giveaway from the UA.
    opts["channel"] = "chromium"
    ctx = p.chromium.launch_persistent_context(str(PROFILE_DIR), headless=True, **opts)
    pg = ctx.pages[0] if ctx.pages else ctx.new_page()
    ua = pg.evaluate("navigator.userAgent").replace("HeadlessChrome", "Chrome")
    ctx.close()
    log("Running headless (no browser window).")
    return p.chromium.launch_persistent_context(str(PROFILE_DIR), headless=True, user_agent=ua, **opts)


def wait_for_login(page, context, headless=False):
    if is_logged_in(context):
        log("Already logged in.")
        return
    if headless:
        log("Not logged in. Run once without --headless to log in, then use --headless.")
        sys.exit(1)
    page.goto("https://www.tiktok.com/login/qrcode", wait_until="domcontentloaded")
    log("Log in in the browser window (scan the QR code with the TikTok app, or pick another method).")
    while not is_logged_in(context):
        time.sleep(2)
    log("Logged in.")
    time.sleep(3)


def detect_username(page):
    page.goto("https://www.tiktok.com/", wait_until="domcontentloaded")
    for sel in ['a[data-e2e="nav-profile"]', 'a[href^="/@"][data-e2e*="profile"]']:
        try:
            href = page.locator(sel).first.get_attribute("href", timeout=8000)
            if href and href.startswith("/@"):
                return href[2:].split("?")[0].strip("/")
        except PWTimeout:
            pass
    return None


# ---------------------------------------------------------------- listing

def open_reposts_tab(page, user, captured):
    """Open profile and click Reposts; `captured` collects the repost-list API URL."""
    def on_response(resp):
        if "/api/repost/item_list" in resp.url and not captured:
            captured.append(resp.url)
    page.on("response", on_response)

    page.goto(f"https://www.tiktok.com/@{user}", wait_until="domcontentloaded")
    # The Reposts tab is in the page but hidden until clicked, so click it from JS.
    try:
        page.locator('[data-e2e="repost-tab"]').first.wait_for(state="attached", timeout=30000)
    except PWTimeout:
        return False
    time.sleep(3)
    page.evaluate("""document.querySelector('[data-e2e="repost-tab"]').click()""")
    try:
        page.locator('[data-e2e="user-repost-item-list"]').first.wait_for(state="attached", timeout=20000)
    except PWTimeout:
        return False
    for _ in range(20):  # wait up to ~10s for the list request
        if captured:
            break
        time.sleep(0.5)
    page.remove_listener("response", on_response)
    return True


def list_reposts_api(page, list_url, user):
    """Page through the repost-list API. Returns [(item_id, url)] newest first, or None on failure."""
    base = strip_sig(list_url)
    items, cursor, seen = [], 0, set()
    while True:
        status, data = xhr(page, set_params(base, cursor=cursor, count=30))
        if not api_ok(status, data) or "itemList" not in data and not items:
            if items:
                break
            return None
        before = len(items)
        for it in data.get("itemList") or []:
            iid = str(it.get("id"))
            if iid in seen:
                continue
            seen.add(iid)
            author = (it.get("author") or {}).get("uniqueId", "_")
            kind = "photo" if it.get("imagePost") else "video"
            items.append((iid, f"https://www.tiktok.com/@{author}/{kind}/{iid}"))
        if len(items) // 250 != before // 250:
            log(f"  listed {len(items)} reposts so far...")
        if not data.get("hasMore") or len(items) == before:
            break
        cursor = data.get("cursor", cursor)
        time.sleep(random.uniform(0.6, 1.2))
    return items


def fetch_repost_page(page, list_url, cursor):
    """One page of the repost-list API. Returns (items, has_more, next_cursor); items is None on error."""
    status, data = xhr(page, set_params(list_url, cursor=cursor, count=30))
    if not api_ok(status, data):
        return None, False, cursor
    items = []
    for it in data.get("itemList") or []:
        iid = str(it.get("id"))
        author = (it.get("author") or {}).get("uniqueId", "_")
        kind = "photo" if it.get("imagePost") else "video"
        items.append((iid, f"https://www.tiktok.com/@{author}/{kind}/{iid}"))
    return items, bool(data.get("hasMore")), data.get("cursor", cursor)


def stream_targets(page, list_url, keep_ids, done, attempted):
    """Yield reposts to remove, walking the live list page by page.

    TikTok keeps removed reposts as empty slots in the list (they're filtered out of
    the response but still count toward the cursor), so pages near the top can come
    back empty while hasMore is still true. Follow TikTok's own cursor, skip empty
    pages, and when the end is reached do another pass from the top until a whole
    pass finds nothing new.
    """
    cursor = 0
    yielded_this_pass = False
    empty_streak = 0
    while True:
        items, has_more, next_cursor = fetch_repost_page(page, list_url, cursor)
        if items is None:
            log("  couldn't read the repost list; stopping")
            return
        fresh = [(iid, u) for iid, u in items
                 if iid not in keep_ids and u not in done and iid not in attempted]
        for it in fresh:
            yield it
        yielded_this_pass |= bool(fresh)
        empty_streak = 0 if items else empty_streak + 1

        at_end = (not has_more) or next_cursor is None or int(next_cursor) <= int(cursor) \
            or empty_streak >= 500
        if at_end:
            if not yielded_this_pass:
                return
            log("  reached the end of the list; one more pass from the top to catch stragglers")
            cursor, yielded_this_pass, empty_streak = 0, False, 0
            continue
        cursor = next_cursor
        if not fresh:
            time.sleep(0.2)


def list_reposts_dom(page):
    """Fallback: scroll the grid and read links."""
    js = """
    () => {
      const scope = document.querySelector('[data-e2e="user-repost-item-list"]') || document;
      const out = [];
      for (const a of scope.querySelectorAll('a[href*="/video/"], a[href*="/photo/"]')) {
        const u = a.href.split('?')[0];
        if (!out.includes(u)) out.push(u);
      }
      return out;
    }
    """
    links, stale = [], 0
    while stale < 4:
        found = page.evaluate(js)
        if len(found) > len(links):
            links, stale = found, 0
            log(f"  loaded {len(links)} reposts so far...")
        else:
            stale += 1
        page.mouse.wheel(0, 4000)
        time.sleep(1.5)
    return [(u.rstrip("/").split("/")[-1], u) for u in links]


# ---------------------------------------------------------------- removing

PICK_ACTION_TAG_JS = """
() => {
  // The repost chip (icon next to "N reposted") on the video currently on screen.
  const vh = innerHeight, vw = innerWidth;
  let best = null, bestArea = 0;
  for (const el of document.querySelectorAll('[data-e2e="repost-action-tag"]')) {
    const r = el.getBoundingClientRect();
    const w = Math.max(0, Math.min(r.right, vw) - Math.max(r.left, 0));
    const h = Math.max(0, Math.min(r.bottom, vh) - Math.max(r.top, 0));
    if (w * h > bestArea) { best = el; bestArea = w * h; }
  }
  if (!best) return null;
  // "You reposted" is a sibling a couple of levels up, not inside the icon's parent.
  let chip = null;
  for (let c = best.parentElement, i = 0; c && i < 5 && !chip; c = c.parentElement, i++)
    chip = c.querySelector('[data-e2e="repost-tag"]');
  return {label: chip ? chip.innerText.trim() : ''};
}
"""

CLICK_ACTION_TAG_JS = """
() => {
  const vh = innerHeight, vw = innerWidth;
  let best = null, bestArea = 0;
  for (const el of document.querySelectorAll('[data-e2e="repost-action-tag"]')) {
    const r = el.getBoundingClientRect();
    const w = Math.max(0, Math.min(r.right, vw) - Math.max(r.left, 0));
    const h = Math.max(0, Math.min(r.bottom, vh) - Math.max(r.top, 0));
    if (w * h > bestArea) { best = el; bestArea = w * h; }
  }
  if (!best) return false;
  best.click();
  return true;
}
"""


def _chip_says_you(page):
    info = page.evaluate(PICK_ACTION_TAG_JS)
    return info is not None and re.search(r"\byou\b", info["label"], re.I) is not None


def click_remove_repost(page):
    # Current TikTok web: the repost icon chip next to "You reposted" toggles your repost.
    # It shows up a few seconds after the page loads.
    try:
        page.locator('[data-e2e="repost-action-tag"]').first.wait_for(state="attached", timeout=15000)
        time.sleep(0.5)
    except PWTimeout:
        pass
    info = page.evaluate(PICK_ACTION_TAG_JS)
    if info is not None:
        # The chip is a toggle. Targets come from your live Reposts list, so they're
        # reposted by you; the label is "You reposted" or "N reposted" (you + others).
        before = info["label"]
        if not re.search(r"reposted", before, re.I):
            log(f"  repost chip label looks wrong ({before!r}); not clicking")
            return False
        page.evaluate(CLICK_ACTION_TAG_JS)
        # If TikTok pops a menu/confirm, pick the remove option.
        time.sleep(1)
        for pat in (REMOVE_REPOST, re.compile(r"^\s*(remove|undo repost|cancel repost)\s*$", re.I)):
            opt = page.get_by_text(pat)
            try:
                if opt.count() and opt.first.is_visible():
                    opt.first.click(force=True)
                    break
            except PWTimeout:
                pass
        # Verify: the label should change ("You reposted" goes, or "N reposted" drops).
        for _ in range(10):
            now = page.evaluate(PICK_ACTION_TAG_JS)
            if now is None or now["label"] != before:
                return True
            time.sleep(0.5)
        log(f"  clicked, but the chip still says {before!r}")
        return False

    # Older layouts: "Remove repost" in the share menu.
    remove = page.get_by_text(REMOVE_REPOST)
    if remove.count() and remove.first.is_visible():
        remove.first.click()
        return True
    for sel in ('[data-e2e="share-icon"]', '[data-e2e="browse-share-icon"]',
                'button[aria-label*="Share" i]', '[data-e2e="share-button"]'):
        btn = page.locator(sel).first
        try:
            if not btn.is_visible(timeout=2000):
                continue
        except PWTimeout:
            continue
        for action in ("hover", "click"):
            try:
                getattr(btn, action)(timeout=3000, force=True)
                remove.first.wait_for(state="visible", timeout=3000)
                remove.first.click()
                return True
            except PWTimeout:
                continue
        page.keyboard.press("Escape")
    return False


def unrepost_ui(page, item_id, url, recorder=None):
    """Remove via UI clicks. If `recorder` is a list, API requests containing item_id are appended."""
    def on_request(req):
        if recorder is not None and req.method in ("POST", "GET") and "tiktok.com" in req.url \
                and "/api/repost/item_list" not in req.url \
                and (item_id in req.url or item_id in (req.post_data or "")) \
                and req.resource_type in ("xhr", "fetch"):
            recorder.append({"url": req.url, "method": req.method,
                             "headers": req.headers, "body": req.post_data})

    page.goto(url, wait_until="domcontentloaded")
    time.sleep(random.uniform(1, 1.5))
    page.on("request", on_request)
    try:
        if not click_remove_repost(page):
            DEBUG_DIR.mkdir(exist_ok=True)
            shot = DEBUG_DIR / f"{item_id}.png"
            page.screenshot(path=str(shot))
            log(f"  could not find 'Remove repost' (screenshot: {shot})")
            return False
        time.sleep(2)
        if recorder is not None:  # first removal: keep a screenshot so the result can be checked
            DEBUG_DIR.mkdir(exist_ok=True)
            page.screenshot(path=str(DEBUG_DIR / f"first-removal-{item_id}.png"))
        return True
    finally:
        page.remove_listener("request", on_request)


def pick_template(recorded):
    """Choose the recorded 'remove repost' call: POST www.tiktok.com/tiktok/v1/upvote/delete."""
    for r in recorded:
        parts = urlsplit(r["url"])
        if parts.netloc == "www.tiktok.com" and "/upvote/delete" in parts.path and r["method"] == "POST":
            return r
    return None


def unrepost_api(page, template, template_id, item_id):
    url = strip_sig(template["url"]).replace(template_id, item_id)
    body = template["body"].replace(template_id, item_id) if template["body"] else None
    headers = {k: v for k, v in template["headers"].items()
               if k.lower() not in SKIP_HEADERS and not k.lower().startswith("sec-")
               and not k.startswith(":") and k not in SIGNATURE_PARAMS}
    status, data = xhr(page, url, template["method"], headers, body)
    # Success looks like {"delete_result": {"delete_video_status": 1, ...}}
    return status == 200 and (data.get("delete_result") or {}).get("delete_video_status") == 1


# ---------------------------------------------------------------- main

def main():
    ap = argparse.ArgumentParser(description="Remove TikTok reposts, keeping the newest N.")
    ap.add_argument("--keep", type=int, default=10, help="how many recent reposts to keep (default 10)")
    ap.add_argument("--dry-run", action="store_true", help="only list what would be removed")
    ap.add_argument("--limit", type=int, default=0, help="max reposts to remove this run (0 = no limit)")
    ap.add_argument("--user", help="your @handle (auto-detected if omitted)")
    ap.add_argument("--delay", type=float, default=1.0,
                    help="base seconds between removals (default 1). Grows on API failures, shrinks back on success")
    ap.add_argument("--max-delay", type=float, default=60.0, help="cap for the backed-off delay (default 60)")
    ap.add_argument("--min-delay", type=float, default=0.2,
                    help="fastest it will speed up to after clean streaks (default 0.2)")
    ap.add_argument("--retry-after", type=int, default=10,
                    help="retry a failed repost after this many more removals (default 10)")
    ap.add_argument("--max-tries", type=int, default=3, help="API tries per repost before one last UI attempt")
    ap.add_argument("--ui-only", action="store_true", help="skip the API path, click everything")
    ap.add_argument("--headless", action="store_true",
                    help="run without a visible browser window (log in once without this first)")
    args = ap.parse_args()

    with sync_playwright() as p:
        context = launch_browser(p, args.headless)
        # TikTok's cookie banner can sit invisibly over the page and eat clicks: hide it.
        context.add_init_script("""(() => {
          const add = () => { const st = document.createElement('style');
            st.textContent = 'tiktok-cookie-banner{display:none!important;pointer-events:none!important}';
            (document.head || document.documentElement).appendChild(st); };
          if (document.documentElement) add(); else document.addEventListener('DOMContentLoaded', add);
        })()""")
        page = context.pages[0] if context.pages else context.new_page()
        try:
            wait_for_login(page, context, args.headless)

            user = (args.user or detect_username(page) or "").lstrip("@")
            if not user:
                user = input("Couldn't detect your username. Enter your @handle: ").strip().lstrip("@")
            log(f"Account: @{user}")

            captured = []
            if not open_reposts_tab(page, user, captured):
                log("Couldn't find the Reposts tab on your profile. Aborting so nothing wrong gets touched.")
                sys.exit(1)

            done = load_done()
            attempted = set()

            if captured:
                # Streaming: lock in the newest N from page 1, then keep re-reading page 1
                # and removing whatever older reposts slide up into it. No full count needed.
                list_url = strip_sig(captured[0])
                keep = []
                cursor = 0
                while len(keep) < args.keep:
                    page_items, has_more, cursor = fetch_repost_page(page, list_url, cursor)
                    if page_items is None:
                        log("Couldn't read the repost list. Aborting so nothing wrong gets touched.")
                        sys.exit(1)
                    keep.extend(page_items[: args.keep - len(keep)])
                    if not has_more:
                        break
                keep_ids = {iid for iid, _ in keep}
                targets = stream_targets(page, list_url, keep_ids, done, attempted)
            else:
                log("API listing unavailable, falling back to scrolling the whole grid...")
                items = list_reposts_dom(page)
                log(f"Found {len(items)} reposts.")
                keep = items[: args.keep]
                targets = iter([it for it in items[args.keep:] if it[1] not in done])

            log(f"Keeping {len(keep)} newest:")
            for _, u in keep:
                print("   keep  ", u)

            if args.dry_run:
                log("Next up for removal (first 20):")
                for n, (_, u) in enumerate(targets):
                    if n >= 20:
                        break
                    print("   remove", u)
                log("Dry run, nothing changed.")
                return

            template = template_id = None
            ok = fail = processed = 0
            delay = args.delay
            streak = 0  # API successes in a row
            retry = []  # [ok_count_when_due, item_id, url, tries]

            def next_target():
                for k, r in enumerate(retry):
                    if ok >= r[0]:
                        return retry.pop(k)
                nxt = next(targets, None)
                if nxt is not None:
                    return [0, nxt[0], nxt[1], 0]
                return retry.pop(0) if retry else None  # list finished: work through leftovers

            while True:
                if args.limit and processed >= args.limit and not retry:
                    break
                item = next_target() if not (args.limit and processed >= args.limit) else (retry.pop(0) if retry else None)
                if item is None:
                    break
                _, iid, url, tries = item
                if tries == 0:
                    processed += 1
                    attempted.add(iid)
                log(f"[{processed}] {url}" + (f"  (retry {tries})" if tries else ""))

                use_api = template is not None and not args.ui_only and tries < args.max_tries
                if use_api:
                    success = unrepost_api(page, template, template_id, iid)
                    if success:
                        streak += 1
                        if delay > args.delay:
                            delay = max(args.delay, delay * 0.75)  # recovering from a backoff
                        elif streak % 5 == 0 and delay > args.min_delay:
                            delay = max(args.min_delay, delay * 0.85)  # 5 clean in a row: speed up
                            log(f"  5 clean in a row, speeding up: delay {delay:.2f}s")
                    else:
                        streak = 0
                        delay = min(args.max_delay, max(args.delay, delay * 2))
                        retry.append([ok + args.retry_after, iid, url, tries + 1])
                        log(f"  API call failed; retrying after {args.retry_after} more removals. "
                            f"Delay now {delay:.1f}s")
                        time.sleep(delay)
                        continue
                else:
                    # First removal (learns the API call), --ui-only, or out of API tries.
                    recorder = [] if (template is None and not args.ui_only) else None
                    success = unrepost_ui(page, iid, url, recorder)
                    if success and recorder:
                        template = pick_template(recorder)
                        if template:
                            template_id = iid
                            log(f"  learned remove endpoint: {template['method']} {urlsplit(template['url']).path}")

                if success:
                    ok += 1
                    done.add(url)
                    save_done(done)
                else:
                    fail += 1
                    log("  gave up on this one for now")
                time.sleep(delay * random.uniform(0.85, 1.15))

            log(f"Done. Removed {ok}, failed {fail}.")
            if fail:
                log("Re-run the script to retry failures (already-removed ones are skipped).")
        except KeyboardInterrupt:
            log("Stopped. Progress is saved; re-run to continue.")
        finally:
            try:
                context.close()
            except Exception:
                pass  # browser already gone (e.g. terminal closed / Ctrl+C)


if __name__ == "__main__":
    main()
