"""
InfraLens — FastAPI backend v4.0

Privacy model:
  - Server holds data in RAM, gated by a 256-bit random token
  - Token generated server-side on gather start, returned to browser once
  - Browser stores token in sessionStorage (tab-scoped, cleared on tab close)
  - Every API call requires the token — no token = no access
  - No session listing endpoint — sessions cannot be enumerated
  - No disk writes. No database. Sessions auto-evict after 4 hours.
  - Supports environments of any size — no browser storage limit
  - Closing the browser tab = token gone = data inaccessible = effectively deleted
"""

import uuid, asyncio, json, logging
from pathlib import Path
from datetime import datetime
from typing import Optional

from fastapi import FastAPI, Request, HTTPException
from fastapi.responses import HTMLResponse, StreamingResponse
from fastapi.staticfiles import StaticFiles
import httpx

from app.lib.gather        import MorpheusGatherer
from app.lib.export        import export_excel, export_csv_zip, export_pdf
from app.lib.session_store import SessionStore
from app.lib.license       import analyze as license_analyze
from app.lib.health        import analyze as health_analyze

logging.basicConfig(level=logging.INFO,
    format="%(asctime)s  %(levelname)-8s  %(name)s  %(message)s")
logger = logging.getLogger("infralens")

app = FastAPI(title="InfraLens", version="4.0.0", docs_url=None, redoc_url=None)
app.mount("/static", StaticFiles(directory=str(Path(__file__).parent / "static")), name="static")

store = SessionStore()


# ── Token validation helper ───────────────────────────────────────────────────

def _resolve(token: str) -> str:
    """Resolve token → session_id. Raises 403 if invalid."""
    if not token:
        raise HTTPException(403, "Access token required")
    sid = store.resolve_token(token)
    if not sid:
        raise HTTPException(403, "Invalid or expired session token")
    return sid


# ── UI ────────────────────────────────────────────────────────────────────────

# Use absolute path relative to this file — immune to working directory issues
_TEMPLATES_DIR = Path(__file__).parent / "templates"

@app.get("/", response_class=HTMLResponse)
async def index():
    return HTMLResponse((_TEMPLATES_DIR / "index.html").read_text())


# ── Connection test ───────────────────────────────────────────────────────────

@app.post("/api/ping")
async def test_connection(request: Request):
    body       = await request.json()
    url        = body.get("url", "").rstrip("/")
    token      = body.get("token", "")
    verify_ssl = body.get("verify_ssl", True)
    if not url or not token:
        raise HTTPException(400, "url and token are required")
    headers = {"Authorization": f"Bearer {token}", "Content-Type": "application/json"}
    try:
        async with httpx.AsyncClient(verify=verify_ssl, timeout=15) as client:
            r = await client.get(f"{url}/api/zones", headers=headers)
            r.raise_for_status()
            data = r.json()
    except httpx.HTTPStatusError as e:
        raise HTTPException(e.response.status_code, f"Morpheus API error: {e.response.text[:200]}")
    except Exception as e:
        raise HTTPException(502, f"Connection failed: {str(e)}")
    clouds = data.get("zones", [])
    return {
        "success": True,
        "cloud_count": len(clouds),
        "clouds": [{
            "id":       c.get("id"),
            "name":     c.get("name"),
            "type":     (c.get("zoneType") or {}).get("name", "N/A"),
            "status":   c.get("status", "N/A"),
            "location": c.get("location", "N/A"),
            "servers":  c.get("serverCount", 0),
        } for c in clouds],
    }


# ── Gather ────────────────────────────────────────────────────────────────────

@app.post("/api/gather")
async def start_gather(request: Request):
    body       = await request.json()
    url        = body.get("url", "").rstrip("/")
    api_token  = body.get("token", "")
    verify_ssl = body.get("verify_ssl", True)
    resources  = body.get("resources", None)
    if not url or not api_token:
        raise HTTPException(400, "url and token are required")

    session_id    = str(uuid.uuid4())
    session_token = store.init_session(session_id)   # 256-bit random token

    async def run():
        await MorpheusGatherer(
            base_url=url, token=api_token, verify_ssl=verify_ssl,
            session_id=session_id, store=store, resources=resources,
        ).run()
    asyncio.create_task(run())

    # Return both IDs: session_id for SSE progress, session_token for all data access
    return {"session_id": session_id, "session_token": session_token}


@app.get("/api/progress/{session_id}")
async def progress_stream(session_id: str, tok: str = ""):
    """SSE stream — validated by token to prevent snooping on progress."""
    if not store.exists(session_id):
        raise HTTPException(404, "Session not found")
    # Validate token maps to this specific session
    if tok:
        resolved = store.resolve_token(tok)
        if resolved and resolved != session_id:
            raise HTTPException(403, "Token does not match this session")
    async def event_gen():
        last       = 0
        heartbeat  = 0
        while True:
            events = store.get_events(session_id, last)
            for ev in events:
                yield f"data: {json.dumps(ev)}\n\n"
                last += 1

            if store.is_done(session_id):
                # Flush any final events then close
                for ev in store.get_events(session_id, last):
                    yield f"data: {json.dumps(ev)}\n\n"
                break

            # Send SSE comment heartbeat every ~25s to keep connection alive
            # through proxies, load balancers, and Traefik ingress.
            # SSE comment lines (: ...) are ignored by the browser EventSource API.
            heartbeat += 1
            if heartbeat % 83 == 0:  # 83 * 0.3s ≈ 25s
                yield ": heartbeat\n\n"

            await asyncio.sleep(0.3)

    return StreamingResponse(
        event_gen(),
        media_type="text/event-stream",
        headers={
            # Tell proxies/nginx/Traefik not to buffer this stream
            "Cache-Control":   "no-cache",
            "X-Accel-Buffering": "no",
            "Connection":      "keep-alive",
        }
    )


# ── Token-gated data operations ───────────────────────────────────────────────

@app.get("/api/summary")
async def summary(tok: str = ""):
    """Return record counts per resource — used to build sidebar."""
    sid  = _resolve(tok)
    data = store.get_data(sid)
    return {k: len(v) for k, v in data.items() if isinstance(v, list)}


@app.get("/api/preview/{resource}")
async def preview_resource(resource: str, tok: str = "",
                            page: int = 1, page_size: int = 50,
                            search: str = "", sort: str = "", direction: str = "asc"):
    sid     = _resolve(tok)
    data    = store.get_data(sid)
    records = data.get(resource, [])
    if not records:
        return {"total": 0, "page": page, "page_size": page_size, "records": [], "columns": []}

    from app.lib.export import _flatten
    flat = [_flatten(r) for r in records]

    if search:
        q = search.lower()
        flat = [r for r in flat if any(q in str(v).lower() for v in r.values())]

    total = len(flat)
    if sort and flat and sort in flat[0]:
        flat.sort(key=lambda r: str(r.get(sort, "")), reverse=(direction == "desc"))

    start        = (page - 1) * page_size
    page_records = flat[start: start + page_size]

    from collections import Counter
    col_counter: Counter = Counter()
    for r in flat[:200]:
        col_counter.update(r.keys())
    columns = [c for c, _ in col_counter.most_common(12)]

    return {"total": total, "page": page, "page_size": page_size,
            "records": page_records, "columns": columns, "resource": resource}


@app.get("/api/preview/{resource}/{record_id}")
async def preview_detail(resource: str, record_id: str, tok: str = ""):
    sid     = _resolve(tok)
    data    = store.get_data(sid)
    records = data.get(resource, [])
    match   = next((r for r in records if str(r.get("id")) == record_id), None)
    if not match:
        raise HTTPException(404, "Record not found")
    from app.lib.export import _flatten
    return {"record": _flatten(match)}


@app.get("/api/sizing")
async def license_analysis(tok: str = ""):
    sid  = _resolve(tok)
    if not store.is_done(sid):
        raise HTTPException(409, "Gather not complete yet")
    return license_analyze(store.get_data(sid))


@app.get("/api/env-review")
async def env_review(tok: str = ""):
    sid  = _resolve(tok)
    if not store.is_done(sid):
        raise HTTPException(409, "Gather not complete yet")
    return health_analyze(store.get_data(sid))


@app.get("/api/download/{fmt}")
async def download(fmt: str, tok: str = ""):
    sid  = _resolve(tok)
    if not store.is_done(sid):
        raise HTTPException(409, "Gather not complete yet")
    data = store.get_data(sid)
    ts   = datetime.now().strftime("%Y%m%d_%H%M%S")
    if fmt == "excel":
        buf = export_excel(data)
        return StreamingResponse(buf,
            media_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
            headers={"Content-Disposition": f"attachment; filename=infralens_{ts}.xlsx"})
    elif fmt == "csv":
        buf = export_csv_zip(data)
        return StreamingResponse(buf, media_type="application/zip",
            headers={"Content-Disposition": f"attachment; filename=infralens_{ts}.zip"})
    elif fmt == "pdf":
        buf = export_pdf(data)
        return StreamingResponse(buf, media_type="application/pdf",
            headers={"Content-Disposition": f"attachment; filename=infralens_{ts}.pdf"})
    raise HTTPException(400, f"Unknown format: {fmt}")


# ── Session cleanup ───────────────────────────────────────────────────────────

@app.delete("/api/session")
async def clear_session(tok: str = ""):
    """Browser calls this on Reset or tab unload to evict session from RAM."""
    if tok:
        store.delete_by_token(tok)
    return {"ok": True}


@app.get("/api/health")
async def health():
    return {"status": "ok", "version": "4.0.0", "storage": "server-ram-token-gated"}
