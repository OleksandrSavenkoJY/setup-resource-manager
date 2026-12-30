import io
import os
import zipfile

from fastapi import FastAPI, Depends, HTTPException, Query, Request, Response
from fastapi.middleware.cors import CORSMiddleware
from sqlalchemy import func, inspect, text
from sqlalchemy.orm import Session, selectinload
from . import secrets_box
from .database import Base, SessionLocal, engine, get_db
from . import models, schemas, crud, auth, aps, trash
from .auth import get_current_user, require_admin
from .prompt import generate_prompt
from .netdiagram import build_network_svg
from .diagram import BOX_H, BOX_W, ICON_LABELS, LAYOUT_VERSION, _prepare, build_drawio, build_svg, icon_catalog, icon_kind
from . import export as exporter

Base.metadata.create_all(bind=engine)

# create_all does not add columns to existing tables.
with engine.begin() as _conn:
    _cols = {c["name"] for c in inspect(_conn).get_columns("setups")}
    if "chamber_count" not in _cols:
        _conn.execute(text("ALTER TABLE setups ADD COLUMN chamber_count INTEGER NOT NULL DEFAULT 0"))
        _conn.execute(text("UPDATE setups SET chamber_count = 1 WHERE chamber"))
    if "criticality" not in _cols:
        _conn.execute(text("ALTER TABLE setups ADD COLUMN criticality INTEGER NOT NULL DEFAULT 3"))
    for _col, _ddl in (
        ("tags", "JSON NOT NULL DEFAULT '[]'"),
        ("used_by", "VARCHAR(100) NOT NULL DEFAULT ''"),
        ("used_until", "VARCHAR(10) NOT NULL DEFAULT ''"),
        ("usage_note", "VARCHAR(255) NOT NULL DEFAULT ''"),
    ):
        if _col not in _cols:
            _conn.execute(text(f"ALTER TABLE setups ADD COLUMN {_col} {_ddl}"))
    # The scale is 2-4 (levels 1 and 5 were removed).
    _conn.execute(text("UPDATE setups SET criticality = 2 WHERE criticality < 2"))
    _conn.execute(text("UPDATE setups SET criticality = 4 WHERE criticality > 4"))

with engine.begin() as _conn:
    _diagram_cols = {c["name"] for c in inspect(_conn).get_columns("setup_diagrams")}
    if "positions" not in _diagram_cols:
        _conn.execute(text("ALTER TABLE setup_diagrams ADD COLUMN positions JSON NOT NULL DEFAULT '{}'"))
    if "layout" not in _diagram_cols:
        _conn.execute(text("ALTER TABLE setup_diagrams ADD COLUMN layout JSON"))
    if "icon" not in {c["name"] for c in inspect(_conn).get_columns("device_types")}:
        _conn.execute(text("ALTER TABLE device_types ADD COLUMN icon VARCHAR(30) NOT NULL DEFAULT ''"))
    _setup_cols = {c["name"] for c in inspect(_conn).get_columns("setups")}
    for _col in ("map_x", "map_y"):
        if _col not in _setup_cols:
            _conn.execute(text(f"ALTER TABLE setups ADD COLUMN {_col} DOUBLE PRECISION"))
    if "radio_mode" not in {c["name"] for c in inspect(_conn).get_columns("connections")}:
        _conn.execute(text("ALTER TABLE connections ADD COLUMN radio_mode VARCHAR(10) NOT NULL DEFAULT ''"))
    if "powers" not in {c["name"] for c in inspect(_conn).get_columns("connections")}:
        _conn.execute(text("ALTER TABLE connections ADD COLUMN powers VARCHAR(4) NOT NULL DEFAULT ''"))
    if "power_from" not in {c["name"] for c in inspect(_conn).get_columns("devices")}:
        _conn.execute(text("ALTER TABLE devices ADD COLUMN power_from VARCHAR(255) NOT NULL DEFAULT ''"))

    if "pfa_ip" not in {c["name"] for c in inspect(_conn).get_columns("devices")}:
        _conn.execute(text("ALTER TABLE devices ADD COLUMN pfa_ip VARCHAR(64) NOT NULL DEFAULT ''"))

# The removed "power only" cable option must not break reading setups that used it.
with engine.begin() as _conn:
    _conn.execute(text("UPDATE connections SET powers = 'from' WHERE powers = 'pfrom'"))
    _conn.execute(text("UPDATE connections SET powers = 'to' WHERE powers = 'pto'"))

if engine.dialect.name == "postgresql":
    with engine.begin() as _conn:
        _conn.execute(text("ALTER TABLE access_points ALTER COLUMN automation TYPE VARCHAR(20)"))
        # Encrypted values are longer than the old 255-character column allows.
        _conn.execute(text("ALTER TABLE access_points ALTER COLUMN password TYPE TEXT"))

# Encrypt passwords that were stored as plain text before APP_SECRET_KEY was configured.
with engine.begin() as _conn:
    for _id, _pw in _conn.execute(text("SELECT id, password FROM access_points")).all():
        if _pw and not _pw.startswith(secrets_box.PREFIX) and secrets_box.encrypt(_pw) != _pw:
            _conn.execute(text("UPDATE access_points SET password = :p WHERE id = :i"), {"p": secrets_box.encrypt(_pw), "i": _id})

DEFAULT_DEVICE_TYPES = ["PC", "Laptop", "Monitor", "UPS", "Board", "Chip", "Raspberry Pi", "Relay", "Antenna", "Attenuator", "3rd party AP"]

DEFAULT_INTERFACES = ["Ethernet", "USB", "HDMI", "DisplayPort", "Power", "UART", "SPI", "I2C", "Serial", "CAN", "GPIO", "Wi-Fi", "BLE", "Bluetooth", "Matter", "Thread", "Zigbee", "Other"]

with SessionLocal() as _db:
    auth.ensure_guest(_db)
    # Defaults are seeded only into empty tables so admin deletions persist across restarts.
    if not _db.query(models.InterfaceType).first():
        _used = {p for c in _db.query(models.Connection).all() for p in (c.from_port, c.to_port) if p}
        for _name in DEFAULT_INTERFACES + sorted(_used - set(DEFAULT_INTERFACES)):
            _db.add(models.InterfaceType(name=_name))
    # Existing databases only know Wi-Fi as a radio interface: add the other common ones once.
    _names = {i.name.lower() for i in _db.query(models.InterfaceType).all()}
    if "wi-fi" in _names and not _names & {"ble", "bluetooth", "matter", "thread", "zigbee"}:
        for _name in ("BLE", "Bluetooth", "Matter", "Thread", "Zigbee"):
            _db.add(models.InterfaceType(name=_name))
    if not _db.query(models.DeviceType).first():
        for _name in DEFAULT_DEVICE_TYPES:
            _db.add(models.DeviceType(name=_name))
    _db.flush()
    if not any(__import__("re").match(r"^3[\s-]*rd[\s-]*party[\s-]*(ap|access point|router)s?$", t.name.strip(), __import__("re").I) for t in _db.query(models.DeviceType).all()):
        _db.add(models.DeviceType(name="3rd party AP"))
    # Legacy lowercase types from the old hard-coded list map to the new ones.
    for _old, _new in {"computer": "PC", "laptop": "Laptop", "monitor": "Monitor", "ups": "UPS"}.items():
        _db.query(models.Device).filter(models.Device.type == _old).update({"type": _new})
    _db.commit()

app = FastAPI(title="Setup Resource Manager API")

# The browser only talks to the frontend /api proxy; keep direct CORS narrow.
app.add_middleware(
    CORSMiddleware,
    allow_origins=os.getenv("CORS_ORIGINS", "http://localhost:3000").split(","),
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)

app.include_router(auth.router)
app.include_router(aps.router)
app.include_router(trash.router)


@app.get("/health")
def health():
    return {"status": "ok"}


@app.post("/setups", response_model=schemas.SetupRead, dependencies=[Depends(require_admin)])
def create_setup(setup_in: schemas.SetupCreate, db: Session = Depends(get_db)):
    return crud.create_setup(db, setup_in)


@app.get("/setups", response_model=list[schemas.SetupRead], dependencies=[Depends(get_current_user)])
def list_setups(db: Session = Depends(get_db)):
    return (
        db.query(models.Setup)
        .options(selectinload(models.Setup.devices), selectinload(models.Setup.connections), selectinload(models.Setup.access_points))
        .order_by(models.Setup.id.desc())
        .all()
    )


@app.get("/setups/{setup_id}", response_model=schemas.SetupRead, dependencies=[Depends(get_current_user)])
def get_setup(setup_id: int, db: Session = Depends(get_db)):
    setup = (
        db.query(models.Setup)
        .options(selectinload(models.Setup.devices), selectinload(models.Setup.connections), selectinload(models.Setup.access_points))
        .filter(models.Setup.id == setup_id)
        .first()
    )
    if not setup:
        raise HTTPException(status_code=404, detail="Setup not found")
    return setup


@app.put("/setups/{setup_id}", response_model=schemas.SetupRead, dependencies=[Depends(require_admin)])
def update_setup(setup_id: int, setup_in: schemas.SetupUpdate, db: Session = Depends(get_db)):
    setup = crud.update_setup(db, setup_id, setup_in)
    if not setup:
        raise HTTPException(status_code=404, detail="Setup not found")
    return get_setup(setup_id, db)


@app.delete("/setups/{setup_id}")
def delete_setup(setup_id: int, db: Session = Depends(get_db), user: models.User = Depends(require_admin)):
    """Moves the setup to the trash (see trash.py); it can be restored for TRASH_DAYS days."""
    entry = trash.move_to_trash(db, setup_id, user)
    if not entry:
        raise HTTPException(status_code=404, detail="Setup not found")
    return {"deleted": True, "id": setup_id, "trash_id": entry.id}


@app.put("/setups/{setup_id}/usage", response_model=schemas.SetupRead, dependencies=[Depends(require_admin)])
def set_usage(setup_id: int, body: schemas.UsageUpdate, db: Session = Depends(get_db)):
    setup = db.get(models.Setup, setup_id)
    if not setup:
        raise HTTPException(status_code=404, detail="Setup not found")
    setup.used_by, setup.used_until, setup.usage_note = body.used_by, body.used_until, body.usage_note
    db.commit()
    return get_setup(setup_id, db)


@app.post("/setups/bulk", dependencies=[Depends(require_admin)])
def bulk_action(body: schemas.BulkAction, db: Session = Depends(get_db), user: models.User = Depends(require_admin)):
    """Applies one action to many setups. Missing ids are skipped and reported."""
    setups = db.query(models.Setup).filter(models.Setup.id.in_(set(body.ids))).all()
    found = {s.id for s in setups}
    result = {"done": len(found), "missing": [i for i in body.ids if i not in found], "trash_ids": []}
    if body.action == "delete":
        for sid in sorted(found):
            entry = trash.move_to_trash(db, sid, user)
            if entry:
                result["trash_ids"].append(entry.id)
        return result
    usage = schemas.UsageUpdate(used_by=body.used_by, used_until=body.used_until, usage_note=body.usage_note)
    for s in setups:
        if body.action == "add_tag":
            tags = list(s.tags or [])
            if body.tag.lower() not in [t.lower() for t in tags]:
                if len(tags) >= schemas.MAX_TAGS:
                    continue
                s.tags = tags + [body.tag]
        elif body.action == "remove_tag":
            s.tags = [t for t in (s.tags or []) if t.lower() != body.tag.lower()]
        elif body.action == "reserve":
            s.used_by, s.used_until, s.usage_note = usage.used_by, usage.used_until, usage.usage_note
        elif body.action == "release":
            s.used_by = s.used_until = s.usage_note = ""
    db.commit()
    return result


@app.post("/setups/{setup_id}/clone", response_model=schemas.SetupRead, dependencies=[Depends(require_admin)])
def clone_setup(setup_id: int, db: Session = Depends(get_db)):
    src = (
        db.query(models.Setup)
        .options(selectinload(models.Setup.devices), selectinload(models.Setup.connections))
        .filter(models.Setup.id == setup_id)
        .first()
    )
    if not src:
        raise HTTPException(status_code=404, detail="Setup not found")
    copy = models.Setup(
        name=f"{src.name} (copy)"[:255],
        description=src.description,
        chamber=src.chamber,
        outlets_used=src.outlets_used,
        chamber_count=src.chamber_count,
        criticality=src.criticality,
        tags=list(src.tags or []),
        devices=[
            models.Device(
                type=d.type, name=d.name, location=d.location, notes=d.notes,
                power_from=d.power_from, pfa_ip=d.pfa_ip,
                net_interfaces=[
                    models.NetInterface(name=n.name, type=n.type, ip=n.ip, mac=n.mac)
                    for n in d.net_interfaces
                ],
            )
            for d in src.devices
        ],
        connections=[
            models.Connection(
                from_device=c.from_device, from_port=c.from_port, to_device=c.to_device,
                to_port=c.to_port, cable_type=c.cable_type, notes=c.notes, powers=c.powers, radio_mode=c.radio_mode,
            )
            for c in src.connections
        ],
    )
    db.add(copy)
    db.commit()
    db.refresh(copy)
    return copy


@app.get("/setups/{setup_id}/prompt", dependencies=[Depends(require_admin)])
def get_prompt(setup_id: int, db: Session = Depends(get_db)):
    setup = (
        db.query(models.Setup)
        .options(selectinload(models.Setup.devices), selectinload(models.Setup.connections))
        .filter(models.Setup.id == setup_id)
        .first()
    )
    if not setup:
        raise HTTPException(status_code=404, detail="Setup not found")
    return {"prompt": generate_prompt(setup)}


MAX_PHOTO_BYTES = 10 * 1024 * 1024
MAX_PHOTO_SIDE = 2400


def _normalize_photo(raw: bytes) -> tuple[bytes, str]:
    """Validate the upload and re-encode it, which drops EXIF/GPS data and any non-image payload."""
    from PIL import Image, ImageOps

    Image.MAX_IMAGE_PIXELS = 40_000_000
    try:
        img = Image.open(io.BytesIO(raw))
        img = ImageOps.exif_transpose(img)
        img.load()
    except Exception:
        raise HTTPException(status_code=422, detail="File is not a supported image (use JPEG, PNG, WebP or GIF)")
    img.thumbnail((MAX_PHOTO_SIDE, MAX_PHOTO_SIDE))
    out = io.BytesIO()
    if img.mode in ("RGBA", "LA", "P"):
        img.convert("RGBA").save(out, "PNG", optimize=True)
        return out.getvalue(), "image/png"
    img.convert("RGB").save(out, "JPEG", quality=88, optimize=True)
    return out.getvalue(), "image/jpeg"


@app.get("/setups/{setup_id}/photo", dependencies=[Depends(get_current_user)])
def get_photo(setup_id: int, db: Session = Depends(get_db)):
    photo = db.get(models.SetupPhoto, setup_id)
    if not photo:
        raise HTTPException(status_code=404, detail="No photo")
    return Response(
        content=photo.data,
        media_type=photo.content_type,
        headers={"X-Content-Type-Options": "nosniff", "Cache-Control": "private, no-cache"},
    )


@app.put("/setups/{setup_id}/photo", dependencies=[Depends(require_admin)])
async def put_photo(setup_id: int, request: Request, db: Session = Depends(get_db)):
    if not db.get(models.Setup, setup_id):
        raise HTTPException(status_code=404, detail="Setup not found")
    declared = request.headers.get("content-length")
    if declared and declared.isdigit() and int(declared) > MAX_PHOTO_BYTES:
        raise HTTPException(status_code=413, detail="Photo is larger than 10 MB")
    raw = b""
    async for chunk in request.stream():
        raw += chunk
        if len(raw) > MAX_PHOTO_BYTES:
            raise HTTPException(status_code=413, detail="Photo is larger than 10 MB")
    if not raw:
        raise HTTPException(status_code=422, detail="Empty file")
    data, content_type = _normalize_photo(raw)
    photo = db.get(models.SetupPhoto, setup_id) or models.SetupPhoto(setup_id=setup_id)
    photo.data, photo.content_type = data, content_type
    db.add(photo)
    db.commit()
    return {"ok": True}


@app.delete("/setups/{setup_id}/photo", status_code=204, dependencies=[Depends(require_admin)])
def delete_photo(setup_id: int, db: Session = Depends(get_db)):
    photo = db.get(models.SetupPhoto, setup_id)
    if photo:
        db.delete(photo)
        db.commit()
    return Response(status_code=204)


async def _read_upload(request: Request, limit: int, label: str) -> bytes:
    declared = request.headers.get("content-length")
    if declared and declared.isdigit() and int(declared) > limit:
        raise HTTPException(status_code=413, detail=f"{label} is larger than 10 MB")
    raw = b""
    async for chunk in request.stream():
        raw += chunk
        if len(raw) > limit:
            raise HTTPException(status_code=413, detail=f"{label} is larger than 10 MB")
    if not raw:
        raise HTTPException(status_code=422, detail="Empty file")
    return raw


@app.get("/setups/{setup_id}/network-diagram", dependencies=[Depends(get_current_user)])
def network_diagram(setup_id: int, db: Session = Depends(get_db)):
    setup = _load_setups(db, setup_id)
    return {"svg": build_network_svg(setup)}


@app.get("/office-map", dependencies=[Depends(get_current_user)])
def get_office_map(db: Session = Depends(get_db)):
    office = db.get(models.OfficeMap, 1)
    if not office:
        raise HTTPException(status_code=404, detail="No office map")
    return Response(
        content=office.data,
        media_type=office.content_type,
        headers={"X-Content-Type-Options": "nosniff", "Cache-Control": "private, no-cache"},
    )


@app.put("/office-map", dependencies=[Depends(require_admin)])
async def put_office_map(request: Request, db: Session = Depends(get_db)):
    raw = await _read_upload(request, MAX_PHOTO_BYTES, "Map")
    data, content_type = _normalize_photo(raw)
    office = db.get(models.OfficeMap, 1) or models.OfficeMap(id=1)
    office.data, office.content_type = data, content_type
    db.add(office)
    db.commit()
    return {"ok": True}


@app.delete("/office-map", status_code=204, dependencies=[Depends(require_admin)])
def delete_office_map(db: Session = Depends(get_db)):
    office = db.get(models.OfficeMap, 1)
    if office:
        db.delete(office)
    # Markers are meaningless without their map.
    db.query(models.Setup).update({models.Setup.map_x: None, models.Setup.map_y: None})
    db.commit()
    return Response(status_code=204)


@app.put("/setups/{setup_id}/location", response_model=schemas.SetupRead, dependencies=[Depends(require_admin)])
def put_location(setup_id: int, loc: schemas.LocationUpdate, db: Session = Depends(get_db)):
    setup = db.get(models.Setup, setup_id)
    if not setup:
        raise HTTPException(status_code=404, detail="Setup not found")
    setup.map_x, setup.map_y = loc.x, loc.y
    db.commit()
    db.refresh(setup)
    return setup


def _diagram_payload(diagram: models.SetupDiagram, user: models.User):
    payload = {"svg": diagram.svg, "generated_at": diagram.generated_at.isoformat(), "layout": diagram.layout}
    if user.role == "admin":
        payload["drawio_xml"] = diagram.drawio_xml
        payload["manual"] = sorted((diagram.positions or {}).keys())
    return payload


def _regenerate(db: Session, setup_id: int):
    setup = (
        db.query(models.Setup)
        .options(selectinload(models.Setup.devices), selectinload(models.Setup.connections))
        .filter(models.Setup.id == setup_id)
        .first()
    )
    if not setup:
        raise HTTPException(status_code=404, detail="Setup not found")
    _attach_icons(db, setup)
    diagram = db.get(models.SetupDiagram, setup_id) or models.SetupDiagram(setup_id=setup_id)
    setup.manual_positions = diagram.positions or {}
    prepared = _prepare(setup)
    diagram.svg = build_svg(setup, prepared)
    diagram.drawio_xml = build_drawio(setup, prepared)
    nodes, pos, width, height = prepared[0], prepared[1], prepared[2], prepared[3]
    diagram.layout = {
        "width": width, "height": height, "box_w": BOX_W, "box_h": BOX_H,
        "nodes": {n: [round(pos[n][0], 1), round(pos[n][1], 1)] for n in nodes if n in pos},
    }
    db.add(diagram)
    db.commit()
    db.refresh(diagram)
    return diagram


@app.get("/setups/{setup_id}/diagram")
def get_diagram(
    setup_id: int,
    db: Session = Depends(get_db),
    user: models.User = Depends(get_current_user),
):
    diagram = db.get(models.SetupDiagram, setup_id)
    if not diagram:
        raise HTTPException(status_code=404, detail="Diagram not generated yet")
    if f'data-layout="{LAYOUT_VERSION}"' not in diagram.svg[:600] or diagram.layout is None:
        diagram = _regenerate(db, setup_id)  # stored by an older layout version
    return _diagram_payload(diagram, user)


@app.post("/setups/{setup_id}/diagram")
def generate_diagram(
    setup_id: int,
    db: Session = Depends(get_db),
    user: models.User = Depends(require_admin),
):
    return _diagram_payload(_regenerate(db, setup_id), user)


@app.put("/setups/{setup_id}/diagram/layout")
def save_diagram_layout(
    setup_id: int,
    body: schemas.DiagramLayoutUpdate,
    db: Session = Depends(get_db),
    user: models.User = Depends(require_admin),
):
    """Stores hand-placed device positions and redraws the schema around them."""
    diagram = _current_diagram(db, setup_id)
    known = set((diagram.layout or {}).get("nodes", {}))
    unknown = [n for n in body.positions if n not in known]
    if unknown:
        raise HTTPException(status_code=422, detail=f"Unknown devices: {', '.join(unknown)}")
    diagram.positions = {**(diagram.positions or {}), **body.positions}
    db.commit()
    return _diagram_payload(_regenerate(db, setup_id), user)


@app.delete("/setups/{setup_id}/diagram/layout")
def reset_diagram_layout(
    setup_id: int,
    db: Session = Depends(get_db),
    user: models.User = Depends(require_admin),
):
    """Forgets hand-placed positions; the next layout is automatic again."""
    diagram = _current_diagram(db, setup_id)
    diagram.positions = {}
    db.commit()
    return _diagram_payload(_regenerate(db, setup_id), user)


XLSX_MIME = "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"


def _download(content: bytes, media_type: str, filename: str) -> Response:
    return Response(
        content=content,
        media_type=media_type,
        headers={"Content-Disposition": f'attachment; filename="{filename}"'},
    )


def _attach_icons(db: Session, setups):
    overrides = {t.name: t.icon for t in db.query(models.DeviceType).all() if t.icon}
    for s in setups if isinstance(setups, list) else [setups]:
        s.icon_overrides = overrides
    return setups


def _load_setups(db: Session, setup_id: int | None = None):
    return _attach_icons(db, _load_setups_raw(db, setup_id))


def _load_setups_raw(db: Session, setup_id: int | None = None):
    query = db.query(models.Setup).options(
        selectinload(models.Setup.devices), selectinload(models.Setup.connections)
    )
    if setup_id is not None:
        setup = query.filter(models.Setup.id == setup_id).first()
        if not setup:
            raise HTTPException(status_code=404, detail="Setup not found")
        return setup
    return query.order_by(models.Setup.id).all()


EXPORT_ITEMS = ("data", "png", "drawio", "photo", "location")
PHOTO_EXT = {"image/jpeg": "jpg", "image/png": "png", "image/webp": "webp", "image/gif": "gif"}


def _current_diagram(db: Session, setup_id: int) -> models.SetupDiagram:
    """The stored schema (what the UI shows); generated when missing or from an older layout."""
    diagram = db.get(models.SetupDiagram, setup_id)
    if not diagram or f'data-layout="{LAYOUT_VERSION}"' not in diagram.svg[:600]:
        diagram = _regenerate(db, setup_id)
    return diagram


@app.get("/export")
def export_bundle(
    ids: str = Query("", description="Comma-separated setup ids; empty means all setups"),
    items: str = Query("data", description="Comma-separated: data, png, drawio, photo, location"),
    db: Session = Depends(get_db),
    user: models.User = Depends(get_current_user),
):
    wanted = [i for i in items.split(",") if i]
    if not wanted or any(i not in EXPORT_ITEMS for i in wanted):
        raise HTTPException(status_code=422, detail=f"items must be a comma-separated subset of {', '.join(EXPORT_ITEMS)}")
    if "drawio" in wanted and user.role != "admin":
        raise HTTPException(status_code=403, detail="Admin access required to export draw.io files")
    try:
        wanted_ids = {int(i) for i in ids.split(",") if i.strip()}
    except ValueError:
        raise HTTPException(status_code=422, detail="ids must be integers")

    setups = _load_setups(db)
    if wanted_ids:
        setups = [s for s in setups if s.id in wanted_ids]
        if len(setups) != len(wanted_ids):
            raise HTTPException(status_code=404, detail="Setup not found")
    if not setups:
        raise HTTPException(status_code=404, detail="No setups to export")

    single = len(setups) == 1
    files: list[tuple[str, bytes, str]] = []  # (name inside the archive, content, media type)

    office_row = db.get(models.OfficeMap, 1) if ("data" in wanted or "location" in wanted) else None
    if "data" in wanted:
        schemas = {s.id: _current_diagram(db, s.id).svg for s in setups}
        name = f"{setups[0].id}_{exporter.safe_name(setups[0].name)}.xlsx" if single else "setups.xlsx"
        files.append((name, exporter.build_workbook(setups, schemas, office_row.data if office_row else None), XLSX_MIME))

    office = office_row if "location" in wanted else None
    for s in setups:
        base = f"{s.id}_{exporter.safe_name(s.name)}"
        place = (lambda suffix, ext: f"{base}_{suffix}.{ext}") if single else (lambda suffix, ext: f"{base}/{suffix}.{ext}")
        if "png" in wanted or "drawio" in wanted:
            diagram = _current_diagram(db, s.id)
            if "png" in wanted:
                files.append((place("schema", "png"), exporter.svg_to_png(diagram.svg), "image/png"))
            if "drawio" in wanted:
                files.append((place("schema", "drawio"), diagram.drawio_xml.encode("utf-8"), "application/vnd.jgraph.mxfile"))
        if office and s.map_x is not None and s.map_y is not None:
            files.append((place("location", "png"), exporter.location_png(office.data, s), "image/png"))
        if "photo" in wanted:
            photo = db.get(models.SetupPhoto, s.id)
            if photo:
                files.append((place("photo", PHOTO_EXT.get(photo.content_type, "bin")), photo.data, photo.content_type))

    if not files:
        raise HTTPException(status_code=404, detail="Nothing to export (the selected setups have no photo or office location)")
    if len(files) == 1:
        name, content, media = files[0]
        return _download(content, media, name)

    out = io.BytesIO()
    with zipfile.ZipFile(out, "w", zipfile.ZIP_DEFLATED) as zf:
        for name, content, _ in files:
            zf.writestr(name, content)
    archive = "setups-export.zip" if not single else f"{setups[0].id}_{exporter.safe_name(setups[0].name)}.zip"
    return _download(out.getvalue(), "application/zip", archive)


def _type_payload(t: models.DeviceType) -> dict:
    return {"id": t.id, "name": t.name, "icon": t.icon or "", "auto_icon": icon_kind(t.name)}


@app.get("/device-types", response_model=list[schemas.DeviceTypeRead], dependencies=[Depends(get_current_user)])
def list_device_types(db: Session = Depends(get_db)):
    return [_type_payload(t) for t in db.query(models.DeviceType).order_by(models.DeviceType.id).all()]


@app.get("/device-icons", dependencies=[Depends(get_current_user)])
def list_device_icons():
    return icon_catalog()


@app.patch("/device-types/{type_id}", response_model=schemas.DeviceTypeRead, dependencies=[Depends(require_admin)])
def update_device_type(type_id: int, body: schemas.DeviceTypeUpdate, db: Session = Depends(get_db)):
    item = db.get(models.DeviceType, type_id)
    if not item:
        raise HTTPException(status_code=404, detail="Device type not found")
    if body.icon and body.icon not in ICON_LABELS:
        raise HTTPException(status_code=422, detail="Unknown icon")
    if body.name is not None:
        new = body.name.strip()
        if not new:
            raise HTTPException(status_code=422, detail="Name is required")
        clash = db.query(models.DeviceType).filter(func.lower(models.DeviceType.name) == new.lower(), models.DeviceType.id != type_id).first()
        if clash:
            raise HTTPException(status_code=409, detail=f"Type '{clash.name}' already exists")
        if new != item.name:
            db.query(models.Device).filter(models.Device.type == item.name).update({"type": new}, synchronize_session=False)
            item.name = new
    if body.icon is not None:
        item.icon = body.icon
    db.commit()
    db.refresh(item)
    return _type_payload(item)


@app.post("/device-types", response_model=schemas.DeviceTypeRead, dependencies=[Depends(require_admin)])
def create_device_type(type_in: schemas.DeviceTypeCreate, db: Session = Depends(get_db)):
    name = type_in.name.strip()
    if not name:
        raise HTTPException(status_code=422, detail="Name is required")
    existing = db.query(models.DeviceType).filter(func.lower(models.DeviceType.name) == name.lower()).first()
    if existing:
        return _type_payload(existing)
    item = models.DeviceType(name=name)
    db.add(item)
    db.commit()
    db.refresh(item)
    return _type_payload(item)


@app.delete("/device-types/{type_id}", status_code=204, dependencies=[Depends(require_admin)])
def delete_device_type(type_id: int, db: Session = Depends(get_db)):
    item = db.get(models.DeviceType, type_id)
    if not item:
        raise HTTPException(status_code=404, detail="Device type not found")
    used = db.query(models.Device).filter(models.Device.type == item.name).count()
    if used:
        raise HTTPException(status_code=409, detail=f"Type '{item.name}' is used by {used} device(s)")
    db.delete(item)
    db.commit()
    return Response(status_code=204)


@app.get("/interfaces", response_model=list[schemas.InterfaceRead], dependencies=[Depends(get_current_user)])
def list_interfaces(db: Session = Depends(get_db)):
    return db.query(models.InterfaceType).order_by(models.InterfaceType.id).all()


@app.post("/interfaces", response_model=schemas.InterfaceRead, dependencies=[Depends(require_admin)])
def create_interface(in_: schemas.InterfaceCreate, db: Session = Depends(get_db)):
    name = in_.name.strip()
    if not name:
        raise HTTPException(status_code=422, detail="Name is required")
    existing = db.query(models.InterfaceType).filter(func.lower(models.InterfaceType.name) == name.lower()).first()
    if existing:
        return existing
    item = models.InterfaceType(name=name)
    db.add(item)
    db.commit()
    db.refresh(item)
    return item


@app.delete("/interfaces/{interface_id}", status_code=204, dependencies=[Depends(require_admin)])
def delete_interface(interface_id: int, db: Session = Depends(get_db)):
    item = db.get(models.InterfaceType, interface_id)
    if not item:
        raise HTTPException(status_code=404, detail="Interface not found")
    used = db.query(models.Connection).filter(
        (models.Connection.from_port == item.name) | (models.Connection.to_port == item.name)
    ).count()
    if used:
        raise HTTPException(status_code=409, detail=f"Interface '{item.name}' is used by {used} connection(s)")
    db.delete(item)
    db.commit()
    return Response(status_code=204)
