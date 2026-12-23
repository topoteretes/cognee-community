"""Regression test for #493: different database_name must yield separate instances."""

import os

import pytest

from cognee_community_graph_adapter_networkx import NetworkXAdapter


@pytest.fixture(autouse=True)
def _clear_singletons():
    """Reset the per-database singleton cache between tests."""
    NetworkXAdapter._instances.clear()
    yield
    NetworkXAdapter._instances.clear()


def test_different_database_names_produce_separate_instances(tmp_path):
    alpha_path = str(tmp_path / "alpha")
    beta_path = str(tmp_path / "beta")

    a = NetworkXAdapter(None, None, None, alpha_path)
    b = NetworkXAdapter(None, None, None, beta_path)

    assert a is not b
    assert a.filename != b.filename
    assert a.filename == f"{alpha_path}.pkl"
    assert b.filename == f"{beta_path}.pkl"


def test_same_database_name_reuses_instance(tmp_path):
    db = str(tmp_path / "shared")

    first = NetworkXAdapter(None, None, None, db)
    second = NetworkXAdapter(None, None, None, db)

    assert first is second


def test_default_database_name_when_empty():
    a = NetworkXAdapter(None, None, None, "")
    b = NetworkXAdapter(None, None, None, "")

    assert a is b
    assert a.database_name == "cognee_graph"


def test_reconstruct_same_name_keeps_in_memory_graph(tmp_path):
    """Re-constructing with the same database_name must return the existing
    instance together with any data already added to its in-memory graph."""
    db = str(tmp_path / "alpha")

    first = NetworkXAdapter(None, None, None, db)
    first.graph.add_edge("A", "B", key="relates_to")

    second = NetworkXAdapter(None, None, None, db)

    assert second is first
    assert second.graph.has_edge("A", "B", key="relates_to")


@pytest.mark.asyncio
async def test_write_through_one_instance_does_not_affect_other(tmp_path):
    alpha_path = str(tmp_path / "alpha")
    beta_path = str(tmp_path / "beta")

    a = NetworkXAdapter(None, None, None, alpha_path)
    b = NetworkXAdapter(None, None, None, beta_path)

    a.graph.add_node("only_in_alpha", label="alpha")
    await a.save_graph_to_file()

    assert a.graph.has_node("only_in_alpha")
    assert not b.graph.has_node("only_in_alpha")

    assert os.path.exists(a.filename)
    assert not os.path.exists(b.filename)
