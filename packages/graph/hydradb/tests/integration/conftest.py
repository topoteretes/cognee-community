"""Fixtures for a live HydraDB node. No LLM key.

Skipped when nothing is listening on the Bolt port.
"""

import pytest
from support import GRAPH_URL, make_adapter, server_available


@pytest.fixture
async def adapter():
    if not server_available():
        pytest.skip(f"no HydraDB bolt listener at {GRAPH_URL}")
    graph = make_adapter()
    await graph.delete_graph()
    yield graph
    await graph.delete_graph()
    await graph.close()
