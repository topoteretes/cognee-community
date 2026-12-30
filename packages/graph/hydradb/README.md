# Cognee Community Graph Adapter - HydraDB

Graph store for [cognee](https://github.com/topoteretes/cognee) on
[HydraDB](https://github.com/hydra-db/hydradb).

Cognee keeps the knowledge graph and the vector index in different stores.
This package is only the graph half. HydraDB does not have a vector index, so
embeddings stay in the vector store you already run (LanceDB, unless you
picked another one).

HydraDB keeps the graph in S3-compatible object storage. The process that
answers queries can be restarted or replaced without copying the graph; its
local disk is a cache. The single-node Docker recipe below uses a local
directory as that store, which is the development setup from HydraDB's own
README. It is not a claim that this adapter is faster or cheaper than
Memgraph or Neo4j. Nothing in this package measures that.

The adapter talks to HydraDB over Bolt with the same `neo4j` async driver the
Memgraph adapter uses. The password is the HydraDB bearer token. There are no
transactions: each statement auto-commits, and writes are upserts so a failed
batch can be run again.

Verified against image `ghcr.io/hydra-db/hydradb:latest`, label `v0.5.0`,
revision `58390740c6d7f0b2f572b5c0c0170ef59da4a3c5`, digest
`sha256:6edb164cfe06015443bbc67003c68ee5e04e42b2d4f088779867ff1654b9bc0b`.

## Installation

```bash
pip install cognee-community-graph-adapter-hydradb
```

From this directory:

```bash
poetry install
```

## Run HydraDB

The container runs as uid 10001. On Linux, the store and the token file have
to be owned by that uid or the process exits with `Permission denied`.

```bash
mkdir -p .hydradb/store
printf '%s\n' 'local-development-token-32-bytes' > .hydradb/auth-token
chmod 600 .hydradb/auth-token
sudo chown -R 10001:10001 .hydradb/store .hydradb/auth-token

docker run -d --name hydradb \
  -p 127.0.0.1:7687:7687 -p 127.0.0.1:8443:8443 -p 127.0.0.1:9090:9090 \
  -v "$PWD/.hydradb/store:/data" \
  -v "$PWD/.hydradb/auth-token:/run/secrets/auth-token:ro" \
  -e CLOUD_PROVIDER=local -e LOCAL_PATH=/data \
  -e GRAPH_NAMESPACE=default -e GRAPH_ID=default \
  -e GRAPH_CELL_ID=cell-0 -e GRAPH_CELLS=cell-0 -e GRAPH_NODE_ID=node-0 \
  -e GRAPH_ADVERTISED_BOLT_ADDR=127.0.0.1:7687 \
  -e GRAPH_BOLT_NODE_ADDRESSES=node-0=127.0.0.1:7687 \
  -e GRAPH_AUTH_TOKEN_FILE=/run/secrets/auth-token -e GRAPH_ALLOW_PLAINTEXT=true \
  ghcr.io/hydra-db/hydradb:latest

curl -s -o /dev/null -w '%{http_code}\n' http://127.0.0.1:9090/readyz
```

`readyz` returns 200 with an empty body. `/healthz` is on port 8443, not 9090.

`examples/docker/docker-compose.yml` is the same node with a named volume for
the data. Create `examples/docker/auth-token` the same way (mode 0600, owner
10001) before `docker compose up`.

The token above is HydraDB's published local-development default. Do not use
it anywhere but a machine you control.

## Usage

```python
import os

os.environ.setdefault("ENABLE_BACKEND_ACCESS_CONTROL", "false")

import cognee
from cognee_community_graph_adapter_hydradb import register

register()
cognee.config.set_graph_database_provider("hydradb")
cognee.config.set_graph_db_config(
    {
        "graph_database_url": "bolt://127.0.0.1:7687",
        "graph_database_username": "neo4j",  # any non-empty username
        "graph_database_password": "local-development-token-32-bytes",
        "graph_database_name": "default",  # Bolt database = HydraDB graph id
    }
)
```

`examples/example.py` runs `add` → `cognify` → `search`. That path needs
`LLM_API_KEY`. Per-dataset databases (`ENABLE_BACKEND_ACCESS_CONTROL`) are
not implemented; leave that flag off. One adapter instance uses one graph id.

| Config key | Default | Meaning |
|---|---|---|
| `graph_database_url` | `bolt://127.0.0.1:7687` | Bolt URL. The port belongs in the URL. |
| `graph_database_username` | `neo4j` | Ignored by HydraDB beyond "non-empty". |
| `graph_database_password` | env `GRAPH_DATABASE_PASSWORD` | Bearer token. |
| `graph_database_name` | `default`, or `HYDRADB_GRAPH_ID` | Graph id passed as the Bolt database. |

`graph_database_port` is accepted because cognee's factory always passes it.
Cognee's own default of `123` is not a Bolt port and is ignored when the URL
already has a port.

## How Cognee's graph is stored

| Cognee | HydraDB | What the adapter does |
|---|---|---|
| String node ids | Integer `id` | `sha256(id)[:8]` masked to 63 bits. The original is `cognee_id`. Point reads check they match. |
| Many relationship names | One type per hop | Every edge is type `REL`. The Cognee name is `relationship_name`. The relationship `id` is the hash of `(source, target, name)`, and `MERGE` uses that id. |
| Nested properties | Scalars only | `name` and `type` are real columns. The whole property dict is a JSON string, `props_json`. |
| `MATCH (n)` | A node pattern needs an id, label, or property | Every node is labeled `CogneeNode`. |
| Undirected neighbours | Directed patterns only | Outgoing and incoming are separate queries. |
| k-hop neighbourhood | `*1..k` cannot return relationship properties | One-hop walks, both directions. `edge_types` filters `relationship_name` in the client. |
| Transactions | None | Upserts only. Re-running a write does not duplicate nodes or edges. |

A second relationship name between the same pair is a second `REL` edge,
because the relationship id includes the name. A plain `CREATE` would
duplicate on every run, and a batched `CREATE` deduplicates only on
`(source, target, type)`, which would collapse those two names into one edge.
The write actually used is:

```cypher
UNWIND $rows AS row
MATCH (s:CogneeNode {id: row.s}), (d:CogneeNode {id: row.d})
MERGE (s)-[r:REL {id: row.rid}]->(d)
SET r.relationship_name = row.rel, r.props_json = row.props_json
```

`USING-HYDRADB.md` says `UNWIND ... MERGE` of an edge is rejected. On the
image above, that unlabeled form is rejected, and this labeled form is
accepted and stays one edge when run twice. An edge whose endpoint was never
written matches nothing and is skipped; the rest of the batch is still
written. Vertex writes are the batch form too (`MERGE` by id, then
`SET n:CogneeNode, ...`), in chunks of 1000 rows (the server cap is 1024).

## Limits

* `supports_cypher_queries` is false. Cognee will not send CYPHER or
  NATURAL_LANGUAGE searches here. `query()` still runs the string you give
  it, and that string has to be HydraDB's dialect. `IN`, `CONTAINS`,
  `IS NULL`, `RETURN *`, `properties()`, `labels()`, and `type()` are
  rejected by the server.
* No vector search and no full-text index. Vectors stay in the vector store.
* No transactions. A crashed batch can be retried; it will not roll back.
* `source_ref_key` / `pipeline_run_id` are accepted and ignored. Provenance
  and per-dataset databases are not implemented.
* `get_graph_metrics` computes components in the client. Diameter, average
  shortest path, and clustering are reported as `-1`.
* `get_top_degree_node_ids` uses `CALL algo.degree` on label `CogneeNode`
  and relationship type `REL`. Parallel edges count. A self-loop counts
  twice. Degree 0 is included, so a graph with no edges still yields seeds.
* Full-graph reads (`get_graph_data`, metrics, filters on properties other
  than `name` and `type`) are paged with `SKIP`/`LIMIT`. HydraDB also caps
  scanned edges, rows, response bytes, and time. A short page ends the scan,
  so a big read can come back smaller than the graph without an error.
* Point reads (`get_node`, `has_edge`, one hop of a neighbourhood) are one
  statement per id. `UNWIND` on this image only returns `row.id, destination.id`
  for reads, and that shape collapsed parallel `REL` edges into one row, so
  it is not used to read properties.
* `RETURN r.id` is rejected (`unbound variable r`). Relationship properties
  other than `id` can be read. The adapter does not read `r.id`.
* `[:REL*1..2]` returns endpoint ids (one hop and two). Binding the
  relationship on that pattern is rejected, which is why the neighbourhood
  does not use it.
* The 63-bit id hash can collide. The later write keeps the integer id.
  A point read of the other Cognee id comes back empty.
* The adapter only deletes vertices labeled `CogneeNode`.

## Tests

From this directory, with HydraDB listening on `127.0.0.1:7687`:

```bash
poetry install --no-interaction
poetry run pip install pytest pytest_asyncio
poetry run pytest tests/unit -q
GRAPH_DATABASE_URL=bolt://127.0.0.1:7687 \
GRAPH_DATABASE_PASSWORD=local-development-token-32-bytes \
  poetry run pytest tests/integration -q
```

Unit tests need no server. Integration tests skip when the Bolt port is
closed. `examples/example.py` is not part of that run.
