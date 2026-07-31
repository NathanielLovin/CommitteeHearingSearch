"""Check whether the hearing video iframe is in the static HTML or JS-injected.

Fetches a Senate Commerce meeting page with requests+BeautifulSoup, then (if
available) with Playwright, and reports whether the iframe inside
div.capigacr-meeting-video__container is present in each case.
"""

import sys

import requests
from bs4 import BeautifulSoup

URL = (
    "https://www.commerce.senate.gov/meetings/"
    "the-blue-economy-advancing-american-fisheries-maritime-strength-and-coastal-economies/"
)
CONTAINER_CLASS = "capigacr-meeting-video__container"
UA = (
    "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/126.0 Safari/537.36"
)


def inspect(html, label):
    """Report on the video container/iframe found in a chunk of HTML."""
    soup = BeautifulSoup(html, "html.parser")
    container = soup.find("div", class_=CONTAINER_CLASS)

    print(f"\n--- {label} ---")
    print(f"html length: {len(html)}")
    print(f"container div present: {container is not None}")

    if container is None:
        # Maybe the class name shifted, or the page is a shell.
        print(f"class string anywhere in html: {CONTAINER_CLASS in html}")
        iframes = soup.find_all("iframe")
        print(f"iframes anywhere on page: {len(iframes)}")
        for f in iframes:
            print(f"  loose iframe src: {f.get('src')}")
        return None

    iframes = container.find_all("iframe")
    print(f"iframes inside container: {len(iframes)}")
    for f in iframes:
        print(f"  src: {f.get('src')}")
        print(f"  data-src: {f.get('data-src')}")
    if not iframes:
        print("container inner html (first 600 chars):")
        print(container.decode()[:600])
    return iframes[0].get("src") if iframes else None


def with_requests():
    resp = requests.get(URL, headers={"User-Agent": UA}, timeout=30)
    print(f"status: {resp.status_code}")
    return inspect(resp.text, "requests + BeautifulSoup (static HTML)")


def with_playwright():
    try:
        from playwright.sync_api import sync_playwright
    except ImportError:
        print("\nplaywright not installed; skipping rendered check")
        return None

    with sync_playwright() as p:
        browser = p.chromium.launch()
        page = browser.new_page(user_agent=UA)
        page.goto(URL, wait_until="networkidle", timeout=60_000)
        try:
            page.wait_for_selector(f"div.{CONTAINER_CLASS} iframe", timeout=15_000)
        except Exception:
            print("\n(no iframe appeared in container within 15s)")
        html = page.content()
        browser.close()
    return inspect(html, "playwright (JS-rendered DOM)")


def main():
    static_src = with_requests()
    rendered_src = with_playwright()

    print("\n=== verdict ===")
    if static_src:
        print("iframe IS in the static HTML — BeautifulSoup is enough.")
    elif rendered_src:
        print("iframe only appears after JS runs — you need Playwright.")
        print(f"rendered src: {rendered_src}")
    else:
        print("no iframe found either way — the video may load via a different")
        print("mechanism (JS player, JSON API, or a click-to-load placeholder).")


if __name__ == "__main__":
    sys.exit(main())
