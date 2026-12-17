# Copilot instructions

Setup Resource Manager: inventory of test setups (devices, connections, power, network interfaces, photos, office map, generated schemas). Backend FastAPI + SQLAlchemy (PostgreSQL 16), frontend Next.js 14 (App Router), deployed with Docker Compose. See README.md for features and deployment.

## Commands

```bash
# Full stack (frontend :8080, backend :8000, postgres :5433); needs .env from .env.example
cp .env.example .env && docker compose up -d --build

# Backend tests (from backend/; use SQLite, no Postgres needed)
pip install -r requirements.txt -r requirements-dev.txt
pytest                                   # all
pytest tests/test_setups.py::test_name   # single test

# Frontend (from frontend/)
npm run dev | npm run build              # no test or lint scripts; `next build` also type-checks
```

## Architecture

- **Backend (`backend/app`)**: `main.py` holds most routes (plus startup schema upkeep); `auth.py`, `trash.py`, `aps.py` (access points) are routers/modules; `models.py` / `schemas.py` / `crud.py` are SQLAlchemy models, Pydantic schemas and helpers; `diagram.py` generates SVG and draw.io schemas, `netdiagram.py` the network diagram; `export.py` builds exports; `secrets_box.py` encrypts access-point passwords with `APP_SECRET_KEY`.
- **Frontend**: the browser only talks to the same-origin proxy `frontend/app/api/[...path]/route.ts`, which forwards to the backend. Server components use `lib/server-api.ts`, client components `lib/api.ts`. Pages are open to everyone; `middleware.ts` does no auth — the backend enforces roles (`admin` can write, `guest` is read-only; anonymous requests are treated as guest).
- **Trash**: deleting a setup stores a JSON snapshot in `DeletedSetup` and then truly deletes the row (so no query needs a "deleted" filter). Restore recreates the setup with a new id; entries expire after `TRASH_DAYS`.

## Conventions

- **No migration tool.** `Base.metadata.create_all` runs at import of `main.py`, and new columns on existing tables must be added by hand as guarded `ALTER TABLE` statements in the block following it in `main.py` (in addition to the model column, with a default so existing rows work).
- **Diagram layout versioning.** Stored SVGs carry `data-layout="<LAYOUT_VERSION>"` (`diagram.py`). Bump `LAYOUT_VERSION` whenever generated schema output changes so stored diagrams regenerate; hand-placed positions are kept on regenerate and dropped by "Reset to auto layout".
- **Tests** (`backend/tests/conftest.py`): `DATABASE_URL` and `APP_SECRET_KEY` are set before importing `app` because the app connects at import. An autouse fixture clears all tables except `device_types` and `interfaces` (seeded at startup). Use the `admin` / `guest` clients and the `make_setup(client, ...)` helper.
- Access-point passwords must go through `secrets_box`; never store or return them in plain text.
