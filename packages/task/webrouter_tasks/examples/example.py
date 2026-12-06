import asyncio
import os

import cognee

from cognee_community_tasks_webrouter import extract_and_add, search_and_add, search_web


async def main():
    # cognee needs an LLM key. WebRouter search and extract need no key.
    os.environ["LLM_API_KEY"] = os.getenv("LLM_API_KEY", "YOUR_OPENAI_API_KEY")

    # --- Example 1: search only ---
    query = "How do knowledge graphs improve LLM memory?"
    print(f"Searching the web with WebRouter: {query!r}")
    results = await search_web(query, max_results=3)
    for result in results:
        print(f"\nURL: {result['url']}")
        print(f"  Title: {result.get('title')}")
        print(f"  Content preview: {result['content'][:300]}...")

    # --- Example 2: extract pages and add them to cognee ---
    print("\nExtracting pages and adding them to cognee...")
    await cognee.prune.prune_data()
    await cognee.prune.prune_system(metadata=True)

    await extract_and_add(["https://docs.cognee.ai/"], dataset_name="webrouter_example")

    # --- Example 3: search the web and add the result pages to cognee ---
    print("\nSearching and adding results to cognee...")
    await search_and_add(query, max_results=3, dataset_name="webrouter_search")

    search_results = await cognee.search("What is cognee?")
    print("\nSearch results after ingestion:")
    for result in search_results:
        print(f"  - {result}")


if __name__ == "__main__":
    asyncio.run(main())
