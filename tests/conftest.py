import pytest

from chaierww.domain import request_pacer


@pytest.fixture(autouse=True)
def _disable_request_pacing(monkeypatch):
    """测试里关掉上行节流：单测不该把时间花在 sleep 上。"""
    monkeypatch.setattr(request_pacer, "enabled", False)
    request_pacer.reset()
    yield
    request_pacer.reset()
