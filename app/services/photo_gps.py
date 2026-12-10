"""Read where and when a photo was taken from its EXIF metadata."""

import io
from dataclasses import dataclass
from datetime import datetime

from PIL import Image

_GPS_IFD = 0x8825
_EXIF_IFD = 0x8769
_DATETIME_ORIGINAL = 0x9003
_OFFSET_TIME_ORIGINAL = 0x9011


@dataclass
class PhotoMeta:
    latitude: float | None = None
    longitude: float | None = None
    captured_at: datetime | None = None

    @property
    def has_location(self) -> bool:
        return self.latitude is not None and self.longitude is not None


def _to_degrees(dms, ref) -> float | None:
    try:
        d, m, s = (float(x) for x in dms)
    except (TypeError, ValueError):
        return None
    value = d + m / 60.0 + s / 3600.0
    if str(ref).upper().startswith(("S", "W")):
        value = -value
    return value


def _captured_at(exif) -> datetime | None:
    sub = exif.get_ifd(_EXIF_IFD)
    raw = sub.get(_DATETIME_ORIGINAL)
    if not raw:
        return None
    offset = sub.get(_OFFSET_TIME_ORIGINAL)  # e.g. "+05:30"
    try:
        if offset:
            return datetime.strptime(f"{raw.strip()}{offset.strip()}", "%Y:%m:%d %H:%M:%S%z")
        return datetime.strptime(raw.strip(), "%Y:%m:%d %H:%M:%S")
    except ValueError:
        return None


def read_photo_meta(data: bytes | None) -> PhotoMeta:
    """GPS position and capture time from the image's EXIF. Empty when absent or unreadable."""
    if not data:
        return PhotoMeta()
    try:
        exif = Image.open(io.BytesIO(data)).getexif()
    except Exception:  # noqa: BLE001 - not an image Pillow can read
        return PhotoMeta()

    meta = PhotoMeta(captured_at=_captured_at(exif))
    gps = exif.get_ifd(_GPS_IFD)
    # 1/2 = latitude ref/value, 3/4 = longitude ref/value
    if gps.get(2) and gps.get(4):
        lat = _to_degrees(gps[2], gps.get(1, "N"))
        lng = _to_degrees(gps[4], gps.get(3, "E"))
        # (0, 0) is what some cameras write when they had no fix
        if lat is not None and lng is not None and not (lat == 0 and lng == 0):
            if -90 <= lat <= 90 and -180 <= lng <= 180:
                meta.latitude, meta.longitude = lat, lng
    return meta
