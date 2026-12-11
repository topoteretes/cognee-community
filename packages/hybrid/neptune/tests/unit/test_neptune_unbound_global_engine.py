"""cognee's global engine under the per-dataset handlers.

With ``GRAPH_DATASET_DATABASE_HANDLER=neptune_analytics_graph`` (or the vector handler)
each dataset has its own graph, but cognee still builds one global graph and vector
engine from ``GRAPH_DATABASE_URL`` / ``VECTOR_DB_URL`` for work outside a dataset, such
as its ``/health`` check. There is no graph for those to name: cognee leaves the graph
URL empty and fills the vector URL with a local LanceDB path. The adapters then start
without a graph instead of failing, and their health check asks the Neptune Analytics
control plane instead.
"""

from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from cognee_community_hybrid_adapter_neptune import NeptuneAnalyticsAdapter, NeptuneGraphDB
from cognee_community_hybrid_adapter_neptune import neptune_graph_adapter as graph_module
from cognee_community_hybrid_adapter_neptune.exceptions import (
    NeptuneAnalyticsConfigurationError,
)
from cognee_community_hybrid_adapter_neptune.neptune_analytics_adapter import IndexSchema

LANCEDB_DEFAULT = "/cognee-storage/system/databases/cognee.lancedb"


@pytest.fixture
def handlers(monkeypatch):
    def configure(graph="ladybug", vector="lancedb"):
        monkeypatch.setattr(
            "cognee.infrastructure.databases.graph.config.get_graph_config",
            lambda: SimpleNamespace(graph_dataset_database_handler=graph),
        )
        monkeypatch.setattr(
            "cognee.infrastructure.databases.vector.get_vectordb_config",
            lambda: SimpleNamespace(vector_dataset_database_handler=vector),
        )

    return configure


@pytest.fixture(autouse=True)
def no_aws():
    with (
        patch.object(NeptuneGraphDB, "_initialize_client", return_value=MagicMock()) as init,
        patch.object(graph_module, "LANGCHAIN_AWS_AVAILABLE", True),
    ):
        yield init


def test_global_graph_engine_has_no_graph_under_the_handlers(handlers, no_aws):
    handlers(graph="neptune_analytics_graph", vector="neptune_analytics_vector")

    graph = NeptuneAnalyticsAdapter(graph_database_url="", graph_database_key="")
    vector = NeptuneAnalyticsAdapter(url=LANCEDB_DEFAULT, embedding_engine=MagicMock())

    for engine in (graph, vector):
        assert engine.unbound
        assert engine.graph_id is None
    no_aws.assert_not_called()  # no client for a graph that does not exist


def test_graph_only_provider_is_unbound_too(handlers):
    handlers(graph="neptune_analytics_graph")

    assert NeptuneGraphDB(graph_database_url="").unbound


async def test_unbound_health_check_asks_the_control_plane(handlers):
    handlers(graph="neptune_analytics_graph", vector="neptune_analytics_vector")
    engine = NeptuneAnalyticsAdapter(graph_database_url="")
    control_plane = MagicMock()

    with patch("boto3.client", return_value=control_plane) as make_client:
        assert await engine.is_empty() is True

    control_plane.list_graphs.assert_called_once_with(maxResults=1)
    config = make_client.call_args.kwargs["config"]
    assert config.connect_timeout == 5 and config.read_timeout == 5


async def test_unbound_health_check_reports_an_unreachable_control_plane(handlers):
    handlers(graph="neptune_analytics_graph")
    engine = NeptuneGraphDB(graph_database_url="")
    control_plane = MagicMock()
    control_plane.list_graphs.side_effect = OSError("connect timeout")

    with patch("boto3.client", return_value=control_plane):
        with pytest.raises(OSError, match="connect timeout"):
            await engine.is_empty()


async def test_unbound_engine_refuses_graph_work(handlers):
    handlers(graph="neptune_analytics_graph")
    engine = NeptuneGraphDB(graph_database_url="")

    # query() wraps the failure in its own error, keeping the message.
    with pytest.raises(Exception, match="has no graph"):
        await engine.query("MATCH (n) RETURN n")
    with pytest.raises(NeptuneAnalyticsConfigurationError, match="has no graph"):
        engine._client.query("MATCH (n) RETURN n")
    await engine.close()  # nothing to close, and no error


def test_dataset_engines_are_bound(handlers, no_aws):
    handlers(graph="neptune_analytics_graph", vector="neptune_analytics_vector")

    engine = NeptuneAnalyticsAdapter(graph_database_url="neptune-graph://g-abc1234567")

    assert not engine.unbound
    assert engine.graph_id == "g-abc1234567"


@pytest.mark.parametrize("url", ["", LANCEDB_DEFAULT])
def test_without_the_handlers_a_missing_endpoint_is_still_an_error(handlers, url):
    handlers()

    with pytest.raises((OSError, ValueError)):
        NeptuneAnalyticsAdapter(graph_database_url=url)


async def test_unbound_vector_store_is_empty_for_cognees_routing_index(handlers):
    """cognee 1.6.10 keeps its dataset routing index in the global vector store.

    Deleting a dataset deletes its routing rows there, and ``improve`` reads them before
    writing. The global engine has no graph, so it reads as an empty store and deletes
    are no-ops; a write still raises, and cognee then searches without routing.
    """
    handlers(graph="neptune_analytics_graph", vector="neptune_analytics_vector")
    engine = NeptuneAnalyticsAdapter(url=LANCEDB_DEFAULT, embedding_engine=MagicMock())
    ids = ["5f0c4a52-3a6b-4c1e-9d0b-0d6f9a1b2c3d"]

    assert await engine.has_collection("DatasetRoute_text") is False
    assert await engine.retrieve("DatasetRoute_text", ids) == []
    assert await engine.score_by_ids("DatasetRoute_text", ids, [0.1, 0.2]) == []
    await engine.delete_data_points("DatasetRoute_text", ids)  # no error
    with pytest.raises(NotImplementedError):
        await engine.upsert_raw_vectors("DatasetRoute_text", [])


async def test_unbound_vector_store_refuses_dataset_writes(handlers):
    handlers(graph="neptune_analytics_graph", vector="neptune_analytics_vector")
    embedding = MagicMock()
    embedding.embed_text = AsyncMock(return_value=[[0.1, 0.2]])
    engine = NeptuneAnalyticsAdapter(url=LANCEDB_DEFAULT, embedding_engine=embedding)
    point = IndexSchema(id="5f0c4a52-3a6b-4c1e-9d0b-0d6f9a1b2c3d", text="a memory")

    with pytest.raises(Exception, match="has no graph"):
        await engine.create_data_points("DocumentChunk_text", [point])


async def test_bound_vector_store_still_queries_its_graph(handlers, no_aws):
    handlers(graph="neptune_analytics_graph", vector="neptune_analytics_vector")
    engine = NeptuneAnalyticsAdapter(graph_database_url="neptune-graph://g-abc1234567")
    engine._client = MagicMock()
    engine._client.query.return_value = []

    assert await engine.has_collection("DatasetRoute_text") is True
    await engine.delete_data_points("DatasetRoute_text", ["x"])
    assert await engine.retrieve("DatasetRoute_text", ["x"]) == []
    assert engine._client.query.call_count == 2
