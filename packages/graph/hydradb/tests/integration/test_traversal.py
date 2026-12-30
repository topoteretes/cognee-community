"""Reads: both directions, neighborhood, nodeset, filters."""

from uuid import uuid4

from support import Person, Project


def _edge_names(edges):
    return {(edge[0], edge[1], edge[2]) for edge in edges}


async def test_edges_neighbors_and_connections_in_both_directions(adapter):
    alice = Person(name="Alice")
    bob = Person(name="Bob")
    carol = Person(name="Carol")
    await adapter.add_nodes([alice, bob, carol])
    await adapter.add_edges(
        [
            (str(alice.id), str(bob.id), "KNOWS", {"since": 2020}),
            (str(carol.id), str(alice.id), "KNOWS", {}),
        ]
    )

    from_alice = await adapter.get_edges(str(alice.id))
    pairs = {(edge[0], edge[1], edge[2]["relationship_name"]) for edge in from_alice}
    assert pairs == {
        (str(alice.id), str(bob.id), "KNOWS"),
        (str(alice.id), str(carol.id), "KNOWS"),
    }

    neighbor_ids = {node["id"] for node in await adapter.get_neighbors(str(alice.id))}
    assert neighbor_ids == {str(bob.id), str(carol.id)}

    connections = await adapter.get_connections(str(alice.id))
    directed = {
        (source["id"], edge["relationship_name"], target["id"])
        for source, edge, target in connections
    }
    assert directed == {
        (str(alice.id), "KNOWS", str(bob.id)),
        (str(carol.id), "KNOWS", str(alice.id)),
    }
    knows = next(edge for _s, edge, _t in connections if edge.get("since") == 2020)
    assert knows["relationship_name"] == "KNOWS"


async def test_neighborhood_depth_and_edge_types(adapter):
    alice = Person(name="Alice")
    bob = Person(name="Bob")
    carol = Person(name="Carol")
    dave = Person(name="Dave")
    await adapter.add_nodes([alice, bob, carol, dave])
    await adapter.add_edges(
        [
            (str(alice.id), str(bob.id), "KNOWS", {}),
            (str(bob.id), str(carol.id), "KNOWS", {}),
            (str(alice.id), str(dave.id), "LIKES", {}),
            (str(bob.id), str(dave.id), "KNOWS", {}),
        ]
    )

    nodes, edges = await adapter.get_neighborhood([str(alice.id)], depth=1)
    assert {node_id for node_id, _props in nodes} == {
        str(alice.id),
        str(bob.id),
        str(dave.id),
    }
    assert _edge_names(edges) == {
        (str(alice.id), str(bob.id), "KNOWS"),
        (str(alice.id), str(dave.id), "LIKES"),
        (str(bob.id), str(dave.id), "KNOWS"),
    }

    nodes, edges = await adapter.get_neighborhood([str(alice.id)], depth=2, edge_types=["KNOWS"])
    assert {node_id for node_id, _props in nodes} == {
        str(alice.id),
        str(bob.id),
        str(carol.id),
        str(dave.id),
    }
    assert all(edge[2] == "KNOWS" for edge in edges)
    assert (str(alice.id), str(dave.id), "LIKES") not in _edge_names(edges)
    assert (str(bob.id), str(carol.id), "KNOWS") in _edge_names(edges)

    only_seed, no_edges = await adapter.get_neighborhood([str(alice.id)], depth=0)
    assert [node_id for node_id, _props in only_seed] == [str(alice.id)]
    assert no_edges == []
    assert await adapter.get_neighborhood([], depth=2) == ([], [])


async def test_nodeset_subgraph_or_and_and(adapter):
    alice = Person(name="Alice")
    bob = Person(name="Bob")
    carol = Person(name="Carol")
    dave = Person(name="Dave")
    eve = Person(name="Eve")
    await adapter.add_nodes([alice, bob, carol, dave, eve])
    await adapter.add_edges(
        [
            (str(alice.id), str(carol.id), "KNOWS", {}),
            (str(bob.id), str(carol.id), "KNOWS", {}),
            (str(alice.id), str(dave.id), "KNOWS", {}),
            (str(bob.id), str(eve.id), "LIKES", {}),
        ]
    )

    nodes, edges = await adapter.get_nodeset_subgraph(Person, ["Alice", "Bob"], "OR")
    assert {node_id for node_id, _props in nodes} == {
        str(alice.id),
        str(bob.id),
        str(carol.id),
        str(dave.id),
        str(eve.id),
    }
    assert (str(alice.id), str(dave.id), "KNOWS") in _edge_names(edges)

    nodes, edges = await adapter.get_nodeset_subgraph(Person, ["Alice", "Bob"], "AND")
    assert {node_id for node_id, _props in nodes} == {
        str(alice.id),
        str(bob.id),
        str(carol.id),
    }
    assert _edge_names(edges) == {
        (str(alice.id), str(carol.id), "KNOWS"),
        (str(bob.id), str(carol.id), "KNOWS"),
    }

    empty_nodes, empty_edges = await adapter.get_nodeset_subgraph(Project, ["Apollo"], "OR")
    assert empty_nodes == []
    assert empty_edges == []


async def test_filtered_graph_data_promoted_and_payload_fields(adapter):
    alice = Person(name="Alice")
    bob = Person(name="Bob")
    apollo = Project(name="Apollo")
    await adapter.add_nodes([alice, bob, apollo])
    await adapter.add_edges(
        [
            (str(alice.id), str(bob.id), "KNOWS", {}),
            (str(alice.id), str(apollo.id), "WORKS_ON", {}),
        ]
    )

    nodes, edges = await adapter.get_filtered_graph_data([{"type": ["Person"], "name": ["Alice"]}])
    assert [node_id for node_id, _props in nodes] == [str(alice.id)]
    assert edges == []

    nodes, edges = await adapter.get_filtered_graph_data([{"type": ["Person"]}])
    assert {node_id for node_id, _props in nodes} == {str(alice.id), str(bob.id)}
    assert _edge_names(edges) == {(str(alice.id), str(bob.id), "KNOWS")}

    # "role" lives only in the JSON payload, so the filter cannot be a Cypher IN/CONTAINS.
    await adapter.add_node(str(uuid4()), {"name": "notes", "type": "Document", "role": "dev"})
    nodes, _edges = await adapter.get_filtered_graph_data([{"role": ["dev"]}])
    assert len(nodes) == 1
    assert nodes[0][1]["role"] == "dev"
