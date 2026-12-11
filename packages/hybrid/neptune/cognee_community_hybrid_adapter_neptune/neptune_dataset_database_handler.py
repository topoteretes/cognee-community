"""Per-dataset Neptune Analytics graphs for cognee's multi-user access control.

With ``ENABLE_BACKEND_ACCESS_CONTROL=true`` cognee gives every dataset its own graph
and vector database through a dataset database handler. These handlers give every
dataset its own Neptune Analytics graph, created on the dataset's first use and
deleted with the dataset. Isolation is a separate graph per dataset, so IAM policies
can also be scoped to a single graph's ARN.

The default graph type is a graph session: it bills compute per second only while it
runs, stops by itself after about 15 minutes without queries, and resumes on the
next query. That makes a graph per dataset affordable for datasets that are used now
and then. A provisioned graph can be chosen instead for steady use.

Two handlers are registered, because cognee asks the graph handler and the vector
handler separately:

* ``neptune_analytics_graph`` (``GRAPH_DATASET_DATABASE_HANDLER``), for the
  ``neptune`` and ``neptune_analytics`` graph providers.
* ``neptune_analytics_vector`` (``VECTOR_DATASET_DATABASE_HANDLER``), for the
  ``neptune_analytics`` vector provider.

Both resolve a dataset to the same graph: its name is derived from the dataset id,
and it carries a tag with that id. A handler only ever uses or deletes a graph that
carries the matching tag, so a graph that was not created for the dataset is never
adopted or deleted.

Settings are read from the environment on every call:

=====================================  ========================================  ==========
Variable                               Meaning                                   Default
=====================================  ========================================  ==========
``NEPTUNE_DATASET_GRAPH_TYPE``         ``session`` or ``provisioned``            ``session``
``NEPTUNE_DATASET_GRAPH_MEMORY``       s-NCU (4 or 8) for a session, m-NCU       4 / 16
                                       (16 and up) for a provisioned graph
``NEPTUNE_DATASET_GRAPH_NAME_PREFIX``  Prefix of each graph's name               ``cognee``
``NEPTUNE_DATASET_PUBLIC_CONNECTIVITY``  Make the graph reachable from the       ``false``
                                       internet (access is still IAM only)
``NEPTUNE_DATASET_KMS_KEY_ID``         KMS key for encryption at rest            AWS owned
``NEPTUNE_DATASET_DELETION_PROTECTION``  Create graphs with deletion protection  ``false``
``NEPTUNE_DATASET_FINAL_SNAPSHOT``     Snapshot a provisioned graph before       ``false``
                                       deleting it (sessions have no snapshots)
``NEPTUNE_DATASET_CREATE_TIMEOUT``     Seconds to wait for a graph to become     ``1800``
                                       available
``NEPTUNE_DATASET_POLL_INTERVAL``      Seconds between status checks             ``10``
=====================================  ========================================  ==========

The region comes from the standard AWS configuration (``AWS_DEFAULT_REGION`` or the
profile's ``region``), the same place the adapters take it from.
"""

from __future__ import annotations

import asyncio
import os
import re
import time
from dataclasses import dataclass
from typing import Any, Callable
from uuid import UUID

from botocore.exceptions import ClientError
from cognee.infrastructure.databases.dataset_database_handler import (
    DatasetDatabaseHandlerInterface,
)
from cognee.infrastructure.databases.graph.config import get_graph_config
from cognee.infrastructure.databases.vector import get_vectordb_config
from cognee.infrastructure.databases.vector.embeddings.config import get_embedding_config
from cognee.modules.users.models import DatasetDatabase, User
from cognee.shared.logging_utils import get_logger

from .exceptions import NeptuneAnalyticsConfigurationError, NeptuneAnalyticsError
from .neptune_graph_adapter import resolve_graph_id

logger = get_logger("NeptuneDatasetDatabaseHandler")

NEPTUNE_ENDPOINT_PREFIX = "neptune-graph://"
GRAPH_HANDLER_NAME = "neptune_analytics_graph"
VECTOR_HANDLER_NAME = "neptune_analytics_vector"
GRAPH_PROVIDERS = ("neptune", "neptune_analytics")
VECTOR_PROVIDER = "neptune_analytics"

DATASET_TAG = "cognee:dataset-id"
OWNER_TAG = "cognee:owner-id"
MANAGED_BY_TAG = "cognee:managed-by"
MANAGED_BY = "cognee-community-hybrid-adapter-neptune"

# Neptune Analytics graph names: lowercase, start with a letter, not "g-", single
# hyphens only, at most 63 characters.
_GRAPH_NAME_PATTERN = re.compile(r"^(?!g-)[a-z][a-z0-9]*(-[a-z0-9]+)*$")
_GRAPH_NAME_MAX = 63

# A graph in one of these states is usable: it answers queries now, or (a stopped
# graph session) resumes on the next query.
_USABLE = {"AVAILABLE", "STOPPED", "STOPPING", "STARTING"}
# The graph is busy and becomes available again by itself.
_TRANSITIONAL = {"CREATING", "UPDATING", "RESETTING", "SNAPSHOTTING", "IMPORTING"}

_TRUE = {"1", "true", "yes", "on"}
_FALSE = {"0", "false", "no", "off", ""}


class NeptuneDatasetGraphError(NeptuneAnalyticsError):
    """A dataset's Neptune Analytics graph could not be created, used or deleted."""

    def __init__(self, message: str, name: str = "NeptuneDatasetGraphError"):
        super().__init__(message=message, name=name)


def _env_bool(name: str, default: bool) -> bool:
    raw = os.getenv(name)
    if raw is None:
        return default
    value = raw.strip().lower()
    if value in _TRUE:
        return True
    if value in _FALSE:
        return False
    raise NeptuneAnalyticsConfigurationError(message=f'{name} must be true or false, got "{raw}".')


def _env_number(name: str, default: float, cast: Callable[[str], Any] = int) -> Any:
    raw = os.getenv(name)
    if raw is None or raw.strip() == "":
        return default
    try:
        value = cast(raw)
    except ValueError as error:
        raise NeptuneAnalyticsConfigurationError(
            message=f'{name} must be a number, got "{raw}".'
        ) from error
    if value <= 0:
        raise NeptuneAnalyticsConfigurationError(message=f"{name} must be positive.")
    return value


@dataclass(frozen=True)
class DatasetGraphSettings:
    """How dataset graphs are created and deleted. See the module docstring."""

    graph_type: str = "session"
    memory: int = 4
    name_prefix: str = "cognee"
    public_connectivity: bool = False
    kms_key_id: str | None = None
    deletion_protection: bool = False
    final_snapshot: bool = False
    create_timeout: float = 1800.0
    poll_interval: float = 10.0

    @classmethod
    def from_env(cls) -> DatasetGraphSettings:
        graph_type = os.getenv("NEPTUNE_DATASET_GRAPH_TYPE", "session").strip().lower()
        if graph_type not in ("session", "provisioned"):
            raise NeptuneAnalyticsConfigurationError(
                message='NEPTUNE_DATASET_GRAPH_TYPE must be "session" or "provisioned", '
                f'got "{graph_type}".'
            )
        memory = _env_number("NEPTUNE_DATASET_GRAPH_MEMORY", 4 if graph_type == "session" else 16)
        if graph_type == "session" and memory not in (4, 8):
            raise NeptuneAnalyticsConfigurationError(
                message="A graph session starts at 4 or 8 s-NCU; "
                f"NEPTUNE_DATASET_GRAPH_MEMORY is {memory}."
            )
        if graph_type == "provisioned" and memory < 16:
            raise NeptuneAnalyticsConfigurationError(
                message="A provisioned graph needs at least 16 m-NCU; "
                f"NEPTUNE_DATASET_GRAPH_MEMORY is {memory}."
            )
        return cls(
            graph_type=graph_type,
            memory=memory,
            name_prefix=os.getenv("NEPTUNE_DATASET_GRAPH_NAME_PREFIX", "cognee").strip(),
            public_connectivity=_env_bool("NEPTUNE_DATASET_PUBLIC_CONNECTIVITY", False),
            kms_key_id=os.getenv("NEPTUNE_DATASET_KMS_KEY_ID") or None,
            deletion_protection=_env_bool("NEPTUNE_DATASET_DELETION_PROTECTION", False),
            final_snapshot=_env_bool("NEPTUNE_DATASET_FINAL_SNAPSHOT", False),
            create_timeout=_env_number("NEPTUNE_DATASET_CREATE_TIMEOUT", 1800.0, float),
            poll_interval=_env_number("NEPTUNE_DATASET_POLL_INTERVAL", 10.0, float),
        )

    def compute_configuration(self) -> dict:
        if self.graph_type == "session":
            return {"graphSession": {"minMemory": self.memory}}
        return {"provisionedGraph": {"memory": self.memory}}


def dataset_graph_name(dataset_id: UUID | str, prefix: str = "cognee") -> str:
    """Return the Neptune Analytics graph name for a dataset (``<prefix>-<dataset id>``)."""
    name = f"{prefix}-{str(dataset_id).lower()}"
    if len(name) > _GRAPH_NAME_MAX or not _GRAPH_NAME_PATTERN.match(name):
        raise NeptuneAnalyticsConfigurationError(
            message=f'"{name}" is not a valid Neptune Analytics graph name. '
            "NEPTUNE_DATASET_GRAPH_NAME_PREFIX must start with a lowercase letter, use "
            'only lowercase letters, digits and single hyphens, not start with "g-", '
            f"and be at most {_GRAPH_NAME_MAX - 37} characters."
        )
    return name


def _client(region: str | None = None):
    """Return a Neptune Analytics control-plane client. Patched out in tests."""
    import boto3

    return boto3.client("neptune-graph", region_name=region or None)


def _configured_region() -> str | None:
    """The region the standard AWS configuration selects (what the adapters use)."""
    import boto3

    return boto3.session.Session().region_name


def _error_code(error: ClientError) -> str:
    return error.response.get("Error", {}).get("Code", "")


class _DatasetGraphs:
    """Create, find and delete the one graph that belongs to a dataset.

    The boto3 client is synchronous; every call runs in a worker thread so the event
    loop is not blocked while a graph is created or deleted.
    """

    def __init__(self, settings: DatasetGraphSettings, region: str | None = None):
        self.settings = settings
        self.client = _client(region)
        self.region = self.client.meta.region_name

    async def _call(self, method: str, **kwargs) -> dict:
        return await asyncio.to_thread(getattr(self.client, method), **kwargs)

    async def get(self, graph_id: str) -> dict | None:
        try:
            return await self._call("get_graph", graphIdentifier=graph_id)
        except ClientError as error:
            if _error_code(error) == "ResourceNotFoundException":
                return None
            raise

    async def find_by_name(self, name: str) -> list[dict]:
        found: list[dict] = []
        token = None
        while True:
            page = await self._call("list_graphs", **({"nextToken": token} if token else {}))
            found.extend(graph for graph in page.get("graphs", []) if graph.get("name") == name)
            token = page.get("nextToken")
            if not token:
                return found

    async def tags(self, graph: dict) -> dict:
        response = await self._call("list_tags_for_resource", resourceArn=graph["arn"])
        return response.get("tags", {}) or {}

    async def check_owned(self, graph: dict, dataset_id: UUID | str) -> None:
        """Refuse a graph that was not created for this dataset."""
        if (await self.tags(graph)).get(DATASET_TAG) != str(dataset_id):
            raise NeptuneDatasetGraphError(
                f'Neptune Analytics graph "{graph.get("name")}" ({graph.get("id")}) is not '
                f"tagged {DATASET_TAG}={dataset_id}, so it was not created for this "
                "dataset. It is left untouched; rename or remove it, or choose another "
                "NEPTUNE_DATASET_GRAPH_NAME_PREFIX."
            )

    async def wait(self, graph_id: str, until: Callable[[dict | None], bool]) -> dict | None:
        deadline = time.monotonic() + self.settings.create_timeout
        while True:
            graph = await self.get(graph_id)
            if until(graph):
                return graph
            if graph is not None and graph.get("status") == "FAILED":
                raise NeptuneDatasetGraphError(
                    f"Neptune Analytics graph {graph_id} failed: {graph.get('statusReason')}"
                )
            if time.monotonic() >= deadline:
                status = graph.get("status") if graph else "deleted"
                raise NeptuneDatasetGraphError(
                    f"Timed out after {self.settings.create_timeout:.0f}s waiting for "
                    f"Neptune Analytics graph {graph_id} (status {status}). Raise "
                    "NEPTUNE_DATASET_CREATE_TIMEOUT if graphs take longer to start."
                )
            await asyncio.sleep(self.settings.poll_interval)

    async def wait_usable(self, graph_id: str) -> dict:
        graph = await self.wait(graph_id, lambda g: g is not None and g["status"] in _USABLE)
        if graph is None:  # Unreachable: the condition only accepts a graph.
            raise NeptuneDatasetGraphError(f"Neptune Analytics graph {graph_id} disappeared.")
        return graph

    def check_vector_dimension(self, graph: dict, dimension: int | None) -> None:
        if dimension is None:
            return
        actual = (graph.get("vectorSearchConfiguration") or {}).get("dimension")
        if actual != dimension:
            raise NeptuneDatasetGraphError(
                f"Neptune Analytics graph {graph.get('id')} has vector dimension {actual}, "
                f"but the embedding model produces {dimension}. A graph's vector "
                "dimension cannot change; delete the dataset and add it again."
            )

    async def ensure(
        self, dataset_id: UUID, owner: User | None, vector_dimension: int | None
    ) -> dict:
        """Return the dataset's graph, creating it and waiting until it is usable."""
        name = dataset_graph_name(dataset_id, self.settings.name_prefix)

        for _ in range(3):
            graphs = await self.find_by_name(name)
            if len(graphs) > 1:
                raise NeptuneDatasetGraphError(
                    f'More than one Neptune Analytics graph is named "{name}". Remove the '
                    "extra graphs before using this dataset."
                )
            if graphs:
                graph = graphs[0]
                await self.check_owned(graph, dataset_id)
                status = graph.get("status")
                if status == "DELETING":
                    # The dataset was deleted (or pruned) and is now used again: dataset
                    # ids are deterministic, so wait for the old graph to go first.
                    logger.info('Waiting for old Neptune Analytics graph "%s" to delete', name)
                    await self.wait(graph["id"], lambda g: g is None)
                    continue
                if status == "FAILED":
                    raise NeptuneDatasetGraphError(
                        f'Neptune Analytics graph "{name}" ({graph["id"]}) is in a FAILED '
                        "state. Delete it, then use the dataset again."
                    )
                if status not in _USABLE:
                    graph = await self.wait_usable(graph["id"])
                else:
                    graph = await self.get(graph["id"]) or graph
                self.check_vector_dimension(graph, vector_dimension)
                return graph

            created = await self._create(name, dataset_id, owner, vector_dimension)
            if created is None:
                continue  # Another caller created it first; pick theirs up.
            graph = await self.wait_usable(created["id"])
            logger.info('Created Neptune Analytics graph "%s" (%s)', name, graph["id"])
            return graph

        raise NeptuneDatasetGraphError(f'Could not create Neptune Analytics graph "{name}".')

    async def _create(
        self, name: str, dataset_id: UUID, owner: User | None, vector_dimension: int | None
    ) -> dict | None:
        settings = self.settings
        request: dict[str, Any] = {
            "graphName": name,
            "computeConfiguration": settings.compute_configuration(),
            "publicConnectivity": settings.public_connectivity,
            "deletionProtection": settings.deletion_protection,
            "tags": {
                DATASET_TAG: str(dataset_id),
                MANAGED_BY_TAG: MANAGED_BY,
                **({OWNER_TAG: str(owner.id)} if owner is not None else {}),
            },
        }
        if settings.graph_type == "provisioned":
            request["replicaCount"] = 0
        if vector_dimension is not None:
            request["vectorSearchConfiguration"] = {"dimension": vector_dimension}
        if settings.kms_key_id:
            request["kmsKeyIdentifier"] = settings.kms_key_id

        logger.info('Creating Neptune Analytics %s graph "%s"', settings.graph_type, name)
        try:
            return await self._call("create_graph", **request)
        except ClientError as error:
            code = _error_code(error)
            if code == "ConflictException":
                return None
            if code == "ServiceQuotaExceededException":
                raise NeptuneDatasetGraphError(
                    "Neptune Analytics graph quota reached while creating a graph for "
                    f"dataset {dataset_id}. An account can have 25 graph sessions (10 "
                    "running at once) or 10 provisioned graphs per Region by default; "
                    "delete unused datasets or request a quota increase. "
                    f"({error})"
                ) from error
            raise

    async def delete(self, graph_id: str, dataset_id: UUID | str) -> None:
        """Delete the dataset's graph. Deleting a graph that is gone is not an error."""
        graph = await self.get(graph_id)
        if graph is None or graph.get("status") == "DELETING":
            return
        await self.check_owned(graph, dataset_id)
        if graph.get("deletionProtection"):
            raise NeptuneDatasetGraphError(
                f'Neptune Analytics graph "{graph.get("name")}" ({graph_id}) has deletion '
                "protection on, so the dataset's graph was not deleted. Turn deletion "
                "protection off for that graph if it should go, then delete the dataset "
                "again."
            )
        is_session = "graphSession" in (graph.get("computeConfiguration") or {})
        skip_snapshot = is_session or not self.settings.final_snapshot
        try:
            await self._call("delete_graph", graphIdentifier=graph_id, skipSnapshot=skip_snapshot)
        except ClientError as error:
            if _error_code(error) in ("ResourceNotFoundException", "ConflictException"):
                current = await self.get(graph_id)
                if current is None or current.get("status") == "DELETING":
                    return
            raise
        logger.info('Deleting Neptune Analytics graph "%s" (%s)', graph.get("name"), graph_id)


def _vector_dimension_if_needed() -> int | None:
    """The embedding width when vectors live in the dataset graph, else None."""
    if get_vectordb_config().vector_db_provider != VECTOR_PROVIDER:
        return None
    dimension = get_embedding_config().embedding_dimensions
    if not dimension:
        raise NeptuneAnalyticsConfigurationError(
            message="EMBEDDING_DIMENSIONS must be set to create a Neptune Analytics graph "
            "with a vector index."
        )
    return int(dimension)


def _connection_info(graph: dict, region: str | None) -> dict:
    return {"graph_id": graph["id"], "graph_arn": graph.get("arn", ""), "region": region or ""}


def _check_region(info: dict, dataset_id: UUID | str) -> None:
    stored = (info or {}).get("region")
    if not stored:
        return
    current = _configured_region()
    if current != stored:
        raise NeptuneAnalyticsConfigurationError(
            message=f"Dataset {dataset_id}'s Neptune Analytics graph is in {stored}, but "
            f"the configured AWS region is {current}. Set AWS_DEFAULT_REGION={stored}."
        )


def _graph_id_from(url: str | None, info: dict | None) -> str | None:
    if info and info.get("graph_id"):
        return info["graph_id"]
    if url and url.startswith(NEPTUNE_ENDPOINT_PREFIX):
        return resolve_graph_id(None, url)
    return None


def _evict_engines(graph_name: str | None) -> None:
    """Drop cached adapters for the graph so nothing keeps using a deleted graph."""
    if not graph_name:
        return
    from cognee.infrastructure.databases.graph.get_graph_engine import graph_engine_cache
    from cognee.infrastructure.databases.vector.create_vector_engine import vector_engine_cache

    graph_engine_cache.evict_for_database(graph_name)
    vector_engine_cache.evict_for_database(graph_name)


class NeptuneGraphDatasetDatabaseHandler(DatasetDatabaseHandlerInterface):
    """Gives each dataset its own Neptune Analytics graph for the graph store.

    Selected with ``GRAPH_DATASET_DATABASE_HANDLER=neptune_analytics_graph`` and
    ``GRAPH_DATABASE_PROVIDER=neptune`` or ``neptune_analytics``.
    """

    @classmethod
    async def create_dataset(cls, dataset_id: UUID | None, user: User | None) -> dict:
        provider = get_graph_config().graph_database_provider
        if provider not in GRAPH_PROVIDERS:
            raise NeptuneAnalyticsConfigurationError(
                message=f"{cls.__name__} only works with the neptune and neptune_analytics "
                f'graph providers, not "{provider}".'
            )
        if dataset_id is None:
            raise NeptuneAnalyticsConfigurationError(
                message=f"{cls.__name__} needs a dataset id to name the dataset's graph."
            )
        graphs = _DatasetGraphs(DatasetGraphSettings.from_env())
        graph = await graphs.ensure(dataset_id, user, _vector_dimension_if_needed())
        return {
            "graph_database_provider": provider,
            "graph_database_url": NEPTUNE_ENDPOINT_PREFIX + graph["id"],
            "graph_database_name": graph["name"],
            "graph_database_key": "",
            "graph_dataset_database_handler": GRAPH_HANDLER_NAME,
            "graph_database_connection_info": _connection_info(graph, graphs.region),
        }

    @classmethod
    async def resolve_dataset_connection_info(
        cls, dataset_database: DatasetDatabase
    ) -> DatasetDatabase:
        # Nothing secret is stored: the adapters authenticate with the standard AWS
        # credential chain. Only check that they will look in the right region.
        _check_region(dataset_database.graph_database_connection_info, dataset_database.dataset_id)
        return dataset_database

    @classmethod
    async def delete_dataset(cls, dataset_database: DatasetDatabase) -> None:
        info = dataset_database.graph_database_connection_info or {}
        graph_id = _graph_id_from(dataset_database.graph_database_url, info)
        if graph_id is None:
            return
        _evict_engines(dataset_database.graph_database_name)
        graphs = _DatasetGraphs(DatasetGraphSettings.from_env(), info.get("region") or None)
        await graphs.delete(graph_id, dataset_database.dataset_id)


class NeptuneAnalyticsVectorDatasetDatabaseHandler(DatasetDatabaseHandlerInterface):
    """Gives each dataset its own Neptune Analytics graph for the vector store.

    Selected with ``VECTOR_DATASET_DATABASE_HANDLER=neptune_analytics_vector`` and
    ``VECTOR_DB_PROVIDER=neptune_analytics``. With ``neptune_analytics`` as the graph
    provider too, both handlers resolve the dataset to the same graph.
    """

    @classmethod
    async def create_dataset(cls, dataset_id: UUID | None, user: User | None) -> dict:
        provider = get_vectordb_config().vector_db_provider
        if provider != VECTOR_PROVIDER:
            raise NeptuneAnalyticsConfigurationError(
                message=f"{cls.__name__} only works with the neptune_analytics vector "
                f'provider, not "{provider}".'
            )
        if dataset_id is None:
            raise NeptuneAnalyticsConfigurationError(
                message=f"{cls.__name__} needs a dataset id to name the dataset's graph."
            )
        graphs = _DatasetGraphs(DatasetGraphSettings.from_env())
        graph = await graphs.ensure(dataset_id, user, _vector_dimension_if_needed())
        return {
            "vector_database_provider": provider,
            "vector_database_url": NEPTUNE_ENDPOINT_PREFIX + graph["id"],
            "vector_database_name": graph["name"],
            "vector_database_key": "",
            "vector_dataset_database_handler": VECTOR_HANDLER_NAME,
            "vector_database_connection_info": _connection_info(graph, graphs.region),
        }

    @classmethod
    async def resolve_dataset_connection_info(
        cls, dataset_database: DatasetDatabase
    ) -> DatasetDatabase:
        _check_region(dataset_database.vector_database_connection_info, dataset_database.dataset_id)
        return dataset_database

    @classmethod
    async def delete_dataset(cls, dataset_database: DatasetDatabase) -> None:
        # With the graph handler on the same graph, it has already asked for the
        # graph's deletion; delete() then finds it deleting and returns.
        info = dataset_database.vector_database_connection_info or {}
        graph_id = _graph_id_from(dataset_database.vector_database_url, info)
        if graph_id is None:
            return
        _evict_engines(dataset_database.vector_database_name)
        graphs = _DatasetGraphs(DatasetGraphSettings.from_env(), info.get("region") or None)
        await graphs.delete(graph_id, dataset_database.dataset_id)
