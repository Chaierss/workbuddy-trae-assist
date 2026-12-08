"""号池实时刷新：余额、登录态、客户端资料三段各自独立，谁失败都不拖垮别人。"""

from __future__ import annotations

from types import SimpleNamespace

from chaierww.adapters.base import ClientProfile
from chaierww.domain.pool_refresh import PoolRefreshService


class FakeRepo:
    def __init__(self, boom: bool = False) -> None:
        self.boom = boom
        self.calls: list[dict[str, object]] = []

    def update_profile(self, account_id: str, **kwargs: object) -> None:
        if self.boom:
            raise RuntimeError("写库失败")
        self.calls.append({"account_id": account_id, **kwargs})


class FakeService:
    def __init__(self, accounts: list[object]) -> None:
        self.accounts = list(accounts)

    def list_merged(self, scopes: list[str]) -> list[object]:
        return list(self.accounts)


class FakeCredits:
    def __init__(self, available: int = 1, boom: bool = False) -> None:
        self.available = available
        self.boom = boom
        self.forces: list[bool] = []

    def query_many(self, accounts: list[object], force: bool = False) -> dict[str, object]:
        self.forces.append(force)
        if self.boom:
            raise RuntimeError("上游超时")
        items: dict[str, object] = {}
        for index, account in enumerate(accounts):
            items[account.id] = SimpleNamespace(
                available=index < self.available, credits=100
            )
        return items


class FakeLoginProbes:
    def __init__(self, boom: bool = False) -> None:
        self.boom = boom
        self.calls: list[list[str]] = []

    def probe(self, account_ids: list[str] | None = None) -> dict[str, object]:
        self.calls.append(list(account_ids or []))
        if self.boom:
            raise RuntimeError("探测失败")
        return {"items": [], "total": 3, "valid": 2, "invalid": 1, "blocked": 0}


class FakeProfileAdapter:
    def __init__(self, profile: ClientProfile | None = None) -> None:
        self.profile = profile

    def profile_current(self) -> ClientProfile | None:
        return self.profile


class FakeResponse:
    def __init__(
        self, status_code: int = 200, content_type: str = "image/png", body: bytes = b"png"
    ) -> None:
        self.status_code = status_code
        self.headers = {"content-type": content_type}
        self.content = body


class FakeClient:
    def __init__(self, response: FakeResponse | Exception) -> None:
        self.response = response

    def __enter__(self) -> FakeClient:
        return self

    def __exit__(self, *_: object) -> None:
        return None

    def get(self, url: str, headers: dict[str, str] | None = None) -> FakeResponse:
        if isinstance(self.response, Exception):
            raise self.response
        return self.response


def make_account(account_id: str, external_id: str, name: str) -> SimpleNamespace:
    return SimpleNamespace(
        id=account_id,
        scope="trae-cn",
        external_id=external_id,
        display_name=name,
        avatar_path=None,
    )


def build(tmp_path, *, accounts, adapter=None, credits=None, probes=None, repo=None):
    return PoolRefreshService(
        repository=repo or FakeRepo(),
        service=FakeService(accounts),
        credits=credits or FakeCredits(),
        login_probes=probes or FakeLoginProbes(),
        adapters={"trae-cn": adapter} if adapter is not None else {},
        home=tmp_path,
        client_factory=lambda: FakeClient(FakeResponse()),
    )


def test_credits_and_login_refresh_are_reported(tmp_path) -> None:
    accounts = [make_account("a1", "uid-1", "用户 1"), make_account("a2", "uid-2", "用户 2")]
    credits = FakeCredits(available=1)
    probes = FakeLoginProbes()
    service = build(tmp_path, accounts=accounts, credits=credits, probes=probes)

    report = service.refresh()

    assert report["accounts"] == 2
    assert report["creditsUpdated"] == 1
    assert report["login"] == {"valid": 2, "invalid": 1, "blocked": 0, "unknown": 0}
    # 刷新必须绕过积分缓存，否则「刷新」拿回的仍是旧值。
    assert credits.forces == [True]
    assert probes.calls == [["a1", "a2"]]


def test_failures_do_not_break_other_sections(tmp_path) -> None:
    accounts = [make_account("a1", "uid-1", "用户 1")]
    service = build(
        tmp_path,
        accounts=accounts,
        credits=FakeCredits(boom=True),
        probes=FakeLoginProbes(boom=True),
    )

    report = service.refresh()

    assert report["creditsUpdated"] == 0
    assert report["login"]["unknown"] == 0
    assert report["changes"] == []


def test_profile_updates_name_and_avatar(tmp_path) -> None:
    accounts = [make_account("a1", "uid-1", "用户 1234")]
    adapter = FakeProfileAdapter(
        ClientProfile(
            external_id="uid-1",
            display_name="阿柴",
            avatar_url="https://cdn.example.com/a.png",
        )
    )
    repo = FakeRepo()
    service = build(tmp_path, accounts=accounts, adapter=adapter, repo=repo)

    report = service.refresh()

    assert repo.calls == [
        {"account_id": "a1", "display_name": "阿柴", "avatar_path": "avatars/a1.png"}
    ]
    assert (tmp_path / "avatars" / "a1.png").read_bytes() == b"png"
    assert report["changes"] == [{"accountId": "a1", "displayName": "阿柴", "avatar": True}]


def test_profile_matches_by_alias(tmp_path) -> None:
    accounts = [make_account("a1", "old-uid", "用户 1")]
    adapter = FakeProfileAdapter(
        ClientProfile(external_id="new-uid", display_name="新名字", aliases=("old-uid",))
    )
    repo = FakeRepo()
    service = build(tmp_path, accounts=accounts, adapter=adapter, repo=repo)

    service.refresh()

    assert repo.calls and repo.calls[0]["account_id"] == "a1"


def test_profile_without_avatar_url_only_renames(tmp_path) -> None:
    accounts = [make_account("a1", "uid-1", "用户 1")]
    adapter = FakeProfileAdapter(ClientProfile(external_id="uid-1", display_name="阿柴"))
    repo = FakeRepo()
    service = build(tmp_path, accounts=accounts, adapter=adapter, repo=repo)

    service.refresh()

    assert repo.calls == [{"account_id": "a1", "display_name": "阿柴", "avatar_path": None}]


def test_non_image_avatar_is_discarded(tmp_path) -> None:
    accounts = [make_account("a1", "uid-1", "用户 1")]
    adapter = FakeProfileAdapter(
        ClientProfile(
            external_id="uid-1",
            display_name="",
            avatar_url="https://cdn.example.com/not-an-image",
        )
    )
    repo = FakeRepo()
    service = PoolRefreshService(
        repository=repo,
        service=FakeService(accounts),
        credits=FakeCredits(),
        login_probes=FakeLoginProbes(),
        adapters={"trae-cn": adapter},
        home=tmp_path,
        client_factory=lambda: FakeClient(FakeResponse(content_type="text/html")),
    )

    service.refresh()

    # HTML 错误页不能被当成头像写进号池，也不该产生一次写库。
    assert repo.calls == []
    assert not (tmp_path / "avatars").exists()


def test_account_ids_filter_and_unknown_profile_is_ignored(tmp_path) -> None:
    accounts = [make_account("a1", "uid-1", "用户 1"), make_account("a2", "uid-2", "用户 2")]
    adapter = FakeProfileAdapter(ClientProfile(external_id="uid-9", display_name="别人"))
    repo = FakeRepo()
    service = build(tmp_path, accounts=accounts, adapter=adapter, repo=repo)

    report = service.refresh(["a2"])

    assert report["accounts"] == 1
    assert repo.calls == []
