"""Writes against a live HydraDB node: idempotency, missing endpoints, deletes."""

from uuid import uuid4

from cognee.infrastructure.engine import DataPoint
from support import Company, Person, Project

from cognee_community_graph_adapter_hydradb.ids import node_int_id


class Note(DataPoint):
    name: str
    tags: list[str] = []


async def _counts(adapter):
    nodes, edges = await adapter.get_graph_data()
    return len(nodes), len(edges)


async def test_add_nodes_and_edges_are_idempotent(adapter):
    person = Person(name="Alice")
    project = Project(name="Apollo")
    company = Company(name="Acme")
    nodes = [person, project, company]
    edges = [
        (str(person.id), str(project.id), "WORKS_ON", {"role": "developer"}),
        (str(person.id), str(company.id), "EMPLOYED_BY", {"since": "2025"}),
        (str(company.id), str(project.id), "OWNS", {"percentage": "100"}),
    ]

    await adapter.add_nodes(nodes)
    await adapter.add_nodes(nodes)
    await adapter.add_edges(edges)
    await adapter.add_edges(edges)

    assert await _counts(adapter) == (3, 3)
    stored = await adapter.get_node(str(person.id))
    assert stored is not None
    assert stored["id"] == str(person.id)
    assert stored["name"] == "Alice"
    assert stored["type"] == "Person"

    updated = [
        (str(person.id), str(project.id), "WORKS_ON", {"role": "lead"}),
    ]
    await adapter.add_edges(updated)
    assert await _counts(adapter) == (3, 3)
    connections = await adapter.get_connections(str(person.id))
    works_on = [
        edge for _source, edge, _target in connections if edge["relationship_name"] == "WORKS_ON"
    ]
    assert len(works_on) == 1
    assert works_on[0]["role"] == "lead"


async def test_several_relationship_names_between_the_same_pair(adapter):
    person = Person(name="Alice")
    project = Project(name="Apollo")
    await adapter.add_nodes([person, project])
    await adapter.add_edges(
        [
            (str(person.id), str(project.id), "WORKS_ON", {"role": "dev"}),
            (str(person.id), str(project.id), "KNOWS", {}),
        ]
    )
    await adapter.add_edges(
        [
            (str(person.id), str(project.id), "WORKS_ON", {"role": "dev"}),
            (str(person.id), str(project.id), "KNOWS", {}),
        ]
    )
    _nodes, edges = await adapter.get_graph_data()
    names = sorted(edge[2] for edge in edges)
    assert names == ["KNOWS", "WORKS_ON"]
    assert await adapter.has_edge(str(person.id), str(project.id), "KNOWS")
    assert not await adapter.has_edge(str(project.id), str(person.id), "KNOWS")


async def test_edge_is_skipped_when_an_endpoint_is_missing(adapter):
    person = Person(name="Alice")
    project = Project(name="Apollo")
    await adapter.add_nodes([person, project])
    missing = str(uuid4())
    await adapter.add_edges(
        [
            (str(person.id), str(project.id), "WORKS_ON", {}),
            (str(person.id), missing, "WORKS_ON", {}),
            (missing, str(project.id), "OWNS", {}),
        ]
    )
    _nodes, edges = await adapter.get_graph_data()
    assert len(edges) == 1
    assert edges[0][0] == str(person.id)
    assert edges[0][1] == str(project.id)
    existing = await adapter.has_edges(
        [
            (str(person.id), str(project.id), "WORKS_ON"),
            (str(person.id), missing, "WORKS_ON"),
        ]
    )
    assert existing == [(str(person.id), str(project.id), "WORKS_ON")]


async def test_nested_properties_roundtrip(adapter):
    note = Note(name="specs", tags=["bolt", "s3"])
    await adapter.add_nodes([note])
    stored = await adapter.get_node(str(note.id))
    assert stored is not None
    assert stored["tags"] == ["bolt", "s3"]
    assert stored["type"] == "Note"


async def test_delete_node_detaches_edges_and_delete_graph_empties(adapter):
    person = Person(name="Alice")
    project = Project(name="Apollo")
    other = Person(name="Bob")
    await adapter.add_nodes([person, project, other])
    await adapter.add_edges(
        [
            (str(person.id), str(project.id), "WORKS_ON", {}),
            (str(other.id), str(project.id), "WORKS_ON", {}),
        ]
    )
    await adapter.delete_node(str(person.id))
    assert await adapter.get_node(str(person.id)) is None
    assert not await adapter.has_edge(str(person.id), str(project.id), "WORKS_ON")
    assert await adapter.has_edge(str(other.id), str(project.id), "WORKS_ON")
    assert await adapter.get_node(str(project.id)) is not None

    await adapter.delete_nodes([str(project.id), str(other.id), str(uuid4())])
    assert await adapter.is_empty()

    await adapter.add_nodes([Person(name="left behind")])
    await adapter.delete_graph()
    assert await adapter.is_empty()


async def test_point_read_checks_cognee_id(adapter):
    person = Person(name="Alice")
    await adapter.add_nodes([person])
    # The integer id is occupied by Alice. A different string that hashed to
    # the same integer would be a miss; this just checks the happy path and
    # that a random id is absent.
    assert (await adapter.get_node(str(person.id)))["name"] == "Alice"
    assert await adapter.get_node(str(uuid4())) is None
    assert node_int_id(str(person.id)) >= 0
