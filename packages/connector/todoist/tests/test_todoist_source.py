"""Tests for Todoist DLT source factory."""

from unittest.mock import Mock, patch

from cognee_community_connector_todoist import todoist_source
from cognee_community_connector_todoist.client import SyncResult
from cognee_community_connector_todoist.todoist import (
    DOCUMENT_SOURCE_ATTR,
    _comments_resource,
    _projects_resource,
    _tasks_resource,
)
from tests.conftest import make_comment, make_project, make_task


def _empty_result(**overrides):
    defaults = {"sync_token": "token", "items": [], "projects": [], "comments": []}
    defaults.update(overrides)
    return SyncResult(**defaults)


def _resource_rows(source):
    return [list(resource) for resource in source.resources.values()]


class TestTodoistSource:
    """Unit tests for the todoist_source factory."""

    def test_source_has_correct_name(self):
        # Accessing .name executes the factory, so mock the sync client.
        with patch(
            "cognee_community_connector_todoist.todoist.TodoistSyncClient"
        ) as mock_client_class:
            mock_client_class.return_value.sync.return_value = _empty_result()

            source = todoist_source(api_token="test-token")
            assert source.name == "todoist"

    def test_source_yields_three_resources_by_default(self):
        # Mock the client to avoid network calls
        with patch(
            "cognee_community_connector_todoist.todoist.TodoistSyncClient"
        ) as mock_client_class:
            mock_client = Mock()
            mock_client.sync.return_value = _empty_result(sync_token="new-token")
            mock_client_class.return_value = mock_client

            source = todoist_source(api_token="test-token")
            resources = list(source.resources.values())
            _resource_rows(source)

            assert len(resources) == 3
            resource_names = [r.name for r in resources]
            assert "tasks" in resource_names
            assert "projects" in resource_names
            assert "comments" in resource_names

    def test_source_persists_sync_token(self):
        with (
            patch(
                "cognee_community_connector_todoist.todoist.TodoistSyncClient"
            ) as mock_client_class,
            patch("cognee_community_connector_todoist.todoist._store_sync_token") as store_token,
        ):
            mock_client = Mock()
            mock_client.sync.return_value = _empty_result(sync_token="persisted-token-123")
            mock_client_class.return_value = mock_client

            source = todoist_source(api_token="test-token")
            _resource_rows(source)  # consume

            # No stored cursor outside a pipeline, so this is an initial sync,
            # and the new cursor must be handed back to dlt state storage.
            mock_client.sync.assert_called_once_with("", ["items", "projects", "comments"])
            store_token.assert_any_call("persisted-token-123")

    def test_source_uses_explicit_sync_token(self):
        with patch(
            "cognee_community_connector_todoist.todoist.TodoistSyncClient"
        ) as mock_client_class:
            mock_client = Mock()
            mock_client.sync.return_value = _empty_result(sync_token="new-token")
            mock_client_class.return_value = mock_client

            source = todoist_source(api_token="test-token", sync_token="explicit-token")
            _resource_rows(source)  # consume

            mock_client.sync.assert_called_once_with(
                "explicit-token", ["items", "projects", "comments"]
            )

    def test_source_respects_resource_types_filter(self):
        with patch(
            "cognee_community_connector_todoist.todoist.TodoistSyncClient"
        ) as mock_client_class:
            mock_client = Mock()
            mock_client.sync.return_value = _empty_result()
            mock_client_class.return_value = mock_client

            source = todoist_source(api_token="test-token", resource_types=["items", "projects"])
            resources = list(source.resources.values())
            _resource_rows(source)

            assert len(resources) == 2
            resource_names = [r.name for r in resources]
            assert "tasks" in resource_names
            assert "projects" in resource_names
            assert "comments" not in resource_names


class TestTasksResource:
    """Tests for the tasks resource generator."""

    def test_active_task_yields_document_with_content(self):
        task = make_task(content="Buy groceries", description="Milk, eggs, bread", project_id="456")

        result = _empty_result(items=[task])

        resource = _tasks_resource(result)
        rows = list(resource)

        assert len(rows) == 1
        row = rows[0]
        assert row["id"] == "task:123"
        assert "Buy groceries" in row["content"]
        assert row["project_id"] == "project:456"
        assert row["source"] == DOCUMENT_SOURCE_ATTR
        assert row["_deleted"] is False

    def test_deleted_task_yields_deleted_marker(self):
        result = _empty_result(deleted_task_ids=["123"])

        resource = _tasks_resource(result)
        rows = list(resource)

        assert len(rows) == 1
        row = rows[0]
        assert row["id"] == "task:123"
        assert row["_deleted"] is True
        assert "content" not in row  # Deleted rows only need ID + _deleted

    def test_completed_task_retained_not_deleted(self):
        """Completed (checked) tasks should be retained, not marked deleted."""
        task = make_task(
            content="Finished task", description="", completed_at="2026-12-01T00:00:00Z"
        )

        result = _empty_result(items=[task])

        resource = _tasks_resource(result)
        rows = list(resource)

        assert len(rows) == 1
        row = rows[0]
        assert row["_deleted"] is False
        assert "Finished task" in row["content"]


class TestProjectsResource:
    """Tests for the projects resource generator."""

    def test_active_project_yields_document(self):
        project = make_project(name="Personal")

        result = _empty_result(projects=[project])

        resource = _projects_resource(result)
        rows = list(resource)

        assert len(rows) == 1
        row = rows[0]
        assert row["id"] == "project:456"
        assert "Personal" in row["content"]
        assert row["source"] == DOCUMENT_SOURCE_ATTR
        assert row["_deleted"] is False

    def test_deleted_project_yields_deleted_marker(self):
        result = _empty_result(deleted_project_ids=["456"])

        resource = _projects_resource(result)
        rows = list(resource)

        assert len(rows) == 1
        row = rows[0]
        assert row["id"] == "project:456"
        assert row["_deleted"] is True


class TestCommentsResource:
    """Tests for the comments resource generator."""

    def test_comment_yields_document(self):
        comment = make_comment(content="This is a comment", task_id="123")

        result = _empty_result(comments=[comment])

        resource = _comments_resource(result)
        rows = list(resource)

        assert len(rows) == 1
        row = rows[0]
        assert row["id"] == "comment:789"
        assert row["content"] == "This is a comment"
        assert row["task_id"] == "task:123"
        assert row["source"] == DOCUMENT_SOURCE_ATTR
        assert row["_deleted"] is False
