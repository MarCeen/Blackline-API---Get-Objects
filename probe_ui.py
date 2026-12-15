"""Interactive SSO diagnostic for python -i probe_ui.py. Separate from both exporters."""

import io
from urllib.parse import urlsplit

from dotenv import dotenv_values
from playwright.sync_api import sync_playwright


def show():
    """Print a short text sample and visible input types and IDs for each frame."""
    p.wait_for_timeout(1800)
    for frame in p.frames:
        url = urlsplit(frame.url)
        print(
            url.hostname,
            url.path[:65],
            frame.locator("body").inner_text()[:550],
            frame.locator("input:visible").evaluate_all("els=>els.map(e=>[e.type,e.id])"),
        )


with open(".env", encoding="utf-8-sig") as settings:
    cfg = dotenv_values(stream=io.StringIO(settings.read().split("BLACKLINE_TOKEN_PATH")[0]), interpolate=False)

# Keep these handles available for the interactive Python session.
pw = sync_playwright().start()
b = pw.chromium.launch()
p = b.new_page()
p.set_default_timeout(12000)
p.goto(cfg["BLACKLINE_URL_SSO"], wait_until="domcontentloaded")
show()

