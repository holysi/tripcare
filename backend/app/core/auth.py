"""使用者登入（ADR-0020、ADR-0037）：session 的建立、驗證、撤銷，以及使用者的建立。

cookie 由 SessionMiddleware 簽章；登入狀態只放一個隨機憑證，是否有效以資料庫為準。
"""

import hashlib
import secrets
from datetime import UTC, datetime, timedelta

from fastapi import Request
from sqlmodel import col, delete, select
from sqlmodel.ext.asyncio.session import AsyncSession

from app.core.config import Settings, settings
from app.models import Identity, User, UserSession

# 秒；cookie 與簽章的有效期，也是一次登入的最長壽命（從登入起算，使用中不延長）
SESSION_MAX_AGE = 14 * 24 * 60 * 60
_TOKEN_KEY = "session_token"  # 憑證在 cookie session 裡的欄位

# 沒設 SESSION_SECRET 的非正式環境用：每次啟動都不同，重啟後舊的 session 失效。
# 正式環境缺它會在啟動時被 check_auth_settings 擋下。
_EPHEMERAL_SECRET = secrets.token_hex(32)


def session_secret(s: Settings = settings) -> str:
    if s.SESSION_SECRET is not None:
        return s.SESSION_SECRET.get_secret_value()
    return _EPHEMERAL_SECRET


def _digest(token: str) -> str:
    return hashlib.sha256(token.encode()).hexdigest()


def _session_token(request: Request) -> str | None:
    token = request.session.get(_TOKEN_KEY)
    return token if isinstance(token, str) else None


async def start_session(db: AsyncSession, request: Request, user: User) -> None:
    """登入：建立一個新的 session，並換掉 cookie 裡原有的內容（含它原本的 session）。"""
    await end_session(db, request)
    # 過期資料的清理：只有登入會新增資料列，在這裡順便刪就不會一直累積，不需要排程
    await db.exec(
        delete(UserSession).where(col(UserSession.expires_at) <= datetime.now(UTC))
    )
    token = secrets.token_urlsafe(32)
    db.add(
        UserSession(
            user_id=user.id,
            token_hash=_digest(token),
            expires_at=datetime.now(UTC) + timedelta(seconds=SESSION_MAX_AGE),
        )
    )
    await db.commit()
    request.session[_TOKEN_KEY] = token


async def session_user(db: AsyncSession, request: Request) -> User | None:
    """cookie 對應的使用者；沒有憑證、已撤銷、已過期或使用者不在了都回 None。"""
    token = _session_token(request)
    if token is None:
        return None
    return (
        await db.exec(
            select(User)
            .join(UserSession, col(UserSession.user_id) == col(User.id))
            .where(
                UserSession.token_hash == _digest(token),
                UserSession.expires_at > datetime.now(UTC),
            )
        )
    ).first()


async def end_session(db: AsyncSession, request: Request) -> None:
    """撤銷 cookie 目前的 session 並清空 cookie；沒有 session 時什麼都不做。"""
    token = _session_token(request)
    if token is not None:
        await db.exec(
            delete(UserSession).where(col(UserSession.token_hash) == _digest(token))
        )
        await db.commit()
    request.session.clear()


async def upsert_user(
    session: AsyncSession,
    provider: str,
    provider_user_id: str,
    email: str,
    name: str | None,
    email_verified: bool = False,
) -> User:
    """以（提供者，提供者的帳號識別）找使用者；email 或名稱變了就更新，沒有就建立。"""
    identity = (
        await session.exec(
            select(Identity).where(
                Identity.provider == provider,
                Identity.provider_user_id == provider_user_id,
            )
        )
    ).first()
    user = await session.get(User, identity.user_id) if identity else None
    if user is None:
        user = User(email=email, name=name)
        session.add(user)
        await session.flush()
        identity = Identity(
            user_id=user.id, provider=provider, provider_user_id=provider_user_id
        )
    else:
        user.email = email
        user.name = name
        session.add(user)
    assert identity is not None
    identity.provider_email = email
    identity.email_verified = email_verified
    identity.last_used_at = datetime.now(UTC)
    session.add(identity)
    await session.commit()
    await session.refresh(user)
    return user
