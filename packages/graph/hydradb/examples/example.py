"""Load a few sentences into Cognee with HydraDB as the graph store.

Needs a running HydraDB node (see the package README) and an LLM API key.
The integration tests do not run this file; they talk to the adapter directly.
"""

import asyncio
import os
import pathlib

os.environ.setdefault("ENABLE_BACKEND_ACCESS_CONTROL", "false")

import cognee
from cognee.infrastructure.databases.graph import get_graph_engine

from cognee_community_graph_adapter_hydradb import register


async def main():
    register()
    cognee.config.set_graph_database_provider("hydradb")
    cognee.config.set_graph_db_config(
        {
            "graph_database_url": os.environ.get("GRAPH_DATABASE_URL", "bolt://127.0.0.1:7687"),
            "graph_database_username": os.environ.get("GRAPH_DATABASE_USERNAME", "neo4j"),
            "graph_database_password": os.environ.get(
                "GRAPH_DATABASE_PASSWORD", "local-development-token-32-bytes"
            ),
            "graph_database_name": os.environ.get("HYDRADB_GRAPH_ID", "default"),
        }
    )

    system_path = pathlib.Path(__file__).parent
    cognee.config.system_root_directory(str(system_path / ".cognee_system"))
    cognee.config.data_root_directory(str(system_path / ".data_storage"))

    sample_data = [
        "Artificial intelligence is a branch of computer science that aims to "
        "create intelligent machines.",
        "Machine learning is a subset of AI that focuses on algorithms that can learn from data.",
        "Deep learning is a subset of machine learning that uses neural networks with many layers.",
    ]

    await cognee.prune.prune_data()
    await cognee.prune.prune_system(metadata=True)

    print("Adding data to Cognee...")
    await cognee.add(sample_data, "ai_knowledge")

    print("Processing data with Cognee...")
    await cognee.cognify(["ai_knowledge"])

    print("Searching for insights...")
    search_results = await cognee.search(
        query_type=cognee.SearchType.GRAPH_COMPLETION,
        query_text="artificial intelligence",
    )
    print(f"Found {len(search_results)} insights:")
    for index, result in enumerate(search_results, 1):
        print(f"{index}. {result}")

    graph_engine = await get_graph_engine()
    nodes, edges = await graph_engine.get_graph_data()
    print(f"\nGraph has {len(nodes)} nodes and {len(edges)} edges.")


if __name__ == "__main__":
    asyncio.run(main())
