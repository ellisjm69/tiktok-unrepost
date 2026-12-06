# tiktok-unrepost

Bulk-remove your TikTok reposts, keeping only the newest few (10 by default).

TikTok has no "remove all reposts" button and no public API for it. This script logs
into TikTok in a real browser and removes reposts through TikTok's own web API,
about 2–3 per second.

## How it works

- **Login:** opens a browser window on TikTok's QR login page. Scan it with the app
  (or log in any other way). The session is saved in `browser-profile/` so you only
  log in once.
- **Listing:** reads your reposts from TikTok's internal repost-list API, page by
  page. It never loads the whole list up front, so removing starts straight away.
- **Removing:** the first removal clicks the repost button on the video page and
  records the request TikTok sends (`POST /tiktok/v1/upvote/delete`). Every removal
  after that replays that request with a different video ID. The requests are sent
  from inside the page, so TikTok's own JavaScript adds the security signatures.
- **Pacing:** starts with 1 second between removals and speeds up after every 5
  clean removals in a row, down to 0.2 seconds. Each failure doubles the delay, and
  the failed repost is retried after 10 more removals.
- **Resumable:** progress is saved to `removed.json`. Stop it any time with Ctrl+C
  and run it again to continue.

## Setup

Needs Python 3.10+.

```sh
git clone <this repo> && cd tiktok-unrepost
python3 -m venv .venv
.venv/bin/pip install -r requirements.txt
.venv/bin/playwright install chromium
```

## Usage

```sh
python3 unrepost.py --dry-run          # show what would be kept and removed, change nothing
python3 unrepost.py --limit 5          # remove just 5, to check it works
python3 unrepost.py                    # remove all but the 10 newest
python3 unrepost.py --headless         # same, without a browser window (log in once without this first)
```

If you start it with the system `python3`, it switches to the `.venv` Python by itself.

| Option | Default | What it does |
|---|---|---|
| `--keep N` | 10 | how many of your newest reposts to keep |
| `--dry-run` | off | only list what would be removed |
| `--limit N` | 0 (no limit) | stop after N removals |
| `--headless` | off | run without a visible browser window |
| `--delay S` | 1.0 | starting delay between removals, in seconds |
| `--min-delay S` | 0.2 | fastest it will speed up to |
| `--max-delay S` | 60 | the slowest it will back off to after failures |
| `--retry-after N` | 10 | retry a failed repost after N more removals |
| `--max-tries N` | 3 | API tries per repost before one last try by clicking |
| `--ui-only` | off | click every removal through the page instead of using the API |
| `--user HANDLE` | auto | your @handle, if it can't be detected |

Output goes to the terminal and to `run.log`. If a removal by clicking fails, a
screenshot is saved to `debug/`.

## Notes

- `browser-profile/` holds your logged-in TikTok session. Don't share it or commit it.
  It's already in `.gitignore`.
- TikTok changes its website often. If the script stops finding the Reposts tab or
  the repost button, the selectors in `unrepost.py` will need updating.
- Running at the fastest speed for a long time could get you rate-limited. The script
  slows down when requests start failing.
- This automates your own account through TikTok's website, which TikTok's terms may
  not allow. Use it at your own risk.
