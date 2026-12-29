import base64
import hashlib
import hmac
import json
import re
import secrets
import uuid
from datetime import datetime, timedelta, timezone
from typing import Any, Dict, Optional

from cryptography.fernet import Fernet, InvalidToken
from fastapi import Depends, HTTPException, Request, Response, status
from fastapi.security import OAuth2PasswordBearer
from jose import JWTError, jwt
from sqlalchemy import select

from app.core.config import settings

AUTH_COOKIE_NAME = "crowdsonic_access_token"
ACCOUNT_VAULT_COOKIE_NAME = "crowdsonic_account_vault"
MAX_VAULT_ACCOUNTS = 6

HTML_TAG_STRIP_RE = re.compile(r"<[^>]*>")
CONTROL_CHARS_RE = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f]")

oauth2_scheme = OAuth2PasswordBearer(
    tokenUrl=f"{settings.API_V1_STR}/auth/login",
    auto_error=False,
)


def is_secure_cookie_env() -> bool:
    return (settings.ENVIRONMENT or "").strip().lower() in ("production", "prod", "staging", "online")


def get_cookie_samesite_and_secure() -> tuple[str, bool]:
    samesite_mode = (settings.COOKIE_SAMESITE or "lax").strip().lower()
    if samesite_mode not in ("lax", "strict", "none"):
        samesite_mode = "lax"
    secure_flag = True if samesite_mode == "none" else is_secure_cookie_env()
    return samesite_mode, secure_flag


def _get_fernet() -> Fernet:
    """Derive a deterministic 32-byte URL-safe base64 key for Fernet from ENCRYPTION_KEY."""
    digest = hashlib.sha256(settings.ENCRYPTION_KEY.encode("utf-8")).digest()
    fernet_key = base64.urlsafe_b64encode(digest)
    return Fernet(fernet_key)


def encrypt_token(plain_token: Optional[str]) -> Optional[str]:
    """Encrypt platform OAuth access/refresh tokens or state user_id using Fernet."""
    if not plain_token:
        return None
    f = _get_fernet()
    return f.encrypt(plain_token.encode("utf-8")).decode("utf-8")


def decrypt_token(cipher_token: Optional[str], ttl: Optional[int] = None) -> Optional[str]:
    """Decrypt platform OAuth access/refresh tokens or time-bounded state user_id retrieved from database/URL."""
    if not cipher_token:
        return None
    f = _get_fernet()
    try:
        return f.decrypt(cipher_token.encode("utf-8"), ttl=ttl).decode("utf-8")
    except (InvalidToken, ValueError) as exc:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Invalid, expired, or tampered encrypted token/state",
        ) from exc


def sanitize_user_text(raw: Optional[str], max_length: int = 200, default: str = "") -> str:
    """
    Sanitize user-supplied or third-party display strings before database persistence
    to block Stored XSS tags, null bytes, and control characters.
    """
    if raw is None:
        return default
    cleaned = CONTROL_CHARS_RE.sub("", str(raw))
    cleaned = HTML_TAG_STRIP_RE.sub("", cleaned).strip()
    if not cleaned:
        return default
    return cleaned[:max_length]


def safe_json_for_html_script(payload: Dict[str, Any]) -> str:
    """
    Safely serialize a dict for embedding inside an HTML `<script>` block,
    preventing `</script>` breakout and line-separator injection.
    """
    raw_json = json.dumps(payload, ensure_ascii=False)
    return (
        raw_json.replace("<", "\\u003c")
        .replace(">", "\\u003e")
        .replace("&", "\\u0026")
        .replace("\u2028", "\\u2028")
        .replace("\u2029", "\\u2029")
    )


def escape_sql_like(raw: str) -> str:
    """Escape SQL LIKE / ILIKE wildcards (`\\`, `%`, `_`) in user search inputs."""
    return raw.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")


def hash_password(password: str) -> str:
    """Hash password using PBKDF2-HMAC-SHA256 with random 16-byte salt (120,000 iterations)."""
    salt = secrets.token_hex(16)
    dk = hashlib.pbkdf2_hmac("sha256", password.encode("utf-8"), salt.encode("utf-8"), 120_000)
    return f"{salt}${dk.hex()}"


def verify_password(plain_password: str, hashed_password: str) -> bool:
    """Verify password against PBKDF2-HMAC-SHA256 hash in constant time."""
    try:
        salt, stored_hash = hashed_password.split("$", 1)
    except ValueError:
        return False
    dk = hashlib.pbkdf2_hmac("sha256", plain_password.encode("utf-8"), salt.encode("utf-8"), 120_000)
    return hmac.compare_digest(dk.hex(), stored_hash)


def create_access_token(subject: str, extra_claims: Optional[Dict[str, Any]] = None) -> str:
    """Create a signed JWT token for user session."""
    expire = datetime.now(timezone.utc) + timedelta(minutes=settings.ACCESS_TOKEN_EXPIRE_MINUTES)
    to_encode: Dict[str, Any] = {"sub": str(subject), "exp": expire}
    if extra_claims:
        to_encode.update(extra_claims)
    return jwt.encode(to_encode, settings.SECRET_KEY, algorithm=settings.ALGORITHM)


def decode_access_token(token: str) -> Dict[str, Any]:
    """Decode and validate a signed JWT token."""
    try:
        return jwt.decode(token, settings.SECRET_KEY, algorithms=[settings.ALGORITHM])
    except JWTError as exc:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Could not validate credentials",
            headers={"WWW-Authenticate": "Bearer"},
        ) from exc


def read_account_vault_cookie(request: Optional[Request]) -> Dict[str, str]:
    """Read Fernet-encrypted `{user_id: jwt_token}` map from HttpOnly vault cookie."""
    if request is None:
        return {}
    raw_cookie = request.cookies.get(ACCOUNT_VAULT_COOKIE_NAME)
    if not raw_cookie:
        return {}
    try:
        decrypted = _get_fernet().decrypt(raw_cookie.encode("utf-8")).decode("utf-8")
        parsed = json.loads(decrypted)
        if isinstance(parsed, dict):
            return {str(k): str(v) for k, v in parsed.items() if k and v}
    except Exception:
        return {}
    return {}


def set_auth_cookies(
    response: Response,
    user_id: str,
    access_token: str,
    request: Optional[Request] = None,
) -> None:
    """
    Persist the active session JWT and multi-account switcher vault exclusively in
    `HttpOnly` cookies so JavaScript / XSS can never read account tokens from `localStorage`.
    """
    max_age = settings.ACCESS_TOKEN_EXPIRE_MINUTES * 60
    samesite_mode, secure_flag = get_cookie_samesite_and_secure()

    response.set_cookie(
        key=AUTH_COOKIE_NAME,
        value=access_token,
        max_age=max_age,
        httponly=True,
        secure=secure_flag,
        samesite=samesite_mode,  # type: ignore[arg-type]
        path="/",
    )

    vault = read_account_vault_cookie(request)
    vault.pop(str(user_id), None)
    vault[str(user_id)] = access_token
    while len(vault) > MAX_VAULT_ACCOUNTS:
        oldest_key = next(iter(vault))
        vault.pop(oldest_key, None)

    encrypted_vault = encrypt_token(json.dumps(vault))
    if encrypted_vault:
        response.set_cookie(
            key=ACCOUNT_VAULT_COOKIE_NAME,
            value=encrypted_vault,
            max_age=max_age,
            httponly=True,
            secure=secure_flag,
            samesite=samesite_mode,  # type: ignore[arg-type]
            path="/",
        )


def clear_active_auth_cookie(response: Response) -> None:
    """Clear the active HttpOnly session cookie with matching security attributes."""
    samesite_mode, secure_flag = get_cookie_samesite_and_secure()
    response.delete_cookie(
        key=AUTH_COOKIE_NAME,
        path="/",
        httponly=True,
        secure=secure_flag,
        samesite=samesite_mode,  # type: ignore[arg-type]
    )


def remove_account_from_vault_cookie(
    response: Response,
    request: Optional[Request],
    user_id: str,
    clear_active: bool = True,
) -> None:
    """
    Remove a deleted `user_id` entry from the Fernet-encrypted `crowdsonic_account_vault`
    HttpOnly cookie, and clear the active session cookie when `clear_active` is True.
    """
    if clear_active:
        clear_active_auth_cookie(response)
    samesite_mode, secure_flag = get_cookie_samesite_and_secure()
    vault = read_account_vault_cookie(request)
    vault.pop(str(user_id), None)

    if not vault:
        response.delete_cookie(
            key=ACCOUNT_VAULT_COOKIE_NAME,
            path="/",
            httponly=True,
            secure=secure_flag,
            samesite=samesite_mode,  # type: ignore[arg-type]
        )
        return

    encrypted_vault = encrypt_token(json.dumps(vault))
    if encrypted_vault:
        max_age = settings.ACCESS_TOKEN_EXPIRE_MINUTES * 60
        response.set_cookie(
            key=ACCOUNT_VAULT_COOKIE_NAME,
            value=encrypted_vault,
            max_age=max_age,
            httponly=True,
            secure=secure_flag,
            samesite=samesite_mode,  # type: ignore[arg-type]
            path="/",
        )
    else:
        response.delete_cookie(
            key=ACCOUNT_VAULT_COOKIE_NAME,
            path="/",
            httponly=True,
            secure=secure_flag,
            samesite=samesite_mode,  # type: ignore[arg-type]
        )


def parse_uuid(value: Any) -> uuid.UUID:
    """Safely parse a string or UUID into a uuid.UUID instance."""
    if isinstance(value, uuid.UUID):
        return value
    try:
        return uuid.UUID(str(value))
    except (ValueError, TypeError) as exc:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Invalid UUID format",
        ) from exc


async def get_current_user(
    request: Request,
    bearer_token: Optional[str] = Depends(oauth2_scheme),
):
    """
    FastAPI dependency returning the authenticated active User (UUID PK) from either
    the `HttpOnly` session cookie (`crowdsonic_access_token`) OR `Authorization: Bearer <jwt>`.
    (URL query `?token=` is intentionally rejected to prevent token leakage in server logs.)
    """
    from app.models.base import AsyncSessionLocal
    from app.models.user import User

    cookie_token = request.cookies.get(AUTH_COOKIE_NAME)
    token = cookie_token or bearer_token
    if not token:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Authentication required",
            headers={"WWW-Authenticate": "Bearer"},
        )
    payload = decode_access_token(token)
    sub = payload.get("sub")
    if not sub:
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="Invalid token payload")

    user_uuid = parse_uuid(sub)
    async with AsyncSessionLocal() as session:
        result = await session.execute(select(User).where(User.id == user_uuid))
        user = result.scalar_one_or_none()
        if not user:
            raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="User not found")
        if not user.is_active:
            raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="此帳號已被停用")
        return user


async def get_optional_user(
    request: Request,
    bearer_token: Optional[str] = Depends(oauth2_scheme),
):
    """FastAPI dependency returning the authenticated active User if present, or None for guest users."""
    if not request.cookies.get(AUTH_COOKIE_NAME) and not bearer_token:
        return None
    try:
        return await get_current_user(request=request, bearer_token=bearer_token)
    except HTTPException:
        return None
