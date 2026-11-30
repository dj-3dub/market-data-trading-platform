#!/usr/bin/env python3
"""Capture README screenshots and an incident time-lapse GIF.

Runs inside the Playwright container on the host network (see
`make readme-media`). Grafana must be reached at its root URL
(http://localhost:3000 by default): it loads plugins, including the Prometheus
data source, from absolute URLs built from it.

    screenshots              Grafana dashboards and the web frontend
    timelapse                Latency dashboard frames during an incident,
                             captioned with live alert state, as a GIF

The time-lapse only records; `make readme-media` injects the incident with
`failure-suite.py consumer` while it runs.
"""

import argparse
import json
import os
import time
from io import BytesIO
from pathlib import Path
from urllib.parse import urlencode
from urllib.request import urlopen

from PIL import Image, ImageDraw, ImageFont
from playwright.sync_api import sync_playwright

GRAFANA = os.environ.get("GRAFANA_URL", "http://localhost:3000")
PROMETHEUS = os.environ.get("PROMETHEUS_URL", "http://localhost:9090")
FRONTEND = os.environ.get("FRONTEND_URL", "http://localhost:8082")
OUT = Path(os.environ.get("README_MEDIA_DIR", "docs/images"))

# (file name, dashboard uid, viewport height, time range)
DASHBOARDS = [
    ("dashboard-latency.png", "trading-platform-latency", 1620, "now-30m"),
    ("dashboard-trading-overview.png", "trading-overview", 1060, "now-30m"),
    ("dashboard-reliability.png", "reliability", 690, "now-6h"),
    ("dashboard-off-cpu.png", "wacker-watch", 1150, "now-1h"),
]
WIDTH = 1600
GIF_WIDTH = 960
# Alerts about the pipeline the incident exercises. Others (for example the
# optional multicast feed lab when it is not running) would mislead.
INCIDENT_ALERTS = ("TradingServiceDown", "StaleStrategyData", "KafkaConsumerBacklog",
                   "StrategySequenceBlocked")


def dashboard_url(uid, since):
    # Bare `kiosk` flag (urlencode would send `kiosk=`, which Grafana ignores);
    # auto-refresh off so the page is still while it is captured.
    query = urlencode({"from": since, "to": "now", "theme": "dark", "refresh": ""})
    return f"{GRAFANA}/d/{uid}?{query}&kiosk"


def new_context(browser, width, height):
    # An explicit locale matters: in a container without one, plugins that
    # pass the browser language to Intl fail with "Incorrect locale
    # information provided" and Grafana reports "Could not load plugin".
    return browser.new_context(
        viewport={"width": width, "height": height},
        device_scale_factor=1,
        color_scheme="dark",
        locale="en-US",
        timezone_id="UTC",
    )


def open_context(browser, height):
    context = new_context(browser, WIDTH, height)
    response = context.request.post(
        f"{GRAFANA}/login",
        data={"user": "admin", "password": os.environ["GRAFANA_ADMIN_PASSWORD"]},
    )
    if not response.ok:
        raise RuntimeError(f"Grafana login failed: HTTP {response.status}")
    return context


def wait_for_panels(page):
    page.wait_for_load_state("networkidle")
    # Time-series panels draw into canvases once their queries return.
    page.wait_for_selector("canvas", timeout=30000)
    page.wait_for_load_state("networkidle")
    page.wait_for_timeout(3000)


def screenshots(browser):
    OUT.mkdir(parents=True, exist_ok=True)
    for name, uid, height, since in DASHBOARDS:
        context = open_context(browser, height)
        page = context.new_page()
        page.goto(dashboard_url(uid, since))
        wait_for_panels(page)
        page.screenshot(path=OUT / name)
        print(f"saved {OUT / name}")
        context.close()

    context = new_context(browser, 1100, 760)
    page = context.new_page()
    page.goto(FRONTEND)
    page.wait_for_function("document.getElementById('price').textContent.trim().startsWith('{')",
                           timeout=20000)
    page.screenshot(path=OUT / "frontend.png")
    print(f"saved {OUT / 'frontend.png'}")
    context.close()


def prometheus(expression):
    with urlopen(f"{PROMETHEUS}/api/v1/query?{urlencode({'query': expression})}", timeout=10) as r:
        return json.load(r)["data"]["result"]


def incident_state():
    up = prometheus('up{job="strategy-engine"}')
    strategy_up = bool(up) and float(up[0]["value"][1]) == 1
    alerts = sorted({row["metric"]["alertname"] for row in prometheus('ALERTS{alertstate="firing"}')
                     if row["metric"]["alertname"] in INCIDENT_ALERTS})
    lag = prometheus('sum(kafka_consumergroup_lag{consumergroup="strategy-engine-v2"})')
    return strategy_up, alerts, float(lag[0]["value"][1]) if lag else 0.0


def caption(image, elapsed, state):
    strategy_up, alerts, lag = state
    bar = 46
    canvas = Image.new("RGB", (image.width, image.height + bar), (17, 18, 23))
    canvas.paste(image, (0, bar))
    draw = ImageDraw.Draw(canvas)
    font = ImageFont.load_default(size=20)
    status = ("strategy engine UP" if strategy_up else "strategy engine DOWN (paused)")
    draw.text((16, 12), f"T+{int(elapsed):03d}s", font=font, fill=(160, 170, 185))
    draw.text((130, 12), status, font=font, fill=(113, 227, 178) if strategy_up else (255, 120, 120))
    alert_text = ("firing: " + ", ".join(alerts)) if alerts else "no alerts firing"
    draw.text((470, 12), f"lag {lag:.0f}   |   {alert_text}", font=font,
              fill=(255, 196, 90) if alerts else (160, 170, 185))
    return canvas


def frame_durations(incident):
    """Linger on the incident and the first recovered frame; skim the rest."""
    durations = []
    for index, active in enumerate(incident):
        recovered = index and incident[index - 1] and not active
        durations.append(1000 if active else 1600 if recovered else 220)
    durations[-1] = 2500
    return durations


def timelapse(browser, frames, interval):
    OUT.mkdir(parents=True, exist_ok=True)
    context = open_context(browser, 990)  # three panel rows, through Data Freshness
    page = context.new_page()
    started = time.monotonic()
    images = []
    incident = []  # per frame: is the incident visible (engine down or alert firing)?
    for index in range(frames):
        tick = time.monotonic()
        page.goto(dashboard_url("trading-platform-latency", "now-10m"))
        wait_for_panels(page)
        frame = Image.open(BytesIO(page.screenshot()))
        state = incident_state()
        incident.append(not state[0] or bool(state[1]))
        frame = caption(frame, time.monotonic() - started, state)
        height = round(frame.height * GIF_WIDTH / frame.width)
        images.append(frame.resize((GIF_WIDTH, height), Image.LANCZOS))
        print(f"frame {index + 1}/{frames}", flush=True)
        time.sleep(max(0.0, interval - (time.monotonic() - tick)))
    context.close()

    # A palette per frame keeps each series' colour; one shared palette
    # flattened the chart lines into the background greys.
    quantized = [image.quantize(colors=256, method=Image.Quantize.MEDIANCUT,
                                dither=Image.Dither.NONE) for image in images]
    path = OUT / "incident-timelapse.gif"
    durations = frame_durations(incident)
    quantized[0].save(path, save_all=True, append_images=quantized[1:], duration=durations,
                      loop=0, optimize=True)
    print(f"saved {path} ({path.stat().st_size / 1e6:.1f} MB)")


def main():
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("mode", choices=("screenshots", "timelapse"))
    parser.add_argument("--frames", type=int, default=50)
    parser.add_argument("--interval", type=float, default=5.0)
    args = parser.parse_args()
    with sync_playwright() as playwright:
        browser = playwright.chromium.launch()
        try:
            if args.mode == "screenshots":
                screenshots(browser)
            else:
                timelapse(browser, args.frames, args.interval)
        finally:
            browser.close()


if __name__ == "__main__":
    main()
