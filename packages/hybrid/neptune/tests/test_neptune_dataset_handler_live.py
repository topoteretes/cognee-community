"""Live check of the per-dataset handlers against a real AWS account.

Creates one graph session (it bills while it exists), writes a node through the
adapter and reads it back, then deletes the graph. Runs only with
``NEPTUNE_DATASET_LIVE_TEST=1`` and AWS credentials for a Region with graph sessions,
for example::

    NEPTUNE_DATASET_LIVE_TEST=1 AWS_DEFAULT_REGION=us-west-2 \\
    NEPTUNE_DATASET_PUBLIC_CONNECTIVITY=true \\
        poetry run pytest tests/test_neptune_dataset_handler_live.py -s

Without a private graph endpoint in your VPC, the adapter can only reach the graph
with ``NEPTUNE_DATASET_PUBLIC_CONNECTIVITY=true`` (access stays IAM-authenticated).
If the test fails part way, find leftovers with the ``cognee:managed-by`` tag.
"""

import os
from types import SimpleNamespace
from uuid import uuid4

import pytest

pytestmark = pytest.mark.skipif(
    os.getenv("NEPTUNE_DATASET_LIVE_TEST") != "1",
    reason="set NEPTUNE_DATASET_LIVE_TEST=1 to create a real Neptune Analytics graph",
)

DIMENSION = 8


async def test_dataset_graph_lifecycle(monkeypatch):
    from cognee_community_hybrid_adapter_neptune import NeptuneAnalyticsAdapter
    from cognee_community_hybrid_adapter_neptune import (
        neptune_dataset_database_handler as handler_module,
    )
    from cognee_community_hybrid_adapter_neptune.neptune_dataset_database_handler import (
        NeptuneAnalyticsVectorDatasetDatabaseHandler,
        NeptuneGraphDatasetDatabaseHandler,
    )

    monkeypatch.setattr(
        handler_module,
        "get_graph_config",
        lambda: SimpleNamespace(graph_database_provider="neptune_analytics"),
    )
    monkeypatch.setattr(
        handler_module,
        "get_vectordb_config",
        lambda: SimpleNamespace(vector_db_provider="neptune_analytics"),
    )
    monkeypatch.setattr(
        handler_module,
        "get_embedding_config",
        lambda: SimpleNamespace(embedding_dimensions=DIMENSION),
    )

    dataset_id = uuid4()
    owner = SimpleNamespace(id=uuid4())
    graph_info = await NeptuneGraphDatasetDatabaseHandler.create_dataset(dataset_id, owner)
    row = SimpleNamespace(dataset_id=dataset_id, **graph_info)
    try:
        vector_info = await NeptuneAnalyticsVectorDatasetDatabaseHandler.create_dataset(
            dataset_id, owner
        )
        assert vector_info["vector_database_url"] == graph_info["graph_database_url"]
        row = SimpleNamespace(dataset_id=dataset_id, **graph_info, **vector_info)
        print("dataset graph:", graph_info["graph_database_url"])

        adapter = NeptuneAnalyticsAdapter(graph_database_url=row.graph_database_url)
        assert await adapter.is_empty()
        await adapter.query("MERGE (n:COGNEE_NODE {`~id`: 'live-check'}) SET n.name = 'x'")
        assert not await adapter.is_empty()
    finally:
        await NeptuneGraphDatasetDatabaseHandler.delete_dataset(row)
        await NeptuneAnalyticsVectorDatasetDatabaseHandler.delete_dataset(row)

    graphs = handler_module._DatasetGraphs(handler_module.DatasetGraphSettings.from_env())
    remaining = await graphs.get(row.graph_database_connection_info["graph_id"])
    assert remaining is None or remaining["status"] == "DELETING"
