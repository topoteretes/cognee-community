"""Integer ids derived from Cognee's string ids. No database."""

from uuid import uuid4

from cognee_community_graph_adapter_hydradb.ids import (
    cognee_ids_match,
    edge_int_id,
    node_int_id,
    stable_int_id,
)


def test_node_id_is_stable_and_fits_signed_int64():
    cognee_id = str(uuid4())
    value = node_int_id(cognee_id)
    assert value == node_int_id(cognee_id)
    assert 0 <= value < 2**63


def test_different_strings_usually_differ_and_zero_is_allowed():
    assert node_int_id("alpha") != node_int_id("beta")
    # The hash space includes 0. Callers must not treat 0 as "missing".
    assert stable_int_id("anything") >= 0


def test_edge_id_depends_on_the_whole_triple():
    assert edge_int_id("a", "b", "WORKS_ON") != edge_int_id("a", "b", "KNOWS")
    assert edge_int_id("a", "b", "KNOWS") != edge_int_id("b", "a", "KNOWS")
    assert edge_int_id("a", "b", "KNOWS") == edge_int_id("a", "b", "KNOWS")


def test_length_prefix_keeps_ids_with_separators_distinct():
    assert edge_int_id("a|b", "c", "r") != edge_int_id("a", "b|c", "r")
    assert node_int_id("ab") != edge_int_id("a", "b", "")


def test_point_read_rejects_a_colliding_stored_id():
    assert cognee_ids_match("same", "same")
    assert not cognee_ids_match("stored-other", "requested")
    assert not cognee_ids_match(None, "requested")
