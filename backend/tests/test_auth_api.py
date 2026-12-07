"""使用者登入（ADR-0020、ADR-0037）：dev-login、session 與 current_user。"""

import base64
import hashlib
import json
from collections.abc import AsyncGenerator
from typing import Any

import pytest
from app.api.main import build_api_router
from app.core import auth
from app.core.config import Settings, settings
from app.core.db import get_session
from app.models import User, UserSession
from fastapi import FastAPI, Request
from httpx import ASGITransport, AsyncClient
from pydantic import SecretStr
from sqlalchemy.ext.asyncio import AsyncEngine
from sqlmodel import func
from sqlmodel import select as sm_select
from sqlmodel.ext.asyncio.session import AsyncSession
from starlette.middleware.sessions import SessionMiddleware

from tests.google_support import GOOGLE_SETTINGS, use_google_settings


def make_settings(**kw: Any) -> Settings:
    """不讀 .env 的 Settings，測試才不受開發者本機設定影響。"""
    return Settings(_env_file=None, **kw)  # pyright: ignore[reportCallIssue]


def make_app(environment: str = "local", dev_login: bool = True) -> FastAPI:
    app = FastAPI()
    app.add_middleware(SessionMiddleware, secret_key="test-secret", same_site="lax")
    app.include_router(
        build_api_router(environment, dev_login), prefix=settings.API_V1_STR
    )
    return app


@pytest.fixture
async def auth_client(engine: AsyncEngine) -> AsyncGenerator[AsyncClient]:
    app = make_app()

    async def override_get_session() -> AsyncGenerator[AsyncSession]:
        async with AsyncSession(engine, expire_on_commit=False) as session:
            yield session

    app.dependency_overrides[get_session] = override_get_session
    async with AsyncClient(
        transport=ASGITransport(app=app), base_url=f"http://test{settings.API_V1_STR}"
    ) as client:
        yield client


async def user_count(session: AsyncSession) -> int:
    return (await session.exec(sm_select(func.count()).select_from(User))).one()


# ---- 純邏輯 ----


def test_dev_login_never_works_in_production() -> None:
    def enabled(environment: str, flag: bool) -> bool:
        return make_settings(
            ENVIRONMENT=environment, DEV_LOGIN_ENABLED=flag
        ).dev_login_enabled

    assert enabled("local", True)
    assert not enabled("local", False)  # 沒明確打開就是關的
    assert not enabled("production", True)


def paths(environment: str, dev_login: bool) -> set[str]:
    return set(make_app(environment, dev_login).openapi()["paths"])


def test_dev_login_route_is_only_registered_when_allowed() -> None:
    route = f"{settings.API_V1_STR}/auth/dev-login"
    assert route in paths("local", True)
    assert route not in paths("local", False)
    assert route not in paths("production", True)  # 就算旗標打開，正式環境也不註冊


def test_production_requires_login_settings() -> None:
    def check(**kw: Any) -> None:
        make_settings(ENVIRONMENT="production", **kw).check_auth_settings()

    complete = {"SESSION_SECRET": SecretStr("s"), **GOOGLE_SETTINGS}
    check(**complete)
    for name in complete:
        with pytest.raises(ValueError, match=name):
            check(**{k: v for k, v in complete.items() if k != name})
    # 非正式環境缺設定只是功能不能用，不擋啟動
    make_settings(ENVIRONMENT="local").check_auth_settings()


def test_production_rejects_a_malformed_encryption_key() -> None:
    settings_ = make_settings(
        ENVIRONMENT="production",
        SESSION_SECRET=SecretStr("s"),
        **{**GOOGLE_SETTINGS, "TOKEN_ENCRYPTION_KEY": SecretStr("not-a-fernet-key")},
    )
    with pytest.raises(ValueError, match="TOKEN_ENCRYPTION_KEY"):
        settings_.check_auth_settings()


def test_google_login_needs_every_google_setting() -> None:
    assert make_settings(**GOOGLE_SETTINGS).google_login_enabled
    for name in GOOGLE_SETTINGS:
        partial = {k: v for k, v in GOOGLE_SETTINGS.items() if k != name}
        assert not make_settings(**partial).google_login_enabled


# ---- 登入狀態 ----


async def test_me_requires_login(auth_client: AsyncClient) -> None:
    assert (await auth_client.get("/auth/me")).status_code == 401


async def test_config_reports_what_is_available(
    auth_client: AsyncClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    # 不受本機 .env 影響
    monkeypatch.setattr(settings, "DEV_LOGIN_ENABLED", False)
    monkeypatch.setattr(settings, "GOOGLE_CLIENT_ID", None)
    assert (await auth_client.get("/auth/config")).json() == {
        "dev_login": False,
        "google_login": False,
    }
    monkeypatch.setattr(settings, "DEV_LOGIN_ENABLED", True)
    use_google_settings(monkeypatch)
    assert (await auth_client.get("/auth/config")).json() == {
        "dev_login": True,
        "google_login": True,
    }


async def test_dev_login_then_me_then_logout(
    auth_client: AsyncClient, session: AsyncSession
) -> None:
    login = await auth_client.post("/auth/dev-login", json={"email": "Dev@Example.com"})
    assert login.status_code == 200
    assert login.json()["email"] == "dev@example.com"
    assert login.json()["login_provider"] == "dev"

    me = await auth_client.get("/auth/me")
    assert me.status_code == 200
    assert me.json() == login.json()

    assert (await auth_client.post("/auth/logout")).status_code == 204
    assert (await auth_client.get("/auth/me")).status_code == 401
    assert await user_count(session) == 1  # 登出不刪使用者


async def test_dev_login_reuses_the_same_user(
    auth_client: AsyncClient, session: AsyncSession
) -> None:
    first = (
        await auth_client.post("/auth/dev-login", json={"email": "a@x.com"})
    ).json()
    again = (
        await auth_client.post("/auth/dev-login", json={"email": "A@x.com"})
    ).json()
    other = (
        await auth_client.post("/auth/dev-login", json={"email": "b@x.com"})
    ).json()
    assert first["id"] == again["id"] != other["id"]
    assert await user_count(session) == 2


@pytest.mark.parametrize("email", ["", "no-at-sign", "a@", "@b.com", "a b@c.com"])
async def test_dev_login_rejects_bad_email(
    auth_client: AsyncClient, email: str
) -> None:
    assert (
        await auth_client.post("/auth/dev-login", json={"email": email})
    ).status_code == 422


async def test_session_of_a_deleted_user_is_rejected(
    auth_client: AsyncClient, session: AsyncSession
) -> None:
    await auth_client.post("/auth/dev-login", json={"email": "gone@x.com"})
    user = (await session.exec(sm_select(User))).one()
    await session.delete(user)
    await session.commit()
    assert (await auth_client.get("/auth/me")).status_code == 401


async def test_a_tampered_session_cookie_is_rejected(auth_client: AsyncClient) -> None:
    await auth_client.post("/auth/dev-login", json={"email": "a@x.com"})
    value = auth_client.cookies["session"]
    use_cookie(auth_client, value[:-4] + "AAAA")  # 簽章對不上
    assert (await auth_client.get("/auth/me")).status_code == 401


# ---- 可撤銷的 session ----


async def dev_login_cookie(client: AsyncClient, email: str = "a@x.com") -> str:
    """以測試登入拿到一個新的 session cookie（等於一台新裝置）。"""
    client.cookies.clear()
    await client.post("/auth/dev-login", json={"email": email})
    return client.cookies["session"]


def use_cookie(client: AsyncClient, cookie: str) -> None:
    """讓 client 只帶指定的 cookie（模擬複製走的 cookie）。"""
    client.cookies.clear()
    client.cookies.set("session", cookie)


async def me_with_cookie(client: AsyncClient, cookie: str) -> int:
    """帶著指定的 cookie 打受保護端點。"""
    use_cookie(client, cookie)
    return (await client.get("/auth/me")).status_code


async def logout_with_cookie(client: AsyncClient, cookie: str) -> int:
    use_cookie(client, cookie)
    return (await client.post("/auth/logout")).status_code


async def test_logout_revokes_only_that_session(auth_client: AsyncClient) -> None:
    laptop = await dev_login_cookie(auth_client)
    phone = await dev_login_cookie(auth_client)
    assert laptop != phone

    assert await logout_with_cookie(auth_client, laptop) == 204

    assert await me_with_cookie(auth_client, laptop) == 401  # 複製的 cookie 不能重放
    assert await me_with_cookie(auth_client, phone) == 200
    assert await logout_with_cookie(auth_client, laptop) == 204  # 重複登出沒事
    assert await me_with_cookie(auth_client, phone) == 200


async def test_an_expired_session_is_rejected(
    auth_client: AsyncClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    # 只讓伺服器端的期限過期；cookie 的簽章仍在有效期內
    monkeypatch.setattr(auth, "SESSION_MAX_AGE", -1)
    cookie = await dev_login_cookie(auth_client)
    assert await me_with_cookie(auth_client, cookie) == 401


async def test_a_legacy_signed_cookie_is_rejected(
    engine: AsyncEngine, session: AsyncSession
) -> None:
    """切換前的 cookie 只有簽章過的 user_id：簽章正確也不算登入。"""
    app = make_app()

    @app.get("/issue-legacy-cookie")
    async def issue(request: Request, user_id: str) -> None:
        request.session["user_id"] = user_id

    async def override_get_session() -> AsyncGenerator[AsyncSession]:
        async with AsyncSession(engine, expire_on_commit=False) as db:
            yield db

    app.dependency_overrides[get_session] = override_get_session
    user = User(email="old@x.com")
    session.add(user)
    await session.commit()

    async with AsyncClient(
        transport=ASGITransport(app=app), base_url="http://test"
    ) as client:
        await client.get("/issue-legacy-cookie", params={"user_id": str(user.id)})
        assert client.cookies["session"]
        me = await client.get(f"{settings.API_V1_STR}/auth/me")

    assert me.status_code == 401


async def test_logging_in_again_replaces_this_browsers_session(
    auth_client: AsyncClient,
) -> None:
    first = await dev_login_cookie(auth_client)
    await auth_client.post(
        "/auth/dev-login", json={"email": "a@x.com"}
    )  # 帶著舊 cookie
    assert await me_with_cookie(auth_client, first) == 401


async def test_login_clears_out_expired_sessions(
    auth_client: AsyncClient,
    session: AsyncSession,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    with monkeypatch.context() as m:
        m.setattr(auth, "SESSION_MAX_AGE", -1)
        await dev_login_cookie(auth_client, "stale@x.com")
    live = await dev_login_cookie(auth_client, "live@x.com")
    await dev_login_cookie(auth_client, "new@x.com")

    rows = (await session.exec(sm_select(UserSession))).all()
    assert len(rows) == 2  # 過期的那筆清掉了
    assert await me_with_cookie(auth_client, live) == 200


async def test_the_session_credential_is_stored_only_as_a_digest(
    auth_client: AsyncClient, session: AsyncSession
) -> None:
    cookie = await dev_login_cookie(auth_client)
    # Starlette 的 cookie：base64(JSON).時間.簽章
    token = json.loads(base64.b64decode(cookie.split(".")[0]))["session_token"]
    row = (await session.exec(sm_select(UserSession))).one()
    assert len(token) >= 43  # 32 bytes 的隨機值
    assert row.token_hash == hashlib.sha256(token.encode()).hexdigest()
    assert token not in row.model_dump_json()


async def test_logout_keeps_access_tokens(auth_client: AsyncClient) -> None:
    await dev_login_cookie(auth_client)
    created = await auth_client.post("/me/api-tokens", json={"name": "助理"})
    assert created.status_code == 201, created.text
    await auth_client.post("/auth/logout")
    await dev_login_cookie(auth_client)
    [token] = (await auth_client.get("/me/api-tokens")).json()
    assert token["revoked_at"] is None
