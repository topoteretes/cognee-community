"""Offline conformance checks for community graph adapters against cognee 1.6.17.

Call-shape sources (cognee v1.6.17):
- construction: cognee/infrastructure/databases/graph/get_graph_engine.py
  -> adapter(graph_database_url=..., graph_database_username=...,
             graph_database_password=..., graph_database_port=...,
             graph_database_key=..., database_name=...)
  Unchanged in 1.5.x and 1.6.x: unlike the vector factory, the graph factory
  did NOT gain new connection keywords.
- writes: cognee/tasks/storage/add_data_points.py ALWAYS calls
  add_nodes(nodes, source_ref_key=..., pipeline_run_id=...) and
  add_edges(edges, source_ref_key=..., pipeline_run_id=...) — values may be
  None, but the keywords are always passed.
- replace (1.6.11): cognee/tasks/memify/consolidate_entities.py calls
  add_nodes(nodes, replace=True), and add_data_points passes replace=True for
  tasks that change a stored node. An adapter that always overwrites may ignore
  the value but must accept the keyword.
- node-only reads (1.6.6): cognee/modules/retrieval/utils/resolved_context.py
  calls get_filtered_graph_data(filters, include_edges=False) on every
  graph-completion search, with no fallback.
- nodeset search: cognee/modules/graph/cognee_graph/CogneeGraph.py calls
  get_nodeset_subgraph(node_type=..., node_name=...,
                       node_name_filter_operator=...).
- graph view (1.6.0): cognee/modules/visualization/subgraph_data.py calls the
  optional get_top_degree_node_ids(top_k), get_entity_type_names(entity_ids)
  and iter_bounded_neighborhood(seeds, depth, max_nodes, chunk_size=...,
  property_keys=...). GraphDBInterface ships working defaults, so an adapter
  only needs these shapes when it overrides one.
"""

import inspect

from cognee.infrastructure.databases.graph.graph_db_interface import GraphDBInterface

_SELF = object()


def _bind(adapter_cls, method_name: str, *args, **kwargs):
    method = getattr(adapter_cls, method_name, None)
    assert method is not None, f"{adapter_cls.__name__} is missing {method_name}()"
    signature = inspect.signature(method)
    try:
        signature.bind(_SELF, *args, **kwargs)
    except TypeError as error:
        raise AssertionError(
            f"{adapter_cls.__name__}.{method_name}{signature} cannot be called as "
            f"cognee 1.6.17 calls it (args={args}, kwargs={kwargs}): {error}"
        ) from error


def _overrides(adapter_cls, method_name: str) -> bool:
    return getattr(adapter_cls, method_name) is not getattr(GraphDBInterface, method_name)


def assert_graph_contract(adapter_cls, *, check_constructor=True):
    """Assert that *adapter_cls* satisfies the cognee 1.6.17 graph adapter contract.

    Parameters:
        adapter_cls: the adapter class registered via use_graph_adapter (or the
            legacy supported_databases mutation).
        check_constructor: when True, assert the class can be constructed the
            way cognee's get_graph_engine constructs community adapters. Set
            False only for adapters constructed through a custom dataset
            database handler.
    """
    assert issubclass(adapter_cls, GraphDBInterface), (
        f"{adapter_cls.__name__} must subclass GraphDBInterface"
    )
    remaining_abstract = getattr(adapter_cls, "__abstractmethods__", frozenset())
    assert not remaining_abstract, (
        f"{adapter_cls.__name__} leaves abstract methods unimplemented and cannot "
        f"be instantiated: {sorted(remaining_abstract)}"
    )

    # The hard 1.4.1 break, still in force: add_data_points always passes these
    # kwargs. Since 1.5.x it may pass a per-row MAPPING instead of a scalar key, but only
    # to adapters that opt in with supports_per_row_source_refs = True.
    _bind(adapter_cls, "add_nodes", [], source_ref_key=None, pipeline_run_id=None)
    _bind(adapter_cls, "add_edges", [], source_ref_key=None, pipeline_run_id=None)
    _bind(adapter_cls, "add_nodes", [], source_ref_key="dataset:data", pipeline_run_id="run-1")
    _bind(adapter_cls, "add_edges", [], source_ref_key="dataset:data", pipeline_run_id="run-1")

    # 1.6.11: entity consolidation overwrites stored nodes.
    _bind(adapter_cls, "add_nodes", [], replace=True)
    _bind(adapter_cls, "add_nodes", [], source_ref_key=None, pipeline_run_id=None, replace=True)

    # 1.6.6: graph-completion search reads user decisions as nodes only.
    _bind(adapter_cls, "get_filtered_graph_data", [{"type": ["FactConflict"]}])
    _bind(adapter_cls, "get_filtered_graph_data", [{"type": ["FactConflict"]}], include_edges=False)

    # NodeSet-filtered retrieval shape.
    _bind(
        adapter_cls,
        "get_nodeset_subgraph",
        node_type=object,
        node_name=["some_node_set"],
        node_name_filter_operator="OR",
    )

    # Other core call shapes.
    _bind(adapter_cls, "query", "MATCH (n) RETURN n", {})
    _bind(adapter_cls, "get_graph_data")
    _bind(adapter_cls, "get_graph_metrics", include_optional=True)
    _bind(adapter_cls, "is_empty")
    _bind(adapter_cls, "delete_graph")

    # Optional graph-view hooks: only overrides need checking, the inherited
    # defaults match by construction.
    if _overrides(adapter_cls, "get_top_degree_node_ids"):
        _bind(adapter_cls, "get_top_degree_node_ids", 10)
    if _overrides(adapter_cls, "get_entity_type_names"):
        _bind(adapter_cls, "get_entity_type_names", ["entity-1"])
    if _overrides(adapter_cls, "iter_bounded_neighborhood"):
        _bind(adapter_cls, "iter_bounded_neighborhood", ["seed-1"], 2, 100, chunk_size=50)
        _bind(
            adapter_cls,
            "iter_bounded_neighborhood",
            ["seed-1"],
            2,
            100,
            chunk_size=50,
            property_keys=["name"],
        )

    if check_constructor:
        init_signature = inspect.signature(adapter_cls.__init__)
        try:
            init_signature.bind(
                _SELF,
                graph_database_url="bolt://localhost:1",
                graph_database_username="user",
                graph_database_password="password",
                graph_database_port=7687,
                graph_database_key="",
                database_name="contract_db",
            )
        except TypeError as error:
            raise AssertionError(
                f"{adapter_cls.__name__}.__init__{init_signature} cannot be constructed "
                f"the way cognee's get_graph_engine constructs community adapters: {error}"
            ) from error


def assert_registered(provider_key: str, adapter_cls):
    """Assert the adapter is registered under *provider_key* after import."""
    from cognee.infrastructure.databases.graph.supported_databases import (
        supported_databases,
    )

    assert supported_databases.get(provider_key) is adapter_cls, (
        f"expected supported_databases[{provider_key!r}] to be {adapter_cls.__name__}, "
        f"got {supported_databases.get(provider_key)!r}"
    )
