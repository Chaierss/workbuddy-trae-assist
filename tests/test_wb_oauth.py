from __future__ import annotations

import time

from chaierww.domain.oauth import LOGIN_PENDING_CODE, OAuthSession, WorkBuddyOAuth


class _FakeResponse:
    def __init__(self, payload: dict) -> None:
        self._payload = payload

    def raise_for_status(self) -> None:
        return None

    def json(self) -> dict:
        return self._payload


class _FakeClient:
    def __init__(self, payload: dict) -> None:
        self.payload = payload

    def get(self, _url: str) -> _FakeResponse:
        return _FakeResponse(self.payload)


def _oauth_with(payload: dict) -> tuple[WorkBuddyOAuth, str]:
    oauth = WorkBuddyOAuth()
    oauth._client = _FakeClient(payload)
    login_id = "wb_test"
    oauth._sessions[login_id] = OAuthSession(
        state="state-1", expires_at=time.time() + 60
    )
    return oauth, login_id


def test_poll_keeps_waiting_on_upstream_pending_code() -> None:
    oauth, login_id = _oauth_with({"code": LOGIN_PENDING_CODE, "msg": "login ing..."})
    assert oauth.poll(login_id) == {"done": False}


def test_poll_surfaces_upstream_error_instead_of_looping() -> None:
    oauth, login_id = _oauth_with({"code": 11218, "msg": "state expired"})
    result = oauth.poll(login_id)
    assert result["done"] is True
    assert "state expired" in str(result["error"])
