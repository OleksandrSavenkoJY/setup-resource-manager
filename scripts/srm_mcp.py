#!/usr/bin/env python3
"""MCP server (stdio) for Setup Resource Manager.

Runs on the user's machine and talks to SRM over its normal web address, so no
domain or HTTPS is needed. Read-only by default (the guest account). Reserve and
release tools appear only when SRM_USER / SRM_PASSWORD belong to an admin.

Env: SRM_URL (default http://localhost:8080), SRM_USER, SRM_PASSWORD (optional).
"""
import json
import os
import urllib.error
import urllib.request
from http.cookiejar import CookieJar

from mcp.server.fastmcp import FastMCP

BASE = os.environ.get("SRM_URL", "http://localhost:8080").rstrip("/") + "/api"
USER = os.environ.get("SRM_USER", "")
PASSWORD = os.environ.get("SRM_PASSWORD", "")
IS_ADMIN = bool(USER) and USER.lower() != "guest"

_opener = urllib.request.build_opener(urllib.request.HTTPCookieProcessor(CookieJar()))
_logged_in = False


def _call(method: str, path: str, body=None):
    global _logged_in
    if USER and not _logged_in and path != "/auth/login":
        _call("POST", "/auth/login", {"username": USER, "password": PASSWORD})
        _logged_in = True
    data = json.dumps(body).encode() if body is not None else None
    req = urllib.request.Request(BASE + path, data=data, method=method, headers={"Content-Type": "application/json"})
    try:
        with _opener.open(req, timeout=30) as res:
            return json.loads(res.read() or "null")
    except urllib.error.HTTPError as err:
        detail = err.read().decode(errors="replace")[:300]
        raise RuntimeError(f"SRM answered {err.code}: {detail}") from None
    except urllib.error.URLError as err:
        raise RuntimeError(f"Cannot reach SRM at {BASE}: {err.reason}") from None


def _pfa(setup: dict):
    devices = [d for d in setup.get("devices") or [] if d.get("pfa_ip")]
    main = next((d for d in devices if "mgmt" in (d.get("notes") or "").lower()), devices[0] if devices else None)
    return f"http://{main['pfa_ip']}:8080" if main else None


def _summary(s: dict) -> dict:
    return {
        "id": s["id"],
        "name": s["name"],
        "criticality": s.get("criticality"),
        "chamber": bool(s.get("chamber")),
        "outlets_used": s.get("outlets_used"),
        "tags": s.get("tags") or [],
        "in_use_by": s.get("used_by") or None,
        "in_use_until": s.get("used_until") or None,
        "pfa_url": _pfa(s),
    }


mcp = FastMCP("srm")


@mcp.tool()
def list_setups(query: str = "", status: str = "", criticality: int = 0, tag: str = "") -> list[dict]:
    """List setups. Filters: query (name or tag substring), status (free | in_use), criticality (2 minor, 3 medium, 4 high), tag."""
    q = query.strip().lower()
    out = []
    for s in _call("GET", "/setups"):
        if q and q not in s["name"].lower() and not any(q in t.lower() for t in s.get("tags") or []):
            continue
        if status == "free" and s.get("used_by"):
            continue
        if status == "in_use" and not s.get("used_by"):
            continue
        if criticality and s.get("criticality") != criticality:
            continue
        if tag and tag not in (s.get("tags") or []):
            continue
        out.append(_summary(s))
    return out


@mcp.tool()
def get_setup(setup_id: int) -> dict:
    """Full details of one setup: devices (type, location, PFA address), connections and usage."""
    s = _call("GET", f"/setups/{setup_id}")
    return {**_summary(s), "description": s.get("description"), "usage_note": s.get("usage_note") or None,
            "devices": s.get("devices") or [], "connections": s.get("connections") or []}


if IS_ADMIN:
    @mcp.tool()
    def reserve_setup(setup_id: int, used_by: str, used_until: str = "", note: str = "") -> dict:
        """Mark a setup as in use by a person. used_until is an optional date, YYYY-MM-DD."""
        return _summary(_call("PUT", f"/setups/{setup_id}/usage", {"used_by": used_by, "used_until": used_until, "usage_note": note}))

    @mcp.tool()
    def release_setup(setup_id: int) -> dict:
        """Mark a setup as free."""
        return _summary(_call("PUT", f"/setups/{setup_id}/usage", {"used_by": ""}))


if __name__ == "__main__":
    mcp.run()
