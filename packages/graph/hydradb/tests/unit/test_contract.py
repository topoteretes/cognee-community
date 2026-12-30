"""Offline cognee-1.6.1 conformance tests. No database, no secrets."""

import importlib

from contract_suite import assert_graph_contract
from contract_suite.graph_contract import assert_registered

from cognee_community_graph_adapter_hydradb import HydraDBAdapter, register


def test_conforms_to_cognee_graph_contract():
    assert_graph_contract(HydraDBAdapter)


def test_register_adds_hydradb_provider():
    register()
    assert_registered("hydradb", HydraDBAdapter)


def test_register_module_import_does_not_shadow_the_function():
    register_module = importlib.import_module("cognee_community_graph_adapter_hydradb.register")
    importlib.reload(register_module)
    assert_registered("hydradb", HydraDBAdapter)
    from cognee_community_graph_adapter_hydradb import register as exported

    assert callable(exported)


def test_cypher_search_is_disabled():
    assert HydraDBAdapter.supports_cypher_queries is False
    assert HydraDBAdapter.supports_per_row_source_refs is False
    assert HydraDBAdapter.supports_incremental_chunk_updates is False


def test_constructor_keeps_factory_arguments():
    adapter = HydraDBAdapter(
        graph_database_url="bolt://hydradb.example:7687",
        graph_database_username="reader",
        graph_database_password="token-value",
        graph_database_port=7687,
        graph_database_key="",
        database_name="graphs",
    )
    assert adapter.url == "bolt://hydradb.example:7687"
    assert adapter.username == "reader"
    assert adapter.password == "token-value"
    assert adapter.graph_id == "graphs"


def test_constructor_defaults_graph_id_and_ignores_cognee_port_placeholder(monkeypatch):
    monkeypatch.delenv("HYDRADB_GRAPH_ID", raising=False)
    monkeypatch.delenv("GRAPH_DATABASE_NAME", raising=False)
    adapter = HydraDBAdapter(
        graph_database_url="bolt://127.0.0.1:7687",
        graph_database_username="",
        graph_database_password="token-value",
        graph_database_port=123,
        graph_database_key="",
        database_name="",
    )
    assert adapter.url == "bolt://127.0.0.1:7687"
    assert adapter.username == "neo4j"
    assert adapter.graph_id == "default"
