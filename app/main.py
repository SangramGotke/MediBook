"""FastAPI application, RBAC enforcement, SSE realtime stream, and HTTP routes."""

from __future__ import annotations

import asyncio
from contextlib import asynccontextmanager
from typing import Any

from fastapi import Body, Depends, FastAPI, File, HTTPException, Request, Response, Query, UploadFile
from fastapi.responses import FileResponse, StreamingResponse
from fastapi.staticfiles import StaticFiles

from app.auth import (
    AuthError,
    ForbiddenError,
    authenticate_user,
    bootstrap_admin,
    create_user,
    has_any_users,
    list_users_and_activity,
    log_audit,
    logout_session,
    resolve_session,
    revoke_user_sessions,
    update_user,
)
from app.db import db_session, get_static_dir, init_db
from app.events import event_bus
from app.services import (
    ValidationError,
    commit_csv_import,
    create_bill,
    create_medicine,
    delete_medicine,
    export_medicines_csv,
    find_generic_alternatives,
    get_bill_detail,
    get_dashboard_stats,
    get_settings,
    list_bills,
    list_medicines,
    parse_biller_csv,
    seed_sample_data,
    update_medicine,
    update_settings,
    void_bill,
)

STATIC_DIR = get_static_dir()
SESSION_COOKIE = "medibook_session"

CSV_TEMPLATE = (
    "name,generic_name,category,manufacturer,batch_no,rate,gst_percent,stock,min_stock,expiry_date,rack_location,notes\n"
    "Dolo 650,Paracetamol 650mg,Tablet,Micro Labs,DL26A1,32.00,12,100,20,2027-08-31,A-01,Fever & pain relief\n"
    "Azithral 500,Azithromycin 500mg,Tablet,Alembic,AZ552,119.00,12,50,15,09/2027,B-04,Antibiotic strip of 5\n"
    "Pan-D,Pantoprazole 40mg + Domperidone 30mg,Capsule,Alkem,PD814,199.00,12,60,15,Nov-2027,C-02,Before breakfast\n"
)


@asynccontextmanager
async def lifespan(_app: FastAPI):
    init_db()
    event_bus.set_loop(asyncio.get_running_loop())
    yield


app = FastAPI(
    title="MediBook Offline Medical Assistant",
    version="2.0.0",
    lifespan=lifespan,
)

app.mount("/static", StaticFiles(directory=str(STATIC_DIR)), name="static")


def _extract_token(request: Request) -> str | None:
    header_tok = request.headers.get("X-Session-Token")
    if header_tok:
        return header_tok.strip()
    auth_hdr = request.headers.get("Authorization") or ""
    if auth_hdr.lower().startswith("bearer "):
        return auth_hdr[7:].strip()
    return request.cookies.get(SESSION_COOKIE)


def get_current_user(request: Request) -> dict[str, Any]:
    token = _extract_token(request)
    with db_session() as conn:
        user = resolve_session(conn, token)
    if not user:
        raise HTTPException(status_code=401, detail="Authentication required")
    return user


def require_perm(*perms: str, any_of: bool = False):
    """Dependency factory verifying the active user holds required privilege(s)."""
    def _checker(user: dict[str, Any] = Depends(get_current_user)) -> dict[str, Any]:
        user_perms = user.get("permissions") or {}
        if user.get("role") == "admin":
            return user
        if any_of:
            ok = any(bool(user_perms.get(p)) for p in perms)
        else:
            ok = all(bool(user_perms.get(p)) for p in perms)
        if not ok:
            raise HTTPException(
                status_code=403,
                detail=f"Permission denied. Required privilege: {', '.join(perms)}",
            )
        return user

    return _checker


def _handle_error(exc: Exception) -> HTTPException:
    if isinstance(exc, AuthError):
        return HTTPException(status_code=401, detail=str(exc))
    if isinstance(exc, ForbiddenError):
        return HTTPException(status_code=403, detail=str(exc))
    if isinstance(exc, ValidationError):
        return HTTPException(status_code=400, detail=str(exc))
    if isinstance(exc, LookupError):
        return HTTPException(status_code=404, detail=str(exc))
    return HTTPException(status_code=500, detail=str(exc))


def _set_session_cookie(response: Response, token: str) -> None:
    response.set_cookie(
        key=SESSION_COOKIE,
        value=token,
        httponly=True,
        samesite="lax",
        max_age=14 * 24 * 3600,
    )


@app.get("/", include_in_schema=False)
def serve_index() -> FileResponse:
    return FileResponse(STATIC_DIR / "index.html")


@app.get("/api/health")
def health() -> dict[str, str]:
    return {"status": "ok", "mode": "offline", "version": "2.0.0"}


# ---------------- Auth & Session ----------------
@app.get("/api/auth/status")
def api_auth_status(request: Request) -> dict[str, Any]:
    token = _extract_token(request)
    with db_session() as conn:
        needs_setup = not has_any_users(conn)
        user = resolve_session(conn, token) if not needs_setup else None
    return {
        "needs_setup": needs_setup,
        "authenticated": user is not None,
        "user": user,
    }


@app.post("/api/auth/setup", status_code=201)
def api_auth_setup(response: Response, payload: dict[str, Any] = Body(...)) -> dict[str, Any]:
    try:
        with db_session() as conn:
            res = bootstrap_admin(conn, payload)
        _set_session_cookie(response, res["token"])
        event_bus.publish("users_updated", {"username": res["user"]["username"]})
        return res
    except Exception as exc:
        raise _handle_error(exc) from exc


@app.post("/api/auth/login")
def api_auth_login(response: Response, payload: dict[str, Any] = Body(...)) -> dict[str, Any]:
    try:
        with db_session() as conn:
            res = authenticate_user(
                conn,
                str(payload.get("username") or ""),
                str(payload.get("password") or ""),
            )
        _set_session_cookie(response, res["token"])
        event_bus.publish("users_updated", {"username": res["user"]["username"]})
        return res
    except Exception as exc:
        raise _handle_error(exc) from exc


@app.post("/api/auth/logout")
def api_auth_logout(request: Request, response: Response) -> dict[str, bool]:
    token = _extract_token(request)
    with db_session() as conn:
        user = resolve_session(conn, token)
        logout_session(conn, token, actor=user)
    response.delete_cookie(SESSION_COOKIE)
    event_bus.publish("users_updated", {})
    return {"logged_out": True}


@app.get("/api/auth/me")
def api_auth_me(user: dict[str, Any] = Depends(get_current_user)) -> dict[str, Any]:
    return user


# ---------------- Realtime SSE ----------------
@app.get("/api/events")
async def api_events(request: Request, user: dict[str, Any] = Depends(get_current_user)):
    queue = event_bus.subscribe()

    async def _stream():
        try:
            yield f"event: connected\ndata: {{\"user\": \"{user['username']}\"}}\n\n"
            while True:
                if await request.is_disconnected():
                    break
                try:
                    msg = await asyncio.wait_for(queue.get(), timeout=20.0)
                    yield msg
                except asyncio.TimeoutError:
                    yield ": keepalive\n\n"
        finally:
            event_bus.unsubscribe(queue)

    return StreamingResponse(
        _stream(),
        media_type="text/event-stream",
        headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
    )


# ---------------- App Users & Privilege Designer ----------------
@app.get("/api/users")
def api_list_users(_user: dict[str, Any] = Depends(require_perm("can_manage_users"))) -> dict[str, Any]:
    with db_session() as conn:
        return list_users_and_activity(conn)


@app.post("/api/users", status_code=201)
def api_create_user(
    payload: dict[str, Any] = Body(...),
    actor: dict[str, Any] = Depends(require_perm("can_manage_users")),
) -> dict[str, Any]:
    try:
        with db_session() as conn:
            created = create_user(conn, payload, actor)
        event_bus.publish("users_updated", {"user_id": created["id"], "action": "created"})
        return created
    except Exception as exc:
        raise _handle_error(exc) from exc


@app.put("/api/users/{user_id}")
def api_update_user(
    user_id: int,
    payload: dict[str, Any] = Body(...),
    actor: dict[str, Any] = Depends(require_perm("can_manage_users")),
) -> dict[str, Any]:
    try:
        with db_session() as conn:
            updated = update_user(conn, user_id, payload, actor)
        event_bus.publish("users_updated", {"user_id": user_id, "action": "updated"})
        return updated
    except Exception as exc:
        raise _handle_error(exc) from exc


@app.post("/api/users/{user_id}/revoke-sessions")
def api_revoke_sessions(
    user_id: int,
    actor: dict[str, Any] = Depends(require_perm("can_manage_users")),
) -> dict[str, bool]:
    try:
        with db_session() as conn:
            revoke_user_sessions(conn, user_id, actor)
        event_bus.publish("users_updated", {"user_id": user_id, "action": "revoked"})
        return {"revoked": True}
    except Exception as exc:
        raise _handle_error(exc) from exc


# ---------------- Dashboard & Settings ----------------
@app.get("/api/dashboard")
def api_dashboard(_user: dict[str, Any] = Depends(require_perm("can_view_reports"))) -> dict[str, Any]:
    with db_session() as conn:
        return get_dashboard_stats(conn)


@app.get("/api/settings")
def api_get_settings(_user: dict[str, Any] = Depends(get_current_user)) -> dict[str, str]:
    with db_session() as conn:
        return get_settings(conn)


@app.put("/api/settings")
def api_update_settings(
    payload: dict[str, Any] = Body(...),
    actor: dict[str, Any] = Depends(require_perm("can_manage_settings")),
) -> dict[str, str]:
    try:
        with db_session() as conn:
            res = update_settings(conn, payload)
            log_audit(conn, actor, "SETTINGS_UPDATED", "shop_settings", "Updated shop configuration")
        event_bus.publish("settings_updated", {})
        return res
    except Exception as exc:
        raise _handle_error(exc) from exc


# ---------------- Medicines ----------------
@app.get("/api/medicines")
def api_list_medicines(
    search: str = Query(default=""),
    status: str = Query(default="all"),
    category: str = Query(default=""),
    sort: str = Query(default="name"),
    limit: int = Query(default=500, ge=1, le=2000),
    offset: int = Query(default=0, ge=0),
    _user: dict[str, Any] = Depends(
        require_perm("can_bill", "can_manage_inventory", "can_view_reports", any_of=True)
    ),
) -> dict[str, Any]:
    with db_session() as conn:
        return list_medicines(
            conn, search=search, status=status, category=category, sort=sort,
            limit=limit, offset=offset,
        )


@app.post("/api/medicines", status_code=201)
def api_create_medicine(
    payload: dict[str, Any] = Body(...),
    actor: dict[str, Any] = Depends(require_perm("can_manage_inventory")),
) -> dict[str, Any]:
    try:
        with db_session() as conn:
            med = create_medicine(conn, payload)
            log_audit(conn, actor, "MEDICINE_ADDED", med["name"], f"Stock {med['stock']}, Rate {med['rate']}")
        event_bus.publish("inventory_updated", {"medicine_id": med["id"]})
        return med
    except Exception as exc:
        raise _handle_error(exc) from exc


@app.put("/api/medicines/{medicine_id}")
def api_update_medicine(
    medicine_id: int,
    payload: dict[str, Any] = Body(...),
    actor: dict[str, Any] = Depends(require_perm("can_manage_inventory")),
) -> dict[str, Any]:
    try:
        with db_session() as conn:
            med = update_medicine(conn, medicine_id, payload)
            log_audit(conn, actor, "MEDICINE_UPDATED", med["name"], f"Stock {med['stock']}, Rate {med['rate']}")
        event_bus.publish("inventory_updated", {"medicine_id": med["id"]})
        return med
    except Exception as exc:
        raise _handle_error(exc) from exc


@app.delete("/api/medicines/{medicine_id}")
def api_delete_medicine(
    medicine_id: int,
    actor: dict[str, Any] = Depends(require_perm("can_manage_inventory")),
) -> dict[str, bool]:
    try:
        with db_session() as conn:
            delete_medicine(conn, medicine_id)
            log_audit(conn, actor, "MEDICINE_DELETED", f"ID {medicine_id}", "Removed from shelf")
        event_bus.publish("inventory_updated", {"medicine_id": medicine_id})
        return {"deleted": True}
    except Exception as exc:
        raise _handle_error(exc) from exc


@app.get("/api/medicines/{medicine_id}/alternatives")
def api_medicine_alternatives(
    medicine_id: int,
    _user: dict[str, Any] = Depends(
        require_perm("can_bill", "can_manage_inventory", "can_view_reports", any_of=True)
    ),
) -> dict[str, Any]:
    try:
        with db_session() as conn:
            return find_generic_alternatives(conn, medicine_id)
    except Exception as exc:
        raise _handle_error(exc) from exc


@app.post("/api/medicines/seed")
def api_seed_medicines(
    actor: dict[str, Any] = Depends(require_perm("can_manage_inventory")),
) -> dict[str, int]:
    with db_session() as conn:
        res = seed_sample_data(conn)
        log_audit(conn, actor, "SEED_SAMPLE", "medicines", f"Loaded {res['total_processed']} sample items")
    event_bus.publish("inventory_updated", {})
    return res


@app.post("/api/medicines/import/preview")
async def api_import_preview(
    file: UploadFile = File(...),
    _user: dict[str, Any] = Depends(require_perm("can_import_csv")),
) -> dict[str, Any]:
    try:
        content = await file.read()
        return parse_biller_csv(content)
    except Exception as exc:
        raise _handle_error(exc) from exc


@app.post("/api/medicines/import/commit")
def api_import_commit(
    payload: dict[str, Any] = Body(...),
    actor: dict[str, Any] = Depends(require_perm("can_import_csv")),
) -> dict[str, int]:
    try:
        rows = payload.get("rows") or []
        mode = str(payload.get("mode") or "upsert_add")
        if not isinstance(rows, list) or not rows:
            raise ValidationError("No valid rows provided to import")
        with db_session() as conn:
            res = commit_csv_import(conn, rows, mode=mode)
            log_audit(
                conn,
                actor,
                "CSV_IMPORTED",
                f"{res['total_processed']} items",
                f"Inserted {res['inserted']}, Updated {res['updated']} ({mode})",
            )
        event_bus.publish("inventory_updated", res)
        return res
    except Exception as exc:
        raise _handle_error(exc) from exc


@app.get("/api/medicines/csv-template")
def api_csv_template() -> Response:
    return Response(
        content=CSV_TEMPLATE,
        media_type="text/csv; charset=utf-8",
        headers={"Content-Disposition": 'attachment; filename="medibook_biller_template.csv"'},
    )


@app.get("/api/medicines/export/csv")
def api_export_csv(
    _user: dict[str, Any] = Depends(require_perm("can_import_csv", "can_manage_inventory", any_of=True)),
) -> Response:
    with db_session() as conn:
        csv_data = export_medicines_csv(conn)
    return Response(
        content=csv_data,
        media_type="text/csv; charset=utf-8",
        headers={"Content-Disposition": 'attachment; filename="medibook_inventory_export.csv"'},
    )


# ---------------- Bills ----------------
@app.get("/api/bills")
def api_list_bills(
    search: str = Query(default=""),
    limit: int = Query(default=100, ge=1, le=500),
    offset: int = Query(default=0, ge=0),
    _user: dict[str, Any] = Depends(require_perm("can_view_reports", "can_bill", any_of=True)),
) -> dict[str, Any]:
    with db_session() as conn:
        return list_bills(conn, search=search, limit=limit, offset=offset)


@app.post("/api/bills", status_code=201)
def api_create_bill(
    payload: dict[str, Any] = Body(...),
    actor: dict[str, Any] = Depends(require_perm("can_bill")),
) -> dict[str, Any]:
    try:
        with db_session() as conn:
            bill = create_bill(conn, payload, actor=actor)
            log_audit(
                conn,
                actor,
                "BILL_CREATED",
                bill["bill_no"],
                f"Total {bill['total_amount']} ({bill['payment_mode']})",
            )
        event_bus.publish("bills_updated", {"bill_id": bill["id"], "bill_no": bill["bill_no"]})
        event_bus.publish("inventory_updated", {})
        return bill
    except Exception as exc:
        raise _handle_error(exc) from exc


@app.get("/api/bills/{bill_id}")
def api_get_bill(
    bill_id: int,
    _user: dict[str, Any] = Depends(require_perm("can_bill", "can_view_reports", any_of=True)),
) -> dict[str, Any]:
    try:
        with db_session() as conn:
            return get_bill_detail(conn, bill_id)
    except Exception as exc:
        raise _handle_error(exc) from exc


@app.post("/api/bills/{bill_id}/void")
def api_void_bill(
    bill_id: int,
    actor: dict[str, Any] = Depends(require_perm("can_void_bills")),
) -> dict[str, Any]:
    try:
        with db_session() as conn:
            bill = void_bill(conn, bill_id)
            log_audit(conn, actor, "BILL_VOIDED", bill["bill_no"], "Stock restored to shelf")
        event_bus.publish("bills_updated", {"bill_id": bill_id, "status": "VOID"})
        event_bus.publish("inventory_updated", {})
        return bill
    except Exception as exc:
        raise _handle_error(exc) from exc
