# Cognee Community Amazon Neptune Adapter

Community-maintained adapters that let Cognee use
[Amazon Neptune Analytics](https://docs.aws.amazon.com/neptune-analytics/latest/userguide/what-is-neptune-analytics.html)
as a graph store, or as a hybrid graph and vector store on a single graph.

These adapters previously shipped inside `cognee` itself (the `cognee[neptune]`
extra). They now live in this package.

| Provider name       | Class                     | Use as                                    |
|---------------------|---------------------------|-------------------------------------------|
| `neptune`           | `NeptuneGraphDB`          | Graph database                            |
| `neptune_analytics` | `NeptuneAnalyticsAdapter` | Graph database and vector database (both) |

## Installation

```bash
pip install cognee-community-hybrid-adapter-neptune
```

## Prerequisites

Unlike most adapters in this repository, Neptune needs a cloud account rather
than a local server:

1. An AWS account with a
   [provisioned Neptune Analytics graph](https://docs.aws.amazon.com/neptune-analytics/latest/userguide/create-graph-using-console.html).
   To use it as a vector store, the graph's vector search dimension must match
   your embedding model's dimension.
2. AWS credentials authorized to access the graph, available through the
   standard AWS credential chain, for example `AWS_ACCESS_KEY_ID`,
   `AWS_SECRET_ACCESS_KEY` and `AWS_DEFAULT_REGION` (plus `AWS_SESSION_TOKEN` for
   temporary credentials).
3. A configured LLM and embedding model for Cognee (`LLM_API_KEY`, ...).

## Configuration

The endpoint has the format `neptune-graph://<GRAPH_ID>`.

Graph and vector on the same Neptune Analytics graph:

```bash
GRAPH_DATABASE_PROVIDER=neptune_analytics
GRAPH_DATABASE_URL=neptune-graph://g-abc1234567
VECTOR_DB_PROVIDER=neptune_analytics
VECTOR_DB_URL=neptune-graph://g-abc1234567
```

Graph only, with another vector store:

```bash
GRAPH_DATABASE_PROVIDER=neptune
GRAPH_DATABASE_URL=neptune-graph://g-abc1234567
```

With these settings alone, every dataset shares the one graph, so they need
`ENABLE_BACKEND_ACCESS_CONTROL=false`. For multi-user access control, give each
dataset its own graph instead (next section).

## Multi-user access control: a graph per dataset

With `ENABLE_BACKEND_ACCESS_CONTROL=true`, cognee keeps every dataset in its own
graph and vector database. The `neptune_analytics_graph` and
`neptune_analytics_vector` dataset database handlers do that with a Neptune
Analytics graph per dataset: the graph is created the first time the dataset is
used and deleted when the dataset is deleted or pruned. Datasets are isolated by
being separate graphs, so an IAM policy can also be limited to one dataset's graph.

```bash
ENABLE_BACKEND_ACCESS_CONTROL=true
GRAPH_DATABASE_PROVIDER=neptune_analytics
VECTOR_DB_PROVIDER=neptune_analytics
GRAPH_DATASET_DATABASE_HANDLER=neptune_analytics_graph
VECTOR_DATASET_DATABASE_HANDLER=neptune_analytics_vector
EMBEDDING_DIMENSIONS=1024          # the vector index width of each new graph
AWS_DEFAULT_REGION=us-east-1       # or the profile's region; boto3 does not read AWS_REGION
# GRAPH_DATABASE_URL / VECTOR_DB_URL are not used: each dataset has its own graph.
```

Leave `GRAPH_DATABASE_URL` and `VECTOR_DB_URL` unset. cognee still builds one global graph
and vector engine for work outside a dataset, such as its `/health` check, but there is no
global graph for them. With the handlers configured, those engines start without a graph:
their health check lists the account's graphs to confirm Neptune Analytics is reachable
with the configured credentials, and anything else they are asked to do fails with an error
saying the engine has no graph.

With the graph-only `neptune` provider and another vector store, set just
`GRAPH_DATASET_DATABASE_HANDLER=neptune_analytics_graph`; its graphs are then
created without a vector index.

By default each graph is a
[graph session](https://docs.aws.amazon.com/neptune-analytics/latest/userguide/graph-sessions.html)
of 4 s-NCU. A session bills compute per second only while it runs, stops by itself
after about 15 minutes without queries (storage still bills), and resumes in under
20 seconds on the next query, so a dataset that is not being used costs only its
storage. Things to know before choosing it:

- **Quotas.** An account can have 25 graph sessions per Region, 10 running at once,
  and 10 provisioned graphs per Region. Each dataset is a graph, so these handlers
  suit a modest number of datasets; request a quota increase for more.
- **Regions.** Graph sessions are available in us-east-1, us-east-2, us-west-2,
  ap-south-1, ap-southeast-1, ap-southeast-2, ap-northeast-1, eu-central-1,
  eu-west-1 and eu-north-1. Elsewhere, set `NEPTUNE_DATASET_GRAPH_TYPE=provisioned`.
- **First use.** A dataset's first use waits while its graph is created (about 30
  seconds for a session, longer for a provisioned graph), and the first query after
  an idle stop waits for the session to resume.
- **Steady use.** A session that is queried all day never stops; a provisioned graph
  can then cost less.

| Variable | Meaning | Default |
|---|---|---|
| `NEPTUNE_DATASET_GRAPH_TYPE` | `session` or `provisioned` | `session` |
| `NEPTUNE_DATASET_GRAPH_MEMORY` | Starting s-NCU of a session (4 or 8), or m-NCU of a provisioned graph (16 and up) | 4 / 16 |
| `NEPTUNE_DATASET_GRAPH_NAME_PREFIX` | Graph names are `<prefix>-<dataset id>`; at most 26 lowercase letters, digits and single hyphens | `cognee` |
| `NEPTUNE_DATASET_PUBLIC_CONNECTIVITY` | Make graphs reachable from the internet. Access is still IAM-authenticated. Without it, reach the graphs through a [private graph endpoint](https://docs.aws.amazon.com/neptune-analytics/latest/userguide/gettingStarted-connecting.html) in your VPC | `false` |
| `NEPTUNE_DATASET_KMS_KEY_ID` | Customer managed KMS key for encryption at rest | AWS owned key |
| `NEPTUNE_DATASET_DELETION_PROTECTION` | Create graphs with deletion protection. Deleting such a dataset then fails until protection is turned off on its graph; the handler never turns it off | `false` |
| `NEPTUNE_DATASET_FINAL_SNAPSHOT` | Take a snapshot of a provisioned graph before deleting it (sessions have no snapshots) | `false` |
| `NEPTUNE_DATASET_CREATE_TIMEOUT` | Seconds to wait for a graph to become available | `1800` |
| `NEPTUNE_DATASET_POLL_INTERVAL` | Seconds between status checks while waiting | `10` |

Each graph is tagged `cognee:dataset-id=<dataset id>`, `cognee:owner-id=<owner id>`
and `cognee:managed-by=cognee-community-hybrid-adapter-neptune`. The handlers only
use or delete a graph whose `cognee:dataset-id` tag matches the dataset: a graph
that happens to have the same name but was not created for the dataset is reported
and left untouched.

The handlers store no credentials; they and the adapters use the standard AWS
credential chain. The identity needs `neptune-graph:CreateGraph`, `TagResource`,
`ListGraphs`, `GetGraph`, `ListTagsForResource` and `DeleteGraph` to manage the
graphs, `ReadDataViaQuery`, `WriteDataViaQuery` and `DeleteDataViaQuery` to use
them, and, for graph sessions, `StartGraph` so a stopped session can resume. The
`cognee:managed-by` tag can limit the management actions to these graphs with
`aws:RequestTag` / `aws:ResourceTag` conditions.

To forbid public graphs in IAM as well, condition `CreateGraph` on
`neptune-graph:PublicConnectivity` being `false`, and deny `CreateGraph`, `UpdateGraph`
and `RestoreGraphFromSnapshot` when it is `true`. Keep `TagResource` in a statement of
its own: creating a graph with tags is also authorized as `TagResource`, which has no
`PublicConnectivity` key, so a statement requiring it never allows the tagging, and
every `CreateGraph` is denied.

```json
[
  {"Effect": "Allow", "Action": "neptune-graph:CreateGraph",
   "Resource": "arn:aws:neptune-graph:<region>:<account>:graph/*",
   "Condition": {"StringEquals": {"aws:RequestTag/cognee:managed-by": "cognee-community-hybrid-adapter-neptune"},
                 "Bool": {"neptune-graph:PublicConnectivity": "false"}}},
  {"Effect": "Allow", "Action": "neptune-graph:TagResource",
   "Resource": "arn:aws:neptune-graph:<region>:<account>:graph/*",
   "Condition": {"StringEquals": {"aws:RequestTag/cognee:managed-by": "cognee-community-hybrid-adapter-neptune"}}},
  {"Effect": "Deny",
   "Action": ["neptune-graph:CreateGraph", "neptune-graph:UpdateGraph", "neptune-graph:RestoreGraphFromSnapshot"],
   "Resource": "*",
   "Condition": {"Bool": {"neptune-graph:PublicConnectivity": "true"}}}
]
```

Grant `StartGraph` on the account's graphs (`graph/*`) without a tag condition. Every
query on a graph session is also authorized as `StartGraph`, and that check carries no
`aws:ResourceTag` context, so a tag-scoped `StartGraph` denies all queries. The data and
management actions themselves can still be scoped with `aws:ResourceTag`.

Private graphs are reached through the Region's Neptune Analytics interface VPC
endpoints (`com.amazonaws.<region>.neptune-graph` for the control plane and
`com.amazonaws.<region>.neptune-graph-data` for queries) with private DNS enabled. One
pair per VPC serves every graph, so no per-graph private endpoint is needed.

## Usage

Import the `register` module before using Cognee. It makes the `neptune` and
`neptune_analytics` providers available.

```python
import asyncio
import os

import cognee
from cognee import SearchType

# Registers the `neptune` and `neptune_analytics` providers with cognee.
from cognee_community_hybrid_adapter_neptune import register  # noqa: F401


async def main():
    endpoint = "neptune-graph://" + os.environ["GRAPH_ID"]

    cognee.config.set_graph_db_config(
        {
            "graph_database_provider": "neptune_analytics",
            "graph_database_url": endpoint,
        }
    )
    cognee.config.set_vector_db_config(
        {
            "vector_db_provider": "neptune_analytics",
            "vector_db_url": endpoint,
        }
    )

    await cognee.add("Neptune Analytics is a memory-optimized graph database engine.")
    await cognee.cognify()

    results = await cognee.search(
        query_type=SearchType.GRAPH_COMPLETION,
        query_text="What is Neptune Analytics?",
    )
    for result in results:
        print(result)


asyncio.run(main())
```

A fuller script is in [`examples/example.py`](examples/example.py).

The adapters can also be constructed directly with a graph identifier:

```python
from cognee_community_hybrid_adapter_neptune import NeptuneGraphDB

graph = NeptuneGraphDB("g-abc1234567", region="us-east-1")
```

## Migrating from `cognee[neptune]`

1. Replace `pip install "cognee[neptune]"` with
   `pip install cognee-community-hybrid-adapter-neptune`.
2. Add `from cognee_community_hybrid_adapter_neptune import register` before
   the first Cognee call.
3. Update direct imports:
   - `cognee.infrastructure.databases.graph.neptune_driver` →
     `cognee_community_hybrid_adapter_neptune`
   - `cognee.infrastructure.databases.hybrid.neptune_analytics.NeptuneAnalyticsAdapter` →
     `cognee_community_hybrid_adapter_neptune.neptune_analytics_adapter`

Provider names, the endpoint format and the stored data layout are unchanged.

## Tests

```bash
poetry install
poetry run pytest tests/unit
```

`tests/unit` runs offline with no AWS access. The scripts directly under
`tests/` (`test_neptune_analytics_graph.py`, `test_neptune_analytics_hybrid.py`,
`test_neptune_analytics_vector.py`) talk to a real Neptune Analytics graph named
by `GRAPH_ID` and **delete its contents**; run them only against a disposable
graph.

`tests/test_neptune_dataset_handler_live.py` checks the per-dataset handlers end to
end: it creates a real graph session, uses it and deletes it. It is skipped unless
`NEPTUNE_DATASET_LIVE_TEST=1`; see the file for the settings it needs.
