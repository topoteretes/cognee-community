"""Todoist /sync endpoint client with rate-limit resilience and cursor management."""

import asyncio
import threading
from dataclasses import dataclass, field
from datetime import UTC, datetime
from email.utils import parsedate_to_datetime
from typing import TypeVar

import httpx
from todoist_api_python.models import Comment, Project, Task

_ModelT = TypeVar("_ModelT")


def _parse_retry_after(value: str | None) -> float | None:
    """Parse a Retry-After header: delta-seconds or HTTP-date (RFC 9110 §10.2.3).

    Returns seconds to wait (>= 0), or None if the value is absent/unparseable.
    """
    if not value:
        return None
    try:
        return max(0.0, float(value))
    except ValueError:
        pass
    try:
        when = parsedate_to_datetime(value)
    except (TypeError, ValueError):
        return None
    if when is None:
        return None
    if when.tzinfo is None:
        when = when.replace(tzinfo=UTC)
    return max(0.0, (when - datetime.now(UTC)).total_seconds())


def _parse_sync_models(model_cls: type[_ModelT], payloads, deleted_ids: list[str]) -> list[_ModelT]:
    """Parse /sync payloads into SDK models, collecting deleted object ids.

    The sync endpoint reports deletions with an ``is_deleted`` flag that has
    no counterpart on the SDK models, so those entries are separated here
    for the caller's forget-on-delete handling. Remaining payloads use the
    sync API's field names, which the SDK models accept via their
    deserialization aliases (``from_dict``).
    """
    objects = []
    for payload in payloads:
        payload = dict(payload)
        if payload.pop("is_deleted", False):
            # A deleted entry without an id cannot be matched to stored
            # state; skip it rather than aborting the whole sync.
            deleted_id = payload.get("id")
            if deleted_id is not None:
                deleted_ids.append(deleted_id)
            continue
        objects.append(model_cls.from_dict(payload))
    return objects


@dataclass
class SyncResult:
    """Result from Todoist /sync endpoint."""

    sync_token: str
    items: list[Task]
    projects: list[Project]
    comments: list[Comment]
    deleted_task_ids: list[str] = field(default_factory=list)
    deleted_project_ids: list[str] = field(default_factory=list)
    deleted_comment_ids: list[str] = field(default_factory=list)


class TodoistSyncClient:
    """
    Thin wrapper around Todoist's /sync endpoint for incremental sync.

    Uses raw httpx for full control over resource_types and sync_token.
    Handles rate limits (429) with Retry-After header and exponential backoff.
    """

    BASE_URL = "https://api.todoist.com/api/v1"
    SYNC_ENDPOINT = "/sync"
    MAX_RETRIES = 3
    BASE_BACKOFF = 1.0  # seconds
    MAX_RETRY_AFTER = 60.0  # seconds; never sleep longer than this on a 429

    def __init__(self, api_token: str):
        self.api_token = api_token
        self._headers = {
            "Authorization": f"Bearer {api_token}",
            "Content-Type": "application/x-www-form-urlencoded",
        }

    def sync(self, sync_token: str = "", resource_types: list[str] | None = None) -> SyncResult:
        """
        Perform a sync request to Todoist.

        Args:
            sync_token: Cursor from previous sync (empty string for initial full sync)
            resource_types: Resources to fetch (default: items, projects, comments)

        Returns:
            SyncResult with new sync_token and parsed resource lists.
        """
        if resource_types is None:
            resource_types = ["items", "projects", "comments"]

        import json

        payload = {"sync_token": sync_token, "resource_types": json.dumps(resource_types)}

        # Run the async sync: directly when no loop is running in this
        # thread (asyncio.run creates and closes one — no leaked global
        # loop), or on a helper thread when called from async code
        # (run_until_complete on a running loop always raises).
        try:
            asyncio.get_running_loop()
        except RuntimeError:
            return asyncio.run(self._async_sync(payload))

        outcome: dict[str, object] = {}

        def _runner() -> None:
            try:
                outcome["value"] = asyncio.run(self._async_sync(payload))
            except BaseException as exc:  # noqa: BLE001 - re-raised below
                outcome["error"] = exc

        thread = threading.Thread(target=_runner, daemon=True)
        thread.start()
        thread.join()
        if "error" in outcome:
            raise outcome["error"]  # type: ignore[misc]
        return outcome["value"]  # type: ignore[return-value]

    async def _async_sync(self, payload: dict) -> SyncResult:
        async with httpx.AsyncClient(timeout=30.0) as client:
            for attempt in range(self.MAX_RETRIES + 1):
                try:
                    resp = await client.post(
                        f"{self.BASE_URL}{self.SYNC_ENDPOINT}", data=payload, headers=self._headers
                    )

                    if resp.status_code == 429:
                        if attempt >= self.MAX_RETRIES:
                            # Surface the 429 itself instead of sleeping and
                            # falling through to a generic retries-exceeded error.
                            resp.raise_for_status()
                        # Rate limited — respect Retry-After (delta-seconds or
                        # HTTP-date) capped at MAX_RETRY_AFTER, else backoff.
                        wait_time = _parse_retry_after(resp.headers.get("Retry-After"))
                        if wait_time is None:
                            wait_time = self.BASE_BACKOFF * (2**attempt)
                        await asyncio.sleep(min(wait_time, self.MAX_RETRY_AFTER))
                        continue

                    resp.raise_for_status()
                    data = resp.json()
                    if not data.get("sync_token"):
                        raise RuntimeError("Todoist sync response is missing sync_token")

                    deleted_task_ids: list[str] = []
                    deleted_project_ids: list[str] = []
                    deleted_comment_ids: list[str] = []
                    return SyncResult(
                        sync_token=data["sync_token"],
                        items=_parse_sync_models(Task, data.get("items", []), deleted_task_ids),
                        projects=_parse_sync_models(
                            Project, data.get("projects", []), deleted_project_ids
                        ),
                        comments=_parse_sync_models(
                            Comment, data.get("comments", []), deleted_comment_ids
                        ),
                        deleted_task_ids=deleted_task_ids,
                        deleted_project_ids=deleted_project_ids,
                        deleted_comment_ids=deleted_comment_ids,
                    )

                except httpx.HTTPStatusError as e:
                    if e.response.status_code >= 500 and attempt < self.MAX_RETRIES:
                        await asyncio.sleep(self.BASE_BACKOFF * (2**attempt))
                        continue
                    raise

                except httpx.RequestError:
                    if attempt < self.MAX_RETRIES:
                        await asyncio.sleep(self.BASE_BACKOFF * (2**attempt))
                        continue
                    raise

        raise RuntimeError(f"Max retries ({self.MAX_RETRIES}) exceeded for Todoist sync")
