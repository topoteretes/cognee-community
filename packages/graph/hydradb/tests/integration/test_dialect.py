"""Behaviours checked on the running image, including ones the docs disagree on."""

import pytest
from neo4j.exceptions import Neo4jError
from support import Person

from cognee_community_graph_adapter_hydradb.ids import node_int_id


async def test_query_runs_caller_cypher_unchanged(adapter):
    person = Person(name="Alice")
    await adapter.add_nodes([person])
    rows = await adapter.query(
        "MATCH (n:CogneeNode {id: $id}) RETURN n.cognee_id AS cognee_id",
        {"id": node_int_id(str(person.id))},
    )
    assert rows == [{"cognee_id": str(person.id)}]


async def test_return_star_is_rejected_by_the_server(adapter):
    with pytest.raises(Neo4jError, match="not supported"):
        await adapter.query("MATCH (n:CogneeNode) RETURN *", {})


async def test_relationship_id_cannot_be_projected(adapter):
    alice = Person(name="Alice")
    bob = Person(name="Bob")
    await adapter.add_nodes([alice, bob])
    await adapter.add_edges([(str(alice.id), str(bob.id), "KNOWS", {})])
    with pytest.raises(Neo4jError, match="unbound variable"):
        await adapter.query(
            """
            MATCH (s:CogneeNode {id: $id})-[r:REL]->(d:CogneeNode)
            RETURN r.id AS rid
            """,
            {"id": node_int_id(str(alice.id))},
        )


async def test_variable_length_returns_endpoints_but_not_a_bound_relationship(adapter):
    alice = Person(name="Alice")
    bob = Person(name="Bob")
    carol = Person(name="Carol")
    await adapter.add_nodes([alice, bob, carol])
    await adapter.add_edges(
        [
            (str(alice.id), str(bob.id), "KNOWS", {}),
            (str(bob.id), str(carol.id), "KNOWS", {}),
        ]
    )
    rows = await adapter.query(
        """
        MATCH (n:CogneeNode {id: $id})-[:REL*1..2]->(m:CogneeNode)
        RETURN m.cognee_id AS cognee_id
        """,
        {"id": node_int_id(str(alice.id))},
    )
    assert {row["cognee_id"] for row in rows} == {str(bob.id), str(carol.id)}

    with pytest.raises(Neo4jError, match="variable-length"):
        await adapter.query(
            """
            MATCH (n:CogneeNode {id: $id})-[r:REL*1..2]->(m:CogneeNode)
            RETURN r.relationship_name AS rel
            """,
            {"id": node_int_id(str(alice.id))},
        )
