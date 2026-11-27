"""Campaign / task report PDF.

Layout follows the reference campaign report: an A4 cover (logo, brand logo, title,
map of all locations, summary stats), one page per task (photo on the left; date,
reference, location card with map and Google Maps button on the right) and an A4
thank-you page. Experientia branding throughout.

Pages are drawn directly on a ReportLab canvas, so every element sits at a fixed
position like the reference instead of flowing.
"""

from __future__ import annotations

import io
import zipfile
from datetime import datetime
from pathlib import Path
from typing import Callable

from PIL import Image as PILImage
from reportlab.lib import colors
from reportlab.lib.pagesizes import A4
from reportlab.lib.utils import ImageReader, simpleSplit
from reportlab.pdfgen import canvas as rl_canvas

from app.config import get_settings
from app.media_rules import normalize_service_type, slot_label
from app.models import Campaign, Task, TaskStatus
from app.services import report_data
from app.services.storage import storage

CHUNK_SIZE = 80
ZIP_THRESHOLD = 100

# --- design tokens --------------------------------------------------------------------

ACCENT_RGB = (15, 72, 141)  # Experientia logo blue (#0F488D)
ACCENT = colors.Color(*(c / 255 for c in ACCENT_RGB))
INK = colors.HexColor("#0F172A")
BODY = colors.HexColor("#1E293B")
MUTED = colors.HexColor("#94A3B8")
SUBTLE = colors.HexColor("#64748B")
LINE = colors.HexColor("#EEF2F6")
CARD = colors.HexColor("#F8FAFC")
DANGER = colors.HexColor("#DC2626")
WARN = colors.HexColor("#D97706")

PAGE_W = A4[0]
A4_H = A4[1]
TASK_PAGE_H = 672.0  # task pages are shorter than A4, and grow when content needs it
MARGIN = 48.0

_ASSETS = Path(__file__).resolve().parent.parent / "assets"


def _register_fonts() -> tuple[str, str, str]:
    """Inter (OFL, app/assets/fonts) like the reference; Helvetica if the files are missing."""
    try:
        from reportlab.pdfbase import pdfmetrics
        from reportlab.pdfbase.ttfonts import TTFont

        for name, weight in (("Inter", 400), ("Inter-SemiBold", 600), ("Inter-Bold", 700)):
            pdfmetrics.registerFont(TTFont(name, str(_ASSETS / "fonts" / f"Inter-{weight}.ttf")))
        return "Inter", "Inter-SemiBold", "Inter-Bold"
    except Exception:  # noqa: BLE001
        return "Helvetica", "Helvetica-Bold", "Helvetica-Bold"


REG, SEMI, BOLD = _register_fonts()


# --- small helpers --------------------------------------------------------------------


def _status(task: Task) -> str:
    return task.status.value if hasattr(task.status, "value") else str(task.status)


def _is_completed(task: Task) -> bool:
    return _status(task) == TaskStatus.ACCEPTED.value


def _reference_id(task: Task) -> str:
    return str(task.id).replace("-", "")[:8].upper()


def _short_date(value: datetime | None) -> str:
    return f"{value.day} {value.strftime('%b %Y')}" if value else "—"


def _task_coords(task: Task, campaign: Campaign) -> tuple[float | None, float | None]:
    """Where the proof was captured (GPS), falling back to the planned target point."""
    meta = task.metadata_ or {}
    candidates = [meta.get("location") or {}]
    candidates += [i for i in (meta.get("images") or []) if isinstance(i, dict)]
    candidates += [meta.get("target") or {}]
    for c in candidates:
        lat, lng = c.get("latitude"), c.get("longitude")
        if lat is not None and lng is not None:
            try:
                return float(lat), float(lng)
            except (TypeError, ValueError):
                continue
    if campaign.latitude is not None and campaign.longitude is not None:
        return float(campaign.latitude), float(campaign.longitude)
    return None, None


def _float_or_none(value) -> float | None:
    try:
        return float(value) if value is not None else None
    except (TypeError, ValueError):
        return None


def _task_photos(task: Task) -> list[tuple[bytes | None, str | None, float | None, float | None]]:
    """(image bytes, slot, latitude, longitude) per photo; coords are where it was taken."""
    out = []
    for img in (task.metadata_ or {}).get("images") or []:
        if isinstance(img, str):
            url, key, slot, lat, lng = img, None, None, None, None
        else:
            url, key, slot = img.get("url", ""), img.get("key"), img.get("slot")
            lat, lng = _float_or_none(img.get("latitude")), _float_or_none(img.get("longitude"))
        out.append((storage.get_bytes(key, url), slot, lat, lng))
    return out


def _cover_crop(data: bytes, w_pt: float, h_pt: float, *, px_per_pt: float = 2.2) -> ImageReader | None:
    """Crop to the box's aspect ratio (object-fit: cover) and downscale for file size."""
    try:
        pil = PILImage.open(io.BytesIO(data))
        pil = _exif_upright(pil).convert("RGB")
    except Exception:  # noqa: BLE001
        return None
    target = w_pt / h_pt
    iw, ih = pil.size
    if iw / ih > target:
        nw = int(ih * target)
        pil = pil.crop(((iw - nw) // 2, 0, (iw - nw) // 2 + nw, ih))
    else:
        nh = int(iw / target)
        pil = pil.crop((0, (ih - nh) // 2, iw, (ih - nh) // 2 + nh))
    max_w = int(w_pt * px_per_pt)
    if pil.width > max_w:
        pil = pil.resize((max_w, int(max_w / target)), PILImage.LANCZOS)
    buf = io.BytesIO()
    pil.save(buf, format="JPEG", quality=74, optimize=True)
    buf.seek(0)
    return ImageReader(buf)


def _exif_upright(pil: PILImage.Image) -> PILImage.Image:
    try:
        from PIL import ImageOps

        return ImageOps.exif_transpose(pil)
    except Exception:  # noqa: BLE001
        return pil


def _pil_reader(pil: PILImage.Image, quality: int = 82) -> ImageReader:
    buf = io.BytesIO()
    pil.convert("RGB").save(buf, format="JPEG", quality=quality, optimize=True)
    buf.seek(0)
    return ImageReader(buf)


def _brand_logo_bytes(campaign: Campaign) -> bytes | None:
    ref = campaign.logo or (campaign.brand.image if campaign.brand else None)
    if not ref:
        return None
    ref = str(ref)
    key = None if ref.startswith(("http", "/")) else ref
    return storage.get_bytes(key, ref)


def _logo_file() -> Path | None:
    configured = get_settings().report_logo_path
    candidates = [Path(configured)] if configured else []
    candidates += [_ASSETS / "experientia-logo.png", _ASSETS / "experientia-logo.jpg"]
    return next((p for p in candidates if p.is_file()), None)


# --- drawing primitives -----------------------------------------------------------------


class Page:
    """Canvas wrapper with top-left coordinates, like the reference measurements."""

    def __init__(self, c: rl_canvas.Canvas, height: float):
        self.c = c
        self.h = height
        c.setPageSize((PAGE_W, height))

    def y(self, top: float) -> float:
        return self.h - top

    def rect(self, x, top, w, h, fill, radius=0.0):
        self.c.setFillColor(fill)
        if radius:
            self.c.roundRect(x, self.y(top + h), w, h, radius, fill=1, stroke=0)
        else:
            self.c.rect(x, self.y(top + h), w, h, fill=1, stroke=0)

    def hline(self, x0, x1, top, color=LINE, width=1.0):
        self.c.setStrokeColor(color)
        self.c.setLineWidth(width)
        self.c.line(x0, self.y(top), x1, self.y(top))

    def vline(self, x, top0, top1, color=LINE, width=1.0):
        self.c.setStrokeColor(color)
        self.c.setLineWidth(width)
        self.c.line(x, self.y(top0), x, self.y(top1))

    def text(self, x, baseline, s, font=REG, size=10, color=BODY, align="left", spacing=0.0):
        c = self.c
        c.setFillColor(color)
        if spacing:
            t = c.beginText()
            t.setFont(font, size)
            t.setCharSpace(spacing)
            w = c.stringWidth(s, font, size) + spacing * max(len(s) - 1, 0)
            sx = x - w if align == "right" else x - w / 2 if align == "center" else x
            t.setTextOrigin(sx, self.y(baseline))
            t.textOut(s)
            c.drawText(t)
            return
        c.setFont(font, size)
        if align == "right":
            c.drawRightString(x, self.y(baseline), s)
        elif align == "center":
            c.drawCentredString(x, self.y(baseline), s)
        else:
            c.drawString(x, self.y(baseline), s)

    def para(self, x, first_baseline, s, width, font=REG, size=10, leading=14, color=BODY,
             align="left", max_lines: int | None = None) -> float:
        """Wrapped text; returns the baseline of the last line."""
        lines = simpleSplit(s, font, size, width) or [""]
        if max_lines and len(lines) > max_lines:
            lines = lines[:max_lines]
            lines[-1] = _ellipsize(lines[-1] + " …", font, size, width)
        b = first_baseline
        for i, line in enumerate(lines):
            b = first_baseline + i * leading
            ax = x + width / 2 if align == "center" else x + width if align == "right" else x
            self.text(ax, b, line, font, size, color, align)
        return b

    def image(self, reader: ImageReader, x, top, w, h, radius=0.0):
        c = self.c
        if radius:
            c.saveState()
            p = c.beginPath()
            p.roundRect(x, self.y(top + h), w, h, radius)
            c.clipPath(p, stroke=0, fill=0)
            c.drawImage(reader, x, self.y(top + h), w, h)
            c.restoreState()
        else:
            c.drawImage(reader, x, self.y(top + h), w, h)

    def image_fit(self, reader: ImageReader, x, top, max_w, max_h, align="center") -> tuple[float, float]:
        iw, ih = reader.getSize()
        s = min(max_w / iw, max_h / ih)
        w, h = iw * s, ih * s
        ox = x + (max_w - w) / 2 if align == "center" else x
        self.c.drawImage(reader, ox, self.y(top + (max_h + h) / 2), w, h, mask="auto")
        return w, h

    def link(self, url, x, top, w, h):
        self.c.linkURL(url, (x, self.y(top + h), x + w, self.y(top)), relative=0)


def _ellipsize(s: str, font: str, size: float, width: float) -> str:
    from reportlab.pdfbase.pdfmetrics import stringWidth

    if stringWidth(s, font, size) <= width:
        return s
    while s and stringWidth(s + "…", font, size) > width:
        s = s[:-1]
    return s.rstrip() + "…"


def _draw_logo(p: Page, x: float, center_top: float, max_w: float = 150, max_h: float = 28) -> float:
    """Experientia logo, left-aligned, vertically centred on `center_top`. Returns width.

    The logo file (app/assets/experientia-logo.png) is used in one of two ways:
    - wide image (a full logo with the name in it): replaces the whole wordmark;
    - square-ish image (an icon): replaces the blue "e" tile, the name is still drawn.
    """
    s = max_h / 30
    tile = 22 * s
    icon = None
    path = _logo_file()
    if path:
        try:
            reader = ImageReader(str(path))
            iw, ih = reader.getSize()
            if iw / ih >= 1.6:
                w, _ = p.image_fit(reader, x, center_top - max_h / 2, max_w, max_h, align="left")
                return w
            icon = reader
        except Exception:  # noqa: BLE001
            icon = None
    if icon is not None:
        icon_h = 26 * s
        tile, _ = p.image_fit(icon, x, center_top - icon_h / 2, icon_h * 1.6, icon_h, align="left")
    else:
        # Drawn mark: blue tile with a white "e"
        p.rect(x, center_top - tile / 2, tile, tile, ACCENT, radius=5 * s)
        p.text(x + tile / 2, center_top + 5.6 * s, "e", BOLD, 17 * s, colors.white, align="center")
    name = get_settings().report_brand_name.lower()
    p.text(x + tile + 6 * s, center_top + 5.2 * s, name, BOLD, 15 * s, INK)
    return tile + 6 * s + p.c.stringWidth(name, BOLD, 15 * s)


def _map_reader(pins, w_pt, h_pt, *, zoom=None, bottom_inset_pt: float = 0) -> ImageReader:
    # Tile labels have a fixed pixel size: retina (512px) tiles can be drawn at 2 px/pt,
    # standard 256px tiles at ~1.35 px/pt so street names stay legible.
    px_per_pt = 2.0 if "{r}" in get_settings().report_map_tiles else 1.35
    w_px, h_px = int(w_pt * px_per_pt), int(h_pt * px_per_pt)
    img = report_data.render_map(
        pins, w_px, h_px, pin_rgb=ACCENT_RGB, zoom=zoom, bottom_inset=int(bottom_inset_pt * px_per_pt)
    )
    return _pil_reader(img or report_data.map_placeholder(w_px, h_px))


# --- pages ------------------------------------------------------------------------------


def _draw_cover(c, campaign: Campaign, tasks: list[Task]) -> None:
    p = Page(c, A4_H)
    settings = get_settings()
    right = PAGE_W - MARGIN
    total = len(tasks)
    verified = sum(1 for t in tasks if _is_completed(t))
    pct = f"{round(verified / total * 100)}%" if total else "0%"
    service = normalize_service_type(campaign.serviceType) or "—"
    generated = datetime.now(report_data.report_tz())

    # Header
    _draw_logo(p, MARGIN, 46)
    p.text(right, 48, f"Report generated on {_short_date(generated)}", REG, 7.5, MUTED, "right")
    p.hline(MARGIN, right, 74, ACCENT, 1.2)

    # Brand logo
    title_top = 268.0
    logo = _brand_logo_bytes(campaign)
    if logo:
        try:
            reader = ImageReader(io.BytesIO(logo))
            p.image_fit(reader, PAGE_W / 2 - 80, 168, 160, 64)
        except Exception:  # noqa: BLE001
            title_top = 210.0
    else:
        title_top = 210.0

    # Title (up to 3 lines, shrinking for long names)
    name = campaign.name or "Campaign report"
    for size in (38, 32, 26, 22):
        lines = simpleSplit(name, BOLD, size, right - MARGIN)
        if len(lines) <= 2 or size == 22:
            break
    leading = size * 1.3
    for i, line in enumerate(lines[:3]):
        p.text(PAGE_W / 2, title_top + size + i * leading, line, BOLD, size, INK, "center")

    # Map card with every captured location
    map_top, map_h = 392.0, 340.0
    pins = [xy for xy in (_task_coords(t, campaign) for t in tasks) if xy[0] is not None]
    if not pins and campaign.latitude is not None and campaign.longitude is not None:
        pins = [(float(campaign.latitude), float(campaign.longitude))]
    # the stats card covers the bottom ~100pt of the map, so keep pins above it
    reader = _map_reader(
        pins, right - MARGIN, map_h, zoom=15 if len(pins) <= 1 else None, bottom_inset_pt=104
    )
    p.image(reader, MARGIN, map_top, right - MARGIN, map_h, radius=12)

    # Stats card over the bottom of the map
    card_x, card_top, card_w, card_h = 62.0, 636.0, right - MARGIN - 28, 82.0
    c.saveState()
    c.setFillColor(colors.Color(0, 0, 0, alpha=0.06))
    c.roundRect(card_x, p.y(card_top + card_h) - 2, card_w, card_h, 10, fill=1, stroke=0)
    c.restoreState()
    p.rect(card_x, card_top, card_w, card_h, colors.white, radius=10)
    col = card_w / 4
    for i in range(1, 4):
        p.vline(card_x + col * i, card_top + 14, card_top + card_h - 14)
    # Service type (wraps like the reference)
    sl = simpleSplit(service, BOLD, 17, col - 24)[:2]
    for i, line in enumerate(sl):
        p.text(card_x + 14, card_top + 30 + i * 21 - (10 if len(sl) == 1 else 0), line, BOLD, 17, INK)
    p.text(card_x + col / 2, card_top + 70, "Service Type", SEMI, 7.5, ACCENT, "center")
    for i, (value, label) in enumerate(((str(total), "Locations"), (str(verified), "Verified"), (pct, "Completion")), 1):
        cx = card_x + col * i + col / 2
        p.text(cx, card_top + 34, value, BOLD, 18, INK, "center")
        p.text(cx, card_top + 48, label, SEMI, 7.5, ACCENT, "center")

    # Footer
    p.hline(MARGIN, right, 806)
    p.text(MARGIN, 828, settings.report_brand_name, REG, 7.5, MUTED)
    if settings.report_website:
        p.text(right, 828, settings.report_website, REG, 7.5, MUTED, "right")


def _draw_task_page(
    c,
    campaign: Campaign,
    task: Task,
    page_no: int,
    page_count: int,
    addresses: report_data.AddressResolver,
) -> None:
    meta = task.metadata_ or {}
    service = normalize_service_type(campaign.serviceType) or ""
    lat, lng = _task_coords(task, campaign)

    address = (meta.get("location") or {}).get("address")
    if not address and lat is not None:
        address = addresses.lookup(task.id, lat, lng)
    if not address:
        address = (
            f"{lat:.6f}, {lng:.6f}" if lat is not None else (campaign.address or "Location not recorded")
        )

    # Right column geometry decides the page height
    rx, rw = 311.0, 252.0
    inner_x, inner_w = rx + 18, rw - 36
    addr_lines = simpleSplit(address, REG, 10, inner_w)
    if len(addr_lines) > 7:  # very long addresses: keep 7 lines, end with an ellipsis
        addr_lines = addr_lines[:7]
        addr_lines[-1] = _ellipsize(addr_lines[-1] + " …", REG, 10, inner_w)
    card_top = 168.0
    addr_first = card_top + 47
    map_top = addr_first + (len(addr_lines) - 1) * 17 + 34
    map_h = 178.0
    card_bottom = map_top + map_h + 18
    btn_top = card_bottom + 21
    extras = _extra_lines(meta)
    extras_top = btn_top + 28 + 38
    content_bottom = (extras_top + 18 + 14 * len(extras)) if extras else btn_top + 28
    height = max(TASK_PAGE_H, content_bottom + 22)

    p = Page(c, height)

    # Chrome + header
    p.rect(0, 0, PAGE_W, 3.5, ACCENT)
    logo_w = _draw_logo(p, MARGIN, 37)
    page_label = f"{page_no}/{page_count}"
    p.text(563, 41, page_label, REG, 10, MUTED, "right")
    sx = 563 - c.stringWidth(page_label, REG, 10) - 12
    if service:
        p.text(sx, 41, service, REG, 10, MUTED, "right")
        sx -= c.stringWidth(service, REG, 10) + 10
    title_room = sx - (MARGIN + logo_w + 24)
    p.text(sx, 41, _ellipsize(campaign.name or "", SEMI, 11, title_room), SEMI, 11, INK, "right")
    p.hline(0, PAGE_W, 70)
    p.vline(287, 70, height)

    # Left: photos
    _draw_photos(p, task, service, lat, lng, left=32, top=94, width=231, bottom=height - 22)

    # Right: completion + reference
    if _is_completed(task):
        label, value, vcolor = "Completed", _short_date(report_data.to_local(task.completedAt)), INK
    else:
        st = _status(task)
        label = "Status"
        value, vcolor = ("Rejected", DANGER) if st == TaskStatus.REJECTED.value else ("Pending", WARN)
    p.text(rx, 103, label, SEMI, 8.5, MUTED)
    p.text(rx, 126, value, BOLD, 16, vcolor)
    p.text(rx + rw, 103, "Reference", SEMI, 8.5, MUTED, "right")
    p.text(rx + rw, 122, _reference_id(task), BOLD, 12, INK, "right")
    p.hline(rx, rx + rw, 147)

    # Location card
    p.rect(rx, card_top, rw, card_bottom - card_top, CARD, radius=10)
    p.text(inner_x, card_top + 25, "Location", SEMI, 8.5, MUTED)
    for i, line in enumerate(addr_lines):
        p.text(inner_x, addr_first + i * 17, line, REG, 10, BODY)
    if lat is not None:
        p.image(_map_reader([(lat, lng)], inner_w, map_h, zoom=16), inner_x, map_top, inner_w, map_h, radius=8)
    else:
        p.rect(inner_x, map_top, inner_w, map_h, LINE, radius=8)
        p.text(inner_x + inner_w / 2, map_top + map_h / 2, "No GPS for this task", REG, 9, SUBTLE, "center")

    # Google Maps button
    p.rect(rx, btn_top, rw, 28, ACCENT, radius=4)
    p.text(rx + rw / 2, btn_top + 17.5, "Open in Google Maps", SEMI, 10, colors.white, "center")
    if lat is not None:
        p.link(f"https://www.google.com/maps/search/?api=1&query={lat},{lng}", rx, btn_top, rw, 28)
    # Task details (driver / gym) when present
    if extras:
        p.hline(rx, rx + rw, btn_top + 28 + 16)
        p.text(rx, extras_top, "DETAILS", SEMI, 8.5, SUBTLE, spacing=0.4)
        for i, (k, v) in enumerate(extras):
            b = extras_top + 18 + i * 14
            p.text(rx, b, k, REG, 9, MUTED)
            p.text(rx + 70, b, _ellipsize(v, REG, 9, rw - 70), REG, 9, BODY)


def _extra_lines(meta: dict) -> list[tuple[str, str]]:
    out = []
    driver = meta.get("driver") or {}
    gym = meta.get("gym") or {}
    for label, value in (
        ("Driver", driver.get("name")),
        ("Phone", driver.get("phone")),
        ("Vehicle", driver.get("vehicleNumber")),
        ("Gym", gym.get("name")),
        ("Gym location", gym.get("location")),
    ):
        if value:
            out.append((label, str(value)))
    return out


def _draw_photos(
    p: Page, task: Task, service: str, task_lat, task_lng, *, left, top, width, bottom
) -> None:
    photos = _task_photos(task)
    caption_h = 34.0  # caption line + lat/lon line
    gap = 12.0
    n = max(1, len(photos))
    slot_h = (bottom - top - n * caption_h - (n - 1) * gap) / n
    for i in range(n):
        y = top + i * (slot_h + caption_h + gap)
        data, slot, lat, lng = photos[i] if photos else (None, None, None, None)
        if lat is None or lng is None:  # photo without its own GPS: use the task's location
            lat, lng = task_lat, task_lng
        reader = _cover_crop(data, width, slot_h) if data else None
        if reader:
            p.image(reader, left, y, width, slot_h, radius=8)
        else:
            p.rect(left, y, width, slot_h, CARD, radius=8)
            p.text(left + width / 2, y + slot_h / 2, "Photo not available" if photos else "No photo yet",
                   REG, 9, MUTED, "center")
        caption = service if n == 1 or not slot else f"{service} · {slot_label(slot)}" if service else slot_label(slot)
        p.text(left + width / 2, y + slot_h + 16, caption, REG, 8.5, SUBTLE, "center")
        if lat is not None and lng is not None:
            p.text(left + width / 2, y + slot_h + 28, f"Lat {lat:.6f}, Lon {lng:.6f}", REG, 8, MUTED, "center")


def _draw_thank_you(c, campaign: Campaign) -> None:
    p = Page(c, A4_H)
    s = get_settings()
    right = PAGE_W - MARGIN
    p.rect(0, 0, PAGE_W, 6, ACCENT)
    p.rect(0, A4_H - 6, PAGE_W, 6, ACCENT)

    p.text(PAGE_W / 2, 152, "Thank You", BOLD, 50, INK, "center")
    p.text(PAGE_W / 2, 188, "This report was prepared for", REG, 11, SUBTLE, "center")
    p.para(MARGIN, 226, campaign.name or "", right - MARGIN, BOLD, 20, 26, INK, "center", max_lines=2)

    _draw_illustration(p, MARGIN, 262, right - MARGIN, 300)

    p.text(MARGIN, 652, "Powered By", SEMI, 8.5, MUTED)
    _draw_logo(p, MARGIN, 682, max_w=160, max_h=30)
    p.para(MARGIN, 716, s.report_tagline, 210, REG, 9, 14, SUBTLE, max_lines=3)

    contacts = [v for v in (s.report_website, s.report_email, s.report_phone) if v]
    if contacts:
        p.text(right, 652, "Get in Touch", SEMI, 8.5, MUTED, "right")
        for i, value in enumerate(contacts):
            b = 678 + i * 18
            is_site = value == s.report_website
            p.text(right, b, value, BOLD if is_site else REG, 10 if is_site else 9.5,
                   ACCENT if is_site else BODY, "right")
            w = c.stringWidth(value, BOLD if is_site else REG, 10 if is_site else 9.5)
            if is_site:
                url = value if value.startswith("http") else f"https://{value}"
                p.link(url, right - w, b - 10, w, 13)
            elif value == s.report_email:
                p.link(f"mailto:{value}", right - w, b - 10, w, 13)


def _draw_illustration(p: Page, x: float, top: float, w: float, h: float) -> None:
    """Simple flat street scene: skyline, billboard, bus shelter with an ad panel, trees."""
    c = p.c
    p.rect(x, top, w, h, CARD, radius=14)
    c.saveState()
    clip = c.beginPath()
    clip.roundRect(x, p.y(top + h), w, h, 14)
    c.clipPath(clip, stroke=0, fill=0)

    ground = top + h * 0.78
    sky_tone = colors.HexColor("#E2E8F0")
    # skyline
    bx = x
    for bw, bh in ((46, 70), (34, 110), (58, 84), (40, 130), (64, 96), (36, 120), (52, 76),
                   (44, 104), (60, 88), (38, 118), (56, 72)):
        p.rect(bx, ground - bh, bw - 4, bh, sky_tone)
        bx += bw
        if bx > x + w:
            break
    # road
    p.rect(x, ground, w, h - (ground - top), colors.HexColor("#CBD5E1"))
    for i in range(10):
        p.rect(x + 14 + i * 52, ground + h * 0.12, 28, 3, colors.white)
    p.rect(x, ground - 4, w, 6, colors.HexColor("#94A3B8"))

    # billboard
    pole_x = x + w * 0.22
    p.rect(pole_x, ground - 150, 7, 150, INK)
    bb_x, bb_top, bb_w, bb_h = pole_x - 70, ground - 210, 150, 72
    p.rect(bb_x - 5, bb_top - 5, bb_w + 10, bb_h + 10, INK, radius=3)
    p.rect(bb_x, bb_top, bb_w, bb_h, ACCENT, radius=2)
    p.rect(bb_x + 14, bb_top + 18, 70, 9, colors.white, radius=2)
    p.rect(bb_x + 14, bb_top + 34, 48, 6, colors.HexColor("#BFDBFE"), radius=2)
    p.rect(bb_x + 14, bb_top + 46, 58, 6, colors.HexColor("#BFDBFE"), radius=2)
    c.setFillColor(colors.white)
    c.circle(bb_x + bb_w - 34, p.y(bb_top + 36), 18, fill=1, stroke=0)
    p.rect(bb_x + 20, ground - 138, bb_w - 40, 4, INK)

    # bus shelter
    sh_x, sh_w = x + w * 0.52, 150
    p.rect(sh_x - 8, ground - 104, sh_w + 16, 10, INK, radius=2)
    p.rect(sh_x, ground - 94, 5, 94, INK)
    p.rect(sh_x + sh_w - 5, ground - 94, 5, 94, INK)
    p.rect(sh_x + 5, ground - 94, sh_w - 10, 94, colors.Color(0.58, 0.64, 0.72, alpha=0.18))
    p.rect(sh_x + 22, ground - 34, 70, 6, INK)
    p.rect(sh_x + sh_w - 44, ground - 84, 34, 74, INK, radius=2)
    p.rect(sh_x + sh_w - 41, ground - 81, 28, 68, ACCENT, radius=1)
    p.rect(sh_x + sh_w - 36, ground - 70, 18, 5, colors.white, radius=1)

    # trees
    for tx, r in ((x + w * 0.40, 20), (x + w * 0.88, 24)):
        p.rect(tx - 2.5, ground - 44, 5, 44, colors.HexColor("#475569"))
        c.setFillColor(colors.HexColor("#93C5FD"))
        c.circle(tx, p.y(ground - 44 - r * 0.8), r, fill=1, stroke=0)
    c.restoreState()


# --- documents --------------------------------------------------------------------------


def _ordered_tasks(tasks: list[Task]) -> list[Task]:
    return sorted(
        tasks,
        key=lambda t: ((t.metadata_ or {}).get("sequenceNumber") or 10**9, t.createdAt, str(t.id)),
    )


def _write_pdf(
    campaign: Campaign,
    tasks: list[Task],
    path: Path,
    *,
    addresses: report_data.AddressResolver,
    cover_tasks: list[Task] | None = None,
    include_cover: bool = True,
    include_thank_you: bool = True,
    on_task_done: Callable[[int], None] | None = None,
) -> None:
    c = rl_canvas.Canvas(str(path), pagesize=A4, pageCompression=1)
    brand = get_settings().report_brand_name
    c.setTitle(f"{campaign.name} — Campaign Report")
    c.setAuthor(brand)
    c.setCreator(brand)
    page_count = int(include_cover) + len(tasks) + int(include_thank_you)
    page_no = 0
    if include_cover:
        _draw_cover(c, campaign, cover_tasks if cover_tasks is not None else tasks)
        c.showPage()
        page_no += 1
    for i, task in enumerate(tasks):
        page_no += 1
        _draw_task_page(c, campaign, task, page_no, page_count, addresses)
        c.showPage()
        if on_task_done:
            on_task_done(i + 1)
    if include_thank_you:
        _draw_thank_you(c, campaign)
        c.showPage()
    c.save()


def build_campaign_pdf(
    campaign: Campaign, tasks: list[Task], *, resolved_addresses: dict | None = None
) -> bytes:
    """In-memory single PDF (small campaigns / sync endpoint)."""
    import tempfile

    addresses = report_data.AddressResolver()
    with tempfile.NamedTemporaryFile(suffix=".pdf", delete=False) as fh:
        path = Path(fh.name)
    try:
        _write_pdf(campaign, _ordered_tasks(tasks), path, addresses=addresses)
        return path.read_bytes()
    finally:
        path.unlink(missing_ok=True)
        if resolved_addresses is not None:
            resolved_addresses.update(addresses.resolved)


def build_campaign_export(
    campaign: Campaign,
    tasks: list[Task],
    *,
    out_dir: Path,
    stem: str,
    on_progress: Callable[[int, int], None] | None = None,
    resolved_addresses: dict | None = None,
) -> tuple[str, str, str]:
    """
    Build the export on disk. Returns (file_path, download_filename, content_type).
    Large campaigns → ZIP of chunked PDFs so generation stays bounded. Addresses looked
    up along the way are added to `resolved_addresses` (task id → address) if given.
    """
    ordered = _ordered_tasks(tasks)
    total = len(ordered)
    out_dir.mkdir(parents=True, exist_ok=True)
    addresses = report_data.AddressResolver()

    try:
        if total < ZIP_THRESHOLD:
            pdf_path = out_dir / f"{stem}.pdf"

            def bump(n: int) -> None:
                if on_progress:
                    on_progress(n, total)

            _write_pdf(campaign, ordered, pdf_path, addresses=addresses, on_task_done=bump)
            if on_progress:
                on_progress(total, total)
            return str(pdf_path), f"experientia-{stem}.pdf", "application/pdf"

        zip_path = out_dir / f"{stem}.zip"
        part = 0
        with zipfile.ZipFile(zip_path, "w", compression=zipfile.ZIP_DEFLATED) as zf:
            for start in range(0, total, CHUNK_SIZE):
                part += 1
                chunk = ordered[start : start + CHUNK_SIZE]
                part_name = f"{stem}-part-{part:03d}-tasks-{start + 1}-{start + len(chunk)}.pdf"
                part_path = out_dir / part_name

                def bump(n: int, base: int = start) -> None:
                    if on_progress:
                        on_progress(base + n, total)

                _write_pdf(
                    campaign,
                    chunk,
                    part_path,
                    addresses=addresses,
                    cover_tasks=ordered,
                    include_cover=(start == 0),
                    include_thank_you=(start + CHUNK_SIZE >= total),
                    on_task_done=bump,
                )
                zf.write(part_path, arcname=part_name)
                part_path.unlink(missing_ok=True)
                if on_progress:
                    on_progress(start + len(chunk), total)

            zf.writestr(
                "README.txt",
                f"{get_settings().report_brand_name} campaign report\n"
                f"Campaign: {campaign.name}\n"
                f"Tasks: {total}\n"
                f"Parts: {part} (up to {CHUNK_SIZE} tasks each)\n"
                f"Generated: {datetime.utcnow().strftime('%Y-%m-%d %H:%M UTC')}\n"
                f"\nPart 1 has the cover and campaign map; the last part ends with the "
                f"thank-you page. Open each PDF part separately.\n",
            )
        return str(zip_path), f"experientia-{stem}.zip", "application/zip"
    finally:
        if resolved_addresses is not None:
            resolved_addresses.update(addresses.resolved)


def build_task_pdf(task: Task, campaign: Campaign, *, resolved_addresses: dict | None = None) -> bytes:
    """Single-task export: cover + task page + thank-you page."""
    return build_campaign_pdf(campaign, [task], resolved_addresses=resolved_addresses)
