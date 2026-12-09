from __future__ import annotations

from fastapi.testclient import TestClient

from chaierww.api.guard import CLIENT_HEADER, DESKTOP_HEADER, TOKEN_COOKIE
from chaierww.config import DESKTOP_TOKEN_ENV, Settings, load_settings
from chaierww.main import create_app


def _client(tmp_path, **overrides) -> TestClient:
    app = create_app(Settings(home=tmp_path, api_guard=True, **overrides))
    return TestClient(app, base_url="http://127.0.0.1:57910")


def test_health_is_public(tmp_path):
    with _client(tmp_path) as client:
        assert client.get("/api/health").status_code == 200


def test_api_requires_session_cookie(tmp_path):
    with _client(tmp_path) as client:
        assert client.get("/api/scopes").status_code == 401
        session = client.get("/api/auth/session")
        assert session.status_code == 200
        assert session.json() == {"guard": True}
        assert TOKEN_COOKIE in session.cookies
        assert client.get("/api/scopes").status_code == 200


def test_bearer_token_is_accepted(tmp_path):
    with _client(tmp_path) as client:
        token = (tmp_path / "api-token").read_text(encoding="utf-8").strip()
        headers = {"Authorization": f"Bearer {token}"}
        assert client.get("/api/scopes", headers=headers).status_code == 200
        assert (
            client.get("/api/scopes", headers={"Authorization": "Bearer wrong"}).status_code
            == 401
        )


def test_host_and_origin_are_checked(tmp_path):
    with _client(tmp_path) as client:
        client.get("/api/auth/session")
        assert client.get("/api/health", headers={"host": "evil.com"}).status_code == 403
        assert (
            client.get("/api/scopes", headers={"origin": "http://evil.com"}).status_code
            == 403
        )
        assert (
            client.get(
                "/api/scopes", headers={"origin": "http://localhost:57911"}
            ).status_code
            == 200
        )
        assert (
            client.get("/api/scopes", headers={"sec-fetch-site": "cross-site"}).status_code
            == 403
        )


def test_unsafe_method_needs_client_header(tmp_path):
    with _client(tmp_path) as client:
        client.get("/api/auth/session")
        body = {"keys": ["workbuddy.daily_checkin"]}
        assert client.post("/api/activities/run", json=body).status_code == 403
        assert (
            client.post(
                "/api/activities/run",
                json=body,
                headers={CLIENT_HEADER: "web"},
            ).status_code
            == 200
        )


def test_desktop_token_blocks_local_browser(tmp_path):
    with _client(tmp_path, desktop_token="desktop-secret") as client:
        # 没有 Electron 注入的 Header：首页、健康检查和领会话都拿不到。
        assert client.get("/").status_code == 403
        assert client.get("/api/health").status_code == 403
        assert client.get("/api/auth/session").status_code == 403
        assert client.get("/api/health", headers={DESKTOP_HEADER: "wrong"}).status_code == 403

        # 桌面端请求带 Header 后正常放行。
        assert (
            client.get("/api/health", headers={DESKTOP_HEADER: "desktop-secret"}).status_code
            == 200
        )
        session = client.get(
            "/api/auth/session", headers={DESKTOP_HEADER: "desktop-secret"}
        )
        assert session.status_code == 200
        assert TOKEN_COOKIE in session.cookies
        assert (
            client.get("/api/scopes", headers={DESKTOP_HEADER: "desktop-secret"}).status_code
            == 200
        )


def test_desktop_token_alone_is_the_desktop_session(tmp_path):
    """桌面端界面走 app://，API 由主进程反代并注入密钥：那个 Header 就是会话。

    因此含 `/api/auth/session` 在内的 Cookie 都不是必需的；没有 Header 的浏览器
    依旧拿不到任何东西。
    """
    with _client(tmp_path, desktop_token="desktop-secret") as client:
        assert client.get("/api/scopes").status_code == 403
        assert (
            client.get("/api/scopes", headers={DESKTOP_HEADER: "desktop-secret"}).status_code
            == 200
        )
        # 写方法仍要显式声明是本机客户端（反 CSRF），桌面端前端会带。
        assert (
            client.post(
                "/api/accounts/import",
                json={},
                headers={DESKTOP_HEADER: "desktop-secret"},
            ).status_code
            == 403
        )
        assert (
            client.post(
                "/api/accounts/import",
                json={},
                headers={DESKTOP_HEADER: "desktop-secret", CLIENT_HEADER: "web"},
            ).status_code
            != 403
        )


def test_desktop_token_keeps_bearer_scripts_working(tmp_path):
    with _client(tmp_path, desktop_token="desktop-secret") as client:
        token = (tmp_path / "api-token").read_text(encoding="utf-8").strip()
        headers = {"Authorization": f"Bearer {token}"}
        # 本机脚本持有 api-token，等价于能读数据目录，继续放行 API。
        assert client.get("/api/scopes", headers=headers).status_code == 200
        # 但网页本身仍只给桌面壳，浏览器拿不到 SPA。
        assert client.get("/").status_code == 403


def test_load_settings_reads_desktop_token(monkeypatch, tmp_path):
    monkeypatch.setenv("CHAIERWW_HOME", str(tmp_path))
    monkeypatch.setenv(DESKTOP_TOKEN_ENV, "desktop-secret")
    assert load_settings().desktop_token == "desktop-secret"


def test_guard_off_allows_everything(tmp_path):
    app = create_app(Settings(home=tmp_path))
    with TestClient(app) as client:
        assert client.get("/api/scopes").status_code == 200
        assert client.get("/api/auth/session").json() == {"guard": False}


def test_token_file_is_stable(tmp_path):
    with _client(tmp_path) as client:
        first = (tmp_path / "api-token").read_text(encoding="utf-8").strip()
    with _client(tmp_path) as client:
        second = (tmp_path / "api-token").read_text(encoding="utf-8").strip()
        assert first == second
        assert len(first) >= 32
        assert client.get("/api/health").status_code == 200
