# contract_suite — shared offline conformance checks for community adapters

This directory holds **non-packaged** test helpers shared by every adapter
package under `packages/graph/`, `packages/vector/`, and `packages/hybrid/`.
It is not published to PyPI and has no dependencies beyond `cognee` itself
(which every adapter package already depends on).

## What it provides

- `FakeEmbeddingEngine` — a deterministic, network-free implementation of
  cognee's `EmbeddingEngine` protocol. Use it in unit and integration tests so
  no LLM or embedding API keys are ever needed.
- `assert_vector_contract(AdapterCls)` — asserts a vector adapter satisfies the
  cognee 1.6.17 call surface: real `VectorDBInterface` subclassing, the factory
  construction shape (`url=`, `api_key=`, `embedding_engine=`,
  `database_name=`, plus the `vector_db_host=` / `vector_db_port=` /
  `vector_db_username=` / `vector_db_password=` keywords added in 1.5.0), and
  the exact `search` / `batch_search` / `create_vector_index` /
  `index_data_points` call shapes cognee core uses.
- `assert_graph_contract(AdapterCls)` — same for graph adapters, including the
  1.4.1 hard requirement that `add_nodes` / `add_edges` accept
  `source_ref_key=` and `pipeline_run_id=` keywords, and that
  `get_nodeset_subgraph` accepts `node_name_filter_operator=`. The graph
  factory's call shape did not change in 1.5.x or 1.6.x.
- Optional hooks added in 1.6.0 (`get_top_degree_node_ids`,
  `iter_bounded_neighborhood`, `get_entity_type_names` on graph adapters,
  `score_by_ids` on vector adapters) have working defaults in cognee's
  interfaces; the suite checks their call shape only when an adapter overrides
  one.
- Keywords added to existing methods in 1.6.x: `add_nodes(..., replace=True)`
  (1.6.11, entity consolidation) and
  `get_filtered_graph_data(..., include_edges=False)` (1.6.6, every
  graph-completion search) are required of every graph adapter.
  `retrieve(..., include_vector=True)` (1.6.6) is optional on vector adapters:
  cognee reads the keyword's presence as "this adapter returns stored
  vectors", so the suite checks it only when an adapter declares it.
- `FakeEmbeddingEngine.embed_text` returns cognee's `EmbeddingResult` (1.6.5),
  which the embedding gateway requires for its token accounting.

## What the suite cannot check

The suite binds signatures; it does not run an adapter against cognee's
pipelines. Three behaviours broke `remember()` / `recall()` on cognee 1.6.17
while every signature check passed, and need a live run to catch:

- `retrieve()` must return rows with `.id` and `.payload` (`ScoredResult`).
  Every cognify run reads `row.id` off them (`find_indexed_chunks`); an adapter
  returning dicts or driver rows fails `remember()`.
- `has_collection()` must agree with `search()`. Retrieval skips the
  collections `existing_collections()` (by default `has_collection()`) reports
  missing, so a wrong `False` makes `recall()` return nothing.
- `get_filtered_graph_data()` must return the cognee `id` of each node and
  match filter values given as strings. Conflict review passes those ids back
  into `get_neighborhood()` and filters by `{"id": [...]}`; a mismatch makes it
  silently record no conflicts.

## How adapter packages use it

Each package's `tests/conftest.py` adds this directory's parent to
`sys.path`:

```python
import pathlib
import sys

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[3] / "shared"))
```

and its unit tier contains a `tests/unit/test_contract.py` along the lines of:

```python
from contract_suite import assert_vector_contract
from cognee_community_vector_adapter_example.example_adapter import ExampleAdapter


def test_conforms_to_cognee_161_vector_contract():
    assert_vector_contract(ExampleAdapter)
```

Hybrid adapters assert **both** contracts.

These contract tests are the always-on CI signal for adapters whose backing
service is cloud-only (no docker image, needs paid credentials): they prove
signature-level compatibility with the pinned cognee version on every PR
without any secrets.

## Test tiers

Every adapter package structures its tests as:

- `tests/unit/` — no network, no services, no secrets. Contract test plus any
  mocked/pure-logic tests. Runs on every PR for every package via
  `.github/workflows/adapter_contract_tests.yml`.
- `tests/integration/` — talks to a real database (dockerized in CI) but uses
  `FakeEmbeddingEngine`; no LLM/embedding secrets.
- `tests/e2e/` — full `cognee.add → cognify → search` pipeline; needs
  LLM/embedding secrets and runs only where secrets are available.
