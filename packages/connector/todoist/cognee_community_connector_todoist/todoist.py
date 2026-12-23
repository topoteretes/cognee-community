"""Todoist DLT source — incremental sync via /sync endpoint with forget-on-delete."""

from collections.abc import Iterable

import dlt
from dlt.common import logger
from dlt.extract.resource import DltResource

from .client import SyncResult, TodoistSyncClient
from .render import render_project, render_task

DOCUMENT_SOURCE_ATTR = "todoist"


def _stored_sync_token() -> str | None:
    """Return the cursor persisted in dlt source state, if any.

    Outside a running pipeline (e.g. unit tests calling the factory
    directly) there is no state context; treat that as an initial sync.
    """
    try:
        return dlt.current.state().get("sync_token")
    except Exception:
        return None


def _store_sync_token(sync_token: str) -> None:
    """Best-effort persist of the sync cursor in dlt source state.

    State writes from a source function are discarded by dlt, so this is
    also called from each resource generator, where writes persist.
    """
    try:
        dlt.current.state()["sync_token"] = sync_token
    except Exception:
        pass


@dlt.source(name="todoist")
def todoist_source(
    api_token: str = dlt.secrets.value,
    sync_token: str | None = None,
    resource_types: list[str] | None = None,
) -> Iterable[DltResource]:
    """
    Todoist incremental sync source using the /sync endpoint.

    Args:
        api_token: Todoist API token (Bearer) — from TODOIST_API_KEY env or secrets
        sync_token: Cursor for incremental sync. If None, the cursor persisted
            in dlt state is used (initial full sync when none is stored yet).
        resource_types: Which resources to sync (default: items, projects, comments)

    Yields:
        DLT resources for tasks, projects, comments with merge write disposition.
    """
    if resource_types is None:
        resource_types = ["items", "projects", "comments"]

    client = TodoistSyncClient(api_token)

    if sync_token is None:
        sync_token = _stored_sync_token()

    # First sync: sync_token="" returns all active data + new sync_token
    # Subsequent: pass stored sync_token to get only changes
    logger.info(f"Syncing Todoist with sync_token={'<stored>' if sync_token else '<initial>'}")
    result: SyncResult = client.sync(sync_token or "", resource_types)

    # Persist new sync_token for next run (resources persist again from
    # their generator context, where dlt state writes are kept)
    _store_sync_token(result.sync_token)

    # Yield resources with merge on prefixed IDs
    if "items" in resource_types:
        yield _tasks_resource(result)
    if "projects" in resource_types:
        yield _projects_resource(result)
    if "comments" in resource_types:
        yield _comments_resource(result)


def _tasks_resource(result: SyncResult) -> DltResource:
    """Tasks (items) resource with merge on prefixed ID."""

    @dlt.resource(
        name="tasks",
        write_disposition="merge",
        primary_key="id",
        columns={
            "id": {"data_type": "text"},
            "content": {"data_type": "text"},
            "project_id": {"data_type": "text"},
            "source": {"data_type": "text"},
            "_deleted": {"data_type": "bool", "hard_delete": True},
        },
    )
    def _gen():
        _store_sync_token(result.sync_token)
        for task_id in result.deleted_task_ids:
            # Hard delete: upstream deletion removes from Cognee
            yield {"id": f"task:{task_id}", "_deleted": True}
        for item in result.items:
            yield {
                "id": f"task:{item.id}",
                "content": render_task(item),
                "project_id": f"project:{item.project_id}" if item.project_id else None,
                "source": DOCUMENT_SOURCE_ATTR,
                "_deleted": False,
            }

    return _gen()


def _projects_resource(result: SyncResult) -> DltResource:
    """Projects resource with merge on prefixed ID."""

    @dlt.resource(
        name="projects",
        write_disposition="merge",
        primary_key="id",
        columns={
            "id": {"data_type": "text"},
            "content": {"data_type": "text"},
            "source": {"data_type": "text"},
            "_deleted": {"data_type": "bool", "hard_delete": True},
        },
    )
    def _gen():
        _store_sync_token(result.sync_token)
        for project_id in result.deleted_project_ids:
            yield {"id": f"project:{project_id}", "_deleted": True}
        for project in result.projects:
            yield {
                "id": f"project:{project.id}",
                "content": render_project(project),
                "source": DOCUMENT_SOURCE_ATTR,
                "_deleted": False,
            }

    return _gen()


def _comments_resource(result: SyncResult) -> DltResource:
    """Comments resource — attached to tasks, merge on prefixed ID."""

    @dlt.resource(
        name="comments",
        write_disposition="merge",
        primary_key="id",
        columns={
            "id": {"data_type": "text"},
            "content": {"data_type": "text"},
            "task_id": {"data_type": "text"},
            "source": {"data_type": "text"},
            "_deleted": {"data_type": "bool", "hard_delete": True},
        },
    )
    def _gen():
        _store_sync_token(result.sync_token)
        for comment_id in result.deleted_comment_ids:
            yield {"id": f"comment:{comment_id}", "_deleted": True}
        for comment in result.comments:
            yield {
                "id": f"comment:{comment.id}",
                "content": comment.content,
                "task_id": f"task:{comment.task_id}" if comment.task_id else None,
                "source": DOCUMENT_SOURCE_ATTR,
                "_deleted": False,
            }

    return _gen()
