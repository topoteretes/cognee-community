"""Pytest configuration and fixtures for Todoist connector tests."""

from unittest.mock import AsyncMock

import pytest
from todoist_api_python.models import Comment, Project, Task


def make_task(**overrides):
    """Build a Task with sane defaults; override any field per test."""
    defaults = {
        "id": "123",
        "content": "Test task",
        "description": "Test description",
        "project_id": "456",
        "section_id": None,
        "parent_id": None,
        "labels": ["test"],
        "priority": 1,
        "due": None,
        "deadline": None,
        "duration": None,
        "is_collapsed": False,
        "order": 0,
        "assignee_id": None,
        "assigner_id": None,
        "completed_at": None,
        "creator_id": "user1",
        "created_at": "2026-01-01T00:00:00Z",
        "updated_at": "2026-01-01T00:00:00Z",
    }
    defaults.update(overrides)
    return Task(**defaults)


def make_project(**overrides):
    """Build a Project with sane defaults; override any field per test."""
    defaults = {
        "id": "456",
        "name": "Test Project",
        "description": "",
        "order": 0,
        "color": "blue",
        "is_collapsed": False,
        "is_shared": False,
        "is_favorite": False,
        "is_archived": False,
        "can_assign_tasks": False,
        "view_style": "list",
        "created_at": "2026-01-01T00:00:00Z",
        "updated_at": "2026-01-01T00:00:00Z",
        "parent_id": None,
        "is_inbox_project": False,
        "workspace_id": None,
        "folder_id": None,
    }
    defaults.update(overrides)
    return Project(**defaults)


def make_comment(**overrides):
    """Build a Comment with sane defaults; override any field per test."""
    defaults = {
        "id": "789",
        "content": "Test comment",
        "poster_id": "user1",
        "posted_at": "2026-01-01T00:00:00Z",
        "task_id": "123",
        "project_id": None,
        "attachment": None,
    }
    defaults.update(overrides)
    return Comment(**defaults)


@pytest.fixture
def mock_task():
    """Create a mock Task object."""
    return make_task()


@pytest.fixture
def mock_project():
    """Create a mock Project object."""
    return make_project()


@pytest.fixture
def mock_comment():
    """Create a mock Comment object."""
    return make_comment()


@pytest.fixture
def mock_todoist_api():
    """Mock the TodoistAPIAsync for integration tests."""
    with pytest.MonkeyPatch().context() as mp:
        mock_api = AsyncMock()
        mp.setattr(
            "cognee_community_connector_todoist.client.TodoistAPIAsync", lambda token: mock_api
        )
        yield mock_api
