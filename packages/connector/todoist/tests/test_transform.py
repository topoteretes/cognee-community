"""Tests for Todoist render and reconciliation transforms."""

from cognee_community_connector_todoist.reconcile import (
    COMMENT_VOLATILE_FIELDS,
    PROJECT_VOLATILE_FIELDS,
    TASK_VOLATILE_FIELDS,
    filter_volatile_fields,
)
from cognee_community_connector_todoist.render import render_project, render_task
from tests.conftest import make_project, make_task


class TestRenderTask:
    """Tests for task → Markdown rendering."""

    def test_basic_task_renders_title_and_content(self):
        task = make_task(content="Buy groceries", description="Milk, eggs, bread")

        markdown = render_task(task)

        assert "# Buy groceries" in markdown
        assert "Milk, eggs, bread" in markdown
        assert "View in Todoist" in markdown

    def test_completed_task_shows_checkmark(self):
        task = make_task(
            content="Finished task", description="", completed_at="2026-12-01T00:00:00Z"
        )

        markdown = render_task(task)

        assert "✅" in markdown
        assert "# ✅ Finished task" in markdown

    def test_task_with_priority_and_due_shows_metadata(self):
        task = make_task(
            content="Important task",
            description="",
            priority=4,
            due="2026-12-01",
            labels=["work", "urgent"],
            project_id="456",
        )

        markdown = render_task(task)

        assert "Priority: 4" in markdown
        assert "Due: 2026-12-01" in markdown
        assert "Labels: work, urgent" in markdown
        assert "Project ID: 456" in markdown

    def test_task_without_optional_fields_renders_cleanly(self):
        task = make_task(
            content="Simple task", description="", priority=1, due=None, labels=[], project_id=None
        )

        markdown = render_task(task)

        assert "# Simple task" in markdown
        assert "Priority:" not in markdown  # Priority 1 = default, not shown
        assert "Due:" not in markdown
        assert "Labels:" not in markdown
        assert "Project ID:" not in markdown


class TestRenderProject:
    """Tests for project → Markdown rendering."""

    def test_basic_project_renders_name(self):
        project = make_project(name="Personal", is_favorite=False)

        markdown = render_project(project)

        assert "# Project: Personal" in markdown
        assert "View in Todoist" in markdown

    def test_favorite_project_shows_star(self):
        project = make_project(name="Work", is_favorite=True)

        markdown = render_project(project)

        assert "★ Favorite" in markdown


class TestFilterVolatileFields:
    """Tests for volatile field filtering (stable content hash)."""

    def test_task_volatile_fields_removed(self):
        task_dict = {
            "id": "123",
            "content": "Task",
            "child_order": 1,
            "day_order": 2,
            "order_key": "abc",
            "completed_count": 0,
            "added_at": "2026-01-01",
            "added_by_uid": "user1",
            "stable_field": "keep",
        }

        filtered = filter_volatile_fields(task_dict, TASK_VOLATILE_FIELDS)

        assert "child_order" not in filtered
        assert "day_order" not in filtered
        assert "order_key" not in filtered
        assert "completed_count" not in filtered
        assert "added_at" not in filtered
        assert "added_by_uid" not in filtered
        assert "stable_field" in filtered
        assert "content" in filtered

    def test_project_volatile_fields_removed(self):
        project_dict = {
            "id": "456",
            "name": "Project",
            "child_order": 1,
            "color": "blue",
            "view_style": "list",
            "stable_field": "keep",
        }

        filtered = filter_volatile_fields(project_dict, PROJECT_VOLATILE_FIELDS)

        assert "child_order" not in filtered
        assert "color" not in filtered
        assert "view_style" not in filtered
        assert "stable_field" in filtered
        assert "name" in filtered

    def test_comment_volatile_fields_removed(self):
        comment_dict = {
            "id": "789",
            "content": "Comment",
            "posted_at": "2026-01-01",
            "posted_by_uid": "user1",
            "stable_field": "keep",
        }

        filtered = filter_volatile_fields(comment_dict, COMMENT_VOLATILE_FIELDS)

        assert "posted_at" not in filtered
        assert "posted_by_uid" not in filtered
        assert "stable_field" in filtered
        assert "content" in filtered
