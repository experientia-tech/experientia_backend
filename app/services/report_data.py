"""Data the campaign report needs beyond what is stored on a task.

- Static maps, stitched from map tiles with pins drawn on top (the old static-map
  service, staticmap.openstreetmap.de, is gone).
- Street addresses, reverse-geocoded via Nominatim within a per-export time budget.

Every lookup degrades quietly: the report still renders when the network is down.
"""

from __future__ import annotations

import io
import json
import math
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone, tzinfo
from functools import lru_cache

from PIL import Image as PILImage, ImageDraw, ImageFont

from app.config import get_settings

_USER_AGENT = "ExperientiaReports/1.0"
_HTTP_TIMEOUT = 10.0


def _http_get(url: str, timeout: float = _HTTP_TIMEOUT) -> bytes | None:
    try:
        req = urllib.request.Request(url, headers={"User-Agent": _USER_AGENT})
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            return resp.read()
    except (urllib.error.URLError, TimeoutError, ValueError, OSError):
        return None


# --- time zone ----------------------------------------------------------------------


@lru_cache
def report_tz() -> tzinfo:
    name = get_settings().report_timezone
    try:
        from zoneinfo import ZoneInfo

        return ZoneInfo(name)
    except Exception:  # noqa: BLE001
        return timezone(timedelta(hours=5, minutes=30), "IST")


def to_local(value: datetime | None) -> datetime | None:
    """DB datetimes are naive UTC (or aware); show them in the report time zone."""
    if value is None:
        return None
    if value.tzinfo is None:
        value = value.replace(tzinfo=timezone.utc)
    return value.astimezone(report_tz())


# --- maps ---------------------------------------------------------------------------

_tile_cache: dict[tuple[int, int, int], PILImage.Image | None] = {}
_tile_lock = threading.Lock()
_TILE_CACHE_MAX = 600


def _tile_template() -> tuple[str, int]:
    tpl = get_settings().report_map_tiles
    return tpl, (512 if "{r}" in tpl else 256)


def _fetch_tile(z: int, x: int, y: int) -> PILImage.Image | None:
    key = (z, x, y)
    with _tile_lock:
        if key in _tile_cache:
            return _tile_cache[key]
    tpl, _ = _tile_template()
    url = tpl.format(s="abcd"[(x + y) % 4], z=z, x=x, y=y, r="@2x")
    data = _http_get(url, timeout=8.0)
    img = None
    if data:
        try:
            img = PILImage.open(io.BytesIO(data)).convert("RGB")
        except Exception:  # noqa: BLE001
            img = None
    with _tile_lock:
        if len(_tile_cache) >= _TILE_CACHE_MAX:
            _tile_cache.pop(next(iter(_tile_cache)))
        _tile_cache[key] = img
    return img


def _world_px(lat: float, lng: float, z: int, tile: int) -> tuple[float, float]:
    scale = tile * (2**z)
    siny = min(max(math.sin(math.radians(lat)), -0.9999), 0.9999)
    x = (lng + 180.0) / 360.0 * scale
    y = (0.5 - math.log((1 + siny) / (1 - siny)) / (4 * math.pi)) * scale
    return x, y


def _fit_zoom(pins: list[tuple[float, float]], w: int, h: int, tile: int, pad: float) -> int:
    if len(pins) < 2:
        return 16
    for z in range(17, 2, -1):
        xs, ys = zip(*(_world_px(lat, lng, z, tile) for lat, lng in pins))
        if max(xs) - min(xs) <= w * (1 - 2 * pad) and max(ys) - min(ys) <= h * (1 - 2 * pad):
            return z
    return 3


@lru_cache(maxsize=8)
def _pin_sprite(height: int, rgb: tuple[int, int, int]) -> PILImage.Image:
    """Teardrop map pin with a soft ground shadow, drawn at 4x and scaled down."""
    ss = 4
    h = height * ss
    r = h * 0.30
    w = int(r * 2 + 8 * ss)
    img = PILImage.new("RGBA", (w, h + int(r * 0.5)), (0, 0, 0, 0))
    d = ImageDraw.Draw(img)
    cx = w / 2
    tip = h
    # shadow
    d.ellipse([cx - r * 0.75, tip - r * 0.22, cx + r * 0.75, tip + r * 0.22], fill=(0, 0, 0, 70))
    cy = r + 2 * ss
    d.ellipse([cx - r, cy - r, cx + r, cy + r], fill=rgb + (255,))
    d.polygon([(cx - r * 0.82, cy + r * 0.55), (cx + r * 0.82, cy + r * 0.55), (cx, tip)], fill=rgb + (255,))
    ir = r * 0.38
    d.ellipse([cx - ir, cy - ir, cx + ir, cy + ir], fill=(255, 255, 255, 255))
    return img.resize((max(1, w // ss), max(1, img.height // ss)), PILImage.LANCZOS)


def render_map(
    pins: list[tuple[float, float]],
    width: int,
    height: int,
    *,
    pin_rgb: tuple[int, int, int],
    zoom: int | None = None,
    pad: float = 0.18,
    bottom_inset: int = 0,
) -> PILImage.Image | None:
    """Map image (width x height px) centred on the pins. None if tiles are unreachable.

    `bottom_inset` px at the bottom will be covered by something (the cover's stats
    card), so pins are fitted and centred in the area above it."""
    if not pins:
        return None
    _, tile = _tile_template()
    visible_h = max(1, height - bottom_inset)
    z = zoom if zoom is not None else _fit_zoom(pins, width, visible_h, tile, pad)
    pts = [_world_px(lat, lng, z, tile) for lat, lng in pins]
    cx = (min(p[0] for p in pts) + max(p[0] for p in pts)) / 2
    cy = (min(p[1] for p in pts) + max(p[1] for p in pts)) / 2
    # pins hang above their point, so nudge the view up by a little under half a pin
    left, top = cx - width / 2, cy - visible_h / 2 - min(width, height) * 0.04
    n = 2**z
    tx0, ty0 = int(math.floor(left / tile)), int(math.floor(top / tile))
    tx1, ty1 = int(math.floor((left + width) / tile)), int(math.floor((top + height) / tile))
    coords = [(tx, ty) for tx in range(tx0, tx1 + 1) for ty in range(ty0, ty1 + 1) if 0 <= ty < n]
    with ThreadPoolExecutor(max_workers=6) as pool:
        tiles = list(pool.map(lambda c: _fetch_tile(z, c[0] % n, c[1]), coords))
    if not coords or sum(1 for t in tiles if t is not None) < len(coords) / 2:
        return None

    canvas = PILImage.new("RGB", (width, height), (242, 242, 240))
    for (tx, ty), img in zip(coords, tiles):
        if img is None:
            continue
        if img.size != (tile, tile):
            img = img.resize((tile, tile))
        canvas.paste(img, (int(round(tx * tile - left)), int(round(ty * tile - top))))
    if get_settings().report_map_greyscale:
        # Soft grey: desaturate, then compress tones towards white (roads stay white,
        # land and water become light greys, labels stay readable).
        grey = canvas.convert("L").point(lambda v: int(255 - (255 - v) * 0.5))
        canvas = grey.convert("RGB")

    pin_h = max(22, int(min(width, height) * 0.11))
    sprite = _pin_sprite(pin_h, pin_rgb)
    for px, py in sorted(pts, key=lambda p: p[1]):  # southern pins drawn last, on top
        x = int(round(px - left - sprite.width / 2))
        y = int(round(py - top - pin_h))
        canvas.paste(sprite, (x, y), sprite)

    attribution = get_settings().report_map_attribution
    if attribution:
        try:
            font = ImageFont.load_default(size=max(10, height // 34))
        except TypeError:
            font = ImageFont.load_default()
        d = ImageDraw.Draw(canvas, "RGBA")
        bbox = d.textbbox((0, 0), attribution, font=font)
        tw, th = bbox[2] - bbox[0], bbox[3] - bbox[1]
        x0, y0 = width - tw - 10, height - th - 8
        d.rectangle([x0 - 5, y0 - 3, width, height], fill=(255, 255, 255, 190))
        d.text((x0, y0 - bbox[1]), attribution, fill=(110, 116, 128), font=font)
    return canvas


def map_placeholder(width: int, height: int) -> PILImage.Image:
    img = PILImage.new("RGB", (width, height), (241, 244, 248))
    d = ImageDraw.Draw(img)
    step = max(24, width // 14)
    for x in range(0, width, step):
        d.line([(x, 0), (x, height)], fill=(228, 233, 240), width=2)
    for y in range(0, height, step):
        d.line([(0, y), (width, y)], fill=(228, 233, 240), width=2)
    return img


# --- addresses ----------------------------------------------------------------------

_addr_cache: dict[tuple[float, float], str | None] = {}
_nominatim_lock = threading.Lock()
_nominatim_last = 0.0


def _reverse_geocode(lat: float, lng: float) -> str | None:
    global _nominatim_last
    key = (round(lat, 4), round(lng, 4))
    if key in _addr_cache:
        return _addr_cache[key]
    params = urllib.parse.urlencode(
        {"format": "jsonv2", "lat": lat, "lon": lng, "zoom": 18, "accept-language": "en"}
    )
    with _nominatim_lock:  # Nominatim usage policy: at most one request per second
        wait = 1.05 - (time.monotonic() - _nominatim_last)
        if wait > 0:
            time.sleep(wait)
        data = _http_get(f"https://nominatim.openstreetmap.org/reverse?{params}", timeout=8.0)
        _nominatim_last = time.monotonic()
    address = None
    if data:
        try:
            address = json.loads(data).get("display_name") or None
        except ValueError:
            address = None
    _addr_cache[key] = address
    return address


class AddressResolver:
    """Per-export address lookups, bounded by a time budget so big exports stay fast."""

    def __init__(self) -> None:
        settings = get_settings()
        self.enabled = settings.report_geocode
        self.deadline = time.monotonic() + settings.report_geocode_budget_seconds
        self.resolved: dict = {}  # task id -> address found during this export

    def lookup(self, task_id, lat: float, lng: float) -> str | None:
        if not self.enabled:
            return None
        key = (round(lat, 4), round(lng, 4))
        if key not in _addr_cache and time.monotonic() > self.deadline:
            return None
        address = _reverse_geocode(lat, lng)
        if address:
            self.resolved[task_id] = address
        return address


def save_addresses(resolved: dict) -> None:
    """Store looked-up addresses on accepted tasks (meta.location.address) so later
    exports skip the lookup. Accepted tasks only: their capture location is final.
    Each task is re-read in a fresh session right before writing, so a concurrent
    proof upload is not overwritten with stale metadata. Never raises."""
    if not resolved:
        return
    from sqlalchemy.orm.attributes import flag_modified

    from app.database import SessionLocal
    from app.models import Task, TaskStatus

    db = SessionLocal()
    try:
        for task_id, address in resolved.items():
            task = db.get(Task, task_id)
            if not task or task.status != TaskStatus.ACCEPTED:
                continue
            meta = dict(task.metadata_ or {})
            loc = dict(meta.get("location") or {})
            if loc.get("address"):
                continue
            loc["address"] = address
            meta["location"] = loc
            task.metadata_ = meta
            flag_modified(task, "metadata_")
            db.commit()
    except Exception as exc:  # noqa: BLE001
        db.rollback()
        print(f"[experientia] saving report addresses skipped: {exc}")
    finally:
        db.close()
