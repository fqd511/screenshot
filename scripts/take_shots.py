"""Take every screenshot listed in shots.yml, one site at a time.

Two things this fixes compared to `shot-scraper multi shots.yml`:

1. One broken site no longer aborts the whole run. Every entry is
   attempted independently; failures are collected and reported.
2. A site that is down, mis-certificated or returning an error page is
   *skipped* instead of screenshotted, so an existing good PNG is never
   overwritten with a "526 error code" page or a 404.

Exit code is 0 as long as at least one screenshot succeeded, so a
permanently broken subdomain can't block the rest of the gallery.
"""

from __future__ import annotations

import os
import ssl
import subprocess
import sys
import time
import urllib.error
import urllib.parse
import urllib.request

import yaml

CONFIG = "shots.yml"
ATTEMPTS = 3
RETRY_DELAY = 10  # seconds
PREFLIGHT_TIMEOUT = 25
UA = (
    "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
)


def preflight(url: str) -> str | None:
    """Return a reason to skip the shot, or None to go ahead and shoot.

    Only *definitive* problems are treated as skips, because a skip keeps
    the existing PNG and we never want to skip a site that would actually
    have worked:

      * HTTP 4xx/5xx  - the page loads but shows an error page
                        (a Cloudflare 526, a 404, a 500 ...) and shooting
                        it would overwrite a good screenshot with garbage.
      * off-host redirect - the subdomain now points at a vendor or parked
                        page, so the shot would no longer be this site.

    Anything inconclusive (DNS blip, TLS reset, timeout) returns None and
    lets shot-scraper make the real attempt. If Playwright cannot load the
    page it fails without writing the file, so the existing PNG survives
    either way.
    """
    request = urllib.request.Request(url, headers={"User-Agent": UA})
    try:
        with urllib.request.urlopen(
            request, timeout=PREFLIGHT_TIMEOUT, context=ssl.create_default_context()
        ) as response:
            if response.status >= 400:
                return f"HTTP {response.status} error page"
            final_host = urllib.parse.urlsplit(response.geturl()).hostname
            want_host = urllib.parse.urlsplit(url).hostname
            if final_host != want_host:
                return f"redirects off-host to {response.geturl()}"
    except urllib.error.HTTPError as exc:
        return f"HTTP {exc.code} error page"
    except Exception:
        # Inconclusive: let the real screenshot attempt decide.
        return None
    return None


def summarize_error(blob: str) -> str:
    """Pick the most useful line out of a shot-scraper / Playwright failure.

    Playwright prints a boxed banner plus a traceback, so "last line" is
    often a row of box-drawing characters. Prefer the line that actually
    names the failure.
    """
    lines = [ln.strip() for ln in blob.splitlines() if ln.strip()]
    if not lines:
        return "no error output"

    def informative(line: str) -> bool:
        return sum(ch.isalnum() for ch in line) > 12

    for pattern in ("Error:", "error:", "Exception", "Executable doesn't exist"):
        for line in reversed(lines):
            if pattern in line and informative(line):
                return line
    for line in reversed(lines):
        if informative(line):
            return line
    return lines[-1]


def shot_args(entry: dict, target: str) -> list[str]:
    args = ["shot-scraper", "shot", entry["url"], "-o", target]
    for flag in ("width", "height", "quality", "wait"):
        if entry.get(flag) is not None:
            args += [f"--{flag}", str(entry[flag])]
    return args


def take_one(entry: dict) -> tuple[bool, str]:
    """Try one shot up to ATTEMPTS times. Returns (ok, message)."""
    output = entry["output"]
    # Shoot to a scratch file and only move it into place on success, so a
    # half-rendered or error page can never overwrite the existing image.
    temp = f"{output}.new"
    args = shot_args(entry, temp)
    last = ""
    for attempt in range(1, ATTEMPTS + 1):
        if os.path.exists(temp):
            os.remove(temp)
        result = subprocess.run(args, capture_output=True, text=True)
        if result.returncode == 0 and os.path.exists(temp) and os.path.getsize(temp) > 0:
            os.replace(temp, output)
            return True, f"ok (attempt {attempt})"
        if result.returncode == 0:
            last = f"shot-scraper exited 0 but wrote no image"
        blob = (result.stderr or result.stdout or "").strip()
        if blob:
            last = summarize_error(blob)
        if attempt < ATTEMPTS:
            print(f"    attempt {attempt} failed ({last}); retrying in {RETRY_DELAY}s")
            time.sleep(RETRY_DELAY)
    # Never leave a partial image behind for `git add -A` to pick up.
    if os.path.exists(temp):
        os.remove(temp)
    return False, last


def main() -> int:
    with open(CONFIG, encoding="utf-8") as fp:
        entries = yaml.safe_load(fp) or []

    ok: list[str] = []
    skipped: list[tuple[str, str]] = []
    failed: list[tuple[str, str]] = []

    for entry in entries:
        if not isinstance(entry, dict) or not entry.get("url") or not entry.get("output"):
            continue
        url, output = entry["url"], entry["output"]
        print(f"==> {url} -> {output}")

        reason = preflight(url)
        if reason:
            skipped.append((output, reason))
            print(f"    skipped, keeping existing {output}: {reason}")
            print(f"::warning title=Shot skipped::{output} ({url}) - {reason}")
            continue

        success, message = take_one(entry)
        if success:
            ok.append(output)
            print(f"    {message}")
        else:
            failed.append((output, message))
            print(f"::warning title=Shot failed::{output} ({url}) - {message}")

    total = len(ok) + len(failed) + len(skipped)
    print()
    print(f"Screenshots updated: {len(ok)}/{total}")
    for name, reason in skipped:
        print(f"  SKIPPED {name}: {reason}")
    for name, reason in failed:
        print(f"  FAILED  {name}: {reason}")

    summary_path = os.environ.get("GITHUB_STEP_SUMMARY")
    if summary_path:
        with open(summary_path, "a", encoding="utf-8") as fp:
            fp.write(f"### Screenshots: {len(ok)}/{total} updated\n\n")
            if skipped or failed:
                fp.write("| image | outcome | reason |\n| --- | --- | --- |\n")
                for name, reason in skipped:
                    fp.write(f"| `{name}` | skipped | {reason.replace('|', chr(92) + '|')[:200]} |\n")
                for name, reason in failed:
                    fp.write(f"| `{name}` | failed | {reason.replace('|', chr(92) + '|')[:200]} |\n")
            else:
                fp.write("All sites captured successfully.\n")

    if not ok:
        if failed:
            print("::error title=All shots failed::no screenshot could be captured")
        else:
            # Every site was skipped on purpose (error pages / dead hosts).
            # Nothing to commit, but this is not a crash.
            print("::warning title=No shots taken::every site was skipped; existing images left untouched")
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
