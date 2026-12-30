"""Graph metrics, degree ranking, and a fresh adapter reading the same graph."""

from support import Company, Person, Project, make_adapter


async def test_get_graph_metrics_reports_two_components(adapter):
    # Two disconnected components: Alice-Apollo-Acme (3) and Bob-Zeus (2).
    alice = Person(name="Alice")
    apollo = Project(name="Apollo")
    acme = Company(name="Acme")
    bob = Person(name="Bob")
    zeus = Project(name="Zeus")
    await adapter.add_nodes([alice, apollo, acme, bob, zeus])
    await adapter.add_edges(
        [
            (str(alice.id), str(apollo.id), "WORKS_ON", {"role": "developer"}),
            (str(alice.id), str(acme.id), "EMPLOYED_BY", {"since": "2025"}),
            (str(bob.id), str(zeus.id), "WORKS_ON", {"role": "designer"}),
        ]
    )

    metrics = await adapter.get_graph_metrics(include_optional=True)
    assert metrics["num_nodes"] == 5
    assert metrics["num_edges"] == 3
    assert metrics["mean_degree"] == (2 * 3) / 5
    assert metrics["edge_density"] == 3 / (5 * 4)
    assert metrics["num_connected_components"] == 2
    assert sorted(metrics["sizes_of_connected_components"], reverse=True) == [3, 2]
    assert metrics["num_selfloops"] == 0
    assert metrics["diameter"] == -1
    assert metrics["avg_shortest_path_length"] == -1
    assert metrics["avg_clustering"] == -1

    top = await adapter.get_top_degree_node_ids(1)
    assert top == [str(alice.id)]


async def test_degree_ranking_includes_an_isolated_node(adapter):
    only = Person(name="Only")
    await adapter.add_nodes([only])
    assert await adapter.get_top_degree_node_ids(3) == [str(only.id)]
    with_self = await adapter.get_graph_metrics(include_optional=False)
    assert with_self["num_selfloops"] == -1


async def test_self_loop_is_one_edge(adapter):
    person = Person(name="Alice")
    await adapter.add_nodes([person])
    await adapter.add_edges([(str(person.id), str(person.id), "RELATES", {})])
    metrics = await adapter.get_graph_metrics(include_optional=True)
    assert metrics["num_nodes"] == 1
    assert metrics["num_edges"] == 1
    assert metrics["num_selfloops"] == 1
    assert metrics["num_connected_components"] == 1


async def test_reload_through_a_fresh_adapter_reads_persisted_nodes(adapter):
    """A second driver, not the session that wrote, reads the same graph."""
    person = Person(name="Ada")
    project = Project(name="Engine")
    await adapter.add_nodes([person, project])
    await adapter.add_edges([(str(person.id), str(project.id), "WORKS_ON", {"role": "dev"})])

    again = make_adapter()
    try:
        stored = await again.get_node(str(person.id))
        assert stored is not None
        assert stored["name"] == "Ada"
        assert await again.has_edge(str(person.id), str(project.id), "WORKS_ON")
        nodes, edges = await again.get_graph_data()
        assert len(nodes) == 2
        assert len(edges) == 1
    finally:
        await again.close()
