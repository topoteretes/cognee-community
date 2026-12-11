"""Per-dataset Neptune Analytics graphs (multi-user access control).

The Neptune Analytics control plane is replaced by an in-memory fake, so these tests
need no AWS account. The fake moves a graph through CREATING -> AVAILABLE and
DELETING -> gone after a set number of status reads, which is how the real service
behaves from the handlers' point of view.
"""

from types import SimpleNamespace
from uuid import UUID, uuid4

import pytest
from botocore.exceptions import ClientError
from cognee_community_hybrid_adapter_neptune import neptune_dataset_database_handler as mod
from cognee_community_hybrid_adapter_neptune.exceptions import (
    NeptuneAnalyticsConfigurationError,
)
from cognee_community_hybrid_adapter_neptune.neptune_dataset_database_handler import (
    DATASET_TAG,
    MANAGED_BY,
    MANAGED_BY_TAG,
    OWNER_TAG,
    DatasetGraphSettings,
    NeptuneAnalyticsVectorDatasetDatabaseHandler,
    NeptuneDatasetGraphError,
    NeptuneGraphDatasetDatabaseHandler,
    dataset_graph_name,
)

REGION = "us-west-2"
DIMENSION = 1024


def _client_error(code: str, operation: str) -> ClientError:
    return ClientError({"Error": {"Code": code, "Message": code}}, operation)


class FakeNeptuneGraph:
    """In-memory stand-in for the boto3 ``neptune-graph`` client."""

    def __init__(self, region=REGION, reads_to_settle=2, page_size=2):
        self.meta = SimpleNamespace(region_name=region)
        self.graphs: dict[str, dict] = {}
        self.tags_by_arn: dict[str, dict] = {}
        self.reads: dict[str, int] = {}
        self.reads_to_settle = reads_to_settle
        self.page_size = page_size
        self.calls: list[tuple[str, dict]] = []
        self.create_error: str | None = None
        self.on_create = None
        self._next = 0

    def add(self, name, status="AVAILABLE", tags=None, dimension=DIMENSION, **extra):
        self._next += 1
        graph_id = f"g-{self._next:010d}"
        arn = f"arn:aws:neptune-graph:{REGION}:123456789012:graph/{graph_id}"
        graph = {
            "id": graph_id,
            "name": name,
            "arn": arn,
            "status": status,
            "deletionProtection": False,
            "computeConfiguration": {"graphSession": {"minMemory": 4}},
            "vectorSearchConfiguration": {"dimension": dimension} if dimension else None,
            **extra,
        }
        self.graphs[graph_id] = graph
        self.tags_by_arn[arn] = dict(tags or {})
        self.reads[graph_id] = 0
        return graph

    # boto3 client methods -------------------------------------------------------

    def create_graph(self, **request):
        self.calls.append(("create_graph", request))
        if self.on_create:
            self.on_create(request)
        if self.create_error:
            raise _client_error(self.create_error, "CreateGraph")
        if any(g["name"] == request["graphName"] for g in self.graphs.values()):
            raise _client_error("ConflictException", "CreateGraph")
        compute = request["computeConfiguration"]
        graph = self.add(
            request["graphName"],
            status="CREATING",
            tags=request.get("tags"),
            dimension=(request.get("vectorSearchConfiguration") or {}).get("dimension"),
            computeConfiguration=compute,
            deletionProtection=request.get("deletionProtection", True),
            publicConnectivity=request.get("publicConnectivity", False),
        )
        return dict(graph)

    def get_graph(self, graphIdentifier):
        self.calls.append(("get_graph", {"graphIdentifier": graphIdentifier}))
        graph = self.graphs.get(graphIdentifier)
        if graph is None:
            raise _client_error("ResourceNotFoundException", "GetGraph")
        self.reads[graphIdentifier] += 1
        if self.reads[graphIdentifier] >= self.reads_to_settle:
            if graph["status"] == "CREATING":
                graph["status"] = "AVAILABLE"
            elif graph["status"] == "DELETING":
                del self.graphs[graphIdentifier]
                raise _client_error("ResourceNotFoundException", "GetGraph")
        return dict(graph)

    def list_graphs(self, nextToken=None):
        self.calls.append(("list_graphs", {}))
        summaries = [
            {k: g[k] for k in ("id", "name", "arn", "status")} for g in self.graphs.values()
        ]
        start = int(nextToken or 0)
        page = summaries[start : start + self.page_size]
        response = {"graphs": page}
        if start + self.page_size < len(summaries):
            response["nextToken"] = str(start + self.page_size)
        return response

    def list_tags_for_resource(self, resourceArn):
        return {"tags": dict(self.tags_by_arn.get(resourceArn, {}))}

    def delete_graph(self, graphIdentifier, skipSnapshot):
        self.calls.append(
            ("delete_graph", {"graphIdentifier": graphIdentifier, "skipSnapshot": skipSnapshot})
        )
        graph = self.graphs.get(graphIdentifier)
        if graph is None:
            raise _client_error("ResourceNotFoundException", "DeleteGraph")
        if graph["status"] == "DELETING":
            raise _client_error("ConflictException", "DeleteGraph")
        graph["status"] = "DELETING"
        self.reads[graphIdentifier] = 0
        return dict(graph)

    # helpers ---------------------------------------------------------------------

    def called(self, method):
        return [request for name, request in self.calls if name == method]


@pytest.fixture
def fake(monkeypatch):
    client = FakeNeptuneGraph()
    monkeypatch.setattr(mod, "_client", lambda region=None: client)
    monkeypatch.setattr(mod, "_configured_region", lambda: client.meta.region_name)
    return client


@pytest.fixture
def evicted(monkeypatch):
    names: list[str | None] = []
    monkeypatch.setattr(mod, "_evict_engines", names.append)
    return names


@pytest.fixture(autouse=True)
def settings_env(monkeypatch):
    for name in (
        "NEPTUNE_DATASET_GRAPH_TYPE",
        "NEPTUNE_DATASET_GRAPH_MEMORY",
        "NEPTUNE_DATASET_GRAPH_NAME_PREFIX",
        "NEPTUNE_DATASET_PUBLIC_CONNECTIVITY",
        "NEPTUNE_DATASET_KMS_KEY_ID",
        "NEPTUNE_DATASET_DELETION_PROTECTION",
        "NEPTUNE_DATASET_FINAL_SNAPSHOT",
        "NEPTUNE_DATASET_CREATE_TIMEOUT",
    ):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("NEPTUNE_DATASET_POLL_INTERVAL", "0.001")


def use_providers(monkeypatch, graph="neptune_analytics", vector="neptune_analytics"):
    monkeypatch.setattr(
        mod, "get_graph_config", lambda: SimpleNamespace(graph_database_provider=graph)
    )
    monkeypatch.setattr(
        mod, "get_vectordb_config", lambda: SimpleNamespace(vector_db_provider=vector)
    )
    monkeypatch.setattr(
        mod, "get_embedding_config", lambda: SimpleNamespace(embedding_dimensions=DIMENSION)
    )


@pytest.fixture
def hybrid(monkeypatch):
    use_providers(monkeypatch)


def owner():
    return SimpleNamespace(id=UUID("00000000-0000-0000-0000-0000000000aa"))


async def provision(dataset_id):
    """What cognee's get_or_create_dataset_database does: graph handler, then vector."""
    graph_info = await NeptuneGraphDatasetDatabaseHandler.create_dataset(dataset_id, owner())
    vector_info = await NeptuneAnalyticsVectorDatasetDatabaseHandler.create_dataset(
        dataset_id, owner()
    )
    return SimpleNamespace(dataset_id=dataset_id, **graph_info, **vector_info)


# Creating ----------------------------------------------------------------------------


async def test_creates_a_private_graph_session_tagged_for_the_dataset(fake, hybrid):
    dataset_id = uuid4()

    info = await NeptuneGraphDatasetDatabaseHandler.create_dataset(dataset_id, owner())

    (request,) = fake.called("create_graph")
    assert request["graphName"] == f"cognee-{dataset_id}"
    assert request["computeConfiguration"] == {"graphSession": {"minMemory": 4}}
    assert request["vectorSearchConfiguration"] == {"dimension": DIMENSION}
    assert request["publicConnectivity"] is False
    assert request["deletionProtection"] is False
    assert "replicaCount" not in request  # graph sessions have no replicas
    assert "kmsKeyIdentifier" not in request
    assert request["tags"] == {
        DATASET_TAG: str(dataset_id),
        OWNER_TAG: str(owner().id),
        MANAGED_BY_TAG: MANAGED_BY,
    }

    graph = next(iter(fake.graphs.values()))
    assert graph["status"] == "AVAILABLE"  # create waited for the graph
    assert info == {
        "graph_database_provider": "neptune_analytics",
        "graph_database_url": f"neptune-graph://{graph['id']}",
        "graph_database_name": f"cognee-{dataset_id}",
        "graph_database_key": "",
        "graph_dataset_database_handler": "neptune_analytics_graph",
        "graph_database_connection_info": {
            "graph_id": graph["id"],
            "graph_arn": graph["arn"],
            "region": REGION,
        },
    }


async def test_graph_and_vector_handlers_share_one_graph(fake, hybrid):
    row = await provision(uuid4())

    assert len(fake.called("create_graph")) == 1
    assert len(fake.graphs) == 1
    assert row.vector_database_url == row.graph_database_url
    assert row.vector_database_name == row.graph_database_name
    assert row.vector_database_provider == "neptune_analytics"
    assert row.vector_dataset_database_handler == "neptune_analytics_vector"


async def test_each_dataset_gets_its_own_graph(fake, hybrid):
    first, second = await provision(uuid4()), await provision(uuid4())

    assert first.graph_database_url != second.graph_database_url
    assert len(fake.graphs) == 2


async def test_graph_only_provider_creates_no_vector_index(fake, monkeypatch):
    use_providers(monkeypatch, graph="neptune", vector="lancedb")

    info = await NeptuneGraphDatasetDatabaseHandler.create_dataset(uuid4(), owner())

    (request,) = fake.called("create_graph")
    assert "vectorSearchConfiguration" not in request
    assert info["graph_database_provider"] == "neptune"


async def test_provisioned_graph_settings(fake, hybrid, monkeypatch):
    monkeypatch.setenv("NEPTUNE_DATASET_GRAPH_TYPE", "provisioned")
    monkeypatch.setenv("NEPTUNE_DATASET_KMS_KEY_ID", "arn:aws:kms:us-west-2:1:key/k")
    monkeypatch.setenv("NEPTUNE_DATASET_PUBLIC_CONNECTIVITY", "true")
    monkeypatch.setenv("NEPTUNE_DATASET_GRAPH_NAME_PREFIX", "team-a")
    dataset_id = uuid4()

    await NeptuneGraphDatasetDatabaseHandler.create_dataset(dataset_id, owner())

    (request,) = fake.called("create_graph")
    assert request["graphName"] == f"team-a-{dataset_id}"
    assert request["computeConfiguration"] == {"provisionedGraph": {"memory": 16}}
    assert request["replicaCount"] == 0
    assert request["kmsKeyIdentifier"] == "arn:aws:kms:us-west-2:1:key/k"
    assert request["publicConnectivity"] is True


async def test_concurrent_first_use_picks_up_the_graph_the_other_caller_created(fake, hybrid):
    dataset_id = uuid4()
    name = dataset_graph_name(dataset_id)
    tags = {DATASET_TAG: str(dataset_id)}

    # Our list finds nothing; another caller creates the graph just before our create,
    # which then fails with ConflictException.
    def other_caller_wins(request):
        fake.on_create = None
        fake.add(name, status="CREATING", tags=tags)

    fake.on_create = other_caller_wins

    info = await NeptuneGraphDatasetDatabaseHandler.create_dataset(dataset_id, owner())

    assert len(fake.graphs) == 1
    graph = next(iter(fake.graphs.values()))
    assert info["graph_database_url"] == f"neptune-graph://{graph['id']}"
    assert graph["status"] == "AVAILABLE"


async def test_reuses_a_stopped_graph_session_without_waiting(fake, hybrid):
    dataset_id = uuid4()
    graph = fake.add(
        dataset_graph_name(dataset_id), status="STOPPED", tags={DATASET_TAG: str(dataset_id)}
    )

    info = await NeptuneGraphDatasetDatabaseHandler.create_dataset(dataset_id, owner())

    assert info["graph_database_url"] == f"neptune-graph://{graph['id']}"
    assert fake.called("create_graph") == []


async def test_waits_for_the_old_graph_to_delete_before_recreating(fake, hybrid):
    # Dataset ids are deterministic: deleting a dataset and adding it again reuses
    # the id while the old graph may still be deleting.
    dataset_id = uuid4()
    old = fake.add(
        dataset_graph_name(dataset_id), status="DELETING", tags={DATASET_TAG: str(dataset_id)}
    )

    info = await NeptuneGraphDatasetDatabaseHandler.create_dataset(dataset_id, owner())

    assert old["id"] not in fake.graphs
    assert len(fake.called("create_graph")) == 1
    assert info["graph_database_url"] != f"neptune-graph://{old['id']}"


async def test_lists_every_page_when_looking_for_the_graph(fake, hybrid):
    for index in range(5):
        fake.add(f"other-graph-{index}")
    dataset_id = uuid4()
    graph = fake.add(dataset_graph_name(dataset_id), tags={DATASET_TAG: str(dataset_id)})

    info = await NeptuneGraphDatasetDatabaseHandler.create_dataset(dataset_id, owner())

    assert info["graph_database_url"] == f"neptune-graph://{graph['id']}"
    assert fake.called("create_graph") == []


# Refusing --------------------------------------------------------------------------


async def test_never_adopts_a_graph_that_was_not_created_for_the_dataset(fake, hybrid):
    dataset_id = uuid4()
    fake.add(dataset_graph_name(dataset_id), tags={"team": "someone-else"})

    with pytest.raises(NeptuneDatasetGraphError, match="not created for this dataset"):
        await NeptuneGraphDatasetDatabaseHandler.create_dataset(dataset_id, owner())
    assert fake.called("create_graph") == []


async def test_quota_error_says_what_to_do(fake, hybrid):
    fake.create_error = "ServiceQuotaExceededException"

    with pytest.raises(NeptuneDatasetGraphError, match="25 graph sessions"):
        await NeptuneGraphDatasetDatabaseHandler.create_dataset(uuid4(), owner())


async def test_failed_graph_is_reported(fake, hybrid):
    dataset_id = uuid4()
    fake.add(dataset_graph_name(dataset_id), status="FAILED", tags={DATASET_TAG: str(dataset_id)})

    with pytest.raises(NeptuneDatasetGraphError, match="FAILED"):
        await NeptuneGraphDatasetDatabaseHandler.create_dataset(dataset_id, owner())


async def test_vector_dimension_mismatch_is_reported(fake, hybrid):
    dataset_id = uuid4()
    fake.add(
        dataset_graph_name(dataset_id),
        tags={DATASET_TAG: str(dataset_id)},
        dimension=768,
    )

    with pytest.raises(NeptuneDatasetGraphError, match="vector dimension 768"):
        await NeptuneAnalyticsVectorDatasetDatabaseHandler.create_dataset(dataset_id, owner())


async def test_times_out_waiting_for_a_graph(fake, hybrid, monkeypatch):
    fake.reads_to_settle = 10**9
    monkeypatch.setenv("NEPTUNE_DATASET_CREATE_TIMEOUT", "0.01")

    with pytest.raises(NeptuneDatasetGraphError, match="Timed out"):
        await NeptuneGraphDatasetDatabaseHandler.create_dataset(uuid4(), owner())


async def test_handlers_refuse_other_providers(fake, monkeypatch):
    use_providers(monkeypatch, graph="ladybug", vector="lancedb")

    with pytest.raises(NeptuneAnalyticsConfigurationError, match="neptune"):
        await NeptuneGraphDatasetDatabaseHandler.create_dataset(uuid4(), owner())
    with pytest.raises(NeptuneAnalyticsConfigurationError, match="neptune_analytics"):
        await NeptuneAnalyticsVectorDatasetDatabaseHandler.create_dataset(uuid4(), owner())


@pytest.mark.parametrize(
    ("env", "match"),
    [
        ({"NEPTUNE_DATASET_GRAPH_TYPE": "serverless"}, "session"),
        ({"NEPTUNE_DATASET_GRAPH_MEMORY": "16"}, "4 or 8"),
        (
            {"NEPTUNE_DATASET_GRAPH_TYPE": "provisioned", "NEPTUNE_DATASET_GRAPH_MEMORY": "8"},
            "at least 16",
        ),
        ({"NEPTUNE_DATASET_PUBLIC_CONNECTIVITY": "maybe"}, "true or false"),
        ({"NEPTUNE_DATASET_CREATE_TIMEOUT": "-1"}, "positive"),
    ],
)
def test_invalid_settings_are_rejected(monkeypatch, env, match):
    for name, value in env.items():
        monkeypatch.setenv(name, value)
    with pytest.raises(NeptuneAnalyticsConfigurationError, match=match):
        DatasetGraphSettings.from_env()


@pytest.mark.parametrize("prefix", ["Cognee", "g", "9x", "a--b", "x" * 27])
def test_invalid_graph_name_prefix_is_rejected(prefix):
    with pytest.raises(NeptuneAnalyticsConfigurationError, match="graph name"):
        dataset_graph_name(uuid4(), prefix)


# Resolving -------------------------------------------------------------------------


async def test_resolve_checks_the_region(fake, hybrid):
    row = await provision(uuid4())

    assert await NeptuneGraphDatasetDatabaseHandler.resolve_dataset_connection_info(row) is row

    fake.meta.region_name = "eu-west-1"
    with pytest.raises(NeptuneAnalyticsConfigurationError, match="AWS_DEFAULT_REGION=us-west-2"):
        await NeptuneGraphDatasetDatabaseHandler.resolve_dataset_connection_info(row)
    with pytest.raises(NeptuneAnalyticsConfigurationError, match="AWS_DEFAULT_REGION=us-west-2"):
        await NeptuneAnalyticsVectorDatasetDatabaseHandler.resolve_dataset_connection_info(row)


# Deleting --------------------------------------------------------------------------


async def delete(row):
    """What cognee's delete_dataset and prune do: graph handler, then vector."""
    await NeptuneGraphDatasetDatabaseHandler.delete_dataset(row)
    await NeptuneAnalyticsVectorDatasetDatabaseHandler.delete_dataset(row)


async def test_delete_removes_the_graph_once_and_evicts_engines(fake, hybrid, evicted):
    row = await provision(uuid4())

    await delete(row)

    (request,) = fake.called("delete_graph")
    assert request["skipSnapshot"] is True  # graph sessions have no snapshots
    assert evicted == [row.graph_database_name, row.vector_database_name]


async def test_delete_of_a_graph_that_is_gone_is_a_no_op(fake, hybrid, evicted):
    row = await provision(uuid4())
    fake.graphs.clear()

    await delete(row)

    assert fake.called("delete_graph") == []


async def test_delete_without_a_neptune_graph_is_a_no_op(fake, evicted):
    row = SimpleNamespace(
        dataset_id=uuid4(),
        graph_database_url="",
        graph_database_name="",
        graph_database_connection_info={},
        vector_database_url="",
        vector_database_name="",
        vector_database_connection_info={},
    )

    await delete(row)

    assert fake.calls == []


async def test_delete_never_touches_a_graph_of_another_dataset(fake, hybrid, evicted):
    row = await provision(uuid4())
    graph = next(iter(fake.graphs.values()))
    fake.tags_by_arn[graph["arn"]] = {DATASET_TAG: str(uuid4())}

    with pytest.raises(NeptuneDatasetGraphError, match="not created for this dataset"):
        await NeptuneGraphDatasetDatabaseHandler.delete_dataset(row)
    assert fake.called("delete_graph") == []


async def test_delete_leaves_deletion_protection_on(fake, hybrid, evicted, monkeypatch):
    monkeypatch.setenv("NEPTUNE_DATASET_DELETION_PROTECTION", "true")
    row = await provision(uuid4())

    with pytest.raises(NeptuneDatasetGraphError, match="deletion protection on"):
        await NeptuneGraphDatasetDatabaseHandler.delete_dataset(row)
    assert fake.called("delete_graph") == []
    assert next(iter(fake.graphs.values()))["deletionProtection"] is True


async def test_provisioned_graph_final_snapshot(fake, hybrid, evicted, monkeypatch):
    monkeypatch.setenv("NEPTUNE_DATASET_GRAPH_TYPE", "provisioned")
    monkeypatch.setenv("NEPTUNE_DATASET_FINAL_SNAPSHOT", "true")
    row = await provision(uuid4())

    await NeptuneGraphDatasetDatabaseHandler.delete_dataset(row)

    (request,) = fake.called("delete_graph")
    assert request["skipSnapshot"] is False


# Registration ------------------------------------------------------------------------


def test_register_adds_both_handlers_for_multi_user_mode(monkeypatch):
    from cognee.context_global_variables import multi_user_support_possible
    from cognee.infrastructure.databases.dataset_database_handler.supported_dataset_database_handlers import (  # noqa: E501
        supported_dataset_database_handlers,
    )
    from cognee_community_hybrid_adapter_neptune import register  # noqa: F401

    assert (
        supported_dataset_database_handlers["neptune_analytics_graph"]["handler_instance"]
        is NeptuneGraphDatasetDatabaseHandler
    )
    assert (
        supported_dataset_database_handlers["neptune_analytics_vector"]["handler_instance"]
        is NeptuneAnalyticsVectorDatasetDatabaseHandler
    )

    from cognee.infrastructure.databases.graph.config import get_graph_config
    from cognee.infrastructure.databases.vector import get_vectordb_config

    graph_config, vector_config = get_graph_config(), get_vectordb_config()
    for config, values in (
        (
            graph_config,
            {
                "graph_database_provider": "neptune_analytics",
                "graph_dataset_database_handler": "neptune_analytics_graph",
            },
        ),
        (
            vector_config,
            {
                "vector_db_provider": "neptune_analytics",
                "vector_dataset_database_handler": "neptune_analytics_vector",
            },
        ),
    ):
        for field, value in values.items():
            monkeypatch.setattr(config, field, value)

    assert multi_user_support_possible() is True
