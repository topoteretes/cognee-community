"""Regression tests for issue #493: per-store instance isolation."""

from uuid import UUID

import pytest

from cognee_community_graph_adapter_networkx import NetworkXAdapter


@pytest.mark.asyncio
async def test_different_stores_are_isolated(tmp_path):
    a = NetworkXAdapter(None, None, None, str(tmp_path / "alpha"))
    await a.add_edge(UUID(int=1), UUID(int=2), "owns")

    # Reconstructing the same store must not reset the live graph.
    again = NetworkXAdapter(None, None, None, str(tmp_path / "alpha"))
    assert again is a
    assert await a.has_edge(UUID(int=1), UUID(int=2), "owns")

    # A different store gets its own handle/graph/file.
    b = NetworkXAdapter(None, None, None, str(tmp_path / "beta"))
    assert b is not a
    assert a.filename.endswith("alpha.pkl")
    await b.add_edge(UUID(int=3), UUID(int=4), "owns")
    assert not await a.has_edge(UUID(int=3), UUID(int=4), "owns")


def test_default_and_kwargs_construction():
    # __init__ defaults every parameter, so __new__ must accept the same
    # call shapes instead of raising TypeError before __init__ runs.
    default = NetworkXAdapter()
    assert default.database_name == "cognee_graph"
    assert NetworkXAdapter(database_name="cognee_graph") is default
