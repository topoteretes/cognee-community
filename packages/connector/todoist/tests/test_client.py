"""Tests for the Todoist /sync client: retry handling and payload parsing."""

import asyncio
from datetime import UTC, datetime, timedelta
from email.utils import format_datetime

import httpx
import pytest
from todoist_api_python.models import Task

from cognee_community_connector_todoist.client import (
    SyncResult,
    TodoistSyncClient,
    _parse_retry_after,
    _parse_sync_models,
)


class TestParseRetryAfter:
    def test_delta_seconds(self):
        assert _parse_retry_after("30") == 30.0
        assert _parse_retry_after("0") == 0.0

    def test_missing_or_garbage(self):
        assert _parse_retry_after(None) is None
        assert _parse_retry_after("") is None
        assert _parse_retry_after("soon") is None

    def test_http_date(self):
        when = datetime.now(UTC) + timedelta(seconds=90)
        wait = _parse_retry_after(format_datetime(when, usegmt=True))
        assert wait is not None
        assert 80 < wait <= 90

    def test_http_date_in_past_clamps_to_zero(self):
        when = datetime.now(UTC) - timedelta(seconds=90)
        assert _parse_retry_after(format_datetime(when, usegmt=True)) == 0.0


class TestParseSyncModelsDeleted:
    def test_deleted_entry_without_id_is_skipped(self):
        deleted: list[str] = []
        objects = _parse_sync_models(
            Task, [{"is_deleted": True}, {"is_deleted": True, "id": "t1"}], deleted
        )
        assert objects == []
        assert deleted == ["t1"]


class TestSyncFromRunningLoop:
    def test_sync_works_inside_async_code(self, monkeypatch):
        async def fake_async_sync(self, payload):
            return SyncResult(sync_token="tok", items=[], projects=[], comments=[])

        monkeypatch.setattr(TodoistSyncClient, "_async_sync", fake_async_sync)

        async def main():
            return TodoistSyncClient("token").sync()

        result = asyncio.run(main())
        assert result.sync_token == "tok"


def _resp(status: int, headers=None, json_data=None) -> httpx.Response:
    request = httpx.Request("POST", "https://api.todoist.com/api/v1/sync")
    return httpx.Response(status, headers=headers or {}, json=json_data, request=request)


class _FakeAsyncClient:
    """Stand-in for httpx.AsyncClient serving a queued list of responses."""

    responses: list[httpx.Response] = []

    def __init__(self, *args, **kwargs):
        pass

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc):
        return False

    async def post(self, url, data=None, headers=None):
        return self.responses.pop(0)


@pytest.fixture
def fake_http(monkeypatch):
    waits: list[float] = []

    async def fake_sleep(seconds):
        waits.append(seconds)

    monkeypatch.setattr(httpx, "AsyncClient", _FakeAsyncClient)
    monkeypatch.setattr(asyncio, "sleep", fake_sleep)
    yield waits
    _FakeAsyncClient.responses = []


class TestAsyncSync429:
    def test_http_date_retry_after_is_capped(self, fake_http):
        when = datetime.now(UTC) + timedelta(seconds=120)
        _FakeAsyncClient.responses = [
            _resp(429, headers={"Retry-After": format_datetime(when, usegmt=True)}),
            _resp(200, json_data={"sync_token": "x", "items": [], "projects": [], "comments": []}),
        ]
        result = TodoistSyncClient("token").sync()
        assert result.sync_token == "x"
        assert fake_http == [TodoistSyncClient.MAX_RETRY_AFTER]

    def test_final_429_surfaces_the_status_error(self, fake_http):
        _FakeAsyncClient.responses = [_resp(429, headers={"Retry-After": "2"}) for _ in range(4)]
        with pytest.raises(httpx.HTTPStatusError) as excinfo:
            TodoistSyncClient("token").sync()
        assert excinfo.value.response.status_code == 429
        assert fake_http == [2.0, 2.0, 2.0]

    def test_missing_sync_token_is_a_clear_error(self, fake_http):
        _FakeAsyncClient.responses = [
            _resp(200, json_data={"items": [], "projects": [], "comments": []})
        ]
        with pytest.raises(RuntimeError, match="missing sync_token"):
            TodoistSyncClient("token").sync()
