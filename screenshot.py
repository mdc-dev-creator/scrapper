#!/usr/bin/env python3
"""Open a browser and take a screenshot of each address in a list.

Examples:
    python screenshot.py                          # read urls.txt, full-page shots
    python screenshot.py --list sites.txt         # use a different list file
    python screenshot.py https://bbc.com x.com    # capture URLs given on the CLI
    python screenshot.py --viewport-only          # just the visible viewport
"""

import argparse
import sys
from datetime import datetime
from pathlib import Path
from urllib.parse import parse_qs, urlparse

from playwright.sync_api import sync_playwright
from playwright_stealth import stealth_sync

DEFAULT_LIST = "urls.txt"
COOKIE_BUTTONS = (
    "Accept additional cookies",
    "Yes, I agree",
    "I agree",
    "Accept all",
    "Accept All",
    "Agree",
)

# Text that signals an anti-bot interstitial rather than the real page.
CHALLENGE_MARKERS = (
    "verify you are human",
    "just a moment",
    "checking your browser",
    "performing security verification",
    "access is temporarily restricted",
    "enable javascript and cookies to continue",
    "ddos protection by",
)


def normalize(url: str) -> str:
    """Add https:// if the address has no scheme."""
    if "://" not in url:
        return "https://" + url
    return url


def is_youtube(url: str) -> bool:
    host = urlparse(url).netloc.lower()
    return "youtube.com" in host or host.endswith("youtu.be")


def youtube_video_id(url: str) -> str | None:
    """Pull the video id out of a watch URL or a youtu.be short link."""
    parsed = urlparse(url)
    host = parsed.netloc.lower()
    if host.endswith("youtu.be"):
        return parsed.path.strip("/").split("/")[0] or None
    if "youtube.com" in host:
        vid = parse_qs(parsed.query).get("v", [None])[0]
        if vid:
            return vid
        # /shorts/<id>, /embed/<id>, /live/<id>
        parts = [p for p in parsed.path.split("/") if p]
        if len(parts) >= 2 and parts[0] in ("shorts", "embed", "live"):
            return parts[1]
    return None


def filename_for(url: str) -> str:
    """Build a safe, readable filename from a URL."""
    parsed = urlparse(url)
    host = parsed.netloc or "page"
    path = parsed.path.strip("/").replace("/", "_")
    base = host + (("_" + path) if path else "")
    # Fold in the YouTube video id so multiple /watch links don't collide
    # (skip if the id is already in the path, e.g. youtu.be/<id>).
    vid = youtube_video_id(url)
    if vid and vid not in base:
        base += "_" + vid
    safe = "".join(c if c.isalnum() or c in "-_." else "-" for c in base)
    stamp = datetime.now().strftime("%Y%m%d-%H%M%S")
    return f"{safe}-{stamp}.png"


def read_list(path: Path) -> list[str]:
    urls = []
    for line in path.read_text().splitlines():
        line = line.strip()
        if line and not line.startswith("#"):
            urls.append(line)
    return urls


def dismiss_cookie_banner(page) -> None:
    for label in COOKIE_BUTTONS:
        try:
            btn = page.get_by_role("button", name=label)
            if btn.count() > 0:
                btn.first.click(timeout=3_000)
                page.wait_for_timeout(800)
                return
        except Exception:
            pass


def handle_youtube_consent(page) -> None:
    """Dismiss YouTube's 'Before you continue' consent screen if it appears.

    Hitting youtube.com often redirects to consent.youtube.com; without clearing
    it you just screenshot the consent dialog instead of the video page.
    """
    if "consent." not in page.url and "youtube.com" not in page.url:
        return
    for name in ("Accept all", "Reject all", "Accept the use of cookies", "Aceitar tudo", "Alle akzeptieren"):
        try:
            btn = page.get_by_role("button", name=name)
            if btn.count() > 0:
                btn.first.click(timeout=3_000)
                # Clicking consent navigates back to the watch page; let it load.
                page.wait_for_load_state("load", timeout=30_000)
                page.wait_for_timeout(2_500)
                return
        except Exception:
            pass


# Language-agnostic DOM fingerprints of anti-bot interstitials (Cloudflare etc.).
CHALLENGE_DOM_MARKERS = (
    "challenges.cloudflare.com",
    "/cdn-cgi/challenge-platform",
    "cf-chl",
    "cf-turnstile",
    "turnstile",
    'id="challenge-form"',
    "ray id",
)


def looks_like_challenge(page) -> bool:
    """True if the page currently shows an anti-bot interstitial.

    Checks both visible text (English markers) and the raw HTML (Cloudflare DOM
    fingerprints), so it works regardless of the challenge page's language.
    """
    try:
        title = (page.title() or "").lower()
        body = (page.inner_text("body", timeout=2_000) or "").lower()[:4_000]
        html = (page.content() or "").lower()
    except Exception:
        return False
    if any(marker in (title + " " + body) for marker in CHALLENGE_MARKERS):
        return True
    # Only trust DOM markers on a thin page; real articles also embed turnstile
    # widgets (newsletter signups), so guard with a small-body heuristic.
    if len(body) < 1_500 and any(marker in html for marker in CHALLENGE_DOM_MARKERS):
        return True
    return False


def wait_out_challenge(page, max_wait_ms: int = 25_000) -> bool:
    """Wait for an anti-bot challenge to clear. Returns True if the real page loaded."""
    if not looks_like_challenge(page):
        return True
    print("    anti-bot challenge detected, waiting for it to clear...")
    waited = 0
    step = 2_500
    while waited < max_wait_ms:
        page.wait_for_timeout(step)
        waited += step
        if not looks_like_challenge(page):
            print("    challenge cleared")
            return True
    print("    challenge did NOT clear in time", file=sys.stderr)
    return False


def capture_all(
    urls: list[str], out_dir: Path, full_page: bool, width: int, height: int, headful: bool
) -> None:
    out_dir.mkdir(parents=True, exist_ok=True)
    ok = 0
    with sync_playwright() as p:
        # Full Chromium (not the easily-detected headless shell) plus a flag that
        # hides the main automation signal. Headful passes more anti-bot checks.
        browser = p.chromium.launch(
            headless=not headful,
            args=["--disable-blink-features=AutomationControlled"],
        )
        context = browser.new_context(
            viewport={"width": width, "height": height},
            locale="en-US",
            user_agent=(
                "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) "
                "AppleWebKit/537.36 (KHTML, like Gecko) "
                "Chrome/124.0.0.0 Safari/537.36"
            ),
        )
        for i, raw in enumerate(urls, 1):
            url = normalize(raw)
            print(f"[{i}/{len(urls)}] {url}")
            page = context.new_page()
            try:
                stealth_sync(page)  # mask navigator.webdriver, plugins, WebGL, etc.
                # "domcontentloaded" always fires; "load"/"networkidle" can hang
                # forever on ad/tracker-heavy news sites (e.g. g1.globo.com). Then
                # give lazy content and late-firing scripts a moment to render.
                page.goto(url, wait_until="domcontentloaded", timeout=60_000)
                try:
                    page.wait_for_load_state("networkidle", timeout=8_000)
                except Exception:
                    pass
                page.wait_for_timeout(3_500)
                if is_youtube(url):
                    handle_youtube_consent(page)
                cleared = wait_out_challenge(page)
                dismiss_cookie_banner(page)
                dest = out_dir / filename_for(url)
                page.screenshot(path=str(dest), full_page=full_page)
                status = "saved" if cleared else "saved (still blocked)"
                print(f"    {status} -> {dest}")
                ok += 1
            except Exception as e:
                print(f"    FAILED: {e}", file=sys.stderr)
            finally:
                page.close()
        browser.close()
    print(f"\nDone: {ok}/{len(urls)} captured into {out_dir.resolve()}")


def main() -> None:
    parser = argparse.ArgumentParser(description="Screenshot a list of web addresses.")
    parser.add_argument("urls", nargs="*", help="URLs to capture (overrides the list file)")
    parser.add_argument("--list", default=DEFAULT_LIST, help=f"File with one URL per line (default: {DEFAULT_LIST})")
    parser.add_argument("--out-dir", type=Path, default=Path("screenshots"), help="Output folder (default: screenshots)")
    parser.add_argument("--viewport-only", action="store_true", help="Capture only the visible viewport, not the full page")
    parser.add_argument("--width", type=int, default=1440, help="Viewport width (default: 1440)")
    parser.add_argument("--height", type=int, default=900, help="Viewport height (default: 900)")
    parser.add_argument("--headful", action="store_true", help="Show a real browser window (passes more anti-bot checks)")
    args = parser.parse_args()

    if args.urls:
        urls = args.urls
    else:
        list_path = Path(args.list)
        if not list_path.exists():
            parser.error(f"List file not found: {list_path}. Create it or pass URLs on the command line.")
        urls = read_list(list_path)

    if not urls:
        parser.error("No URLs to capture.")

    capture_all(
        urls=urls,
        out_dir=args.out_dir,
        full_page=not args.viewport_only,
        width=args.width,
        height=args.height,
        headful=args.headful,
    )


if __name__ == "__main__":
    main()
