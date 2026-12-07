"""Security helpers: password hashing, face data encryption, per-tab tokens, and RBAC decorators."""
from functools import wraps
from typing import Optional

from cryptography.fernet import Fernet
from flask import current_app, g, jsonify, redirect, request, session, url_for
from itsdangerous import BadSignature, SignatureExpired, URLSafeTimedSerializer
from werkzeug.security import check_password_hash, generate_password_hash


def hash_password(raw_password: str) -> str:
    """Hash a plaintext password securely using Werkzeug."""
    return generate_password_hash(raw_password, method="pbkdf2:sha256", salt_length=16)


def verify_password(password_hash: str, raw_password: str) -> bool:
    """Verify a plaintext password against its stored hash."""
    if not password_hash or not raw_password:
        return False
    return check_password_hash(password_hash, raw_password)


def _get_fernet() -> Fernet:
    key = current_app.config["FACE_ENCRYPTION_KEY"]
    if isinstance(key, str):
        key = key.encode("ascii")
    return Fernet(key)


def encrypt_bytes(data: bytes) -> bytes:
    """Encrypt sensitive biometric face data for storage."""
    return _get_fernet().encrypt(data)


def decrypt_bytes(token: bytes) -> bytes:
    """Decrypt protected biometric face data."""
    return _get_fernet().decrypt(token)


def _tab_serializer() -> URLSafeTimedSerializer:
    return URLSafeTimedSerializer(current_app.config["SECRET_KEY"], salt="hostel-tab-auth")


def issue_tab_token(user_id: int, username: str, role: str) -> str:
    """Issue a signed per-tab session token so multiple roles can stay active simultaneously in separate tabs."""
    return _tab_serializer().dumps({"uid": int(user_id), "username": username, "role": role})


def resolve_tab_token(token: str) -> Optional[dict]:
    """Validate and decode a signed per-tab session token."""
    if not token:
        return None
    try:
        data = _tab_serializer().loads(token, max_age=86400 * 7)
        uid = data.get("uid")
        role = data.get("role")
        if uid is None or not role:
            return None
        return {
            "user_id": int(uid),
            "username": data.get("username") or "",
            "role": str(role),
            "via": "tab_token",
        }
    except (BadSignature, SignatureExpired, TypeError, ValueError):
        return None


def get_request_auth() -> Optional[dict]:
    """Resolve authenticated user identity from per-tab token first, then Flask cookie session."""
    cached = getattr(g, "_resolved_auth", False)
    if cached is not False:
        return cached

    raw_token = (
        request.headers.get("X-Tab-Token")
        or request.args.get("tab_token")
        or ""
    ).strip()
    if raw_token:
        auth = resolve_tab_token(raw_token)
        g._resolved_auth = auth
        return auth

    uid = session.get("user_id")
    role = session.get("role")
    if uid is not None and role:
        auth = {
            "user_id": int(uid),
            "username": session.get("username") or "",
            "role": str(role),
            "via": "session",
        }
        g._resolved_auth = auth
        return auth

    g._resolved_auth = None
    return None


def current_user_id() -> Optional[int]:
    """Return authenticated user ID for the current request (tab token or session)."""
    auth = get_request_auth()
    return int(auth["user_id"]) if auth else None


def current_user_role() -> Optional[str]:
    """Return authenticated user role for the current request (tab token or session)."""
    auth = get_request_auth()
    return auth["role"] if auth else None


def login_required(fn):
    """Require an authenticated user for API or page routes."""

    @wraps(fn)
    def wrapper(*args, **kwargs):
        if not get_request_auth():
            if request.path.startswith("/api/"):
                return jsonify({"ok": False, "error": "Authentication required"}), 401
            return redirect(url_for("login_page"))
        return fn(*args, **kwargs)

    return wrapper


def role_required(*allowed_roles: str):
    """Restrict access to users whose role is in allowed_roles."""

    def decorator(fn):
        @wraps(fn)
        def wrapper(*args, **kwargs):
            auth = get_request_auth()
            if not auth:
                if request.path.startswith("/api/"):
                    return jsonify({"ok": False, "error": "Authentication required"}), 401
                return redirect(url_for("login_page"))
            if auth["role"] not in allowed_roles:
                if request.path.startswith("/api/"):
                    return (
                        jsonify(
                            {
                                "ok": False,
                                "error": f"Access denied. Required role: {', '.join(allowed_roles)}",
                            }
                        ),
                        403,
                    )
                return redirect(url_for("dashboard_page"))
            return fn(*args, **kwargs)

        return wrapper

    return decorator
