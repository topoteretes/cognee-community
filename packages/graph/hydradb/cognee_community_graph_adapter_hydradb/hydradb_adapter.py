"""Cognee graph store on HydraDB.

Cognee keeps the knowledge graph and the vector index in separate stores.
This adapter is the graph half. HydraDB has no vector index, so vectors stay
in whatever vector store the user already configured (LanceDB by default).

HydraDB speaks Bolt and rejects Bolt transactions, so every call is one
auto-commit ``session.run``. Writes are idempotent upserts: a partial batch
can be retried. See ``queries.py`` for the Cypher and for the shapes this
server accepts that the public docs describe differently.

``source_ref_key`` and ``pipeline_run_id`` are accepted, because cognee always
passes them, and ignored. Provenance stamping is not implemented.
"""

import os
from collections.abc import Iterable, Mapping, Sequence
from contextlib import asynccontextmanager
from itertools import product
from typing import Any
from urllib.parse import urlparse

from cognee.infrastructure.databases.graph.graph_db_interface import GraphDBInterface
from cognee.infrastructure.engine import DataPoint
from cognee.shared.logging_utils import ERROR, get_logger
from neo4j import AsyncGraphDatabase
from neo4j.exceptions import Neo4jError

from .ids import cognee_ids_match, node_int_id
from .properties import (
    edge_properties_from_json,
    edge_row,
    node_row,
    properties_from_json,
)
from .queries import (
    BATCH_SIZE,
    DEGREE,
    EDGE_PAGE,
    EDGE_UPSERT,
    EMPTY_PROBE,
    HAS_EDGE,
    INCOMING,
    NODE_BY_ID,
    NODE_BY_TYPE_AND_NAME,
    NODE_DELETE,
    NODE_ID_PAGE,
    NODE_PAGE,
    NODE_UPSERT,
    OUTGOING,
    PAGE_SIZE,
    checked,
    nodes_by_equality,
)

logger = get_logger("HydraDBAdapter", level=ERROR)

# Cognee's GraphConfig defaults graph_database_port to 123 for file-backed
# stores. That value is not a Bolt port, so it must not be appended to a URL.
_UNUSED_PORT_DEFAULT = 123
_PROMOTED_FILTERS = frozenset({"name", "type"})


def _resolve_url(url: str | None, port: int | None) -> str:
    if not url:
        url = os.environ.get("GRAPH_DATABASE_URL", "bolt://127.0.0.1:7687")
    if "://" not in url:
        url = "bolt://" + url
    parsed = urlparse(url)
    if parsed.port is None and port not in (None, _UNUSED_PORT_DEFAULT):
        host = parsed.hostname or "127.0.0.1"
        return f"{parsed.scheme}://{host}:{int(port)}"
    return url


def _resolve_graph_id(database_name: str | None) -> str:
    """Bolt ``database`` is the HydraDB graph id, not a Cognee dataset name."""
    if database_name:
        return str(database_name)
    return os.environ.get("HYDRADB_GRAPH_ID") or os.environ.get("GRAPH_DATABASE_NAME") or "default"


def _chunks(rows: Sequence[Any], size: int) -> Iterable[Sequence[Any]]:
    for start in range(0, len(rows), size):
        yield rows[start : start + size]


def _component_sizes(node_ids: list[str], endpoints: list[tuple[str, str]]) -> list[int]:
    parent = {node_id: node_id for node_id in node_ids}

    def find(node_id: str) -> str:
        while parent[node_id] != node_id:
            parent[node_id] = parent[parent[node_id]]
            node_id = parent[node_id]
        return node_id

    for source, target in endpoints:
        if source in parent and target in parent:
            source_root, target_root = find(source), find(target)
            if source_root != target_root:
                parent[target_root] = source_root

    sizes: dict[str, int] = {}
    for node_id in parent:
        root = find(node_id)
        sizes[root] = sizes.get(root, 0) + 1
    return list(sizes.values())


class HydraDBAdapter(GraphDBInterface):
    """GraphDBInterface backed by a HydraDB graph over the neo4j async driver.

    ``supports_cypher_queries`` is false so Cognee's CYPHER and
    NATURAL_LANGUAGE retrievers do not send model-written Neo4j Cypher at
    this dialect. ``query()`` still runs whatever string the caller passes;
    that string has to be HydraDB Cypher.
    """

    supports_cypher_queries = False
    supports_per_row_source_refs = False
    supports_incremental_chunk_updates = False

    def __init__(
        self,
        graph_database_url: str | None = None,
        graph_database_username: str | None = None,
        graph_database_password: str | None = None,
        graph_database_port: int | None = None,
        graph_database_key: str | None = None,
        database_name: str | None = None,
        driver: Any | None = None,
        **kwargs: Any,
    ):
        # graph_database_key is part of cognee's factory signature. HydraDB
        # authenticates with the bearer token in the password field.
        del graph_database_key, kwargs
        self.url = _resolve_url(graph_database_url, graph_database_port)
        self.username = (
            graph_database_username or os.environ.get("GRAPH_DATABASE_USERNAME") or "neo4j"
        )
        self.password = (
            graph_database_password
            if graph_database_password is not None and graph_database_password != ""
            else os.environ.get("GRAPH_DATABASE_PASSWORD", "")
        )
        self.graph_id = _resolve_graph_id(database_name)
        self.driver = driver or AsyncGraphDatabase.driver(
            self.url,
            auth=(self.username, self.password),
            max_connection_lifetime=120,
        )

    async def close(self) -> None:
        await self.driver.close()

    @asynccontextmanager
    async def _session(self):
        # database= is the graph id. Do not open a transaction: HydraDB
        # rejects Bolt BEGIN / COMMIT, and execute_read / execute_write open one.
        async with self.driver.session(database=self.graph_id) as session:
            yield session

    async def _execute(self, cypher: str, params: dict[str, Any] | None = None) -> list[dict]:
        checked(cypher)
        try:
            async with self._session() as session:
                result = await session.run(cypher, params or {})
                return await result.data()
        except Neo4jError as error:
            logger.error("HydraDB query error: %s", error, exc_info=True)
            raise

    async def query(self, query: str, params: dict | None = None) -> list[Any]:
        """Run caller Cypher as written. It is not rewritten and not checked.

        HydraDB error text arrives wrapped as
        ``OpenCypher query is not supported yet: ...``. Match a substring.
        """
        try:
            async with self._session() as session:
                result = await session.run(query, params or {})
                return await result.data()
        except Neo4jError as error:
            logger.error("HydraDB query error: %s", error, exc_info=True)
            raise

    async def _page(self, cypher: str, params: dict[str, Any] | None = None) -> list[dict]:
        """Read an ordered scan in pages.

        A short page ends the scan. HydraDB can also cut a result because a
        read budget was hit, and that looks the same from here, so a large
        ``get_graph_data`` can come back smaller than the graph. The package
        README says so.
        """
        rows: list[dict] = []
        skip = 0
        base = dict(params or {})
        while True:
            page = await self._execute(cypher, {**base, "skip": skip, "limit": PAGE_SIZE})
            if not page:
                break
            rows.extend(page)
            if len(page) < PAGE_SIZE:
                break
            skip += len(page)
            if skip > 10_000_000:
                raise RuntimeError("HydraDB page scan exceeded 10000000 rows")
        return rows

    def _node_record(self, node: DataPoint | tuple | str, properties: dict | None = None) -> dict:
        if isinstance(node, DataPoint):
            return node_row(str(node.id), node.model_dump(), type(node).__name__)
        if isinstance(node, tuple) and len(node) == 2:
            cognee_id = str(node[0])
            body = dict(node[1] or {})
            return node_row(cognee_id, body, str(body.get("type") or ""))
        cognee_id = str(node)
        body = dict(properties or {})
        return node_row(cognee_id, body, str(body.get("type") or ""))

    async def _upsert_nodes(self, records: list[dict]) -> None:
        # Last write for a given integer id wins. Two Cognee ids that hash
        # to the same integer cannot both be stored.
        deduped: dict[int, dict] = {}
        for record in records:
            previous = deduped.get(record["id"])
            if previous is not None and previous["cognee_id"] != record["cognee_id"]:
                logger.error(
                    "HydraDB id collision between %s and %s",
                    previous["cognee_id"],
                    record["cognee_id"],
                )
            deduped[record["id"]] = record
        rows = list(deduped.values())
        for chunk in _chunks(rows, BATCH_SIZE):
            await self._execute(NODE_UPSERT, {"rows": list(chunk)})

    async def add_node(
        self, node: DataPoint | str, properties: dict[str, Any] | None = None
    ) -> None:
        if isinstance(node, DataPoint):
            await self._upsert_nodes([self._node_record(node)])
            return
        await self._upsert_nodes([self._node_record(str(node), properties)])

    async def add_nodes(
        self,
        nodes: list[DataPoint] | list[tuple],
        source_ref_key: str | None = None,
        pipeline_run_id: str | None = None,
    ) -> None:
        # Provenance arguments are part of the call shape since cognee 1.4.1.
        # They are not written. HydraDB has no transaction to attach them in.
        del source_ref_key, pipeline_run_id
        if not nodes:
            return
        await self._upsert_nodes([self._node_record(node) for node in nodes])

    async def delete_node(self, node_id: str) -> None:
        await self.delete_nodes([node_id])

    async def delete_nodes(self, node_ids: list[str]) -> None:
        if not node_ids:
            return
        rows = [{"id": node_int_id(str(node_id))} for node_id in dict.fromkeys(map(str, node_ids))]
        for chunk in _chunks(rows, BATCH_SIZE):
            await self._execute(NODE_DELETE, {"rows": list(chunk)})

    async def _node_from_row(self, row: Mapping[str, Any], requested: str | None) -> dict | None:
        stored = row.get("cognee_id")
        stored_text = str(stored) if stored is not None else None
        if requested is not None and not cognee_ids_match(stored_text, requested):
            logger.error(
                "HydraDB vertex for %s stores cognee_id %s; treating the read as a miss",
                requested,
                stored_text,
            )
            return None
        if stored_text is None:
            return None
        return properties_from_json(row.get("props_json"), stored_text)

    async def get_node(self, node_id: str) -> dict[str, Any] | None:
        nodes = await self.get_nodes([node_id])
        return nodes[0] if nodes else None

    async def get_nodes(self, node_ids: list[str]) -> list[dict[str, Any]]:
        found: list[dict[str, Any]] = []
        for node_id in node_ids:
            requested = str(node_id)
            rows = await self._execute(NODE_BY_ID, {"id": node_int_id(requested)})
            for row in rows:
                properties = await self._node_from_row(row, requested)
                if properties is not None:
                    found.append(properties)
                    break
        return found

    async def add_edge(
        self,
        source_id: str,
        target_id: str,
        relationship_name: str,
        properties: dict[str, Any] | None = None,
    ) -> None:
        await self.add_edges([(str(source_id), str(target_id), relationship_name, properties)])

    async def add_edges(
        self,
        edges: list[tuple],
        source_ref_key: str | None = None,
        pipeline_run_id: str | None = None,
    ) -> None:
        del source_ref_key, pipeline_run_id
        if not edges:
            return
        deduped: dict[int, dict] = {}
        for edge in edges:
            source_id, target_id, relationship_name = edge[0], edge[1], edge[2]
            properties = edge[3] if len(edge) > 3 else None
            record = edge_row(source_id, target_id, relationship_name, properties)
            deduped[record["rid"]] = record
        rows = list(deduped.values())
        for chunk in _chunks(rows, BATCH_SIZE):
            # A row whose endpoint was never written matches nothing and is
            # skipped. The other rows in the batch still upsert.
            await self._execute(EDGE_UPSERT, {"rows": list(chunk)})

    async def delete_graph(self) -> None:
        """Delete every ``CogneeNode``. Other labels in the graph are left alone.

        Ids are paged, then deleted with the unlabeled batch form. The loop
        always reads the first page, because deleting shifts the remainder.
        """
        previous_first = object()
        for _ in range(100_000):
            page = await self._execute(NODE_ID_PAGE, {"limit": BATCH_SIZE})
            if not page:
                break
            first = page[0]["id"]
            if first == previous_first:
                raise RuntimeError("delete_graph made no progress deleting CogneeNode vertices")
            previous_first = first
            await self._execute(NODE_DELETE, {"rows": [{"id": int(row["id"])} for row in page]})
        else:
            raise RuntimeError("delete_graph did not finish")
        if not await self.is_empty():
            raise RuntimeError("delete_graph left CogneeNode vertices behind")

    async def is_empty(self) -> bool:
        rows = await self._execute(EMPTY_PROBE, {})
        return len(rows) == 0

    async def _decode_edge(self, row: Mapping[str, Any]) -> tuple | None:
        source = row.get("source")
        target = row.get("target")
        relationship_name = row.get("rel")
        if source is None or target is None or relationship_name is None:
            return None
        source_text, target_text = str(source), str(target)
        rel_text = str(relationship_name)
        properties = edge_properties_from_json(
            row.get("props_json"), source_text, target_text, rel_text
        )
        ends: dict[str, dict] = {}
        if row.get("target_props") is not None:
            ends[target_text] = properties_from_json(row.get("target_props"), target_text)
        if row.get("source_props") is not None:
            ends[source_text] = properties_from_json(row.get("source_props"), source_text)
        return source_text, target_text, rel_text, properties, ends

    async def _incident(self, cognee_id: str) -> list[tuple]:
        """Both directions. HydraDB rejects an undirected pattern."""
        int_id = node_int_id(cognee_id)
        outgoing = await self._execute(OUTGOING, {"id": int_id})
        incoming = await self._execute(INCOMING, {"id": int_id})
        edges: dict[tuple[str, str, str], tuple] = {}
        for row in list(outgoing) + list(incoming):
            decoded = await self._decode_edge(row)
            if decoded is None:
                continue
            source, target, relationship_name, properties, ends = decoded
            key = (source, target, relationship_name)
            if key in edges:
                # A self-loop is returned by both queries. Keep any endpoint
                # payload the other direction filled in.
                _, _, _, _, previous_ends = edges[key]
                previous_ends.update(ends)
                continue
            edges[key] = (source, target, relationship_name, properties, ends)
        return list(edges.values())

    async def has_edge(self, source_id: str, target_id: str, relationship_name: str) -> bool:
        return bool(await self.has_edges([(source_id, target_id, relationship_name)]))

    async def has_edges(self, edges: list[tuple]) -> list[tuple]:
        """The ``(source, target, relationship_name)`` tuples that exist.

        Cognee's dedup path unpacks these as tuples, not booleans.
        """
        if not edges:
            return []
        found: list[tuple] = []
        seen: set[tuple] = set()
        for edge in edges:
            source, target, relationship_name = str(edge[0]), str(edge[1]), str(edge[2])
            key = (source, target, relationship_name)
            if key in seen:
                continue
            rows = await self._execute(
                HAS_EDGE,
                {
                    "s": node_int_id(source),
                    "d": node_int_id(target),
                    "rel": relationship_name,
                },
            )
            for row in rows:
                if (
                    str(row.get("source")) == source
                    and str(row.get("target")) == target
                    and str(row.get("rel")) == relationship_name
                ):
                    found.append(key)
                    seen.add(key)
                    break
        return found

    async def get_edges(self, node_id: str) -> list[tuple]:
        """Incident edges as ``(node_id, neighbour_id, {relationship_name})``.

        Slot 0 is the node that was asked about, in either direction. That is
        the shape cognee's edge formatter reads.
        """
        anchor = str(node_id)
        result = []
        seen: set[tuple] = set()
        for source, target, relationship_name, _properties, _ends in await self._incident(anchor):
            if anchor not in (source, target):
                continue
            other = target if source == anchor else source
            key = (anchor, other, relationship_name)
            if key in seen:
                continue
            seen.add(key)
            result.append((anchor, other, {"relationship_name": relationship_name}))
        return result

    async def get_neighbors(self, node_id: str) -> list[dict[str, Any]]:
        anchor = str(node_id)
        anchor_body = await self.get_node(anchor)
        neighbors: list[dict[str, Any]] = []
        seen: set[str] = set()
        for source, target, _rel, _properties, ends in await self._incident(anchor):
            other = target if source == anchor else source
            if other in seen:
                continue
            seen.add(other)
            body = anchor_body if other == anchor else ends.get(other) or await self.get_node(other)
            if body is not None:
                neighbors.append(body)
        return neighbors

    async def get_connections(self, node_id: str) -> list[tuple]:
        anchor = str(node_id)
        anchor_body = await self.get_node(anchor)
        if anchor_body is None:
            return []
        connections = []
        seen: set[tuple] = set()
        for source, target, _rel, properties, ends in await self._incident(anchor):
            key = (source, target, properties.get("relationship_name"))
            if key in seen:
                continue
            seen.add(key)
            source_body = anchor_body if source == anchor else ends.get(source)
            target_body = anchor_body if target == anchor else ends.get(target)
            if source_body is None:
                source_body = await self.get_node(source) or {"id": source}
            if target_body is None:
                target_body = await self.get_node(target) or {"id": target}
            connections.append((source_body, properties, target_body))
        return connections

    async def get_neighborhood(
        self,
        node_ids: list[str],
        depth: int = 1,
        edge_types: list[str] | None = None,
    ) -> tuple[list[tuple[str, dict]], list[tuple[str, str, str, dict]]]:
        """Nodes within ``depth`` hops, and the edges among them.

        Walked one hop at a time in both directions. ``[:REL*1..k]`` does
        return endpoints on current HydraDB, but binding the relationship
        variable on that pattern is rejected, so ``relationship_name`` cannot
        be filtered or returned that way. ``edge_types`` is applied to the
        Cognee relationship name, not the Bolt type (always ``REL``).
        """
        if not node_ids:
            return [], []
        depth = max(0, int(depth))
        wanted = set(edge_types) if edge_types is not None else None

        nodes: dict[str, dict] = {}
        for node_id in node_ids:
            body = await self.get_node(str(node_id))
            if body is not None:
                nodes[str(node_id)] = body

        frontier = set(nodes)
        expanded: set[str] = set()
        for _hop in range(depth):
            step = frontier - expanded
            if not step:
                break
            expanded |= step
            frontier = set()
            for node_id in step:
                for source, target, relationship_name, _props, ends in await self._incident(
                    node_id
                ):
                    if wanted is not None and relationship_name not in wanted:
                        continue
                    for endpoint in (source, target):
                        if endpoint in nodes:
                            continue
                        body = ends.get(endpoint) or await self.get_node(endpoint)
                        if body is None:
                            continue
                        nodes[endpoint] = body
                        frontier.add(endpoint)

        if depth == 0:
            return list(nodes.items()), []

        selected = set(nodes)
        edge_map: dict[tuple[str, str, str], dict] = {}
        for node_id in selected:
            for source, target, relationship_name, properties, _ends in await self._incident(
                node_id
            ):
                if wanted is not None and relationship_name not in wanted:
                    continue
                if source in selected and target in selected:
                    edge_map[(source, target, relationship_name)] = properties
        edges = [
            (source, target, relationship_name, properties)
            for (source, target, relationship_name), properties in edge_map.items()
        ]
        return list(nodes.items()), edges

    async def _nodes_named(self, label: str, name: str) -> dict[str, dict]:
        found: dict[str, dict] = {}
        for row in await self._page(NODE_BY_TYPE_AND_NAME, {"type": label, "name": name}):
            properties = await self._node_from_row(row, None)
            if properties is None:
                continue
            found[str(properties["id"])] = properties
        return found

    async def get_nodeset_subgraph(
        self,
        node_type: type[Any],
        node_name: list[str],
        node_name_filter_operator: str = "OR",
    ) -> tuple[list[tuple[str, dict]], list[tuple[str, str, str, dict]]]:
        """Seeds of ``node_type`` whose ``name`` is in ``node_name``, plus neighbours.

        ``OR`` keeps every neighbour of any seed. ``AND`` keeps a neighbour
        only when it is linked to every seed. ``IN`` is not available, so each
        name is its own equality query.
        """
        if not node_name:
            return [], []
        label = node_type.__name__
        seeds: dict[str, dict] = {}
        for name in node_name:
            seeds.update(await self._nodes_named(label, str(name)))
        if not seeds:
            return [], []

        neighbour_seeds: dict[str, set[str]] = {}
        neighbour_bodies: dict[str, dict] = {}
        touched: dict[tuple[str, str, str], dict] = {}
        for seed_id in seeds:
            for source, target, relationship_name, properties, ends in await self._incident(
                seed_id
            ):
                touched[(source, target, relationship_name)] = properties
                other = target if source == seed_id else source
                if other in seeds or other == seed_id:
                    continue
                neighbour_seeds.setdefault(other, set()).add(seed_id)
                if other in ends:
                    neighbour_bodies[other] = ends[other]

        if node_name_filter_operator == "AND":
            wanted = {
                node_id for node_id, connected in neighbour_seeds.items() if connected == set(seeds)
            }
        else:
            wanted = set(neighbour_seeds)

        nodes = dict(seeds)
        for node_id in wanted:
            body = neighbour_bodies.get(node_id) or await self.get_node(node_id)
            if body is not None:
                nodes[node_id] = body

        selected = set(nodes)
        edge_map = {
            key: properties
            for key, properties in touched.items()
            if key[0] in selected and key[1] in selected
        }
        for node_id in wanted:
            for source, target, relationship_name, properties, _ends in await self._incident(
                node_id
            ):
                if source in selected and target in selected:
                    edge_map[(source, target, relationship_name)] = properties
        edges = [
            (source, target, relationship_name, properties)
            for (source, target, relationship_name), properties in edge_map.items()
        ]
        return list(nodes.items()), edges

    async def _edges_among(self, selected: set[str]) -> list[tuple]:
        edge_map: dict[tuple[str, str, str], dict] = {}
        for node_id in selected:
            for source, target, relationship_name, properties, _ends in await self._incident(
                node_id
            ):
                if source in selected and target in selected:
                    edge_map[(source, target, relationship_name)] = properties
        return [
            (source, target, relationship_name, properties)
            for (source, target, relationship_name), properties in edge_map.items()
        ]

    async def get_filtered_graph_data(
        self, attribute_filters: list[dict[str, list[str | int]]]
    ) -> tuple[list[tuple[str, dict]], list[tuple]]:
        """Nodes matching every attribute, and the edges between them.

        ``name`` and ``type`` are real columns, so each value is its own
        equality (``IN`` is rejected). Anything else is filtered in Python
        after a paged read of ``CogneeNode``.
        """
        if not attribute_filters:
            return [], []
        filters = {key: list(values) for key, values in attribute_filters[0].items()}
        if not filters:
            nodes, edges = await self.get_graph_data()
            return nodes, edges

        promoted = set(filters) <= _PROMOTED_FILTERS and all(
            isinstance(value, str) for values in filters.values() for value in values
        )
        if not promoted:
            all_nodes, all_edges = await self.get_graph_data()
            nodes = [
                (node_id, properties)
                for node_id, properties in all_nodes
                if all(properties.get(key) in values for key, values in filters.items())
            ]
            selected = {node_id for node_id, _properties in nodes}
            edges = [edge for edge in all_edges if edge[0] in selected and edge[1] in selected]
            return nodes, edges

        keys = [key for key in ("type", "name") if key in filters]
        cypher = nodes_by_equality(keys)
        nodes_by_id: dict[str, dict] = {}
        for combo in product(*(filters[key] for key in keys)):
            params = dict(zip(keys, combo, strict=True))
            for row in await self._page(cypher, params):
                properties = await self._node_from_row(row, None)
                if properties is None:
                    continue
                if all(properties.get(key) in filters[key] for key in filters):
                    nodes_by_id[str(properties["id"])] = properties
        edges = await self._edges_among(set(nodes_by_id))
        return list(nodes_by_id.items()), edges

    async def get_graph_data(self) -> tuple[list[tuple[str, dict]], list[tuple]]:
        node_rows = await self._page(NODE_PAGE)
        edge_rows = await self._page(EDGE_PAGE)
        nodes_by_id: dict[str, dict] = {}
        for row in node_rows:
            properties = await self._node_from_row(row, None)
            if properties is None:
                continue
            nodes_by_id[str(properties["id"])] = properties
        edges = []
        seen: set[tuple] = set()
        for row in edge_rows:
            decoded = await self._decode_edge(row)
            if decoded is None:
                continue
            source, target, relationship_name, properties, _ends = decoded
            key = (source, target, relationship_name)
            if key in seen:
                continue
            seen.add(key)
            edges.append((source, target, relationship_name, properties))
        return list(nodes_by_id.items()), edges

    async def get_graph_metrics(self, include_optional: bool = False) -> dict[str, Any]:
        """Counts from a paged read. All-pairs metrics are -1, same as the other adapters.

        The numbers match the pages that came back. A read budget that cuts
        the scan makes every count low together, rather than mixing a server
        ``count(*)`` with a truncated edge list.
        """
        nodes, edges = await self.get_graph_data()
        node_ids = [node_id for node_id, _properties in nodes]
        endpoints = [(edge[0], edge[1]) for edge in edges]
        num_nodes = len(node_ids)
        num_edges = len(endpoints)
        component_sizes = _component_sizes(node_ids, endpoints)
        return {
            "num_nodes": num_nodes,
            "num_edges": num_edges,
            "mean_degree": (2 * num_edges) / num_nodes if num_nodes else 0,
            "edge_density": (num_edges / (num_nodes * (num_nodes - 1)) if num_nodes > 1 else 0),
            "num_connected_components": len(component_sizes),
            "sizes_of_connected_components": component_sizes,
            "num_selfloops": (
                sum(1 for source, target in endpoints if source == target)
                if include_optional
                else -1
            ),
            "diameter": -1,
            "avg_shortest_path_length": -1,
            "avg_clustering": -1,
        }

    async def get_top_degree_node_ids(self, top_k: int) -> list[str]:
        """Up to ``top_k`` ``CogneeNode`` ids, highest ``REL`` degree first.

        ``algo.degree`` on this image counts parallel relationships, counts a
        self-loop twice for ``both``, includes degree 0, and orders by degree
        descending. Isolated nodes are therefore valid seeds. On failure the
        adapter falls back to the interface's full-graph count.
        """
        if top_k < 1:
            raise ValueError("top_k must be >= 1")
        try:
            rows = await self._execute(DEGREE, {"k": int(top_k)})
        except Neo4jError as error:
            logger.error("algo.degree failed (%s); ranking from a full graph read", error)
            return await GraphDBInterface.get_top_degree_node_ids(self, top_k)
        return [str(row["cognee_id"]) for row in rows if row.get("cognee_id")][:top_k]
