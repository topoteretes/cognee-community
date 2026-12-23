# cognee-community-tasks-webrouter

Custom cognee tasks for searching and extracting the web using [WebRouter](https://github.com/Nimbleway/webrouter), an open-source Python library that routes web search and page extraction across many backends behind one API ([documentation](https://docs.webrouter.net/)).

Search and extract work with no API key: WebRouter falls back across its keyless backends, so a question or a list of URLs becomes graph-ready context without signing up for a search service. If you already have a key for a backend such as Tavily or Exa, pass it in `provider_config` and WebRouter uses it.

## Overview

This package provides four async tasks:

- **`search_web`** runs a web search and returns structured results, with each result page's text when the backend returns it.
- **`search_and_add`** runs a search and ingests the result pages directly into a cognee dataset.
- **`extract_urls`** extracts a list of URLs into markdown and returns one structured result per URL.
- **`extract_and_add`** extracts a list of URLs and ingests the markdown directly into a cognee dataset.

## Installation

```bash
uv pip install cognee-community-tasks-webrouter
```

Or install locally with all dependencies:

```bash
cd packages/task/webrouter_tasks
uv sync --all-extras
```

## Requirements

cognee needs an LLM key:

| Variable | Description |
|---|---|
| `LLM_API_KEY` | OpenAI (or other LLM provider) API key used by cognee |

WebRouter search and extract need no key.

### Using your own backend keys

The tasks build the WebRouter client with `use_environment=False`, so they never pick up backend keys that happen to be in the process environment or a `.env` file. Only the keys you pass in `provider_config` are used:

```python
results = await search_web(
    "cognee knowledge graph",
    provider="tavily",
    provider_config={"tavily": {"api_key": "tvly-..."}},
)
```

`provider="auto"` (the default) lets WebRouter pick an available backend and fall back to the next one if it fails. A backend name such as `tavily` or `exa` pins that backend.

## Usage

### Search only

```python
import asyncio
from cognee_community_tasks_webrouter import search_web

results = asyncio.run(search_web("How do knowledge graphs improve LLM memory?", max_results=5))

for result in results:
    print(result["url"], result["title"])
    print(result["content"][:200])
```

### Search and add to cognee

```python
import asyncio
from cognee_community_tasks_webrouter import search_and_add

asyncio.run(
    search_and_add(
        query="How do knowledge graphs improve LLM memory?",
        max_results=5,
        dataset_name="webrouter_search",
    )
)
```

### Extract and add to cognee

```python
import asyncio
from cognee_community_tasks_webrouter import extract_and_add

asyncio.run(
    extract_and_add(
        urls=["https://docs.cognee.ai/"],
        dataset_name="webrouter",
    )
)
```

## Configuration

- `max_results` (default `5`) is the number of search results.
- `include_domains` / `exclude_domains` restrict a search to, or keep it away from, the listed domains.
- `timeout` (default: WebRouter's own) is the overall timeout in seconds for one call.
- `provider` (default `"auto"`) and `provider_config` choose the backend and pass its settings, as above.

A URL that fails to extract does not stop the batch. Its entry has empty `content`, the HTTP status when there was one, and the reason in `error`. The `*_and_add` tasks skip results without content or with an HTTP error status (404, 500 and so on), cognify only their own dataset, and raise a `RuntimeError` when nothing is left to add.

The keyless backends may return news results without a publish date, so `published_date` can be `None`.

## Run the example

```bash
cd packages/task/webrouter_tasks
uv run python examples/example.py
```

## Run the tests

```bash
cd packages/task/webrouter_tasks
uv run --with pytest pytest tests
```

The tests run offline.

## API Reference

### `search_web`

```python
async def search_web(
    query: str,
    max_results: int = 5,
    include_domains: list[str] | None = None,
    exclude_domains: list[str] | None = None,
    timeout: float | None = None,
    provider: str = "auto",
    provider_config: dict[str, dict[str, Any]] | None = None,
) -> list[dict]
```

Returns one dict per result:

```python
{
    "url": "https://docs.cognee.ai/",
    "title": "Cognee Documentation",
    "content": "...",  # page text, empty when the backend returned only a snippet
    "description": "...",  # the result snippet
    "published_date": None,
    "status_code": None,
    "error": None,
}
```

### `search_and_add`

```python
async def search_and_add(
    query: str,
    max_results: int = 5,
    include_domains: list[str] | None = None,
    exclude_domains: list[str] | None = None,
    timeout: float | None = None,
    provider: str = "auto",
    provider_config: dict[str, dict[str, Any]] | None = None,
    dataset_name: str = "webrouter_search",
) -> Any
```

Runs the search, skips results without page text, combines the rest into a single text document, calls `cognee.add`, and then `cognee.cognify` on `dataset_name`. Returns the cognify result.

### `extract_urls`

```python
async def extract_urls(
    urls: list[str],
    timeout: float | None = None,
    provider: str = "auto",
    provider_config: dict[str, dict[str, Any]] | None = None,
) -> list[dict]
```

Returns one dict per input URL, in input order, with the same keys as `search_web`. `content` is the page as markdown.

### `extract_and_add`

```python
async def extract_and_add(
    urls: list[str],
    timeout: float | None = None,
    provider: str = "auto",
    provider_config: dict[str, dict[str, Any]] | None = None,
    dataset_name: str = "webrouter",
) -> Any
```

Extracts the URLs, combines every usable page into a single text document, calls `cognee.add`, and then `cognee.cognify` on `dataset_name`. Returns the cognify result.
