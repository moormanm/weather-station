#!/usr/bin/env python3
"""
Weather Station - Stability Edition
"""

import pygame
import sys
import os
import json
import time
import threading
import math
import hashlib
import urllib.request
import urllib.error
import socket
import subprocess
import random
import re
import io
import copy
import sqlite3
from contextlib import closing
from datetime import datetime, timedelta


from configparser import ConfigParser
from pathlib import Path


def _apply_deployment_settings(local_config):
    deployment_id = local_config.get("GENERAL", "DEPLOYMENT_ID", fallback="").strip()
    if not deployment_id:
        return local_config
    if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_-]{0,127}", deployment_id):
        print("Remote settings: DEPLOYMENT_ID must use letters, numbers, underscores, or hyphens.")
        return local_config
    url = (
        "https://raw.githubusercontent.com/moormanm/weather-station/main/"
        f"deployments/{deployment_id}.ini"
    )
    try:
        with urllib.request.urlopen(url, timeout=5) as response:
            data = response.read(65537)
        if len(data) > 65536:
            raise ValueError("The settings file exceeds 64 KiB.")
        remote = ConfigParser()
        remote.read_string(data.decode("utf-8-sig"))
        if remote.has_option("GENERAL", "DEPLOYMENT_ID"):
            remote.remove_option("GENERAL", "DEPLOYMENT_ID")
        remote.defaults().pop("deployment_id", None)
        merged = copy.deepcopy(local_config)
        merged.read_dict(remote)
        for key, limit in (("LATITUDE", 90), ("LONGITUDE", 180),
                           ("MAP_LAT", 90), ("MAP_LONG", 180)):
            value = merged.getfloat("LOCATION", key, fallback=None)
            if value is not None and (not math.isfinite(value) or not -limit <= value <= limit):
                raise ValueError(f"{key} must be between {-limit} and {limit}.")
        if not merged.get("LOCATION", "NAME").strip():
            raise ValueError("LOCATION NAME must not be empty.")
        for key in ("OSV_COUNT", "OSV_TIDES", "COORDINATE_TIDES", "HOURLY_FORECAST",
                    "HOURLY_PRECIP", "ALT_PREDICTIONS", "SUNTIME", "POTOMAC",
                    "PRESSURE", "LOCAL_DAY_NIGHT", "GLOBAL_DAY_NIGHT"):
            merged.getboolean("FEATURES", key, fallback=False)
        if merged.getint("GENERAL", "SELF_UPDATE_INTERVAL_S", fallback=21600) <= 0:
            raise ValueError("SELF_UPDATE_INTERVAL_S must be greater than zero.")
    except Exception as error:
        print(f"Remote settings: using local settings: {error}")
        return local_config
    print(f"Remote settings: applied deployment {deployment_id}.")
    return merged


config_path = Path("~/ws-settings.ini").expanduser()

if not config_path.exists():
    raise FileNotFoundError(f"Config file not found at: {config_path}")


config = ConfigParser()
config.read(config_path)
config = _apply_deployment_settings(config)

LATITUDE = config.getfloat("LOCATION", "LATITUDE")
LONGITUDE = config.getfloat("LOCATION", "LONGITUDE")

MAP_LAT = config.getfloat("LOCATION", "MAP_LAT", fallback=LATITUDE)
MAP_LONG = config.getfloat("LOCATION", "MAP_LONG", fallback=LONGITUDE)

LOCATION_NAME = config.get("LOCATION", "NAME")
SENSOR_URL = config.get("FEATURES", "LOCAL_SENSOR", fallback="").strip()

FEATURES = {
    "OSV_COUNT":       config.getboolean("FEATURES", "OSV_COUNT",       fallback=False),
    "OSV_TIDES":       config.getboolean("FEATURES", "OSV_TIDES",       fallback=False),
    "COORDINATE_TIDES": config.getboolean("FEATURES", "COORDINATE_TIDES", fallback=False),
    "HOURLY_FORECAST": config.getboolean("FEATURES", "HOURLY_FORECAST", fallback=True),
    "HOURLY_PRECIP":   config.getboolean(
        "FEATURES",
        "HOURLY_PRECIP",
        fallback=config.getboolean("FEATURES", "HOURLY_FORECAST", fallback=True),
    ),
    "ALT_PREDICTIONS": config.getboolean("FEATURES", "ALT_PREDICTIONS", fallback=False),
    "SUNTIME":         config.getboolean("FEATURES", "SUNTIME",         fallback=True),
    "POTOMAC":         config.getboolean("FEATURES", "POTOMAC",         fallback=False),
    "LOCAL_SENSOR":    bool(SENSOR_URL),
    "PRESSURE":        config.getboolean("FEATURES", "PRESSURE",        fallback=True),
    "LOCAL_DAY_NIGHT": config.getboolean("FEATURES", "LOCAL_DAY_NIGHT", fallback=True),
    "GLOBAL_DAY_NIGHT": config.getboolean("FEATURES", "GLOBAL_DAY_NIGHT", fallback=True),
}

SCREEN_W, SCREEN_H = 1920, 1080  # Logical layout size, not the display resolution.

SENSOR_HISTORY_PATH = Path("~/.cache/weather_station_sensor.sqlite3").expanduser()
SENSOR_HISTORY_SECONDS = 24 * 3600
SENSOR_STALE_SECONDS = 180

MAP_ZOOM = 7  # zoom level for both basemap and radar tiles (RainViewer max = 7)
SELF_UPDATE_INTERVAL_S = config.getint("GENERAL", "SELF_UPDATE_INTERVAL_S", fallback=6 * 3600)
SELF_UPDATE_TIMEOUT_S = 120

def _loc_pixel_offset(lat, lon, zoom):
    """Sub-tile pixel offset of exact location from center of its tile at given zoom."""
    n = 2 ** zoom
    lat_rad = math.radians(lat)
    xt = int((lon + 180.0) / 360.0 * n)
    yt = int((1.0 - math.log(math.tan(lat_rad) + 1/math.cos(lat_rad)) / math.pi) / 2.0 * n)
    fx = (lon + 180.0) / 360.0 * n - xt
    fy = (1.0 - math.log(math.tan(lat_rad) + 1/math.cos(lat_rad)) / math.pi) / 2.0 * n - yt
    return int(fx * 256 - 128), int(fy * 256 - 128)

def _tile_xy(lat, lon, zoom):
    """Return the integer Web-Mercator tile x/y containing a location."""
    n = 2 ** zoom
    lat_rad = math.radians(lat)
    x = int((lon + 180.0) / 360.0 * n)
    y = int((1.0 - math.log(math.tan(lat_rad) + 1 / math.cos(lat_rad)) / math.pi) / 2.0 * n)
    return x, y

LOC_DOT_OFFSET = (0,0)  # computed dynamically

USER_AGENT = "FrederickWeatherStation/1.8 (RPi3B+; Dashboard)"
HEADERS = {"User-Agent": USER_AGENT}

_NWS_ENDPOINTS_TTL = 3600
_NWS_ENDPOINTS_LOCK = threading.Lock()

# How long a fetched payload stays fresh before we revalidate it.  The screen
# refreshes every 60s, but these upstreams change far more slowly: NWS gridpoint
# forecasts are regenerated roughly hourly and station observations arrive about
# every 20 minutes, so a 60s poll re-downloaded identical bytes ~50x over.
_TTL_OPEN_METEO   = 60
_TTL_NWS_FORECAST = 60
_TTL_NWS_HOURLY   = 300
_TTL_NWS_OBS_LIST = 60

_HTTP_CACHE = {}
_HTTP_CACHE_LOCK = threading.Lock()

_NWS_ENDPOINTS_CACHE = {
    "forecast": None,
    "observations": None,
    "timezone": None,
    "expires_at": 0,
}
TILE_CACHE_DIR = os.path.join(os.path.expanduser("~"), ".cache", "weather_station_tiles")
os.makedirs(TILE_CACHE_DIR, exist_ok=True)

# ── Colors ────────────────────────────────────────────────────────────────────
BG, PANEL = (10, 14, 26), (18, 24, 42)
ACCENT, GOLD, RAIN = (64, 196, 255), (255, 200, 80), (60, 140, 255)
RAIN_PROB_COLOR = (170, 210, 255)
TEMP_NEUTRAL = (200, 200, 210)
TEXT_DIM, TEXT_BRIGHT = (110, 130, 170), (255, 255, 255)
GREEN, RED = (60, 220, 100), (220, 70, 70)

# Icons: only codepoints confirmed in DejaVu Sans on Raspberry Pi OS
# U+2600 ☀  U+2601 ☁  U+2602 ☂  U+2603 ☃  — always present
WMO_ICON_TYPE = {
    0:"sun",       1:"sun",       2:"cloud",     3:"cloud",
    45:"cloud",    48:"cloud",
    51:"rain",     53:"rain",     55:"rain",
    61:"rain",     63:"rain",     65:"rain",
    71:"snow",     73:"snow",     75:"snow",     77:"snow",
    80:"rain",     81:"rain",     82:"rain",
    85:"snow",     86:"snow",
    95:"thunder",  96:"thunder",  99:"thunder",
}
WMO_DESC = {
    0:"Clear sky",       1:"Mainly clear",    2:"Partly cloudy",   3:"Overcast",
    45:"Fog",            48:"Icy fog",
    51:"Light drizzle",  53:"Drizzle",         55:"Heavy drizzle",
    61:"Light rain",     63:"Rain",            65:"Heavy rain",
    71:"Light snow",     73:"Snow",            75:"Heavy snow",     77:"Snow grains",
    80:"Showers",        81:"Showers",         82:"Heavy showers",
    85:"Snow showers",   86:"Heavy snow showers",
    95:"Thunderstorm",   96:"T-storm w/ hail", 99:"Heavy t-storm",
}

# ── Data Core ─────────────────────────────────────────────────────────────────
WIND_DIR = ["N","NNE","NE","ENE","E","ESE","SE","SSE","S","SSW","SW","WSW","W","WNW","NW","NNW"]

def _wind_direction(deg):
    return WIND_DIR[round(deg / 22.5) % 16]

def _cloud_circles(size):
    """Return list of (ox, oy, r) puff definitions for a cloud of given size."""
    s = size
    return [
        ( 0.00*s, -0.08*s,  0.32*s),   # top center — tallest puff
        (-0.28*s,  0.04*s,  0.24*s),   # top left
        ( 0.28*s,  0.04*s,  0.24*s),   # top right
        (-0.42*s,  0.22*s,  0.18*s),   # bottom left edge
        ( 0.42*s,  0.22*s,  0.18*s),   # bottom right edge
        (-0.14*s,  0.18*s,  0.22*s),   # bottom left center
        ( 0.14*s,  0.18*s,  0.22*s),   # bottom right center
    ]

def _draw_cloud_on(surf, cx, cy, size, color):
    """Draw a smooth filled cloud onto surf at (cx,cy)."""
    for ox, oy, r in _cloud_circles(size):
        pygame.draw.circle(surf, color, (int(cx+ox), int(cy+oy)), int(r))

def draw_weather_icon(surf, code, cx, cy, size, color):
    """Draw a detailed weather icon as pygame primitives.
    cx, cy = center; size = nominal half-width of bounding box."""
    if isinstance(surf, _RenderSurface):
        cx, cy = surf.point((cx, cy))
        size = max(1, round(size * surf.scale))
        surf = surf.surface
    kind  = WMO_ICON_TYPE.get(code, "sun")
    lw    = max(2, size // 20)
    small = size < 60

    # Render onto a 2× SRCALPHA surface then scale down for smooth edges
    scale = 2
    S     = size * scale
    pad   = S + 10
    tmp   = pygame.Surface((pad*2, pad*2), pygame.SRCALPHA)
    tc    = (pad, pad)   # center on tmp surface

    if kind == "sun":
        core_r  = int(S * 0.30)
        inner_r = core_r + max(3, S // 12)
        outer_r = core_r + int(S * 0.32)
        hw      = max(3, S // 18)
        # Rays first so core covers ray bases
        for i in range(8):
            angle = math.radians(i * 45)
            perp  = angle + math.pi / 2
            bx = tc[0] + int(math.cos(angle) * inner_r)
            by = tc[1] + int(math.sin(angle) * inner_r)
            tx = tc[0] + int(math.cos(angle) * outer_r)
            ty = tc[1] + int(math.sin(angle) * outer_r)
            p1 = (bx + int(math.cos(perp)*hw), by + int(math.sin(perp)*hw))
            p2 = (bx - int(math.cos(perp)*hw), by - int(math.sin(perp)*hw))
            pygame.draw.polygon(tmp, color, [p1, p2, (tx, ty)])
        pygame.draw.circle(tmp, color, tc, core_r)

    elif kind == "cloud":
        _draw_cloud_on(tmp, tc[0], tc[1], S * 0.90, color)

    elif kind == "rain":
        cloud_cy = tc[1] - int(S * 0.10)
        _draw_cloud_on(tmp, tc[0], cloud_cy, S * 0.78, color)
        # Rain drops: staggered rows, angled
        cols     = 3 if small else 5
        spacingx = int(S * 0.22)
        start_x  = tc[0] - spacingx * (cols // 2)
        drop_top = tc[1] + int(S * 0.22)
        drop_len = int(S * 0.28)
        slant    = int(S * 0.08)
        droplw   = max(2, lw * scale - 1)
        for i in range(cols):
            x  = start_x + i * spacingx
            yo = int(S * 0.13) if i % 2 == 1 else 0
            pygame.draw.line(tmp, color,
                             (x,         drop_top + yo),
                             (x + slant, drop_top + yo + drop_len), droplw)

    elif kind == "snow":
        cloud_cy = tc[1] - int(S * 0.10)
        _draw_cloud_on(tmp, tc[0], cloud_cy, S * 0.78, color)
        # Proper snowflake
        fx, fy   = tc[0], tc[1] + int(S * 0.30)
        arm      = int(S * 0.22)
        tick     = int(S * 0.09)
        flw      = max(2, lw * scale - 1)
        for deg in range(0, 360, 60):
            rad  = math.radians(deg)
            ex   = fx + int(math.cos(rad) * arm)
            ey   = fy + int(math.sin(rad) * arm)
            pygame.draw.line(tmp, color, (fx, fy), (ex, ey), flw)
            if not small:
                for frac in (0.45, 0.75):
                    tx   = fx + int(math.cos(rad) * arm * frac)
                    ty   = fy + int(math.sin(rad) * arm * frac)
                    perp = rad + math.pi / 2
                    pygame.draw.line(tmp, color,
                        (int(tx - math.cos(perp)*tick), int(ty - math.sin(perp)*tick)),
                        (int(tx + math.cos(perp)*tick), int(ty + math.sin(perp)*tick)), flw)

    elif kind == "thunder":
        cloud_cy = tc[1] - int(S * 0.12)
        _draw_cloud_on(tmp, tc[0], cloud_cy, S * 0.76, color)
        # Lightning bolt
        bx, by = tc[0] + int(S*0.04), tc[1] + int(S*0.08)
        bolt = [
            (bx + int(S*0.12), by),
            (bx - int(S*0.02), by + int(S*0.24)),
            (bx + int(S*0.07), by + int(S*0.24)),
            (bx - int(S*0.14), by + int(S*0.52)),
            (bx + int(S*0.01), by + int(S*0.26)),
            (bx - int(S*0.07), by + int(S*0.26)),
        ]
        pygame.draw.polygon(tmp, color, bolt)

    # Scale down 2× → smooth anti-aliased result
    out = pygame.transform.smoothscale(tmp, (pad, pad))
    surf.blit(out, (cx - pad//2, cy - pad//2))

def _fetch_quote_pool():
    """Fetch a batch of inspirational quotes from zenquotes.io.
    Returns a list of 'quote — author' strings, or empty list on failure."""
    try:
        raw = safe_fetch("https://zenquotes.io/api/quotes", timeout=30)
        if raw and raw != "RATE_LIMITED":
            quotes = json.loads(raw.decode())
            result = [f"{q['q'].strip()} — {q['a']}" for q in quotes if q.get("q") and q.get("a")]
            if result:
                return result
    except Exception as e:
        print(f"Quote fetch error: {e}")
    return []


def _is_timeout_like_error(err):
    reason = getattr(err, "reason", err)
    if isinstance(reason, socket.timeout):
        return True
    msg = str(reason).lower()
    return "timed out" in msg or "timeout" in msg


def safe_fetch(url, timeout=15, headers=None, retries=0, retry_delay=1.5):
    print("fetching: ", url)
    attempts = max(1, int(retries) + 1)
    for attempt in range(1, attempts + 1):
        try:
            req = urllib.request.Request(url, headers=headers or HEADERS)
            with urllib.request.urlopen(req, timeout=timeout) as r:
                return r.read()
        except urllib.error.HTTPError as e:
            if e.code == 429:
                print("!!! Rate limited (429). Cooling down.")
                return "RATE_LIMITED"
            print(f"Fetch error for {url}: {e}")
            return None
        except urllib.error.URLError as e:
            if attempt < attempts and _is_timeout_like_error(e):
                delay = retry_delay * attempt
                print(f"Fetch timeout for {url} (attempt {attempt}/{attempts}), retrying in {delay:.1f}s")
                time.sleep(delay)
                continue
            print(f"Fetch error for {url}: {e}")
            return None
        except Exception as e:
            if attempt < attempts and _is_timeout_like_error(e):
                delay = retry_delay * attempt
                print(f"Fetch timeout for {url} (attempt {attempt}/{attempts}), retrying in {delay:.1f}s")
                time.sleep(delay)
                continue
            print(f"Fetch error for {url}: {e}")
            return None
    return None


def _cached_fetch(url, ttl, timeout=15, retries=2, retry_delay=1.5, headers=None):
    """safe_fetch() plus a TTL cache and conditional revalidation.

    Inside the TTL the cached body is returned with no network call at all.
    Once it lapses we revalidate with If-None-Match/If-Modified-Since, so an
    unchanged resource costs a small 304 instead of a full payload.  If the
    network call fails outright we fall back to the stale body rather than
    dropping a widget back to "Loading...".
    """
    now = time.time()
    with _HTTP_CACHE_LOCK:
        entry = _HTTP_CACHE.get(url)
        if entry and now < entry["expires_at"]:
            return entry["body"]

    req_headers = dict(headers or HEADERS)
    if entry:
        if entry.get("etag"):
            req_headers["If-None-Match"] = entry["etag"]
        if entry.get("last_modified"):
            req_headers["If-Modified-Since"] = entry["last_modified"]

    attempts = max(1, int(retries) + 1)
    for attempt in range(1, attempts + 1):
        try:
            req = urllib.request.Request(url, headers=req_headers)
            with urllib.request.urlopen(req, timeout=timeout) as r:
                body = r.read()
                etag = r.headers.get("ETag")
                last_modified = r.headers.get("Last-Modified")
            with _HTTP_CACHE_LOCK:
                _HTTP_CACHE[url] = {
                    "body": body,
                    "etag": etag,
                    "last_modified": last_modified,
                    "expires_at": time.time() + ttl,
                }
            return body
        except urllib.error.HTTPError as e:
            if e.code == 304 and entry:
                with _HTTP_CACHE_LOCK:
                    entry["expires_at"] = time.time() + ttl
                    _HTTP_CACHE[url] = entry
                return entry["body"]
            if e.code == 429:
                print("!!! Rate limited (429). Cooling down.")
                return "RATE_LIMITED"
            print(f"Fetch error for {url}: {e}")
            break
        except Exception as e:
            if attempt < attempts and _is_timeout_like_error(e):
                delay = retry_delay * attempt
                print(f"Fetch timeout for {url} (attempt {attempt}/{attempts}), retrying in {delay:.1f}s")
                time.sleep(delay)
                continue
            print(f"Fetch error for {url}: {e}")
            break

    if entry:
        print(f"Serving stale cached response for {url}")
        return entry["body"]
    return None


def _json_or_raise(raw, label):
    """json.loads() that reports the responding endpoint and the start of the body.

    Upstream services intermittently answer HTTP 200 with a non-JSON payload
    (captive-portal/CDN HTML, a whitespace-only body, a truncated response).  A
    bare decode failure only says 'char 0', which hides which endpoint misbehaved
    and what it actually sent, so attach both to the raised error.
    """
    text = raw.decode(errors="replace") if isinstance(raw, (bytes, bytearray)) else str(raw)
    try:
        return json.loads(text)
    except Exception as e:
        preview = text[:100]
        raise ValueError(
            f"{label} returned non-JSON ({e}); {len(text)} bytes, first 100 chars: {preview!r}"
        ) from e


def _resolve_nws_endpoints():
    """Resolve NWS forecast + observations URLs + timezone for configured LAT/LON."""
    now = time.time()
    with _NWS_ENDPOINTS_LOCK:
        if (
            _NWS_ENDPOINTS_CACHE["expires_at"] > now
            and _NWS_ENDPOINTS_CACHE["forecast"]
            and _NWS_ENDPOINTS_CACHE["observations"]
            and _NWS_ENDPOINTS_CACHE["timezone"]
        ):
            return (
                _NWS_ENDPOINTS_CACHE["forecast"],
                _NWS_ENDPOINTS_CACHE["observations"],
                _NWS_ENDPOINTS_CACHE["timezone"],
            )

    points_url = f"https://api.weather.gov/points/{LATITUDE:.4f},{LONGITUDE:.4f}"
    raw = safe_fetch(points_url, timeout=15, retries=2)
    if not raw or raw == "RATE_LIMITED":
        raise RuntimeError("Failed to resolve NWS points data for configured coordinates")

    props = _json_or_raise(raw, f"NWS points ({points_url})").get("properties", {})
    forecast_url = props.get("forecast")
    timezone = props.get("timeZone")
    stations_url = props.get("observationStations")
    if not forecast_url or not timezone or not stations_url:
        raise RuntimeError("NWS points response missing forecast, timeZone, or observationStations")

    stations_raw = safe_fetch(stations_url, timeout=15, retries=2)
    if not stations_raw or stations_raw == "RATE_LIMITED":
        raise RuntimeError("Failed to resolve NWS observation station list")

    stations_data = _json_or_raise(stations_raw, f"NWS observation stations ({stations_url})")
    features = stations_data.get("features") or []
    if not features:
        raise RuntimeError("NWS observation station list is empty")

    observations_url = None
    for feature in features:
        station_props = feature.get("properties", {})
        station_id = station_props.get("stationIdentifier")
        station_url = station_props.get("@id")
        if station_id:
            observations_url = f"https://api.weather.gov/stations/{station_id}/observations?limit=24"
            break
        if station_url:
            observations_url = f"{station_url}/observations?limit=24"
            break
    if not observations_url:
        raise RuntimeError("No usable NWS observation station endpoint found")

    with _NWS_ENDPOINTS_LOCK:
        _NWS_ENDPOINTS_CACHE["forecast"] = forecast_url
        _NWS_ENDPOINTS_CACHE["observations"] = observations_url
        _NWS_ENDPOINTS_CACHE["timezone"] = timezone
        _NWS_ENDPOINTS_CACHE["expires_at"] = time.time() + _NWS_ENDPOINTS_TTL
        return (
            _NWS_ENDPOINTS_CACHE["forecast"],
            _NWS_ENDPOINTS_CACHE["observations"],
            _NWS_ENDPOINTS_CACHE["timezone"],
        )


def _fetch_nws_hilo(forecast_url, stations_url):
    """Return NWS daily highs/lows and current observation values."""
    hilo = {}
    current_obs_temp_f = None
    current_obs_rh = None
    current_pressure_inhg = None
    pressure_trend_3h = None
    latest_obs_dt = None
    pressure_history = []

    try:
        # NWS 7-day forecast for days 1+
        raw = _cached_fetch(forecast_url, _TTL_NWS_FORECAST, timeout=15, retries=2)
        if raw and raw != "RATE_LIMITED":
            periods = _json_or_raise(raw, f"NWS forecast ({forecast_url})")["properties"]["periods"]
            hi_by_date = {}
            lo_by_date = {}
            for p in periods:
                date = p["startTime"][:10]
                temp = p["temperature"]  # already in °F (NWS default)
                if p["isDaytime"]:
                    hi_by_date[date] = temp
                else:
                    lo_by_date[date] = temp
            all_dates = set(list(hi_by_date.keys()) + list(lo_by_date.keys()))
            for date in all_dates:
                hi = hi_by_date.get(date)
                lo = lo_by_date.get(date)
                if hi is not None or lo is not None:
                    hilo[date] = (hi, lo)
    except Exception as e:
        print(f"NWS forecast fetch error: {e}")

    try:
        latest_url = stations_url.split("?", 1)[0].rstrip("/") + "/latest?require_qc=true"
        latest_raw = _cached_fetch(latest_url, _TTL_NWS_OBS_LIST, timeout=15, retries=2)
        if latest_raw and latest_raw != "RATE_LIMITED":
            latest_props = _json_or_raise(
                latest_raw, f"NWS latest observation ({latest_url})"
            ).get("properties", {})
            temperature = latest_props.get("temperature") or {}
            if temperature.get("value") is not None:
                current_obs_temp_f = float(temperature["value"]) * 9 / 5 + 32
            humidity = latest_props.get("relativeHumidity") or {}
            if humidity.get("value") is not None:
                current_obs_rh = float(humidity["value"])
            pressure = latest_props.get("seaLevelPressure") or {}
            if pressure.get("value") is not None:
                current_pressure_inhg = float(pressure["value"]) / 3386.389
            timestamp = latest_props.get("timestamp")
            if timestamp:
                latest_obs_dt = datetime.fromisoformat(timestamp.replace("Z", "+00:00"))
    except Exception as e:
        print(f"NWS latest observation fetch error: {e}")

    try:
        # Today's observed high and pressure history from the nearest NWS station
        raw = _cached_fetch(stations_url, _TTL_NWS_OBS_LIST, timeout=15, retries=2)
        if raw and raw != "RATE_LIMITED":
            obs = _json_or_raise(raw, f"NWS station observations ({stations_url})")["features"]
            today = datetime.now().strftime("%Y-%m-%d")
            today_temps = []
            newest_temp_f = None
            newest_ts = None
            for o in obs:
                props = o.get("properties", {})
                ts = props.get("timestamp")
                if not ts:
                    continue
                try:
                    ts_dt = datetime.fromisoformat(ts.replace("Z", "+00:00"))
                except Exception:
                    continue
                t_obj = props.get("temperature") or {}
                t_c = t_obj.get("value")
                if ts and t_c is not None:
                    t_f = t_c * 9 / 5 + 32
                    if ts[:10] == today:
                        today_temps.append(t_f)
                    if newest_ts is None or ts_dt > newest_ts:
                        newest_ts = ts_dt
                        newest_temp_f = t_f
                p_obj = props.get("seaLevelPressure") or {}
                p_pa = p_obj.get("value")
                if p_pa is not None:
                    pressure_history.append((ts_dt, float(p_pa) / 3386.389))

            if today_temps:
                obs_hi = round(max(today_temps))
                existing = hilo.get(today, (None, None))
                # Use the greater of observed high and forecast high; keep forecast low
                forecast_hi = existing[0]
                hi = max(obs_hi, forecast_hi) if forecast_hi is not None else obs_hi
                hilo[today] = (hi, existing[1])
            if current_obs_temp_f is None:
                current_obs_temp_f = newest_temp_f
            pressure_history.sort(key=lambda item: item[0])
            if pressure_history and current_pressure_inhg is None:
                newest_pressure_dt, current_pressure_inhg = pressure_history[-1]
                if latest_obs_dt is None:
                    latest_obs_dt = newest_pressure_dt
    except Exception as e:
        print(f"NWS observation fetch error: {e}")

    if current_pressure_inhg is not None and pressure_history:
        if latest_obs_dt is None:
            latest_obs_dt = pressure_history[-1][0]
        latest_ts = latest_obs_dt.timestamp()
        target_ts = latest_ts - 3 * 3600
        prior_items = [item for item in pressure_history if item[0].timestamp() < latest_ts]
        if prior_items:
            before = None
            after = None
            for item in prior_items:
                item_ts = item[0].timestamp()
                if item_ts <= target_ts:
                    before = item
                elif after is None:
                    after = item
                    break
            target_pressure = None
            if before is not None and after is not None:
                t0, p0 = before[0].timestamp(), before[1]
                t1, p1 = after[0].timestamp(), after[1]
                if t1 > t0:
                    frac = (target_ts - t0) / (t1 - t0)
                    target_pressure = p0 + frac * (p1 - p0)
            elif before is not None and (target_ts - before[0].timestamp()) <= 6 * 3600:
                target_pressure = before[1]
            else:
                nearest = min(prior_items, key=lambda item: abs(item[0].timestamp() - target_ts))
                if abs(nearest[0].timestamp() - target_ts) <= 6 * 3600:
                    target_pressure = nearest[1]
            if target_pressure is not None:
                pressure_trend_3h = current_pressure_inhg - target_pressure

    return (hilo, current_obs_temp_f, current_obs_rh,
            current_pressure_inhg, pressure_trend_3h)


def _open_meteo_pressure(data):
    """Return sea-level pressure and its 3-hour change in inHg."""
    current = data.get("current") or {}
    pressure = current.get("pressure_msl")
    if (isinstance(pressure, bool) or not isinstance(pressure, (int, float))
            or not math.isfinite(pressure) or pressure <= 0):
        return None, None
    value = pressure / 33.86389
    try:
        target = datetime.fromisoformat(current["time"]) - timedelta(hours=3)
        hourly = data.get("hourly") or {}
        samples = []
        for timestamp, reading in zip(hourly.get("time", []), hourly.get("pressure_msl", [])):
            if (isinstance(reading, bool) or not isinstance(reading, (int, float))
                    or not math.isfinite(reading) or reading <= 0):
                continue
            samples.append((datetime.fromisoformat(timestamp), reading))
        before = max((item for item in samples if item[0] <= target), default=None)
        after = min((item for item in samples if item[0] >= target), default=None)
        if before is None or after is None:
            return value, None
        left = (target - before[0]).total_seconds()
        right = (after[0] - target).total_seconds()
        if left > 3600 or right > 3600:
            return value, None
        previous = before[1] if left + right == 0 else (
            before[1] + (after[1] - before[1]) * left / (left + right)
        )
        return value, (pressure - previous) / 33.86389
    except (KeyError, TypeError, ValueError, OverflowError):
        return value, None


def _fetch_nws_hourly(forecast_url):
    """Fetch the NWS hourly forecast once and derive both series from it.

    The temperature and precipitation charts read the same endpoint, so fetching
    it separately for each doubled the NWS request rate and let the two charts
    render data from two different responses.

    Returns ((pop_dict, temp_dict), source_label).
    """
    empty_pop = {"hourly": {"time": [], "precipitation_probability": []}}
    empty_temp = {"hourly": {"time": [], "temperature_2m": []}}

    hourly_url = forecast_url.rstrip("/") + "/hourly"
    raw = _cached_fetch(hourly_url, _TTL_NWS_HOURLY, timeout=15, retries=2)
    if not raw or raw == "RATE_LIMITED":
        return (empty_pop, empty_temp), "NWS"

    periods = _json_or_raise(raw, f"NWS hourly ({hourly_url})").get("properties", {}).get("periods", [])
    pop_times, pops = [], []
    temp_times, temps = [], []
    for p in periods[:48]:
        start = p.get("startTime")
        if not start:
            continue
        try:
            dt = datetime.fromisoformat(start.replace("Z", "+00:00"))
        except Exception:
            continue
        stamp = dt.strftime("%Y-%m-%dT%H:00")

        pop_obj = p.get("probabilityOfPrecipitation") or {}
        pop_val = pop_obj.get("value")
        pop_times.append(stamp)
        pops.append(0 if pop_val is None else max(0, min(100, int(round(float(pop_val))))))

        temp_f = p.get("temperature")
        if temp_f is not None:
            try:
                temps.append(float(temp_f))
                temp_times.append(stamp)
            except (TypeError, ValueError):
                pass

    return (
        {"hourly": {"time": pop_times, "precipitation_probability": pops}},
        {"hourly": {"time": temp_times, "temperature_2m": temps}},
    ), "NWS"


def _resolve_tide_station():
    raw = safe_fetch(
        "https://api.tidesandcurrents.noaa.gov/mdapi/prod/webapi/stations.json?type=tidepredictions",
        timeout=15,
    )
    if not raw or raw == "RATE_LIMITED":
        raise ValueError("NOAA tide station list is not available")
    stations = json.loads(raw.decode()).get("stations", [])
    if not stations:
        raise ValueError("No NOAA tide prediction stations found")
    lat, lon = math.radians(LATITUDE), math.radians(LONGITUDE)

    def distance(station):
        station_lat = math.radians(float(station["lat"]))
        station_lon = math.radians(float(station["lng"]))
        # The haversine value increases with great-circle distance.
        return (
            math.sin((station_lat - lat) / 2) ** 2
            + math.cos(lat) * math.cos(station_lat)
            * math.sin((station_lon - lon) / 2) ** 2
        )

    return min(stations, key=distance)


class AppState:
    def __init__(self):
        self.started_at = time.time()
        self.screen_dirty = True
        self.weather_loaded_once = False
        self.weather = None
        self.air_quality = None
        self.nws_hilo = {}              # {date_str: (hi_f, lo_f)} from NWS observed+forecast
        self.nws_hourly_precip = None   # NWS hourly POP data mapped to open-meteo style hourly keys
        self.nws_hourly_temp = None     # NWS hourly temp data mapped to open-meteo style hourly keys
        self.obs_temp_f = None
        self.obs_rh = None
        self.obs_pressure_inhg = None
        self.pressure_trend_3h = None
        self.pressure_source = None
        self.map_tiles = {}
        self.map_label_tiles = {}
        self.radar_tiles = {}
        self.global_map_tiles = {}
        self.global_map_label_tiles = {}
        self._global_map_complete = False
        self.last_weather_upd = 0
        self.last_map_upd = 0
        self.last_global_map_upd = 0
        self.backoff_until = 0
        self.motd = "Loading..."
        self.motd_pool = []
        self.motd_index = 0
        self.motd_last_cycle = 0
        self._quotes_running = False
        # Tide state
        self.tides = []              # list of {"t": "HH:MM", "v": float, "type": "H"/"L"} for today+tomorrow
        self.tide_station = None
        self.last_tide_upd = 0
        self._tide_running = False
        # OSV state
        self.osv_count = None        # int
        self.osv_max = 145           # int
        self.osv_status = None       # str
        self.osv_reported_at = None  # datetime or None
        self.last_osv_upd = 0
        self._osv_running = False
        # Potomac River state
        self.potomac_level    = []   # list of (epoch_float, feet_float)
        self.potomac_temp     = []   # list of (epoch_float, celsius_float)
        self.last_potomac_upd = 0
        self._potomac_running = False
        self.sensor_reading = None
        self.sensor_history = []
        self.meteo_history = []
        self.last_sensor_upd = 0
        self._sensor_running = False
        self.lock = threading.Lock()
        self._weather_running = False
        self._map_running = False
        self._global_map_running = False
        self.runtime_error_source = None
        self.runtime_error_message = None
        self.runtime_error_at = 0
        if FEATURES["LOCAL_SENSOR"]:
            self.sensor_history = self._load_sensor_history()
            try:
                with closing(self._sensor_db()) as db, db:
                    self.meteo_history = db.execute(
                        "SELECT timestamp, temperature FROM meteo_readings "
                        "WHERE location = ? AND timestamp BETWEEN ? AND ? ORDER BY timestamp",
                        (f"{LATITUDE},{LONGITUDE}", time.time() - SENSOR_HISTORY_SECONDS, time.time()),
                    ).fetchall()
            except (OSError, sqlite3.Error) as error:
                print(f"Open-Meteo history unavailable: {error}")

    def _sensor_db(self):
        SENSOR_HISTORY_PATH.parent.mkdir(parents=True, exist_ok=True)
        db = sqlite3.connect(str(SENSOR_HISTORY_PATH), timeout=5)
        db.execute("CREATE TABLE IF NOT EXISTS readings "
                   "(url TEXT, timestamp REAL, temperature REAL, humidity REAL)")
        db.execute("CREATE TABLE IF NOT EXISTS meteo_readings "
                   "(location TEXT, timestamp REAL, temperature REAL)")
        return db

    def _record_meteo_temperature(self, data):
        temp = (data.get("current") or {}).get("temperature_2m")
        if isinstance(temp, bool) or not isinstance(temp, (int, float)) or not math.isfinite(temp):
            return
        now = time.time()
        with self.lock:
            self.meteo_history = [r for r in self.meteo_history
                                  if now - SENSOR_HISTORY_SECONDS <= r[0] <= now]
            self.meteo_history.append((now, float(temp)))
            self.screen_dirty = True
        try:
            with closing(self._sensor_db()) as db, db:
                db.execute("DELETE FROM meteo_readings WHERE timestamp < ?",
                           (now - SENSOR_HISTORY_SECONDS,))
                db.execute("INSERT INTO meteo_readings VALUES (?, ?, ?)",
                           (f"{LATITUDE},{LONGITUDE}", now, float(temp)))
        except (OSError, sqlite3.Error) as error:
            print(f"Open-Meteo history unavailable: {error}")

    def _load_sensor_history(self):
        try:
            with closing(self._sensor_db()) as db, db:
                return db.execute(
                    "SELECT timestamp, temperature, humidity FROM readings "
                    "WHERE url = ? AND timestamp BETWEEN ? AND ? ORDER BY timestamp",
                    (SENSOR_URL, time.time() - SENSOR_HISTORY_SECONDS, time.time()),
                ).fetchall()
        except (OSError, sqlite3.Error) as error:
            print(f"Sensor history unavailable: {error}")
            return []

    def update_sensor(self):
        if self._sensor_running:
            return
        self._sensor_running = True
        try:
            if not SENSOR_URL:
                raise ValueError("Set LOCAL_SENSOR in [FEATURES]")
            with urllib.request.urlopen(SENSOR_URL, timeout=5) as response:
                data = json.loads(response.read(4097))
            temp = data["temperature_f"]
            humidity = data["humidity_percent"]
            if (isinstance(temp, bool) or isinstance(humidity, bool)
                    or not isinstance(temp, (int, float))
                    or not isinstance(humidity, (int, float))
                    or not math.isfinite(temp) or not math.isfinite(humidity)
                    or not -459.67 <= temp <= 1000
                    or not 0 <= humidity <= 100):
                raise ValueError("Invalid sensor reading")
            now = time.time()
            reading = (now, float(temp), float(humidity))
            with self.lock:
                self.sensor_reading = reading
                self.sensor_history = [r for r in self.sensor_history
                                       if now - SENSOR_HISTORY_SECONDS <= r[0] <= now]
                self.sensor_history.append(reading)
                self.screen_dirty = True
            try:
                with closing(self._sensor_db()) as db, db:
                    db.execute("DELETE FROM readings WHERE timestamp < ?",
                               (now - SENSOR_HISTORY_SECONDS,))
                    db.execute("INSERT INTO readings VALUES (?, ?, ?, ?)", (SENSOR_URL, *reading))
            except (OSError, sqlite3.Error) as error:
                print(f"Sensor history unavailable: {error}")
        except Exception as error:
            print(f"Sensor unavailable: {error}")
            with self.lock:
                self.sensor_reading = None
                self.screen_dirty = True
        finally:
            self._sensor_running = False

    def set_runtime_error(self, source, message):
        msg = str(message).strip() or "Unknown error"
        if len(msg) > 240:
            msg = msg[:237] + "..."
        with self.lock:
            self.runtime_error_source = source
            self.runtime_error_message = msg
            self.runtime_error_at = time.time()

    def clear_runtime_error(self, source=None):
        with self.lock:
            if source is None or self.runtime_error_source == source:
                self.runtime_error_source = None
                self.runtime_error_message = None
                self.runtime_error_at = 0

    def mark_screen_dirty(self):
        with self.lock:
            self.screen_dirty = True

    # ── Weather ───────────────────────────────────────────────────────────────
    def update_weather(self):
        if self._weather_running:
            return
        self._weather_running = True
        try:
            self._do_update_weather()
            self.update_air_quality()
        finally:
            self._weather_running = False

    def update_air_quality(self):
        aqi = None
        try:
            url = ("https://air-quality-api.open-meteo.com/v1/air-quality"
                   f"?latitude={LATITUDE}&longitude={LONGITUDE}&current=us_aqi")
            raw = _cached_fetch(url, 3600, timeout=5, retries=0)
            value = (json.loads(raw).get("current") or {}).get("us_aqi") if raw else None
            if (isinstance(value, bool) or not isinstance(value, (int, float))
                    or not math.isfinite(value) or value < 0):
                raise ValueError("Invalid air-quality reading")
            aqi = round(value)
        except Exception as error:
            print(f"Air quality unavailable: {error}")
        with self.lock:
            self.air_quality = aqi
            self.screen_dirty = True

    def _do_update_weather(self):
        if time.time() < self.backoff_until:
            return
        nws_error = None
        try:
            forecast_url, stations_url, timezone = _resolve_nws_endpoints()
        except Exception as e:
            forecast_url, stations_url, timezone = None, None, "auto"
            nws_error = e
            print(f"NWS endpoint resolve failed: {e}")
        url = (f"https://api.open-meteo.com/v1/forecast?latitude={LATITUDE}&longitude={LONGITUDE}"
               f"&daily=weather_code,temperature_2m_max,temperature_2m_min,precipitation_sum,sunrise,sunset"
               f"&hourly=temperature_2m,relative_humidity_2m,precipitation_probability,pressure_msl"
               f"&current=temperature_2m,relative_humidity_2m,weather_code,wind_speed_10m,wind_direction_10m,pressure_msl"
               f"&temperature_unit=fahrenheit&timezone={timezone}&forecast_days=10&past_hours=4")
        raw = _cached_fetch(url, _TTL_OPEN_METEO, timeout=20, retries=3, retry_delay=2.0)
        if raw == "RATE_LIMITED":
            self.backoff_until = time.time() + 1800
            self.set_runtime_error("WEATHER", "Open-Meteo rate limited; retrying in 30 minutes")
            self.last_weather_upd = time.time()
            return
        if raw:
            try:
                data = _json_or_raise(raw, "Open-Meteo forecast")
            except Exception as e:
                print(f"Weather parse error: {e}")
                self.set_runtime_error("WEATHER", f"Weather parse failed: {e}")
                self.last_weather_upd = time.time()
                return

            nws_hilo = None
            nws_hourly = None
            obs_temp_f = None
            obs_rh = None
            obs_pressure_inhg = None
            pressure_trend_3h = None
            try:
                if forecast_url and stations_url:
                    (nws_hilo, obs_temp_f, obs_rh,
                     obs_pressure_inhg, pressure_trend_3h) = _fetch_nws_hilo(
                        forecast_url, stations_url
                    )
                    # These series only feed the ALT_PREDICTIONS overlay.
                    if FEATURES.get("ALT_PREDICTIONS", False):
                        nws_hourly, _ = _fetch_nws_hourly(forecast_url)
            except Exception as e:
                nws_error = e
                print(f"NWS supplemental data unavailable: {e}")

            pressure_source = "NWS" if obs_pressure_inhg is not None else None
            if obs_pressure_inhg is None:
                obs_pressure_inhg, pressure_trend_3h = _open_meteo_pressure(data)
                if obs_pressure_inhg is not None:
                    pressure_source = "Open-Meteo"

            # Open-Meteo is the primary source and it parsed fine, so publish it
            # even when the NWS extras failed; a transient NWS blip used to throw
            # this away and leave the whole dashboard on "Loading...".
            with self.lock:
                self.weather = data
                if nws_hilo is not None:
                    self.nws_hilo = nws_hilo
                self.obs_temp_f = obs_temp_f
                self.obs_rh = obs_rh
                self.obs_pressure_inhg = obs_pressure_inhg
                self.pressure_trend_3h = pressure_trend_3h
                self.pressure_source = pressure_source
                if nws_hourly is not None:
                    self.nws_hourly_precip, self.nws_hourly_temp = nws_hourly
                    self.nws_hourly_source = "NWS"
                    self.nws_hourly_temp_source = "NWS"
                self.weather_loaded_once = True
                self.last_weather_upd = time.time()

            if FEATURES["LOCAL_SENSOR"]:
                self._record_meteo_temperature(data)
            if nws_error is None:
                self.clear_runtime_error("WEATHER")
            else:
                self.set_runtime_error("WEATHER", f"NWS data unavailable: {nws_error}")
        else:
            self.set_runtime_error("WEATHER", "Open-Meteo weather fetch failed")
            self.last_weather_upd = time.time()

    # ── Map + Radar ───────────────────────────────────────────────────────────
    def update_map(self):
        if self._map_running:
            return
        self._map_running = True
        try:
            self._do_update_map()
        finally:
            self._map_running = False

    def _do_update_map(self):
        zoom = MAP_ZOOM  # 7
        lat_rad = math.radians(MAP_LAT)
        n = 2 ** zoom
        tile_x = (MAP_LONG + 180.0) / 360.0 * n
        tile_y = (1.0 - math.log(math.tan(lat_rad) + 1/math.cos(lat_rad)) / math.pi) / 2.0 * n
        xt, yt = math.floor(tile_x), math.floor(tile_y)
        # Cover the full 768-pixel map around the exact geographic center.
        columns = range(math.floor(tile_x - 1.5) - xt, math.ceil(tile_x + 1.5) - xt)
        rows = range(math.floor(tile_y - 1.5) - yt, math.ceil(tile_y + 1.5) - yt)

        new_tiles = {}
        for dy in rows:
            for dx in columns:
                # ArcGIS World Imagery (Esri), using the standard XYZ tile scheme.
                url = f"https://server.arcgisonline.com/ArcGIS/rest/services/World_Imagery/MapServer/tile/{zoom}/{yt+dy}/{xt+dx}"
                fname = os.path.join(TILE_CACHE_DIR, hashlib.md5(url.encode()).hexdigest() + ".png")
                if os.path.exists(fname):
                    with open(fname, "rb") as f:
                        data = f.read()
                else:
                    data = safe_fetch(url, timeout=5)
                    if data and data != "RATE_LIMITED" and len(data) > 2000:
                        with open(fname, "wb") as f:
                            f.write(data)
                if data and data != "RATE_LIMITED":
                    new_tiles[(dx, dy)] = data

        # ArcGIS place-name/reference overlay. World Imagery intentionally has
        # no city labels, so draw Esri's transparent reference layer over it.
        # This supplies city/town names while leaving the aerial imagery visible.
        new_label_tiles = {}
        for dy in rows:
            for dx in columns:
                label_url = (
                    f"https://server.arcgisonline.com/ArcGIS/rest/services/"
                    f"Reference/World_Boundaries_and_Places/MapServer/tile/"
                    f"{zoom}/{yt+dy}/{xt+dx}"
                )
                label_fname = os.path.join(
                    TILE_CACHE_DIR, hashlib.md5(label_url.encode()).hexdigest() + ".png"
                )
                label_data = None
                if os.path.exists(label_fname):
                    try:
                        with open(label_fname, "rb") as f:
                            label_data = f.read()
                    except Exception:
                        label_data = None
                if not label_data:
                    label_data = safe_fetch(label_url, timeout=5)
                    if label_data and label_data != "RATE_LIMITED" and len(label_data) > 100:
                        try:
                            with open(label_fname, "wb") as f:
                                f.write(label_data)
                        except Exception:
                            pass
                if label_data and label_data != "RATE_LIMITED":
                    new_label_tiles[(dx, dy)] = label_data

        # Use the same coverage for the basemap, labels, and radar.
        new_radar_tiles = {}
        meta = safe_fetch("https://api.rainviewer.com/public/weather-maps.json")
        if meta and meta != "RATE_LIMITED":
            try:
                rv = json.loads(meta.decode())
                path, host = rv["radar"]["past"][-1]["path"], rv["host"]
                for dy in rows:
                    for dx in columns:
                        radar_url = f"{host}{path}/256/{zoom}/{xt+dx}/{yt+dy}/6/1_1.png"
                        raw = safe_fetch(radar_url, timeout=10)
                        if raw and raw != "RATE_LIMITED":
                            if raw[:4] == b'\x89PNG':
                                new_radar_tiles[(dx, dy)] = raw
                            else:
                                print(f"Radar tile ({dx},{dy}) not PNG: {raw[:120]}")
                            # else: transparent/empty tile, skip silently
            except Exception as e:
                print(f"Radar fetch error: {e}")

        with self.lock:
            self.map_tiles = new_tiles
            self.map_label_tiles = new_label_tiles
            self.radar_tiles = new_radar_tiles
            self.last_map_upd = time.time()
            self.screen_dirty = True

    def update_global_map(self):
        if not FEATURES["GLOBAL_DAY_NIGHT"] or self._global_map_running or self._global_map_complete:
            return
        self._global_map_running = True
        try:
            self._do_update_global_map()
        finally:
            self._global_map_running = False

    def _do_update_global_map(self):
        def valid_tile(data):
            if not isinstance(data, bytes) or not data.startswith((b"\x89PNG\r\n\x1a\n", b"\xff\xd8\xff")):
                return False
            try:
                pygame.image.load(io.BytesIO(data))
                return True
            except (pygame.error, OSError, ValueError):
                return False

        with self.lock:
            global_tiles = self.global_map_tiles.copy()
            global_labels = self.global_map_label_tiles.copy()

        for gy in range(2):
            for gx in range(2):
                for service, tiles in (
                    ("World_Imagery", global_tiles),
                    ("Reference/World_Boundaries_and_Places", global_labels),
                ):
                    if (gx, gy) in tiles:
                        continue
                    url = f"https://server.arcgisonline.com/ArcGIS/rest/services/{service}/MapServer/tile/1/{gy}/{gx}"
                    fname = os.path.join(TILE_CACHE_DIR, hashlib.md5(url.encode()).hexdigest() + ".png")
                    data = None
                    try:
                        if os.path.exists(fname):
                            with open(fname, "rb") as f:
                                data = f.read()
                    except OSError:
                        pass
                    if not valid_tile(data):
                        data = None
                    if not data:
                        fetched = safe_fetch(url, timeout=8)
                        if valid_tile(fetched):
                            data = fetched
                            try:
                                with open(fname, "wb") as f:
                                    f.write(data)
                            except OSError:
                                pass
                    if data:
                        tiles[(gx, gy)] = data
        with self.lock:
            self.global_map_tiles = global_tiles
            self.global_map_label_tiles = global_labels
            self._global_map_complete = all(
                (gx, gy) in global_tiles and (gx, gy) in global_labels
                for gy in range(2) for gx in range(2)
            )
            self.screen_dirty = True

    # ── Quotes ────────────────────────────────────────────────────────────────
    def update_quotes(self):
        if self._quotes_running:
            return
        self._quotes_running = True
        try:
            import random
            pool = _fetch_quote_pool()
            if not pool:
                with self.lock:
                    self.motd_last_cycle = time.time()  # start retry clock even on failure
                return
            random.shuffle(pool)
            start = random.randrange(len(pool))
            with self.lock:
                self.motd_pool = pool
                self.motd_index = start
                self.motd = pool[start]
                self.motd_last_cycle = time.time()
        except Exception as e:
            print(f"Quote pool update error: {e}")
        finally:
            self._quotes_running = False

    # ── Tides ─────────────────────────────────────────────────────────────────
    def update_tides(self):
        if self._tide_running:
            return
        self._tide_running = True
        try:
            self._do_update_tides()
        finally:
            self._tide_running = False

    def _do_update_tides(self):
        from datetime import date as _date, timedelta as _td
        station_id = "8570283"
        if FEATURES["COORDINATE_TIDES"]:
            if self.tide_station is None:
                station = _resolve_tide_station()
                with self.lock:
                    self.tide_station = station
            station_id = self.tide_station["id"]
        today    = _date.today().strftime("%Y%m%d")
        tomorrow = (_date.today() + _td(days=1)).strftime("%Y%m%d")
        url = (
            "https://api.tidesandcurrents.noaa.gov/api/prod/datagetter"
            f"?station={station_id}&product=predictions&datum=MLLW"
            f"&time_zone=lst_ldt&interval=hilo&units=english"
            f"&application=weather_station&format=json"
            f"&begin_date={today}&end_date={tomorrow}"
        )
        raw = safe_fetch(url, timeout=15)
        if not raw or raw == "RATE_LIMITED":
            return
        try:
            data = json.loads(raw.decode())
            preds = data.get("predictions", [])
            tides = []
            for p in preds:
                tides.append({"t": p["t"], "v": float(p["v"]), "type": p["type"]})
            with self.lock:
                self.tides = tides
                self.last_tide_upd = time.time()
        except Exception as e:
            print(f"Tide parse error: {e}")

    # ── OSV ───────────────────────────────────────────────────────────────────
    def update_osv(self):
        if self._osv_running:
            return
        self._osv_running = True
        try:
            self._do_update_osv()
        finally:
            self._osv_running = False

    def _do_update_osv(self):
        raw = safe_fetch("https://osvcount.com/", timeout=15)
        if not raw or raw == "RATE_LIMITED":
            return
        try:
            html = raw.decode("utf-8", errors="replace")
            m_count  = re.search(r'id="fn-expired"[^>]*>(\d+)<', html)
            m_max    = re.search(r'Vehicles on the beach[^/]*/(\d+)', html)
            m_status = re.search(r'(OSV (?:Open[^<]*|Closed))', html)
            m_utc    = re.search(r'data-utc="([^"]+)"', html)
            count  = int(m_count.group(1))  if m_count  else None
            maxv   = int(m_max.group(1))    if m_max    else 145
            status = m_status.group(1).strip() if m_status else None
            reported_at = None
            if m_utc:
                try:
                    from datetime import timezone as _tz
                    utc_dt = datetime.strptime(m_utc.group(1), "%Y-%m-%dT%H:%M:%SZ")
                    utc_dt = utc_dt.replace(tzinfo=_tz.utc)
                    reported_at = utc_dt.astimezone().replace(tzinfo=None)
                except Exception:
                    pass
            with self.lock:
                self.osv_count       = count
                self.osv_max         = maxv
                self.osv_status      = status
                self.osv_reported_at = reported_at
                self.last_osv_upd    = time.time()
        except Exception as e:
            print(f"OSV parse error: {e}")

    # ── Potomac River ────────────────────────────────────────────────────────
    def update_potomac(self):
        if self._potomac_running:
            return
        self._potomac_running = True
        try:
            self._do_update_potomac()
        finally:
            self._potomac_running = False

    def _do_update_potomac(self):
        url = (
            "https://waterservices.usgs.gov/nwis/iv/"
            "?sites=01646500&parameterCd=00065&period=P7D&format=json"
        )
        raw = safe_fetch(url, timeout=20)
        if not raw or raw == "RATE_LIMITED":
            return
        try:
            data    = json.loads(raw.decode())
            series  = data["value"]["timeSeries"]
            level_pts: list = []
            for ts in series:
                code     = ts["variable"]["variableCode"][0]["value"]
                no_data  = float(ts["values"][0].get("noDataValue", -999999))
                vals     = ts["values"][0]["value"]
                pts: list = []
                for v in vals:
                    raw_v = float(v["value"])
                    if raw_v == no_data:
                        continue
                    dt_str = re.sub(r"\.\d+", "", v["dateTime"])
                    try:
                        epoch = datetime.strptime(dt_str, "%Y-%m-%dT%H:%M:%S%z").timestamp()
                    except Exception:
                        continue
                    pts.append((epoch, raw_v))
                if code == "00065":
                    level_pts = pts
            with self.lock:
                self.potomac_level    = level_pts
                self.last_potomac_upd = time.time()
        except Exception as e:
            print(f"Potomac parse error: {e}")

# ── UI Rendering ──────────────────────────────────────────────────────────────
class _RenderSurface:
    """Keep layout coordinates while drawing directly at display resolution."""

    def __init__(self, surface, size):
        self.surface = surface
        self.size = size
        self.scale = surface.get_width() / size[0]

    def get_size(self):
        return self.size

    def get_width(self):
        return self.size[0]

    def get_height(self):
        return self.size[1]

    def get_rect(self, **kwargs):
        rect = pygame.Rect((0, 0), self.size)
        for key, value in kwargs.items():
            setattr(rect, key, value)
        return rect

    def point(self, point):
        return tuple(round(value * self.scale) for value in point)

    def child(self, size):
        pixels = tuple(max(1, round(value * self.scale)) for value in size)
        return _RenderSurface(pygame.Surface(pixels, pygame.SRCALPHA), size)

    def fill(self, color):
        self.surface.fill(color)

    def blit(self, image, dest, special_flags=0):
        position = self.point(dest[:2])
        if isinstance(image, _RenderSurface):
            image = image.surface
        else:
            size = tuple(max(1, round(value * self.scale)) for value in image.get_size())
            if size != image.get_size():
                image = pygame.transform.smoothscale(image, size)
        self.surface.blit(image, position, special_flags=special_flags)


class _RenderFont:
    def __init__(self, path, size, scale):
        self.font = pygame.font.Font(path, max(1, round(size * scale)))
        self.scale = scale

    def render(self, text, antialias, color):
        image = self.font.render(text, antialias, color)
        size = tuple(max(1, round(value / self.scale)) for value in image.get_size())
        return _RenderSurface(image, size)


class _Draw:
    @staticmethod
    def rect(surface, color, rect, width=0, border_radius=0):
        if isinstance(surface, _RenderSurface):
            rect = pygame.Rect(rect)
            rect = (*surface.point(rect.topleft), *surface.point(rect.size))
            width = max(1, round(width * surface.scale)) if width else 0
            border_radius = round(border_radius * surface.scale)
            surface = surface.surface
        return pygame.draw.rect(surface, color, rect, width, border_radius=border_radius)

    @staticmethod
    def circle(surface, color, center, radius, width=0):
        if isinstance(surface, _RenderSurface):
            center = surface.point(center)
            radius = max(1, round(radius * surface.scale))
            width = max(1, round(width * surface.scale)) if width else 0
            surface = surface.surface
        return pygame.draw.circle(surface, color, center, radius, width)

    @staticmethod
    def line(surface, color, start, end, width=1):
        if isinstance(surface, _RenderSurface):
            start, end = surface.point(start), surface.point(end)
            width = max(1, round(width * surface.scale))
            surface = surface.surface
        return pygame.draw.line(surface, color, start, end, width)

    @staticmethod
    def lines(surface, color, closed, points, width=1):
        if isinstance(surface, _RenderSurface):
            points = [surface.point(point) for point in points]
            width = max(1, round(width * surface.scale))
            surface = surface.surface
        return pygame.draw.lines(surface, color, closed, points, width)


def _render_child(surface, size):
    if isinstance(surface, _RenderSurface):
        return surface.child(size)
    return pygame.Surface(size, pygame.SRCALPHA)


def draw_text(surf, text, font, color, x, y, anchor="topleft"):
    img = font.render(str(text), True, color)
    surf.blit(img, img.get_rect(**{anchor: (x, y)}))


def draw_error_banner(screen, fonts, W, H, source, message):
    if not message:
        return
    label = f"{source}: {message}" if source else str(message)
    label = label.replace("\n", " ")
    if len(label) > 130:
        label = label[:127] + "..."

    box_h = 32
    box_w = min(W - 120, 980)
    box_x = (W - box_w) // 2
    box_y = H - 84
    rect = pygame.Rect(box_x, box_y, box_w, box_h)
    _Draw.rect(screen, (88, 20, 20), rect, border_radius=8)
    _Draw.rect(screen, RED, rect, 1, border_radius=8)
    draw_text(screen, label, fonts["tiny"], (255, 230, 230), box_x + 10, box_y + box_h // 2, anchor="midleft")


def _run_update_task(state, source, fn, clear_on_success=True):
    try:
        fn()
        if clear_on_success:
            state.clear_runtime_error(source)
    except Exception as e:
        print(f"{source} update crash: {e}")
        state.set_runtime_error(source, f"{type(e).__name__}: {e}")
    finally:
        state.mark_screen_dirty()


def _git_head(repo_dir):
    try:
        proc = subprocess.run(
            ["git", "rev-parse", "HEAD"],
            cwd=repo_dir,
            capture_output=True,
            text=True,
            timeout=15,
            check=True,
        )
        return proc.stdout.strip()
    except Exception as e:
        print(f"Self-update: git rev-parse failed: {e}")
        return None


def _maybe_self_update_and_restart(repo_dir):
    if not os.path.isdir(os.path.join(repo_dir, ".git")):
        return False

    before = _git_head(repo_dir)
    print("Self-update: running git pull")
    try:
        pull = subprocess.run(
            ["git", "pull"],
            cwd=repo_dir,
            capture_output=True,
            text=True,
            timeout=SELF_UPDATE_TIMEOUT_S,
        )
    except Exception as e:
        print(f"Self-update: git pull failed: {e}")
        return False

    stdout = (pull.stdout or "").strip()
    stderr = (pull.stderr or "").strip()
    if stdout:
        print(f"Self-update git pull stdout: {stdout}")
    if stderr:
        print(f"Self-update git pull stderr: {stderr}")
    if pull.returncode != 0:
        print(f"Self-update: git pull exited with status {pull.returncode}")
        return False

    after = _git_head(repo_dir)
    combined = f"{stdout}\n{stderr}"
    already_up_to_date = (
        "Already up to date." in combined
        or "Already up-to-date." in combined
    )
    if before and after:
        updated = before != after
    else:
        updated = not already_up_to_date

    if not updated:
        print("Self-update: no remote updates found")
        return False

    script_path = os.path.abspath(__file__)
    print("Self-update: updates found, launching fresh process")
    try:
        env = os.environ.copy()
        env["PYTHONUNBUFFERED"] = "1"
        subprocess.Popen([sys.executable, "-u", script_path], cwd=repo_dir, env=env)
        return True
    except Exception as e:
        print(f"Self-update: failed to launch fresh process: {e}")
        return False


_SUNRISE_ELEVATION = -0.833
_SUNRISE_SIN_ELEVATION = math.sin(math.radians(_SUNRISE_ELEVATION))


def _sunrise_hour_angle_cos(lat, decl):
    return (_SUNRISE_SIN_ELEVATION - math.sin(lat) * math.sin(decl)) / (math.cos(lat) * math.cos(decl))


def _sun_subpoint_utc(dt_utc):
    """Approximate the subsolar latitude and longitude for a UTC datetime."""
    n = dt_utc.timetuple().tm_yday
    hour = dt_utc.hour + dt_utc.minute / 60.0 + dt_utc.second / 3600.0
    gamma = 2.0 * math.pi / 365.0 * (n - 1 + (hour - 12.0) / 24.0)
    decl = (
        0.006918
        - 0.399912 * math.cos(gamma)
        + 0.070257 * math.sin(gamma)
        - 0.006758 * math.cos(2 * gamma)
        + 0.000907 * math.sin(2 * gamma)
        - 0.002697 * math.cos(3 * gamma)
        + 0.00148 * math.sin(3 * gamma)
    )
    equation_of_time = 229.18 * (
        0.000075
        + 0.001868 * math.cos(gamma)
        - 0.032077 * math.sin(gamma)
        - 0.014615 * math.cos(2 * gamma)
        - 0.040849 * math.sin(2 * gamma)
    )
    subsolar_lon = (720.0 - hour * 60.0 - equation_of_time) / 4.0
    while subsolar_lon > 180:
        subsolar_lon -= 360
    while subsolar_lon < -180:
        subsolar_lon += 360
    return math.degrees(decl), subsolar_lon


def draw_day_night_overlay(tile_surf, map_world_x, map_world_y, n, size=768):
    """Draw cached astronomical day/night shading over the local map."""
    if isinstance(tile_surf, _RenderSurface):
        surface = tile_surf.surface
        scale = tile_surf.scale
        size = surface.get_width()
        map_world_x *= scale
        map_world_y *= scale
        world_w = n * 256.0 * scale
    else:
        surface = tile_surf
        scale = 1
        world_w = n * 256.0

    now = time.time()
    cache_key = (round(map_world_x, 2), round(map_world_y, 2), world_w, size)
    cached = getattr(draw_day_night_overlay, "_cache", None)
    if cached and cached[0] == cache_key and cached[3] == int(now // (5 if cached[2] else 30)):
        surface.blit(cached[1], (0, 0))
        return

    sun_lat, sun_lon = _sun_subpoint_utc(datetime.utcnow())
    decl = math.radians(sun_lat)
    shade_size = max(1, (size + 1) // 2)
    shade = pygame.Surface((shade_size, shade_size), pygame.SRCALPHA)
    shade.fill((8, 14, 30, 80))
    world_left = map_world_x - size / 2.0
    sun_x = (sun_lon + 180.0) / 360.0 * world_w
    has_day = has_night = False

    for yy in range(shade_size):
        world_y = map_world_y - size / 2.0 + (yy + 0.5) * size / shade_size
        merc_y = max(0.0, min(world_w, world_y))
        ynorm = 1.0 - 2.0 * merc_y / world_w
        lat = math.atan(math.sinh(math.pi * ynorm))
        threshold = _sunrise_hour_angle_cos(lat, decl)
        if threshold >= 1:
            has_night = True
            continue
        if threshold <= -1:
            has_day = True
            pygame.draw.line(shade, (255, 248, 225, 38), (0, yy), (shade_size - 1, yy))
            continue
        half_day = math.acos(threshold) / (2 * math.pi) * world_w
        first = math.floor((world_left - sun_x - half_day) / world_w)
        last = math.ceil((world_left + size - sun_x + half_day) / world_w)
        day_pixels = 0
        for wrap in range(first, last + 1):
            center = sun_x + wrap * world_w
            left = max(0, math.ceil((center - half_day - world_left) * shade_size / size - 0.5))
            right = min(shade_size - 1, math.floor((center + half_day - world_left) * shade_size / size - 0.5))
            if left <= right:
                pygame.draw.line(shade, (255, 248, 225, 38), (left, yy), (right, yy))
                day_pixels += right - left + 1
        has_day |= day_pixels > 0
        has_night |= day_pixels < shade_size

    shade = pygame.transform.smoothscale(shade, (size, size))
    surface.blit(shade, (0, 0))
    boundary_visible = has_day and has_night
    draw_day_night_overlay._cache = (cache_key, shade, boundary_visible, int(now // (5 if boundary_visible else 30)))


def draw_map(screen, state, fonts, mx, my, mw, mh):
    """Draw the map centered on MAP_LAT/MAP_LONG and the weather marker at LATITUDE/LONGITUDE."""
    if not state.map_tiles:
        return

    TILE = 256.0
    zoom = MAP_ZOOM
    n = 2 ** zoom

    # MAP_LAT/MAP_LONG define the exact geographic point at the center
    # of the displayed map.  They are used only by the map renderer.
    map_lat_rad = math.radians(MAP_LAT)
    map_world_x = (MAP_LONG + 180.0) / 360.0 * n * TILE
    map_world_y = (1.0 - math.log(
        math.tan(map_lat_rad) + 1 / math.cos(map_lat_rad)
    ) / math.pi) / 2.0 * n * TILE

    # The downloaded grid is indexed relative to the tile containing
    # MAP_LAT/MAP_LONG.  Shift every tile by the fractional position of the
    # exact map center so that MAP_LAT/MAP_LONG is precisely at (384,384).
    center_xt = int(map_world_x // TILE)
    center_yt = int(map_world_y // TILE)

    tile_surf = _render_child(screen, (768, 768))
    tile_ox = (mw - 768) // 2
    tile_oy = (mh - 768) // 2

    def tile_position(dx, dy):
        tx = center_xt + dx
        ty = center_yt + dy
        return (int(round(384.0 + tx * TILE - map_world_x)),
                int(round(384.0 + ty * TILE - map_world_y)))

    # Basemap: these tiles were selected using MAP_LAT/MAP_LONG.
    for (dx, dy), d in state.map_tiles.items():
        try:
            img = pygame.image.load(io.BytesIO(d)).convert_alpha()
            tile_surf.blit(img, tile_position(dx, dy))
        except Exception:
            pass

    # Radar uses the same geographic tile positions as the basemap.
    for (dx, dy), blob in state.radar_tiles.items():
        try:
            rd = pygame.image.load(io.BytesIO(blob)).convert_alpha()
            rd.set_alpha(180)
            tile_surf.blit(rd, tile_position(dx, dy))
        except Exception as e:
            print(f"Radar draw error: {e}")

    # ArcGIS city/place-name reference layer.
    for (dx, dy), blob in state.map_label_tiles.items():
        try:
            labels = pygame.image.load(io.BytesIO(blob)).convert_alpha()
            tile_surf.blit(labels, tile_position(dx, dy))
        except Exception as e:
            print(f"Map label draw error: {e}")

    if FEATURES["LOCAL_DAY_NIGHT"]:
        draw_day_night_overlay(tile_surf, map_world_x, map_world_y, n)

    # ------------------------------------------------------------------
    # WEATHER LOCATION -- LATITUDE/LONGITUDE ONLY
    # ------------------------------------------------------------------
    # Project the actual weather coordinates into the same world-pixel
    # coordinate system.  This does not use MAP_LAT or MAP_LONG.
    weather_lat_rad = math.radians(LATITUDE)
    weather_world_x = (LONGITUDE + 180.0) / 360.0 * n * TILE
    weather_world_y = (1.0 - math.log(
        math.tan(weather_lat_rad) + 1 / math.cos(weather_lat_rad)
    ) / math.pi) / 2.0 * n * TILE

    # Because MAP_LAT/MAP_LONG is the exact center of the map, the exact
    # weather coordinate is simply its world-pixel displacement from that
    # independent map center.
    dot_x = int(round(384.0 + weather_world_x - map_world_x))
    dot_y = int(round(384.0 + weather_world_y - map_world_y))

    _Draw.circle(tile_surf, (0, 0, 0), (dot_x, dot_y), 8)
    _Draw.circle(tile_surf, ACCENT, (dot_x, dot_y), 6)
    _Draw.circle(tile_surf, (255, 255, 255), (dot_x, dot_y), 2)

    # LOCATION_NAME is anchored to the exact LATITUDE/LONGITUDE marker.
    label_font = fonts["tiny"]
    label_img = label_font.render(LOCATION_NAME, True, TEXT_BRIGHT)
    label_pad_x, label_pad_y = 8, 4
    label_w, label_h = label_img.get_size()
    label_box_w = label_w + label_pad_x * 2
    label_box_h = label_h + label_pad_y * 2

    label_x = dot_x - label_box_w // 2
    label_y = dot_y - label_box_h - 12
    label_x = max(6, min(label_x, 768 - label_box_w - 6))
    label_y = max(6, min(label_y, 768 - label_box_h - 6))
    label_box = pygame.Rect(label_x, label_y, label_box_w, label_box_h)
    _Draw.rect(tile_surf, (12, 16, 28, 230), label_box, border_radius=6)
    _Draw.rect(tile_surf, ACCENT, label_box, 1, border_radius=6)
    tile_surf.blit(label_img, (label_box.x + label_pad_x, label_box.y + label_pad_y))

    # Rounded clipping mask.
    mask_surf = _render_child(screen, (768, 768))
    mask_surf.fill((0, 0, 0, 0))
    _Draw.rect(mask_surf, (255, 255, 255, 255), (0, 0, 768, 768), border_radius=16)
    tile_surf.blit(mask_surf, (0, 0), special_flags=pygame.BLEND_RGBA_MIN)

    screen.blit(tile_surf, (mx + tile_ox, my + tile_oy))


def draw_wind_widget(screen, state, fonts, cx, cy):
    """Compass rose with arrow pointing toward where wind is going.
    cx, cy = center of circle."""
    RADIUS = 52
    cur = state.weather["current"] if state.weather else None

    if cur is None:
        line1 = "Wind"
        line2 = None
        speed_mph = None
        direction = 0
    else:
        speed_kmh = cur.get("wind_speed_10m", 0)
        speed_mph = speed_kmh * 0.621371
        direction = cur.get("wind_direction_10m", 0)  # meteorological: wind coming FROM this bearing
        dirs = ["N","NNE","NE","ENE","E","ESE","SE","SSE",
                "S","SSW","SW","WSW","W","WNW","NW","NNW"]
        compass = dirs[round(direction / 22.5) % 16]
        line1 = f"{round(speed_mph)} mph"
        line2 = f"from {compass}"

    line1_img = fonts["tiny"].render(line1, True, TEXT_BRIGHT if speed_mph is not None else TEXT_DIM)
    line2_img = fonts["tiny"].render(line2, True, TEXT_DIM) if line2 else None
    widget_w = max(
        RADIUS * 2 + 2,
        line1_img.get_width(),
        line2_img.get_width() if line2_img else 0,
    ) + 8
    if widget_w % 2:
        widget_w += 1
    widget_h = (RADIUS * 2) + 42

    ws = _render_child(screen, (widget_w, widget_h))
    wcx = widget_w // 2
    wcy = RADIUS + 1

    _Draw.circle(ws, PANEL, (wcx, wcy), RADIUS)
    _Draw.circle(ws, TEXT_DIM, (wcx, wcy), RADIUS, 1)

    # Cardinal labels — placed just inside the rim
    for label, sx, sy in (("N", 0, -1), ("S", 0, 1), ("E", 1, 0), ("W", -1, 0)):
        lx = wcx + int((RADIUS - 12) * sx)
        ly = wcy + int((RADIUS - 12) * sy)
        draw_text(ws, label, fonts["tiny"], TEXT_DIM, lx, ly, anchor="center")

    if cur is not None:
        # Open-Meteo reports meteorological direction as the direction the wind
        # comes FROM.  The display arrow should point in the direction the wind
        # is going TO, exactly 180 degrees opposite.
        to_direction = (direction + 180.0) % 360.0
        from_rad = math.radians(to_direction)
        arrow_len = RADIUS - 22
        head_len  = 9

        tip_x  = wcx + int(arrow_len * math.sin(from_rad))
        tip_y  = wcy - int(arrow_len * math.cos(from_rad))
        tail_x = wcx - int(arrow_len * math.sin(from_rad))
        tail_y = wcy + int(arrow_len * math.cos(from_rad))

        _Draw.line(ws, ACCENT, (tail_x, tail_y), (tip_x, tip_y), 2)
        for side in (+1, -1):
            wing_rad = from_rad + side * math.radians(145)
            _Draw.line(ws, ACCENT, (tip_x, tip_y),
                             (tip_x + int(head_len * math.sin(wing_rad)),
                              tip_y - int(head_len * math.cos(wing_rad))), 2)

    ws.blit(line1_img, line1_img.get_rect(center=(wcx, wcy + RADIUS + 8)))
    if line2_img:
        ws.blit(line2_img, line2_img.get_rect(center=(wcx, wcy + RADIUS + 26)))

    if isinstance(screen, _RenderSurface):
        target_x, target_y = screen.point((cx, cy))
        center_x, center_y = ws.point((wcx, wcy))
        screen.surface.blit(ws.surface, (target_x - center_x, target_y - center_y))
    else:
        screen.blit(ws, (cx - widget_w // 2, cy - wcy))


def draw_pressure_widget(screen, state, fonts, cx, cy):
    """Draw sea-level pressure and the 3-hour trend."""
    pressure = state.obs_pressure_inhg
    trend = state.pressure_trend_3h
    pressure_text = "-- inHg" if pressure is None else f"{pressure:.2f} inHg"
    if trend is None:
        trend_text = "3 hr: --"
    elif trend > 0.005:
        trend_text = f"3 hr: ↑ {trend:+.2f}"
    elif trend < -0.005:
        trend_text = f"3 hr: ↓ {trend:+.2f}"
    else:
        trend_text = "3 hr: → 0.00"

    title = f"Pressure ({state.pressure_source})" if state.pressure_source else "Atmospheric Pressure"
    title_font = fonts.get("pressure_label", fonts["tiny"])
    panel_w, panel_h = max(200, title_font.render(title, True, TEXT_DIM).get_width() + 10), 100
    panel_x = cx - panel_w // 2
    panel_y = cy - panel_h // 2
    _Draw.rect(screen, PANEL, (panel_x, panel_y, panel_w, panel_h), border_radius=10)
    draw_text(screen, title, title_font, TEXT_DIM,
              cx, panel_y + 5, anchor="midtop")
    draw_text(screen, pressure_text, fonts["small"], TEXT_BRIGHT,
              cx, panel_y + 28, anchor="midtop")
    draw_text(screen, trend_text, fonts["tiny"], RAIN_PROB_COLOR,
              cx, panel_y + 70, anchor="midtop")


def draw_tide_widget(screen, state, fonts, x, y, w=480, h=230):
    """Tide sine-curve widget showing today's hi/lo predictions.
    x,y = top-left corner.  w×h = bounding box."""
    from datetime import date as _date
    title_y = y + 4
    title = "Ocean City Tides"
    if FEATURES["COORDINATE_TIDES"]:
        title = f"Tides: {state.tide_station['name']}" if state.tide_station else "Local Tides"
    draw_text(screen, title, fonts["tiny"], TEXT_DIM, x, title_y)

    tides = state.tides  # today + tomorrow from NOAA

    if not tides:
        draw_text(screen, "Loading...", fonts["small"], TEXT_DIM, x, y + 30)
        return

    graph_x = x
    graph_y = y + 26
    graph_w = w
    graph_h = h - 26

    # Background panel
    _Draw.rect(screen, PANEL, (graph_x, graph_y, graph_w, graph_h), border_radius=10)

    def _minutes(t_str):
        # t_str: "YYYY-MM-DD HH:MM"  — convert to minutes since today midnight
        from datetime import date as _d2, datetime as _dt2
        today = _d2.today()
        dt = _dt2.strptime(t_str, "%Y-%m-%d %H:%M")
        delta = dt - _dt2.combine(today, _dt2.min.time())
        return int(delta.total_seconds() / 60)

    sorted_tides = sorted(tides, key=lambda t: _minutes(t["t"]))

    # Value range — use all fetched tides for normalisation
    all_vals = [t["v"] for t in sorted_tides]
    vmin = min(all_vals) - 0.3
    vmax = max(all_vals) + 0.3
    vrange = max(vmax - vmin, 0.5)

    def _norm(v):
        return (v - vmin) / vrange  # 0=low, 1=high

    def _px(minutes, norm_v):
        px = graph_x + int(minutes / 1440 * graph_w)
        py = graph_y + graph_h - 20 - int(norm_v * (graph_h - 38))
        return px, py

    # Gridlines at 6-hour marks
    for hr in range(0, 25, 6):
        gx = graph_x + int(hr / 24 * graph_w)
        _Draw.line(screen, BG, (gx, graph_y + 4), (gx, graph_y + graph_h - 22), 1)
        label = f"{hr % 12 or 12}{'a' if hr < 12 else 'p'}"
        draw_text(screen, label, fonts["tiny"], TEXT_DIM, gx, graph_y + graph_h - 20, anchor="midtop")

    # Build smooth polyline via cosine interpolation between all tide events
    # (curve continues naturally into tomorrow, graph clips at graph_w)
    pts_data = [(_minutes(t["t"]), t["v"]) for t in sorted_tides]

    poly = []
    for i in range(len(pts_data) - 1):
        m0, v0 = pts_data[i]
        m1, v1 = pts_data[i + 1]
        steps = max(int((m1 - m0) / 5), 2)
        for s in range(steps):
            frac = s / steps
            frac_cos = (1 - math.cos(frac * math.pi)) / 2
            mv = m0 + (m1 - m0) * frac
            vv = v0 + (v1 - v0) * frac_cos
            ppx, ppy = _px(mv, _norm(vv))
            if ppx > graph_x + graph_w:
                break
            poly.append((ppx, ppy))

    if len(poly) >= 2:
        _Draw.lines(screen, ACCENT, False, poly, 2)

    # Mark only today's hi/lo events — one combined label each
    today_tides = [t for t in sorted_tides if 0 <= _minutes(t["t"]) < 1440]
    for t in today_tides:
        m = _minutes(t["t"])
        n = _norm(t["v"])
        px, py = _px(m, n)
        is_high = t["type"] == "H"
        color = TEXT_BRIGHT if is_high else RAIN
        _Draw.circle(screen, color, (px, py), 5)
        # e.g. "H 3.2ft 10:24a"
        t_hm   = t["t"].split(" ")[1]
        hh, mm = int(t_hm.split(":")[0]), int(t_hm.split(":")[1])
        ampm   = "a" if hh < 12 else "p"
        h12    = hh % 12 or 12
        t_fmt  = f"{h12}:{mm:02d}{ampm}"
        lbl    = f"{'H' if is_high else 'L'} {t['v']:.1f}ft {t_fmt}"
        offset_y = -14 if is_high else 8
        draw_text(screen, lbl, fonts["tiny"], color, px, py + offset_y, anchor="center")

    # Now-marker
    now_min = datetime.now().hour * 60 + datetime.now().minute
    nx = graph_x + int(now_min / 1440 * graph_w)
    _Draw.line(screen, GOLD, (nx, graph_y + 4), (nx, graph_y + graph_h - 22), 2)


def draw_osv_widget(screen, state, fonts, x, y, w=480):
    """Off-Street Vehicle count widget for Assateague Island beach.
    x,y = top-left corner."""
    draw_text(screen, "Assateague OSV Count", fonts["tiny"], TEXT_DIM, x, y + 4)

    osv_max    = state.osv_max or 145
    osv_count  = state.osv_count
    osv_status = state.osv_status
    reported   = state.osv_reported_at

    bar_x = x
    bar_y = y + 28
    bar_w = w
    bar_h = 28

    if osv_count is None:
        draw_text(screen, "Loading...", fonts["small"], TEXT_DIM, x, bar_y)
        return

    # Fill bar
    fill_frac = min(osv_count / osv_max, 1.0)
    fill_color = GREEN if fill_frac < 0.7 else (GOLD if fill_frac < 0.9 else RED)
    _Draw.rect(screen, PANEL, (bar_x, bar_y, bar_w, bar_h), border_radius=6)
    if fill_frac > 0:
        _Draw.rect(screen, fill_color, (bar_x, bar_y, int(bar_w * fill_frac), bar_h), border_radius=6)
    _Draw.rect(screen, TEXT_DIM, (bar_x, bar_y, bar_w, bar_h), 1, border_radius=6)

    # Count / max text — vertically centered in bar
    draw_text(screen, f"{osv_count} / {osv_max}", fonts["small"], TEXT_BRIGHT, x + bar_w // 2, bar_y + bar_h // 2, anchor="center")

    # Status line
    if osv_status:
        status_short = osv_status.replace("OSV ", "")
        status_col   = GREEN if "Open" in osv_status else RED
        draw_text(screen, status_short, fonts["small"], status_col, x, bar_y + bar_h + 6)

    # Reported-at timestamp
    if reported:
        ts_str = reported.strftime("%I:%M %p").lstrip("0")
        draw_text(screen, f"as of {ts_str}", fonts["tiny"], TEXT_DIM, x + w, bar_y + bar_h + 8, anchor="topright")


def draw_global_day_night_widget(screen, state, fonts, x, y, w=440, h=260):
    """Draw a global day/night display."""
    ws = _render_child(screen, (w, h))
    _Draw.rect(ws, PANEL, (0, 0, w, h), border_radius=10)
    draw_text(ws, "World Day / Night", fonts.get("global_day_night", fonts["tiny"]), TEXT_DIM, 10, 4)

    map_x, map_y = 6, 28
    map_w, map_h = w - 12, h - 34
    def mercator_row(lat):
        latr = math.radians(lat)
        ynorm = (1.0 - math.log(math.tan(latr) + 1 / math.cos(latr)) / math.pi) / 2.0
        return int(round(ynorm * 512))

    source_y0 = max(0, mercator_row(75.0))
    source_y_end = max(source_y0 + 1, min(512, mercator_row(-71.0)))
    source_h = source_y_end - source_y0
    world_w = 512.0
    center_world_x = ((LONGITUDE + 180.0) / 360.0) * world_w
    scale_x = map_w / world_w
    scale_y = map_h / float(source_h)

    src = pygame.Surface((512, 512), pygame.SRCALPHA)
    src.fill((220, 225, 230))
    for tiles in (state.global_map_tiles, state.global_map_label_tiles):
        for (gx, gy), blob in tiles.items():
            try:
                src.blit(pygame.image.load(io.BytesIO(blob)).convert_alpha(), (gx * 256, gy * 256))
            except Exception:
                pass
    cropped = src.subsurface((0, source_y0, 512, source_h))
    scaled = pygame.transform.smoothscale(cropped, (map_w, map_h))
    repeated = pygame.Surface((map_w * 2, map_h), pygame.SRCALPHA)
    repeated.blit(scaled, (0, 0))
    repeated.blit(scaled, (map_w, 0))
    crop_left = int(round(center_world_x * scale_x - map_w / 2)) % map_w
    ws.blit(repeated.subsurface((crop_left, 0, map_w, map_h)), (map_x, map_y))

    sun_lat, sun_lon = _sun_subpoint_utc(datetime.utcnow())
    decl = math.radians(sun_lat)
    overlay = pygame.Surface((map_w, map_h), pygame.SRCALPHA)
    overlay.fill((255, 248, 225, 42))
    for yy in range(0, map_h, 3):
        src_y = source_y0 + (yy + 1.5) / scale_y
        lat = math.atan(math.sinh(math.pi * (1.0 - 2.0 * src_y / 512.0)))
        for xx in range(0, map_w, 3):
            src_x = center_world_x + (xx + 1.5 - map_w / 2.0) / scale_x
            lon = ((src_x % world_w) / world_w) * 360.0 - 180.0
            dlon = math.radians(lon - sun_lon)
            if math.sin(lat) * math.sin(decl) + math.cos(lat) * math.cos(decl) * math.cos(dlon) < _SUNRISE_SIN_ELEVATION:
                pygame.draw.rect(overlay, (8, 14, 30, 80), (xx, yy, 3, 3))
    ws.blit(overlay, (map_x, map_y))

    branch_a, branch_b = [], []
    rows = list(range(0, map_h + 1, 2))
    for lat in (sun_lat + 90 - _SUNRISE_ELEVATION, sun_lat - 90 + _SUNRISE_ELEVATION,
                -sun_lat + 90 + _SUNRISE_ELEVATION, -sun_lat - 90 - _SUNRISE_ELEVATION):
        if abs(lat) < 85:
            latr = math.radians(lat)
            source_y = (1 - math.asinh(math.tan(latr)) / math.pi) * 256
            row = (source_y - source_y0) * scale_y
            if 0 <= row <= map_h:
                rows.append(row)
    for yy in sorted(rows):
        src_y = source_y0 + yy / scale_y
        ynorm = 1.0 - 2.0 * src_y / 512.0
        lat = math.degrees(math.atan(math.sinh(math.pi * ynorm)))
        latr = math.radians(max(-85.0, min(85.0, lat)))
        val = _sunrise_hour_angle_cos(latr, decl)
        if abs(val) <= 1.0 + 1e-12:
            h0 = math.degrees(math.acos(max(-1.0, min(1.0, val))))
            xs = []
            for sign in (-1, 1):
                lon = sun_lon + sign * h0
                dx = ((lon - LONGITUDE + 180.0) % 360.0) - 180.0
                xs.append(map_w / 2.0 + dx / 360.0 * (world_w * scale_x))
            branch_a.append((xs[0], yy))
            branch_b.append((xs[1], yy))

    for branch in (branch_a, branch_b):
        for i in range(len(branch) - 1):
            x1, y1 = branch[i]
            x2, y2 = branch[i + 1]
            if abs(x2 - x1) < map_w * 0.75:
                _Draw.line(ws, (255, 205, 90),
                           (map_x + x1, map_y + y1), (map_x + x2, map_y + y2), 2)

    axis_x = map_x + map_w // 2
    _Draw.line(ws, (0, 220, 255), (axis_x, map_y), (axis_x, map_y + map_h), 2)
    equator_source_y = 256.0
    equator_y = map_y + int((equator_source_y - source_y0) / source_h * map_h)
    equator_y = max(map_y, min(map_y + map_h - 1, equator_y))
    _Draw.line(ws, (0, 0, 0), (map_x, equator_y), (map_x + map_w, equator_y), 2)

    lat_for_map = max(-71.0, min(75.0, LATITUDE))
    latr = math.radians(lat_for_map)
    ynorm = (1.0 - math.log(math.tan(latr) + 1 / math.cos(latr)) / math.pi) / 2.0
    dot_y = map_y + int((ynorm * 512.0 - source_y0) / source_h * map_h)
    dot_y = max(map_y + 2, min(map_y + map_h - 2, dot_y))
    _Draw.circle(ws, (0, 0, 0), (axis_x, dot_y), 5)
    _Draw.circle(ws, (0, 220, 255), (axis_x, dot_y), 3)

    lon_delta = ((sun_lon - LONGITUDE + 180.0) % 360.0) - 180.0
    sun_x = axis_x + int(lon_delta / 360.0 * map_w)
    sun_x = max(map_x + 2, min(map_x + map_w - 2, sun_x))
    sun_lat_clamped = max(-71.0, min(75.0, sun_lat))
    sun_latr = math.radians(sun_lat_clamped)
    sun_ynorm = (1.0 - math.log(math.tan(sun_latr) + 1 / math.cos(sun_latr)) / math.pi) / 2.0
    sun_y = map_y + int((sun_ynorm * 512.0 - source_y0) / source_h * map_h)
    sun_y = max(map_y + 2, min(map_y + map_h - 2, sun_y))
    _Draw.circle(ws, (255, 255, 255), (sun_x, sun_y), 6)
    _Draw.circle(ws, (0, 0, 0), (sun_x, sun_y), 5)
    _Draw.rect(ws, TEXT_DIM, (map_x, map_y, map_w, map_h), 1, border_radius=6)

    screen.blit(ws, (x, y))


# ── Left-column layout engine ─────────────────────────────────────────────────
# The zone below the current-temp / icon block is divided dynamically among
# whichever features are enabled.  "Growable" widgets (chart types) expand
# equally to absorb remaining space, capped at _COL_MAX_H each.

_COL_X        = 60    # x for text-only widgets (SUNTIME title row)
_COL_WIDGET_X = 80    # x for chart / bar widgets
_COL_W        = 440   # width for chart / bar widgets  (right edge at x = 520)
_COL_Y_TOP    = 366   # top of dynamic zone (just below current-temp / icon block)
_COL_Y_BOT    = 1000  # bottom of dynamic zone (above MOTD bar)
_COL_MAX_GAP  = 40    # maximum gap between adjacent widgets (actual gap is computed dynamically)
_COL_MAX_H    = 400   # maximum height a growable widget may reach

# Ordered catalog: (feature_key, min_h, growable)
# Growable widgets grow equally to fill leftover space (up to _COL_MAX_H).
# Non-growable widgets keep their fixed min_h.
_COL_CATALOG = [
    ("SUNTIME",          52,  False),
    ("OSV_TIDES",       120,  True),
    ("OSV_COUNT",        95,  False),
    ("HOURLY_FORECAST", 150,  True),
    ("HOURLY_PRECIP",   150,  True),
    ("POTOMAC",         120,  True),
]


def _left_column_layout():
    """Return [(widget_key, y, h), ...] for all enabled left-column widgets.

    Inter-widget gap is computed dynamically so all remaining space is shared
    evenly, up to _COL_MAX_GAP.  After the gap is fixed, any leftover space
    goes to the growable chart widgets (up to _COL_MAX_H each).
    """
    active = [
        (key, mn, grow) for key, mn, grow in _COL_CATALOG
        if FEATURES.get(key) or (key == "OSV_TIDES" and FEATURES["COORDINATE_TIDES"])
    ]
    if not active:
        return []

    n         = len(active)
    available = _COL_Y_BOT - _COL_Y_TOP
    sum_min   = sum(mn for _, mn, _ in active)

    # Target gap: evenly share the space left at minimum heights, capped at _COL_MAX_GAP
    target_gap = min(_COL_MAX_GAP, (available - sum_min) // (n - 1)) if n > 1 else 0
    target_gap = max(target_gap, 0)

    # Remainder after gaps goes to growable widgets
    grow_budget = max(0, available - sum_min - target_gap * (n - 1))
    heights     = [mn for _, mn, _ in active]
    grow_idxs   = [i for i, (_, _, grow) in enumerate(active) if grow]

    if sum_min > available and grow_idxs:
        excess = sum_min - available
        for i in grow_idxs:
            reduction = min(excess, math.ceil(excess / (len(grow_idxs) - grow_idxs.index(i))))
            heights[i] -= reduction
            excess -= reduction

    if grow_idxs and grow_budget > 0:
        share     = grow_budget // len(grow_idxs)
        remainder = grow_budget - share * len(grow_idxs)
        for i in grow_idxs:
            heights[i] = min(heights[i] + share, _COL_MAX_H)
        fi = grow_idxs[0]
        heights[fi] = min(heights[fi] + remainder, _COL_MAX_H)

    # Recompute the actual gap from the final heights so any unclaimed space
    # (e.g. charts hitting _COL_MAX_H) is still distributed evenly
    total_h    = sum(heights)
    actual_gap = min(_COL_MAX_GAP, (available - total_h) // (n - 1)) if n > 1 else 0
    actual_gap = max(actual_gap, 0)

    result, y = [], _COL_Y_TOP
    for (key, _, _), h in zip(active, heights):
        result.append((key, y, h))
        y += h + actual_gap
    return result


def draw_suntime(screen, state, fonts, x, y):
    """Sunrise / sunset two-line display.  x,y = top-left; occupies ~52 px tall."""
    daily    = (state.weather or {}).get("daily", {})
    sunrises = daily.get("sunrise", [])
    sunsets  = daily.get("sunset",  [])
    if not sunrises or not sunsets:
        return
    try:
        rise = datetime.strptime(sunrises[0], "%Y-%m-%dT%H:%M").strftime("%I:%M %p").lstrip("0")
        setr = datetime.strptime(sunsets[0],  "%Y-%m-%dT%H:%M").strftime("%I:%M %p").lstrip("0")
    except Exception:
        return
    draw_text(screen, "Sun up",            fonts["tiny"],  TEXT_DIM, x,       y + 2)
    draw_text(screen, f"\u2191 {rise}",    fonts["small"], GOLD,     x,       y + 20)
    draw_text(screen, "Sun down",          fonts["tiny"],  TEXT_DIM, x + 220, y + 2)
    draw_text(screen, f"\u2193 {setr}",    fonts["small"], TEXT_DIM, x + 220, y + 20)


def _hourly_series(hourly, key, n=8):
    times = hourly.get("time", [])
    vals = hourly.get(key, [])
    if not times or not vals:
        return [], []

    now_str = datetime.now().strftime("%Y-%m-%dT%H:00")
    if now_str in times:
        idx = times.index(now_str)
    else:
        idx = max((i for i, t in enumerate(times) if t <= now_str), default=0)

    s_times = times[idx: idx + n]
    s_vals = vals[idx: idx + n]
    m = min(len(s_times), len(s_vals))
    return s_times[:m], s_vals[:m]


def draw_hourly_widget(screen, state, fonts, x, y, w=440, h=200):
    """8-hour temperature chart with Open-Meteo (white) and NWS (gold) overlaid."""
    TITLE_H = 24
    PAD_L = 10
    PAD_R = 12
    PAD_TOP = 8
    PAD_BOT = 22

    panel_y = y + TITLE_H
    panel_h = h - TITLE_H
    _Draw.rect(screen, PANEL, (x, panel_y, w, panel_h), border_radius=10)
    draw_text(screen, "Next 8 Hours Temp", fonts["tiny"], TEXT_DIM, x, y + 4)

    hourly = (state.weather or {}).get("hourly", {})
    s_times, s_temps = _hourly_series(hourly, "temperature_2m")
    show_alt = FEATURES.get("ALT_PREDICTIONS", False)
    nws_hourly = (state.nws_hourly_temp or {}).get("hourly", {}) if show_alt else {}
    nws_times, nws_temps = _hourly_series(nws_hourly, "temperature_2m") if show_alt else ([], [])

    if len(s_times) < 2:
        draw_text(screen, "Loading...", fonts["small"], TEXT_DIM,
                  x + w // 2, panel_y + panel_h // 2, anchor="center")
        return

    try:
        s_temps = [float(v) for v in s_temps]
        nws_temps = [float(v) for v in nws_temps]
    except Exception:
        draw_text(screen, "No data", fonts["small"], TEXT_DIM,
                  x + w // 2, panel_y + panel_h // 2, anchor="center")
        return

    n = len(s_times)
    chart_x = x + PAD_L
    chart_y = panel_y + PAD_TOP
    chart_w = w - PAD_L - PAD_R
    chart_h = panel_h - PAD_TOP - PAD_BOT

    if chart_h < 40:
        draw_text(screen, "Panel too small", fonts["tiny"], TEXT_DIM,
                  x + w // 2, panel_y + panel_h // 2, anchor="center")
        return

    def _cx(i):
        return chart_x + int(i / max(1, n - 1) * chart_w)

    all_temps = list(s_temps) + list(nws_temps)
    t_lo = min(all_temps)
    t_hi = max(all_temps)
    pad = max(2.0, (t_hi - t_lo) * 0.20)
    t_lo -= pad
    t_hi += pad
    t_rng = max(t_hi - t_lo, 1.0)

    def _ty(v):
        return chart_y + chart_h - int((v - t_lo) / t_rng * chart_h)

    for i in range(n):
        _Draw.line(screen, BG, (_cx(i), chart_y), (_cx(i), chart_y + chart_h), 1)
    for frac in (0.0, 0.5, 1.0):
        gy = chart_y + int(chart_h * frac)
        _Draw.line(screen, BG, (chart_x, gy), (chart_x + chart_w, gy), 1)

    om_pts = [(_cx(i), _ty(s_temps[i])) for i in range(n)]
    if len(om_pts) >= 2:
        _Draw.lines(screen, TEXT_BRIGHT, False, om_pts, 2)

    nws_idx = {t: v for t, v in zip(nws_times, nws_temps)}
    if show_alt and len(nws_times) >= 2:
        nws_pts = [(_cx(i), _ty(nws_idx[t])) for i, t in enumerate(s_times) if t in nws_idx]
        if len(nws_pts) >= 2:
            _Draw.lines(screen, GOLD, False, nws_pts, 2)

    for i, (px, om_py) in enumerate(om_pts):
        _Draw.circle(screen, TEXT_BRIGHT, (px, om_py), 4 if i == 0 else 3)

        has_nws = s_times[i] in nws_idx
        nws_py = _ty(nws_idx[s_times[i]]) if has_nws else None
        if show_alt and has_nws:
            _Draw.circle(screen, GOLD, (px, nws_py), 4 if i == 0 else 3)

        om_lbl = f"{round(s_temps[i])}\u00b0"
        if show_alt and has_nws:
            nws_lbl = f"{round(nws_idx[s_times[i]])}\u00b0"
            if abs(om_py - nws_py) < 14:
                if om_py <= nws_py:
                    draw_text(screen, om_lbl, fonts["tiny"], TEXT_BRIGHT, px, om_py - 4, anchor="midbottom")
                    draw_text(screen, nws_lbl, fonts["tiny"], GOLD, px, nws_py + 6, anchor="midtop")
                else:
                    draw_text(screen, om_lbl, fonts["tiny"], TEXT_BRIGHT, px, om_py + 6, anchor="midtop")
                    draw_text(screen, nws_lbl, fonts["tiny"], GOLD, px, nws_py - 4, anchor="midbottom")
            else:
                if om_py - chart_y < 14:
                    draw_text(screen, om_lbl, fonts["tiny"], TEXT_BRIGHT, px, om_py + 6, anchor="midtop")
                else:
                    draw_text(screen, om_lbl, fonts["tiny"], TEXT_BRIGHT, px, om_py - 4, anchor="midbottom")
                if nws_py - chart_y < 14:
                    draw_text(screen, nws_lbl, fonts["tiny"], GOLD, px, nws_py + 6, anchor="midtop")
                else:
                    draw_text(screen, nws_lbl, fonts["tiny"], GOLD, px, nws_py - 4, anchor="midbottom")
        else:
            if om_py - chart_y < 14:
                draw_text(screen, om_lbl, fonts["tiny"], TEXT_BRIGHT, px, om_py + 6, anchor="midtop")
            else:
                draw_text(screen, om_lbl, fonts["tiny"], TEXT_BRIGHT, px, om_py - 4, anchor="midbottom")

    hour_y = chart_y + chart_h + 1
    for i, t_str in enumerate(s_times):
        hr = int(t_str[11:13])
        ampm = "a" if hr < 12 else "p"
        h12 = hr % 12 or 12
        draw_text(screen, f"{h12}{ampm}", fonts["tiny"], TEXT_DIM, _cx(i), hour_y, anchor="midtop")

    if show_alt:
        legend_x = x + 300
        legend_y = y + 20
        legend_gap = 24
        _Draw.line(screen, TEXT_BRIGHT, (legend_x, legend_y + 8), (legend_x + 18, legend_y + 8), 3)
        draw_text(screen, "Open-Meteo", fonts["tiny"], TEXT_DIM, legend_x + 22, legend_y, anchor="topleft")
        _Draw.line(screen, GOLD, (legend_x, legend_y + 8 + legend_gap), (legend_x + 18, legend_y + 8 + legend_gap), 3)
        draw_text(screen, "NWS", fonts["tiny"], TEXT_DIM, legend_x + 22, legend_y + legend_gap, anchor="topleft")


def draw_hourly_precip_widget(screen, state, fonts, x, y, w=440, h=200):
    """8-hour precipitation chance chart with Open-Meteo (white) and NWS (gold) overlaid."""
    TITLE_H = 24
    PAD_L = 10
    PAD_R = 12
    PAD_TOP = 10
    PAD_BOT = 24

    panel_y = y + TITLE_H
    panel_h = h - TITLE_H
    _Draw.rect(screen, PANEL, (x, panel_y, w, panel_h), border_radius=10)
    draw_text(screen, "Rain Chance", fonts["tiny"], TEXT_DIM, x, y + 4)

    hourly = (state.weather or {}).get("hourly", {})
    s_times, s_pops = _hourly_series(hourly, "precipitation_probability")
    show_alt = FEATURES.get("ALT_PREDICTIONS", False)
    nws_hourly = (state.nws_hourly_precip or {}).get("hourly", {}) if show_alt else {}
    nws_times, nws_pops = _hourly_series(nws_hourly, "precipitation_probability") if show_alt else ([], [])

    if len(s_times) < 2:
        draw_text(screen, "Loading...", fonts["small"], TEXT_DIM,
                  x + w // 2, panel_y + panel_h // 2, anchor="center")
        return

    try:
        s_pops = [max(0.0, min(100.0, float(v or 0))) for v in s_pops]
        nws_pops = [max(0.0, min(100.0, float(v or 0))) for v in nws_pops]
    except Exception:
        draw_text(screen, "No data", fonts["small"], TEXT_DIM,
                  x + w // 2, panel_y + panel_h // 2, anchor="center")
        return

    n = len(s_times)
    chart_x = x + PAD_L
    chart_y = panel_y + PAD_TOP
    chart_w = w - PAD_L - PAD_R
    chart_h = panel_h - PAD_TOP - PAD_BOT

    if chart_h < 60:
        draw_text(screen, "Panel too small", fonts["tiny"], TEXT_DIM,
                  x + w // 2, panel_y + panel_h // 2, anchor="center")
        return

    def _py(p):
        return chart_y + chart_h - int((p / 100.0) * chart_h)

    for pct in (0, 25, 50, 75, 100):
        gy = _py(pct)
        _Draw.line(screen, BG, (chart_x, gy), (chart_x + chart_w, gy), 1)

    slot_w = chart_w / max(1, n)
    bar_w = max(8, min(18, int(slot_w * 0.36)))
    label_font = fonts.get("rain_label", fonts["tiny"])
    label_h = label_font.render("100%", True, TEXT_BRIGHT).get_height()
    labels = []

    for i in range(1, n):
        gx = chart_x + int(i * slot_w)
        _Draw.line(screen, BG, (gx, chart_y), (gx, chart_y + chart_h), 1)

    nws_by_time = {t: p for t, p in zip(nws_times, nws_pops)}
    for i, pct in enumerate(s_pops):
        cx = chart_x + int((i + 0.5) * slot_w)
        om_py = _py(pct)
        om_h = max(1, chart_y + chart_h - om_py)
        om_x = cx - bar_w - 2
        _Draw.rect(screen, TEXT_BRIGHT, (om_x, om_py, bar_w, om_h), border_radius=min(3, om_h // 2))
        om_lbl_y = max(chart_y + label_h, min(chart_y + chart_h - 2, om_py - 2))

        if s_times[i] in nws_by_time:
            n_pct = nws_by_time[s_times[i]]
            nws_py = _py(n_pct)
            nws_h = max(1, chart_y + chart_h - nws_py)
            nws_x = cx + 2
            _Draw.rect(screen, (128, 102, 34), (nws_x, nws_py, bar_w, nws_h), border_radius=min(3, nws_h // 2))
            _Draw.rect(screen, GOLD, (nws_x, nws_py, bar_w, nws_h), 1, border_radius=min(3, nws_h // 2))
            nws_lbl_y = max(chart_y + label_h, min(chart_y + chart_h - 2, nws_py - 2))

            if round(pct) and round(n_pct) and abs(om_lbl_y - nws_lbl_y) < label_h + 2:
                if om_py <= nws_py:
                    nws_lbl_y = max(nws_lbl_y, chart_y + 2 * label_h + 2)
                    om_lbl_y = min(om_lbl_y, nws_lbl_y - label_h - 2)
                else:
                    om_lbl_y = max(om_lbl_y, chart_y + 2 * label_h + 2)
                    nws_lbl_y = min(nws_lbl_y, om_lbl_y - label_h - 2)
            if round(pct):
                labels.append((f"{int(round(pct))}%", TEXT_BRIGHT, cx, om_lbl_y))
            if round(n_pct):
                labels.append((f"{int(round(n_pct))}%", GOLD, cx, nws_lbl_y))
        elif round(pct):
            labels.append((f"{int(round(pct))}%", TEXT_BRIGHT, cx, om_lbl_y))

    for label, color, cx, label_y in labels:
        rect = label_font.render(label, True, color).get_rect(midbottom=(cx, label_y))
        _Draw.rect(screen, PANEL, rect, border_radius=2)
    for label, color, cx, label_y in labels:
        draw_text(screen, label, label_font, color, cx, label_y, anchor="midbottom")

    hour_y = chart_y + chart_h + 2
    for i in range(n):
        hr = int(s_times[i][11:13])
        ampm = "a" if hr < 12 else "p"
        h12 = hr % 12 or 12
        draw_text(screen, f"{h12}{ampm}", fonts["tiny"], TEXT_DIM,
                  chart_x + int((i + 0.5) * slot_w), hour_y, anchor="midtop")

    if show_alt:
        legend_x = x + w - 300
        legend_y = y + 4
        _Draw.line(screen, TEXT_BRIGHT, (legend_x, legend_y + 8), (legend_x + 18, legend_y + 8), 3)
        draw_text(screen, "Open-Meteo", fonts["tiny"], TEXT_DIM, legend_x + 22, legend_y, anchor="topleft")
        legend_x = x + w - 140
        _Draw.line(screen, GOLD, (legend_x, legend_y + 8), (legend_x + 18, legend_y + 8), 3)
        draw_text(screen, "NWS", fonts["tiny"], TEXT_DIM, legend_x + 22, legend_y, anchor="topleft")


def draw_potomac_widget(screen, state, fonts, x, y, w=440, h=200):
    """Potomac River gage height 7-day history chart (USGS Little Falls).
    x,y = top-left corner.  w×h = total bounding box (two-line title included).
    Y-axis labels (lo / mid / hi) with spine; no inline annotations.
    """
    from datetime import date as _date, timedelta as _td

    TITLE_H = 44   # two lines at tiny (20 px) with 4 px top margin
    PAD_L   = 48   # room for y-axis labels fully inside the panel
    PAD_R   = 8
    PAD_T   = 10
    PAD_BOT = 22

    # Two-line title
    draw_text(screen, "Potomac at Little Falls", fonts["tiny"], TEXT_DIM, x, y + 4)
    draw_text(screen, "gage height (ft) \u00b7 last 7 days", fonts["tiny"], TEXT_DIM, x, y + 22)

    panel_y = y + TITLE_H
    panel_h = h - TITLE_H
    _Draw.rect(screen, PANEL, (x, panel_y, w, panel_h), border_radius=10)

    lvl_pts = state.potomac_level   # [(epoch, feet), ...]

    if not lvl_pts:
        draw_text(screen, "Loading...", fonts["small"], TEXT_DIM,
                  x + w // 2, panel_y + panel_h // 2, anchor="center")
        return

    chart_x = x + PAD_L
    chart_y = panel_y + PAD_T
    chart_w = w - PAD_L - PAD_R
    chart_h = panel_h - PAD_T - PAD_BOT

    # Time axis: 7 days ago → now
    now_ep = time.time()
    t_min  = now_ep - 7 * 86400
    t_rng  = now_ep - t_min

    def _cx(ep):
        return chart_x + int((ep - t_min) / t_rng * chart_w)

    # Day gridlines + labels
    for d_off in range(-7, 1):
        midnight_ep = datetime.combine(
            _date.today() + _td(days=d_off),
            datetime.min.time()
        ).timestamp()
        if t_min <= midnight_ep <= now_ep:
            gx = _cx(midnight_ep)
            _Draw.line(screen, BG, (gx, chart_y), (gx, chart_y + chart_h), 1)
            day_lbl = (_date.today() + _td(days=d_off)).strftime("%a")
            draw_text(screen, day_lbl, fonts["tiny"], TEXT_DIM,
                      gx + 3, chart_y + chart_h + 2, anchor="midtop")

    vis_lv  = [(ep, v) for ep, v in lvl_pts if t_min <= ep <= now_ep]
    lv_vals = [v for _, v in vis_lv]
    if not lv_vals:
        return

    lv_lo  = min(lv_vals) - 0.2
    lv_hi  = max(lv_vals) + 0.2
    lv_rng = max(lv_hi - lv_lo, 0.1)

    def _ly(v, _lo=lv_lo, _rng=lv_rng):
        return chart_y + chart_h - int((v - _lo) / _rng * chart_h)

    # ── Y-axis: lo / mid / hi of the data, deduplicated after rounding ────────
    lo_v  = min(lv_vals)
    hi_v  = max(lv_vals)
    mid_v = (lo_v + hi_v) / 2
    seen, ticks = set(), []
    for tv in (lo_v, mid_v, hi_v):
        rv = round(tv, 1)
        if rv not in seen:
            seen.add(rv)
            ticks.append(rv)

    # Spine
    _Draw.line(screen, TEMP_NEUTRAL, (chart_x, chart_y), (chart_x, chart_y + chart_h), 1)
    for tv in ticks:
        ty = _ly(tv)
        _Draw.line(screen, BG, (chart_x, ty), (chart_x + chart_w, ty), 1)
        _Draw.line(screen, TEMP_NEUTRAL, (chart_x - 3, ty), (chart_x, ty), 1)  # tick mark
        draw_text(screen, f"{tv:.1f}", fonts["tiny"], TEMP_NEUTRAL,
                  chart_x - 6, ty, anchor="midright")

    # ── Gage height line ──────────────────────────────────────────────────────
    pts = [(_cx(ep), _ly(v)) for ep, v in vis_lv]
    if len(pts) >= 2:
        _Draw.lines(screen, TEMP_NEUTRAL, False, pts, 2)

    # Current value — top-right
    cur_lvl = lvl_pts[-1][1]
    draw_text(screen, f"Now {cur_lvl:.1f} ft", fonts["tiny"], TEMP_NEUTRAL,
              chart_x + chart_w - 2, chart_y + 2, anchor="topright")


def _daily_temperatures(daily, index, nws_hilo):
    """Use full-day values for today and valid NWS pairs for later days."""
    hi = daily["temperature_2m_max"][index]
    lo = daily["temperature_2m_min"][index]
    nws = nws_hilo.get(daily["time"][index])
    if index > 0 and nws and nws[0] is not None and nws[1] is not None and nws[0] >= nws[1]:
        hi, lo = nws
    return round(hi), round(lo)


def draw_air_quality(screen, font, aqi):
    draw_text(screen, "Air Quality", font, TEXT_DIM, 60, 332)
    draw_text(screen, aqi if aqi is not None else "--", font, TEXT_DIM, 235, 332, anchor="topright")
    if aqi is None:
        return
    for limit, color, category in (
        (50, (0, 228, 0), "Good"),
        (100, (255, 255, 0), "Moderate"),
        (150, (255, 126, 0), "Unhealthy for Sensitive Groups"),
        (200, (255, 0, 0), "Unhealthy"),
        (300, (143, 63, 151), "Very Unhealthy"),
        (float("inf"), (126, 0, 35), "Hazardous"),
    ):
        if aqi <= limit:
            break
    _Draw.rect(screen, color, (246, 336, 14, 14))
    draw_text(screen, f"({category})", font, TEXT_DIM, 268, 332)


def _draw_temperature_readout(screen, font, source, temperature, humidity, color, y):
    temp = f"{round(temperature)}°" if isinstance(temperature, (int, float)) and math.isfinite(temperature) else "--°"
    rh = f"{round(humidity)}%" if isinstance(humidity, (int, float)) and math.isfinite(humidity) else "--%"
    draw_text(screen, source, font, color, 60, y)
    draw_text(screen, temp, font, color, 235, y, anchor="topright")
    draw_text(screen, f"|  Humidity {rh}", font, color, 246, y)


def draw_screen(screen, state, fonts, tick):
    screen.fill(BG)
    W, H = screen.get_size()
    from datetime import timedelta as _td

    with state.lock:
        started_at = state.started_at
        weather_loaded_once = state.weather_loaded_once
        runtime_error_source = state.runtime_error_source
        runtime_error_message = state.runtime_error_message
        now_local = datetime.now().astimezone()
        draw_text(screen, now_local.strftime("%I:%M %p"), fonts["medium"], TEXT_BRIGHT, W - 40, 40, anchor="topright")
        draw_text(screen, LOCATION_NAME, fonts["large"], TEXT_BRIGHT, 60, 40)
        date_display = f"{now_local:%A, %B} {now_local.day}, {now_local:%Y}"
        tz_abbrev = now_local.tzname() or "UNKNOWN"
        draw_text(screen, date_display, fonts["small"], TEXT_BRIGHT, W // 2, 52, anchor="midtop")

        cur = (state.weather or {}).get("current")
        daily = (state.weather or {}).get("daily")
        has_current = bool(cur and "temperature_2m" in cur and "weather_code" in cur)
        has_daily = bool(
            daily
            and len(daily.get("time", [])) >= 7
            and len(daily.get("weather_code", [])) >= 7
            and len(daily.get("temperature_2m_max", [])) >= 7
            and len(daily.get("temperature_2m_min", [])) >= 7
            and len(daily.get("precipitation_sum", [])) >= 7
        )

        # Current temp + icon
        sensor_enabled = FEATURES["LOCAL_SENSOR"]
        sensor = state.sensor_reading
        sensor_live = bool(sensor and 0 <= time.time() - sensor[0] <= SENSOR_STALE_SECONDS)
        if sensor_enabled or has_current:
            temp_str = (f"{round(sensor[1])}°" if sensor_live else "--°") if sensor_enabled else f"{round(cur['temperature_2m'])}°"
            temp_font = fonts.get("current", fonts["huge"])
            temp_surf = temp_font.render(temp_str, True, TEXT_BRIGHT)
            screen.blit(temp_surf, (60, 100))
            if has_current:
                icon_x = 60 + temp_surf.get_width() + 18 + 65
                draw_weather_icon(screen, cur["weather_code"], icon_x, 100 + temp_surf.get_height() // 2, 130, GOLD)
            if sensor_enabled:
                _draw_temperature_readout(screen, fonts["tiny"], "Live",
                                          sensor[1] if sensor_live else None, sensor[2] if sensor_live else None, ACCENT, 254)
            _draw_temperature_readout(screen, fonts["tiny"], "NWS",
                                      state.obs_temp_f, state.obs_rh, TEXT_BRIGHT, 280)
            _draw_temperature_readout(screen, fonts["tiny"], "Open-Meteo",
                                      (cur or {}).get("temperature_2m"), (cur or {}).get("relative_humidity_2m"), GOLD, 306)
        else:
            bootstrap_loading = (not weather_loaded_once) and (time.time() - started_at < 90)
            if bootstrap_loading:
                draw_text(screen, "Loading forecast...", fonts["small"], GOLD, 60, 132)
                draw_text(screen, "Waiting for first weather update", fonts["tiny"], TEXT_DIM, 60, 170)
            else:
                draw_text(screen, "Forecast unavailable", fonts["small"], GOLD, 60, 132)
                draw_text(screen, "Weather API offline", fonts["tiny"], TEXT_DIM, 60, 170)
        draw_air_quality(screen, fonts["tiny"], state.air_quality)

        # Keep the map centered on the screen, independent of the side panels.
        mw, mh = 820, 720
        mx = (W - mw) // 2
        my = 160
        draw_map(screen, state, fonts, mx, my, mw, mh)

        # Wind widget — center from the actual rendered 768px map surface.
        map_draw_x = mx + (mw - 768) // 2
        map_center_x = map_draw_x + 768 // 2
        if isinstance(screen, _RenderSurface):
            map_left = screen.point((map_draw_x, 0))[0]
            map_center_x = (map_left + round(768 * screen.scale) // 2) / screen.scale
        draw_wind_widget(screen, state, fonts, map_center_x, my + mh + 50)
        if FEATURES["PRESSURE"]:
            draw_pressure_widget(screen, state, fonts, map_center_x + 180, my + mh + 50)

        # 10-Day Forecast
        forecast_x, forecast_y = W - 560, 140
        row_h = 60
        table_font = fonts.get("table", fonts["tiny"])
        _Draw.rect(screen, PANEL, (forecast_x, forecast_y, 520, 34 + 10 * row_h), border_radius=15)
        for label, dx in (("Day", 12), ("Weather", 140)):
            draw_text(screen, label, table_font, TEXT_DIM, forecast_x + dx, forecast_y + 10)
        for label, dx in (("High", 370), ("Low", 437), ("Rain", 510)):
            draw_text(screen, label, table_font, TEXT_DIM, forecast_x + dx, forecast_y + 10, anchor="topright")
        for i in range(10):
            ry = forecast_y + 34 + i * row_h
            _Draw.line(screen, BG, (forecast_x + 8, ry), (forecast_x + 512, ry), 1)
            row_has_daily = has_daily and all(
                len(daily.get(key, [])) > i for key in
                ("time", "weather_code", "temperature_2m_max", "temperature_2m_min", "precipitation_sum")
            )
            if row_has_daily:
                dt = datetime.strptime(daily["time"][i], "%Y-%m-%d")
                code = daily["weather_code"][i]
                draw_weather_icon(screen, code, forecast_x + 100, ry + row_h // 2, 32, GOLD)
                desc = WMO_DESC.get(code, "")
                hi, lo = _daily_temperatures(daily, i, state.nws_hilo)
                hi, lo = f"{hi}°", f"{lo}°"
                precip_in = daily["precipitation_sum"][i] / 25.4
                rain = f'{precip_in:.2f}"' if precip_in > 0.01 else "Dry"
            else:
                dt = datetime.now() + _td(days=i)
                desc, hi, lo, rain = "No forecast", "--", "--", "N/A"
            cy = ry + row_h // 2
            draw_text(screen, dt.strftime("%a").upper(), table_font, TEXT_BRIGHT, forecast_x + 12, cy - 9, anchor="midleft")
            draw_text(screen, dt.strftime("%b ") + str(dt.day), fonts.get("sensor", fonts["tiny"]),
                      TEXT_DIM, forecast_x + 12, cy + 12, anchor="midleft")
            desc_lines = desc.rsplit(" ", 1) if len(desc) > 16 and " " in desc else [desc]
            for line, text in enumerate(desc_lines):
                text_y = cy + (line - (len(desc_lines) - 1) / 2) * 26
                draw_text(screen, text, table_font, ACCENT, forecast_x + 140, text_y, anchor="midleft")
            draw_text(screen, hi, table_font, TEXT_BRIGHT, forecast_x + 370, cy, anchor="midright")
            draw_text(screen, lo, table_font, TEXT_DIM, forecast_x + 437, cy, anchor="midright")
            draw_text(screen, rain, table_font, RAIN if row_has_daily and precip_in > 0.01 else TEXT_DIM,
                      forecast_x + 510, cy, anchor="midright")

        if FEATURES["GLOBAL_DAY_NIGHT"]:
            global_y = forecast_y + 34 + 10 * row_h + 12
            draw_global_day_night_widget(
                screen, state, fonts, forecast_x, global_y, w=520, h=226,
            )

        # Left-column dynamic layout — positions and heights computed by _left_column_layout()
        for _wkey, _wy, _wh in _left_column_layout():
            if _wkey == "SUNTIME":
                draw_suntime(screen, state, fonts, _COL_X, _wy)
            elif _wkey == "OSV_TIDES":
                draw_tide_widget(screen, state, fonts, _COL_WIDGET_X, _wy, w=_COL_W, h=_wh)
            elif _wkey == "OSV_COUNT":
                draw_osv_widget(screen, state, fonts, _COL_WIDGET_X, _wy, w=_COL_W)
            elif _wkey == "HOURLY_FORECAST":
                draw_hourly_widget(screen, state, fonts, _COL_WIDGET_X, _wy, w=_COL_W, h=_wh)
            elif _wkey == "HOURLY_PRECIP":
                draw_hourly_precip_widget(screen, state, fonts, _COL_WIDGET_X, _wy, w=_COL_W, h=_wh)
            elif _wkey == "POTOMAC":
                draw_potomac_widget(screen, state, fonts, _COL_WIDGET_X, _wy, w=_COL_W, h=_wh)

        show_banner = True
        if runtime_error_source == "WEATHER" and (not weather_loaded_once) and (time.time() - started_at < 90):
            show_banner = False
        if show_banner:
            draw_error_banner(screen, fonts, W, H, runtime_error_source, runtime_error_message)


    # MOTD — shrink font until it fits within the screen width with padding
    max_w = W - 80
    for font_key in ("small", "tiny"):
        motd_surf = fonts[font_key].render(state.motd, True, GOLD)
        if motd_surf.get_width() <= max_w:
            break
    screen.blit(motd_surf, motd_surf.get_rect(center=(W // 2, H - 40)))

    # Cycle MOTD every 30 seconds; retry fetch if pool is empty or exhausted
    now = time.time()
    if now - state.motd_last_cycle > 30:
        if not state.motd_pool or state.motd_index + 1 >= len(state.motd_pool):
            # Pool empty (fetch failed) or exhausted — request a fresh batch
            if not state._quotes_running:
                threading.Thread(
                    target=_run_update_task,
                    args=(state, "QUOTES", state.update_quotes),
                    daemon=True,
                ).start()
            state.motd_last_cycle = now  # throttle: don't re-trigger next frame
        else:
            state.motd_index += 1
            state.motd = state.motd_pool[state.motd_index]
            state.motd_last_cycle = now
            state.mark_screen_dirty()


def _display_surface(display):
    """Use a native-resolution viewport with the existing layout coordinates."""
    width, height = display.get_size()
    if width * SCREEN_H <= height * SCREEN_W:
        size = (width, max(1, width * SCREEN_H // SCREEN_W))
    else:
        size = (max(1, height * SCREEN_W // SCREEN_H), height)
    viewport = pygame.Rect((0, 0), size)
    viewport.center = display.get_rect().center
    display.fill(BG)
    return _RenderSurface(display.subsurface(viewport), (SCREEN_W, SCREEN_H))


def _fullscreen_size():
    """Use Retina pixels instead of desktop points on macOS."""
    if sys.platform != "darwin" or pygame.display.get_driver() != "cocoa":
        return (0, 0)

    import ctypes

    core = ctypes.CDLL("/System/Library/Frameworks/CoreGraphics.framework/CoreGraphics")
    core.CGMainDisplayID.argtypes = []
    core.CGMainDisplayID.restype = ctypes.c_uint32
    core.CGDisplayCopyDisplayMode.argtypes = [ctypes.c_uint32]
    core.CGDisplayCopyDisplayMode.restype = ctypes.c_void_p
    core.CGDisplayModeRelease.argtypes = [ctypes.c_void_p]
    core.CGDisplayModeRelease.restype = None
    for name in ("CGDisplayModeGetPixelWidth", "CGDisplayModeGetPixelHeight"):
        function = getattr(core, name)
        function.argtypes = [ctypes.c_void_p]
        function.restype = ctypes.c_size_t
    mode = core.CGDisplayCopyDisplayMode(core.CGMainDisplayID())
    if not mode:
        return (0, 0)
    try:
        return (core.CGDisplayModeGetPixelWidth(mode), core.CGDisplayModeGetPixelHeight(mode))
    finally:
        core.CGDisplayModeRelease(mode)


def _screen_redraw_due(state, now, time_key, last_time_key, last_bootstrap_loading):
    with state.lock:
        bootstrap_loading = (
            not state.weather_loaded_once and now - state.started_at < 90
        )
        redraw = (
            state.screen_dirty
            or time_key != last_time_key
            or bootstrap_loading != last_bootstrap_loading
            or now - state.motd_last_cycle > 30
        )
        if redraw:
            state.screen_dirty = False
    return redraw, bootstrap_loading


def _sensor_update_due(state, now):
    interval = 60 if state.sensor_reading is not None else 10
    return (FEATURES["LOCAL_SENSOR"] and not state._sensor_running
            and now - state.last_sensor_upd >= interval)


def main():
    if sys.platform == "win32":
        os.environ.setdefault("SDL_WINDOWS_DPI_AWARENESS", "permonitorv2")
    pygame.display.init()
    pygame.font.init()
    display = pygame.display.set_mode(_fullscreen_size(), pygame.FULLSCREEN | pygame.DOUBLEBUF | pygame.HWSURFACE)
    screen = _display_surface(display)
    pygame.mouse.set_visible(False)

    asset_dir = os.path.join(os.path.dirname(os.path.abspath(__file__)), "assets")
    regular_font_path = os.path.join(asset_dir, "LiberationSans-Regular.ttf")
    bold_font_path = os.path.join(asset_dir, "LiberationSans-Bold.ttf")
    fonts = {
        "huge":   _RenderFont(bold_font_path, 160, screen.scale),
        "current": _RenderFont(bold_font_path, 128, screen.scale),
        "large":  _RenderFont(bold_font_path, 65, screen.scale),
        "medium": _RenderFont(regular_font_path, 40, screen.scale),
        "small":  _RenderFont(regular_font_path, 30, screen.scale),
        "tiny":   _RenderFont(regular_font_path, 20, screen.scale),
        "rain_label": _RenderFont(regular_font_path, 18, screen.scale),
        "pressure_label": _RenderFont(regular_font_path, 18, screen.scale),
        "global_day_night": _RenderFont(pygame.font.match_font("dejavusans"), 20, screen.scale),
        "sensor": _RenderFont(regular_font_path, 12, screen.scale),
        "table":  _RenderFont(regular_font_path, 22, screen.scale),
    }

    state = AppState()
    repo_dir = os.path.dirname(os.path.abspath(__file__))
    next_self_update_check = time.time() + SELF_UPDATE_INTERVAL_S

    def _spawn(source, fn, clear_on_success=True):
        threading.Thread(
            target=_run_update_task,
            args=(state, source, fn, clear_on_success),
            daemon=True,
        ).start()

    def _spawn_delayed(delay_s, source, fn, clear_on_success=True):
        def _delayed():
            time.sleep(delay_s)
            _run_update_task(state, source, fn, clear_on_success)

        threading.Thread(target=_delayed, daemon=True).start()

    _spawn("WEATHER", state.update_weather, clear_on_success=False)
    _spawn("QUOTES", state.update_quotes)
    if FEATURES["LOCAL_SENSOR"]:
        state.last_sensor_upd = time.monotonic()
        _spawn("SENSOR", state.update_sensor)
    state.last_weather_upd = time.time()
    state.last_map_upd = time.time()

    if FEATURES["GLOBAL_DAY_NIGHT"]:
        state.last_global_map_upd = time.time()
        _spawn("GLOBAL_MAP", state.update_global_map)
    _spawn_delayed(5, "MAP", state.update_map)
    if FEATURES["OSV_TIDES"] or FEATURES["COORDINATE_TIDES"]: _spawn_delayed(3, "TIDES", state.update_tides)
    if FEATURES["OSV_COUNT"]: _spawn_delayed(6, "OSV", state.update_osv)
    if FEATURES["POTOMAC"]:   _spawn_delayed(7, "POTOMAC", state.update_potomac)

    clock, tick = pygame.time.Clock(), 0
    last_time_key = None
    last_bootstrap_loading = None
    while True:
        for e in pygame.event.get():
            if e.type == pygame.QUIT or (e.type == pygame.KEYDOWN and e.key == pygame.K_q):
                pygame.quit()
                sys.exit()

        now = time.time()
        if now >= next_self_update_check:
            next_self_update_check = now + SELF_UPDATE_INTERVAL_S
            if _maybe_self_update_and_restart(repo_dir):
                pygame.quit()
                sys.exit(0)
        if now - state.last_weather_upd > 60 and not state._weather_running:
            state.last_weather_upd = now
            _spawn("WEATHER", state.update_weather, clear_on_success=False)
        if now - state.last_map_upd > 60 and not state._map_running:
            state.last_map_upd = now
            _spawn("MAP", state.update_map)
        if (FEATURES["GLOBAL_DAY_NIGHT"] and not state._global_map_complete
                and now - state.last_global_map_upd >= 30 and not state._global_map_running):
            state.last_global_map_upd = now
            _spawn("GLOBAL_MAP", state.update_global_map)
        if now - state.last_tide_upd > 300 and not state._tide_running and (FEATURES["OSV_TIDES"] or FEATURES["COORDINATE_TIDES"]):
            state.last_tide_upd = now
            _spawn("TIDES", state.update_tides)
        if now - state.last_osv_upd > 60 and not state._osv_running and FEATURES["OSV_COUNT"]:
            state.last_osv_upd = now
            _spawn("OSV", state.update_osv)
        if now - state.last_potomac_upd > 300 and not state._potomac_running and FEATURES["POTOMAC"]:
            state.last_potomac_upd = now
            _spawn("POTOMAC", state.update_potomac)
        sensor_now = time.monotonic()
        if _sensor_update_due(state, sensor_now):
            state.last_sensor_upd = sensor_now
            _spawn("SENSOR", state.update_sensor)

        local_shade = getattr(draw_day_night_overlay, "_cache", None)
        boundary_visible = FEATURES["LOCAL_DAY_NIGHT"] and local_shade and local_shade[2]
        redraw_interval = 5 if boundary_visible else 30 if FEATURES["LOCAL_DAY_NIGHT"] or FEATURES["GLOBAL_DAY_NIGHT"] else 60
        time_key = (redraw_interval, int(now // redraw_interval))
        redraw, bootstrap_loading = _screen_redraw_due(
            state, now, time_key, last_time_key, last_bootstrap_loading
        )
        if redraw:
            draw_screen(screen, state, fonts, tick)
            pygame.display.flip()
            last_time_key = time_key
            last_bootstrap_loading = bootstrap_loading
        clock.tick(1)
        tick += 1


if __name__ == "__main__":
    main()
