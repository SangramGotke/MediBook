"""Authentication, session tokens, RBAC privileges, and audit logging for MediBook."""

from __future__ import annotations

import hashlib
import hmac
import json
import secrets
import sqlite3
from datetime import datetime, timedelta
from typing import Any

from app.db import now_iso
from app.services import ValidationError

PERMISSION_KEYS = (
    "can_bill",
    "can_manage_inventory",
    "can_import_csv",
    "can_void_bills",
    "can_view_reports",
    "can_manage_settings",
    "can_manage_users",
)

ROLE_PRESETS: dict[str, dict[str, bool]] = {
    "admin": {k: True for k in PERMISSION_KEYS},
    "pharmacist": {
        "can_bill": True,
        "can_manage_inventory": True,
        "can_import_csv": True,
        "can_void_bills": False,
        "can_view_reports": True,
        "can_manage_settings": False,
        "can_manage_users": False,
    },
    "biller": {
        "can_bill": True,
        "can_manage_inventory": False,
        "can_import_csv": False,
        "can_void_bills": False,
        "can_view_reports": True,
        "can_manage_settings": False,
        "can_manage_users": False,
    },
    "viewer": {
        "can_bill": False,
        "can_manage_inventory": False,
        "can_import_csv": False,
        "can_void_bills": False,
        "can_view_reports": True,
        "can_manage_settings": False,
        "can_manage_users": False,
    },
}


class AuthError(PermissionError):
    """Raised for invalid credentials or expired session."""


class ForbiddenError(PermissionError):
    """Raised when user lacks required privilege."""


def _hash_password(password: str, salt: str | None = None) -> tuple[str, str]:
    if not password or len(password) < 4:
        raise ValidationError("Password / PIN must be at least 4 characters")
    used_salt = salt or secrets.token_hex(16)
    digest = hashlib.pbkdf2_hmac(
        "sha256", password.encode("utf-8"), used_salt.encode("utf-8"), 120_000
    ).hex()
    return digest, used_salt


def _verify_password(password: str, expected_hash: str, salt: str) -> bool:
    candidate, _ = _hash_password(password, salt=salt)
    return hmac.compare_digest(candidate, expected_hash)


def normalize_permissions(role: str, raw_perms: dict[str, Any] | None = None) -> dict[str, bool]:
    """Normalize role + custom permission flags, guaranteeing Admin keeps user access."""
    role_key = (role or "biller").strip().lower()
    if role_key not in ROLE_PRESETS:
        raise ValidationError(f"Unsupported role '{role}'. Choose admin, pharmacist, biller, or viewer.")
    base = dict(ROLE_PRESETS[role_key])
    if raw_perms:
        for k in PERMISSION_KEYS:
            if k in raw_perms:
                base[k] = bool(raw_perms[k])
    if role_key == "admin":
        base = dict(ROLE_PRESETS["admin"])
    return base


def _serialize_user(row: sqlite3.Row, active_sessions: int = 0) -> dict[str, Any]:
    perms = json.loads(row["permissions_json"])
    last_seen = row["last_seen_at"] or ""
    is_online = False
    if last_seen:
        try:
            seen_dt = datetime.fromisoformat(last_seen)
            is_online = (datetime.now().astimezone() - seen_dt).total_seconds() <= 120
        except ValueError:
            is_online = False

    return {
        "id": row["id"],
        "username": row["username"],
        "full_name": row["full_name"],
        "role": row["role"],
        "permissions": perms,
        "is_active": bool(row["is_active"]),
        "is_online": bool(row["is_active"]) and (is_online or active_sessions > 0),
        "active_sessions": active_sessions,
        "last_login_at": row["last_login_at"],
        "last_seen_at": last_seen,
        "created_at": row["created_at"],
        "updated_at": row["updated_at"],
    }


def log_audit(
    conn: sqlite3.Connection,
    actor: dict[str, Any] | None,
    action: str,
    target: str = "",
    details: str = "",
) -> None:
    """Record an action in audit_logs."""
    conn.execute(
        """
        INSERT INTO audit_logs (actor_user_id, actor_username, action, target, details, created_at)
        VALUES (?, ?, ?, ?, ?, ?)
        """,
        (
            actor["id"] if actor else None,
            actor["username"] if actor else "system",
            action,
            target,
            details,
            now_iso(),
        ),
    )


def has_any_users(conn: sqlite3.Connection) -> bool:
    row = conn.execute("SELECT COUNT(*) AS c FROM users").fetchone()
    return int(row["c"]) > 0


def bootstrap_admin(conn: sqlite3.Connection, payload: dict[str, Any]) -> dict[str, Any]:
    """Create the initial Admin user when zero users exist."""
    if has_any_users(conn):
        raise ValidationError("Admin setup is already complete. Please sign in.")
    username = str(payload.get("username") or "").strip()
    full_name = str(payload.get("full_name") or "").strip() or "Store Admin"
    password = str(payload.get("password") or "")
    if not username:
        raise ValidationError("Username is required")
    pw_hash, salt = _hash_password(password)
    perms = ROLE_PRESETS["admin"]
    ts = now_iso()
    cur = conn.execute(
        """
        INSERT INTO users (
            username, full_name, role, password_hash, password_salt,
            permissions_json, is_active, last_login_at, last_seen_at, created_at, updated_at
        ) VALUES (?, ?, 'admin', ?, ?, ?, 1, ?, ?, ?, ?)
        """,
        (username, full_name, pw_hash, salt, json.dumps(perms), ts, ts, ts, ts),
    )
    user_row = conn.execute("SELECT * FROM users WHERE id = ?", (cur.lastrowid,)).fetchone()
    user = _serialize_user(user_row, active_sessions=1)
    log_audit(conn, user, "SETUP_ADMIN", username, "Initial Admin account created")
    token = _create_session_for_user(conn, user["id"])
    return {"token": token, "user": user}


def _create_session_for_user(conn: sqlite3.Connection, user_id: int) -> str:
    token = secrets.token_urlsafe(32)
    ts = now_iso()
    expires = (datetime.now().astimezone() + timedelta(days=14)).isoformat(timespec="seconds")
    conn.execute(
        "INSERT INTO sessions (token, user_id, created_at, last_seen_at, expires_at) VALUES (?, ?, ?, ?, ?)",
        (token, user_id, ts, ts, expires),
    )
    return token


def authenticate_user(conn: sqlite3.Connection, username: str, password: str) -> dict[str, Any]:
    """Verify credentials, create session token, and return token + user."""
    uname = (username or "").strip()
    if not uname or not password:
        raise AuthError("Username and password are required")
    row = conn.execute("SELECT * FROM users WHERE LOWER(username) = LOWER(?)", (uname,)).fetchone()
    if not row or not _verify_password(password, row["password_hash"], row["password_salt"]):
        raise AuthError("Invalid username or password")
    if not row["is_active"]:
        raise AuthError("This account has been suspended by an Admin")

    ts = now_iso()
    conn.execute(
        "UPDATE users SET last_login_at = ?, last_seen_at = ? WHERE id = ?",
        (ts, ts, row["id"]),
    )
    token = _create_session_for_user(conn, row["id"])
    updated = conn.execute("SELECT * FROM users WHERE id = ?", (row["id"],)).fetchone()
    user = _serialize_user(updated, active_sessions=1)
    log_audit(conn, user, "LOGIN", uname, f"Signed in as {user['role']}")
    return {"token": token, "user": user}


def resolve_session(conn: sqlite3.Connection, token: str | None) -> dict[str, Any] | None:
    """Resolve a session token into an active user dictionary or None."""
    if not token:
        return None
    sess = conn.execute("SELECT * FROM sessions WHERE token = ?", (token,)).fetchone()
    if not sess:
        return None
    now = now_iso()
    if sess["expires_at"] < now:
        conn.execute("DELETE FROM sessions WHERE token = ?", (token,))
        return None

    user_row = conn.execute("SELECT * FROM users WHERE id = ?", (sess["user_id"],)).fetchone()
    if not user_row or not user_row["is_active"]:
        conn.execute("DELETE FROM sessions WHERE token = ?", (token,))
        return None

    conn.execute("UPDATE sessions SET last_seen_at = ? WHERE token = ?", (now, token))
    conn.execute("UPDATE users SET last_seen_at = ? WHERE id = ?", (now, user_row["id"]))
    count_row = conn.execute(
        "SELECT COUNT(*) AS c FROM sessions WHERE user_id = ? AND expires_at >= ?",
        (user_row["id"], now),
    ).fetchone()
    return _serialize_user(user_row, active_sessions=int(count_row["c"]))


def logout_session(conn: sqlite3.Connection, token: str | None, actor: dict[str, Any] | None = None) -> None:
    if token:
        conn.execute("DELETE FROM sessions WHERE token = ?", (token,))
    if actor:
        log_audit(conn, actor, "LOGOUT", actor["username"], "Signed out")


def list_users_and_activity(conn: sqlite3.Connection) -> dict[str, Any]:
    """Return all users with live session counts, plus recent audit logs."""
    now = now_iso()
    rows = conn.execute("SELECT * FROM users ORDER BY id ASC").fetchall()
    sess_rows = conn.execute(
        "SELECT user_id, COUNT(*) AS c FROM sessions WHERE expires_at >= ? GROUP BY user_id",
        (now,),
    ).fetchall()
    sess_map = {r["user_id"]: int(r["c"]) for r in sess_rows}
    users = [_serialize_user(r, active_sessions=sess_map.get(r["id"], 0)) for r in rows]

    logs = conn.execute(
        "SELECT * FROM audit_logs ORDER BY id DESC LIMIT 40"
    ).fetchall()
    return {
        "users": users,
        "role_presets": ROLE_PRESETS,
        "permission_keys": list(PERMISSION_KEYS),
        "audit_logs": [dict(l) for l in logs],
    }


def _count_active_admins(conn: sqlite3.Connection, exclude_user_id: int | None = None) -> int:
    if exclude_user_id is None:
        row = conn.execute(
            "SELECT COUNT(*) AS c FROM users WHERE role = 'admin' AND is_active = 1"
        ).fetchone()
    else:
        row = conn.execute(
            "SELECT COUNT(*) AS c FROM users WHERE role = 'admin' AND is_active = 1 AND id != ?",
            (exclude_user_id,),
        ).fetchone()
    return int(row["c"])


def create_user(conn: sqlite3.Connection, payload: dict[str, Any], actor: dict[str, Any]) -> dict[str, Any]:
    """Create a new app user with designed role and custom privileges."""
    username = str(payload.get("username") or "").strip()
    full_name = str(payload.get("full_name") or "").strip()
    role = str(payload.get("role") or "biller").strip().lower()
    password = str(payload.get("password") or "")
    is_active = bool(payload.get("is_active", True))

    if not username:
        raise ValidationError("Username is required")
    if not full_name:
        raise ValidationError("Full name is required")

    dup = conn.execute("SELECT id FROM users WHERE LOWER(username) = LOWER(?)", (username,)).fetchone()
    if dup:
        raise ValidationError(f"Username '{username}' is already taken")

    perms = normalize_permissions(role, payload.get("permissions"))
    pw_hash, salt = _hash_password(password)
    ts = now_iso()

    cur = conn.execute(
        """
        INSERT INTO users (
            username, full_name, role, password_hash, password_salt,
            permissions_json, is_active, last_login_at, last_seen_at, created_at, updated_at
        ) VALUES (?, ?, ?, ?, ?, ?, ?, '', '', ?, ?)
        """,
        (username, full_name, role, pw_hash, salt, json.dumps(perms), 1 if is_active else 0, ts, ts),
    )
    row = conn.execute("SELECT * FROM users WHERE id = ?", (cur.lastrowid,)).fetchone()
    created = _serialize_user(row, active_sessions=0)
    log_audit(conn, actor, "USER_CREATED", username, f"Role: {role}")
    return created


def update_user(
    conn: sqlite3.Connection,
    user_id: int,
    payload: dict[str, Any],
    actor: dict[str, Any],
) -> dict[str, Any]:
    """Update a user's full name, role, custom privileges, password, or active state."""
    existing = conn.execute("SELECT * FROM users WHERE id = ?", (user_id,)).fetchone()
    if not existing:
        raise LookupError("User not found")

    full_name = str(payload.get("full_name") if payload.get("full_name") is not None else existing["full_name"]).strip()
    if not full_name:
        raise ValidationError("Full name cannot be empty")

    role = str(payload.get("role") if payload.get("role") is not None else existing["role"]).strip().lower()
    is_active = bool(payload["is_active"]) if "is_active" in payload else bool(existing["is_active"])

    # Protect last active Admin from losing admin rights or being deactivated
    if existing["role"] == "admin" and (role != "admin" or not is_active):
        if _count_active_admins(conn, exclude_user_id=user_id) == 0:
            raise ValidationError("Cannot demote or suspend the last active Admin")

    existing_perms = json.loads(existing["permissions_json"])
    incoming_perms = payload.get("permissions") if "permissions" in payload else existing_perms
    perms = normalize_permissions(role, incoming_perms)

    pw_hash = existing["password_hash"]
    pw_salt = existing["password_salt"]
    new_password = str(payload.get("password") or "")
    if new_password:
        pw_hash, pw_salt = _hash_password(new_password)

    ts = now_iso()
    conn.execute(
        """
        UPDATE users SET
            full_name = ?, role = ?, password_hash = ?, password_salt = ?,
            permissions_json = ?, is_active = ?, updated_at = ?
        WHERE id = ?
        """,
        (full_name, role, pw_hash, pw_salt, json.dumps(perms), 1 if is_active else 0, ts, user_id),
    )

    if not is_active:
        conn.execute("DELETE FROM sessions WHERE user_id = ?", (user_id,))

    row = conn.execute("SELECT * FROM users WHERE id = ?", (user_id,)).fetchone()
    updated = _serialize_user(row, active_sessions=0)
    log_audit(
        conn,
        actor,
        "USER_UPDATED",
        existing["username"],
        f"Role: {role}, Active: {is_active}",
    )
    return updated


def revoke_user_sessions(conn: sqlite3.Connection, user_id: int, actor: dict[str, Any]) -> None:
    """Force sign-out all active sessions for a given user."""
    existing = conn.execute("SELECT username FROM users WHERE id = ?", (user_id,)).fetchone()
    if not existing:
        raise LookupError("User not found")
    conn.execute("DELETE FROM sessions WHERE user_id = ?", (user_id,))
    log_audit(conn, actor, "FORCE_LOGOUT", existing["username"], "Active sessions revoked")
