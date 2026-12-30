"""Query text and property JSON. No database.

The builders must not emit Cypher this HydraDB image rejects: ``IN``,
``CONTAINS``, ``IS NULL``, ``RETURN *``, ``properties()``, ``labels()``,
``type()``, ``count(DISTINCT ...)``, ``min()``, ``max()``.
"""

from uuid import UUID

import pytest

from cognee_community_graph_adapter_hydradb.properties import (
    edge_properties_from_json,
    edge_row,
    node_row,
    properties_from_json,
)
from cognee_community_graph_adapter_hydradb.queries import (
    ADAPTER_QUERIES,
    BATCH_SIZE,
    EDGE_UPSERT,
    NODE_DELETE,
    NODE_UPSERT,
    UnsupportedHydraQueryError,
    ensure_supported,
    nodes_by_equality,
)


def test_shipped_queries_stay_inside_the_dialect():
    for cypher in ADAPTER_QUERIES:
        assert ensure_supported(cypher) == cypher


def test_builders_reject_in_contains_and_null_checks():
    samples = [
        "MATCH (n:CogneeNode) WHERE n.type IN ['Person'] RETURN n.cognee_id AS cognee_id",
        "MATCH (n:CogneeNode) WHERE n.name CONTAINS 'ada' RETURN n.cognee_id AS cognee_id",
        "MATCH (n:CogneeNode) WHERE n.name IS NULL RETURN n.cognee_id AS cognee_id",
        "MATCH (n:CogneeNode) RETURN *",
        "MATCH (n:CogneeNode) RETURN properties(n) AS props",
        "MATCH (n:CogneeNode)-[r:REL]->(m) RETURN type(r) AS rel",
        "MATCH (n:CogneeNode) RETURN count(DISTINCT n.id) AS cnt",
    ]
    for cypher in samples:
        with pytest.raises(UnsupportedHydraQueryError):
            ensure_supported(cypher)


def test_equality_filter_is_one_comparison_per_column():
    cypher = nodes_by_equality(["type", "name"])
    assert "n.type = $type" in cypher
    assert "n.name = $name" in cypher
    assert " IN " not in cypher
    with pytest.raises(UnsupportedHydraQueryError):
        nodes_by_equality(["description"])


def test_write_shapes_match_what_this_server_accepted():
    assert "MERGE (n {id: row.id})" in NODE_UPSERT
    assert "SET n:CogneeNode" in NODE_UPSERT
    assert "ON CREATE" not in NODE_UPSERT
    assert "MATCH (s:CogneeNode {id: row.s}), (d:CogneeNode {id: row.d})" in EDGE_UPSERT
    assert "MERGE (s)-[r:REL {id: row.rid}]->(d)" in EDGE_UPSERT
    assert "CREATE" not in EDGE_UPSERT
    # A label on the batched delete pattern was rejected by the server.
    assert ":CogneeNode" not in NODE_DELETE
    assert "DETACH DELETE n" in NODE_DELETE
    assert BATCH_SIZE <= 1000
    assert BATCH_SIZE < 1024


def test_property_json_roundtrip_keeps_nested_values_and_uuids():
    cognee_id = "6f9619ff-8b86-d011-b42d-00c04fc964ff"
    properties = {
        "id": UUID(cognee_id),
        "name": "Ada",
        "type": "Person",
        "tags": ["graph", "memory"],
        "meta": {"nested": True, "n": 2},
        "score": 0.5,
    }
    row = node_row(cognee_id, properties, "Person")
    assert row["name"] == "Ada"
    assert row["type"] == "Person"
    assert isinstance(row["props_json"], str)
    restored = properties_from_json(row["props_json"], cognee_id)
    assert restored["id"] == cognee_id
    assert restored["tags"] == ["graph", "memory"]
    assert restored["meta"] == {"nested": True, "n": 2}
    assert restored["score"] == 0.5
    assert restored["name"] == "Ada"


def test_missing_name_is_an_empty_column_not_null():
    row = node_row("n1", {"type": "Document"}, "Document")
    assert row["name"] == ""
    assert row["type"] == "Document"


def test_edge_row_uses_the_triple_and_keeps_properties():
    row = edge_row("src", "dst", "WORKS_ON", {"role": "dev"})
    assert row["rel"] == "WORKS_ON"
    restored = edge_properties_from_json(row["props_json"], "src", "dst", "WORKS_ON")
    assert restored["role"] == "dev"
    assert restored["source_node_id"] == "src"
    assert restored["target_node_id"] == "dst"
    assert restored["relationship_name"] == "WORKS_ON"
    other = edge_row("src", "dst", "KNOWS", None)
    assert row["rid"] != other["rid"]
