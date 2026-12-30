import io
import re

from openpyxl import Workbook
from openpyxl.drawing.image import Image as XlImage
from openpyxl.styles import Alignment, Font, PatternFill
from openpyxl.utils import get_column_letter


HEADER_FILL = PatternFill("solid", fgColor="DCE6F5")


def svg_to_png(svg: str, scale: float = 2.0) -> bytes:
    import cairosvg

    return cairosvg.svg2png(bytestring=svg.encode("utf-8"), scale=scale)


def safe_name(name: str) -> str:
    return re.sub(r"[^\w.\- ]+", "_", name, flags=re.UNICODE).strip() or "setup"


def _sheet_title(name: str, used: set[str]) -> str:
    base = re.sub(r"[\[\]:*?/\\]", "_", name)[:25] or "Setup"
    title, n = base, 2
    while title.lower() in used:
        title = f"{base[:22]}_{n}"
        n += 1
    used.add(title.lower())
    return title


def _write_table(ws, headers, rows):
    ws.append(headers)
    for cell in ws[1]:
        cell.font = Font(bold=True)
        cell.fill = HEADER_FILL
    for row in rows:
        ws.append(row)
    for i, header in enumerate(headers, start=1):
        width = max([len(str(header))] + [len(str(r[i - 1] or "")) for r in rows]) + 2
        ws.column_dimensions[get_column_letter(i)].width = min(max(width, 10), 60)
    for row in ws.iter_rows(min_row=2):
        for cell in row:
            cell.alignment = Alignment(vertical="top", wrap_text=True)
    ws.freeze_panes = "A2"


def _power_label(d):
    src = getattr(d, "power_from", "") or ""
    return "Wall outlet" if src == "__outlet__" else src


def location_png(map_bytes: bytes, setup) -> bytes:
    """The office map with a marker where the setup stands."""
    from PIL import Image, ImageDraw, ImageFont

    img = Image.open(io.BytesIO(map_bytes)).convert("RGB")
    w, h = img.size
    r = max(10, round(min(w, h) * 0.025))
    cx, cy = setup.map_x * w, setup.map_y * h
    draw = ImageDraw.Draw(img)
    draw.ellipse([cx - r * 1.8, cy - r * 1.8, cx + r * 1.8, cy + r * 1.8], outline=(220, 38, 38), width=max(3, r // 4))
    draw.ellipse([cx - r, cy - r, cx + r, cy + r], fill=(220, 38, 38), outline=(255, 255, 255), width=max(2, r // 5))
    try:
        font = ImageFont.load_default(size=max(14, r * 2))
    except TypeError:
        font = ImageFont.load_default()
    label = setup.name
    box = draw.textbbox((0, 0), label, font=font)
    tw, th = box[2] - box[0], box[3] - box[1]
    tx = min(max(4, cx - tw / 2), max(4, w - tw - 8))
    ty = cy + r * 2.2 if cy + r * 2.2 + th + 8 < h else cy - r * 2.2 - th - 8
    draw.rectangle([tx - 4, ty - 4, tx + tw + 4, ty + th + 4], fill=(255, 255, 255), outline=(220, 38, 38))
    draw.text((tx - box[0], ty - box[1]), label, fill=(17, 17, 17), font=font)
    out = io.BytesIO()
    img.save(out, "PNG")
    return out.getvalue()




ROW_PX = 20
MAX_IMG_W = 1100


def _stamp(dt):
    return dt.strftime("%Y-%m-%d %H:%M") if dt else None


def _place_image(ws, png: bytes, row: int, title: str) -> int:
    """Put a titled picture at column A, scaled to a sane width; returns the next free row."""
    ws.cell(row=row, column=1, value=title).font = Font(bold=True, size=12)
    img = XlImage(io.BytesIO(png))
    if img.width > MAX_IMG_W:
        img.height = round(img.height * MAX_IMG_W / img.width)
        img.width = MAX_IMG_W
    ws.add_image(img, f"A{row + 1}")
    return row + 2 + -(-img.height // ROW_PX) + 1


def _setup_sheet(ws, setup, schema_svg: str | None, office_map: bytes | None):
    for col, width in zip("ABCDE", (18, 40, 24, 24, 40)):
        ws.column_dimensions[col].width = width
    ws["A1"] = setup.name
    ws["A1"].font = Font(bold=True, size=16)
    info = [
        ("ID", setup.id),
        ("Description", setup.description),
        ("Criticality", {2: "2 · Minor", 3: "3 · Medium", 4: "4 · High"}.get(setup.criticality, setup.criticality)),
        ("Chamber", "Yes" if setup.chamber else "No"),
        ("Chambers", setup.chamber_count),
        ("Outlets used", setup.outlets_used),
        ("Tags", ", ".join(setup.tags or [])),
        ("In use by", setup.used_by or "Free"),
        ("In use until", setup.used_until or None),
        ("Usage note", setup.usage_note or None),
        ("Updated", _stamp(setup.updated_at)),
    ]
    row = 3
    for key, value in info:
        ws.cell(row=row, column=1, value=key).font = Font(bold=True)
        cell = ws.cell(row=row, column=2, value=value)
        cell.alignment = Alignment(wrap_text=True, vertical="top", horizontal="left")
        row += 1

    row += 1
    ws.cell(row=row, column=1, value="Devices").font = Font(bold=True, size=12)
    row += 1
    for col, head in enumerate(("Type", "Device", "Location", "Powered from", "Notes"), start=1):
        cell = ws.cell(row=row, column=col, value=head)
        cell.font = Font(bold=True)
        cell.fill = HEADER_FILL
    for d in setup.devices:
        row += 1
        for col, value in enumerate((d.type, d.name, d.location, _power_label(d), d.notes), start=1):
            ws.cell(row=row, column=col, value=value).alignment = Alignment(wrap_text=True, vertical="top")
    if not setup.devices:
        ws.cell(row=row + 1, column=1, value="No devices")
        row += 1

    row += 2
    if schema_svg:
        row = _place_image(ws, svg_to_png(schema_svg, scale=1.0), row, "Schema")
    if office_map and setup.map_x is not None and setup.map_y is not None:
        _place_image(ws, location_png(office_map, setup), row, "Location")
    else:
        ws.cell(row=row, column=1, value="Location").font = Font(bold=True, size=12)
        ws.cell(row=row + 1, column=1, value="Not placed on the office map" if office_map else "No office map uploaded")


def build_workbook(setups, schemas: dict, office_map: bytes | None) -> bytes:
    """One sheet per setup (description, devices, schema, location); several setups also get a Summary sheet."""
    wb = Workbook()
    wb.remove(wb.active)
    used = {"summary"}
    summary = wb.create_sheet("Summary") if len(setups) > 1 else None
    titles = {}
    for s in setups:
        titles[s.id] = _sheet_title(s.name, used)
        _setup_sheet(wb.create_sheet(titles[s.id]), s, schemas.get(s.id), office_map)
    if summary:
        headers = ["ID", "Name", "Criticality", "Chamber", "Outlets used", "Tags", "In use by", "In use until", "Devices"]
        rows = [
            [s.id, s.name, s.criticality, "Yes" if s.chamber else "No", s.outlets_used, ", ".join(s.tags or []),
             s.used_by or "Free", s.used_until or None, len(s.devices)]
            for s in setups
        ]
        _write_table(summary, headers, rows)
        for n, s in enumerate(setups, start=2):
            cell = summary.cell(row=n, column=2)
            cell.hyperlink = f"#'{titles[s.id]}'!A1"
            cell.font = Font(color="0563C1", underline="single")
    out = io.BytesIO()
    wb.save(out)
    return out.getvalue()
