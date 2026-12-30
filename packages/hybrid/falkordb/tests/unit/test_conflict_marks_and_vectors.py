"""Unit tests for reading back what FalkorDB stores as primitives.

``add_edges`` JSON-encodes list-valued edge properties, and node embeddings live
on the node as ``<field>_vector``. cognee reads an edge's ``conflict_marks`` as a
list and asks ``retrieve`` for stored vectors with ``include_vector=True``. No
FalkorDB server is needed: ``query`` is mocked.
"""

import asyncio
import json
from types import SimpleNamespace
from unittest.mock import AsyncMock
from uuid import uuid4

from cognee_community_hybrid_adapter_falkor.falkor_adapter import FalkorDBAdapter

MARKS = [{"conflict_id": "c1", "status": "superseded"}]


def _adapter(*result_sets):
    adapter = object.__new__(FalkorDBAdapter)
    adapter.query = AsyncMock(
        side_effect=[SimpleNamespace(result_set=result_set) for result_set in result_sets]
    )
    return adapter


def test_deserialize_edge_properties_decodes_only_json_lists():
    decode = FalkorDBAdapter._deserialize_edge_properties

    assert decode({"conflict_marks": json.dumps(MARKS)})["conflict_marks"] == MARKS
    assert decode({"conflict_marks": MARKS})["conflict_marks"] == MARKS
    assert decode({"conflict_marks": "not json"})["conflict_marks"] == "not json"
    assert decode({"conflict_marks": '{"a": 1}'})["conflict_marks"] == '{"a": 1}'
    # Other JSON-looking strings are not touched.
    assert decode({"text": "[1, 2]"}) == {"text": "[1, 2]"}
    assert decode(None) is None


def test_get_neighborhood_returns_conflict_marks_as_list():
    node = SimpleNamespace(properties={"id": "a"})
    edge_row = ["a", "b", "founded_in", {"conflict_marks": json.dumps(MARKS)}]
    adapter = _adapter([["b"]], [[node]], [edge_row])

    _, edges = asyncio.run(adapter.get_neighborhood(["a"], depth=1))

    assert edges[0][3]["conflict_marks"] == MARKS


def test_get_graph_data_returns_conflict_marks_as_list():
    edge_row = ["a", "b", "founded_in", {"conflict_marks": json.dumps(MARKS)}]
    adapter = _adapter([[0, ["Entity"], {"id": "a"}]], [edge_row])

    _, edges = asyncio.run(adapter.get_graph_data())

    assert edges[0][3]["conflict_marks"] == MARKS


def test_retrieve_returns_the_stored_vector_only_when_asked():
    point_id = str(uuid4())
    node = SimpleNamespace(properties={"id": point_id, "text": "hello", "text_vector": [0.1, 0.2]})

    plain = asyncio.run(_adapter([[node]]).retrieve("TextSummary_text", [point_id]))
    assert plain[0].payload == {"id": point_id, "text": "hello"}

    with_vector = asyncio.run(
        _adapter([[node]]).retrieve("TextSummary_text", [point_id], include_vector=True)
    )
    assert str(with_vector[0].id) == point_id
    assert with_vector[0].payload["vector"] == [0.1, 0.2]


def _index_row(label, vector_property, dimension):
    return [
        label,
        [vector_property],
        {vector_property: ["VECTOR"]},
        {vector_property: {"dimension": dimension, "similarityFunction": "cosine"}},
    ]


def _adapter_with_graph(index_rows, graphs=("cognee_graph",)):
    from unittest.mock import MagicMock

    adapter = object.__new__(FalkorDBAdapter)
    adapter.graph_name = "cognee_graph"
    adapter.query = AsyncMock()
    graph = MagicMock()
    graph.list_indices.return_value = SimpleNamespace(result_set=index_rows)
    adapter.driver = MagicMock()
    adapter.driver.list_graphs.return_value = list(graphs)
    adapter.driver.select_graph.return_value = graph
    return adapter, graph


def test_delete_collection_drops_the_index_and_the_vectors_but_not_the_nodes():
    adapter, graph = _adapter_with_graph([_index_row("EdgeType", "relationship_name_vector", 384)])

    asyncio.run(adapter.delete_collection("EdgeType_relationship_name"))

    graph.drop_node_vector_index.assert_called_once_with("EdgeType", "relationship_name_vector")
    statement = adapter.query.call_args.args[0]
    assert "SET node.`relationship_name_vector` = NULL" in statement
    assert "DELETE" not in statement


def test_delete_collection_of_a_missing_collection_is_not_an_error():
    for adapter, graph in (
        _adapter_with_graph([_index_row("Entity", "name_vector", 384)]),
        _adapter_with_graph([], graphs=()),
    ):
        asyncio.run(adapter.delete_collection("EdgeType_relationship_name"))

        graph.drop_node_vector_index.assert_not_called()
        adapter.query.assert_not_called()


def test_stored_vector_size_is_read_from_the_vector_indexes():
    adapter, _ = _adapter_with_graph(
        [_index_row("Entity", "name_vector", 384), _index_row("TextSummary", "text_vector", 384)]
    )
    assert asyncio.run(adapter.get_stored_vector_size()) == 384

    assert asyncio.run(_adapter_with_graph([])[0].get_stored_vector_size()) is None
    assert asyncio.run(_adapter_with_graph([], graphs=())[0].get_stored_vector_size()) is None
