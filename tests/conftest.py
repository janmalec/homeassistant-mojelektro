"""Test setup: no real waiting between API requests."""

import pytest


@pytest.fixture(autouse=True)
def no_api_pauses(monkeypatch):
    monkeypatch.setattr("custom_components.mojelektro.moj_elektro_api.REQUEST_PAUSE", 0)
    monkeypatch.setattr("custom_components.mojelektro.moj_elektro_api.RATE_LIMIT_WAIT", 0)
