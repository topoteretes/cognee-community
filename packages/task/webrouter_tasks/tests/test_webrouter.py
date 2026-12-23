import asyncio
import json
from unittest.mock import AsyncMock, MagicMock, patch

import httpx
import pytest
from web_router import (
    ConfigurationError,
    ExtractedDocument,
    ExtractFailedError,
    ExtractFailure,
    ExtractResponse,
    SearchResponse,
    SearchResult,
)

from cognee_community_tasks_webrouter import (
    extract_and_add,
    extract_urls,
    search_and_add,
    search_web,
)

ROUTER_PATH = "cognee_community_tasks_webrouter.webrouter_task.AsyncWebRouter"
COGNEE_PATH = "cognee_community_tasks_webrouter.webrouter_task.cognee"


def _search_response(*results):
    return SearchResponse(provider="test", query="q", results=list(results))


def _document(url, content="# Page", title="Page", status_code=200):
    return ExtractedDocument(
        url=url, title=title, content=content, format="markdown", status_code=status_code
    )


def _fake_router(search=None, extract=None):
    """A stand-in for AsyncWebRouter: returns the instance, which is its own context manager."""
    inst = MagicMock()
    inst.__aenter__ = AsyncMock(return_value=inst)
    inst.__aexit__ = AsyncMock(return_value=None)
    inst.search = search or AsyncMock(return_value=_search_response())
    inst.extract = extract or AsyncMock(return_value=ExtractResponse(provider="test"))
    return inst


def _mock_cognee():
    mock_cognee = MagicMock()
    mock_cognee.add = AsyncMock()
    mock_cognee.cognify = AsyncMock(return_value="graph_result")
    return mock_cognee


class TestRouter:
    def test_router_ignores_the_environment(self):
        inst = _fake_router()
        with patch(ROUTER_PATH, return_value=inst) as mock_cls:
            asyncio.run(search_web("q"))
        mock_cls.assert_called_once_with("auto", provider_config=None, use_environment=False)

    def test_provider_and_config_are_passed_through(self):
        inst = _fake_router()
        config = {"tavily": {"api_key": "explicit-key"}}
        with patch(ROUTER_PATH, return_value=inst) as mock_cls:
            asyncio.run(
                extract_urls(["https://example.com"], provider="tavily", provider_config=config)
            )
        mock_cls.assert_called_once_with("tavily", provider_config=config, use_environment=False)

    def test_key_only_in_environment_is_not_used(self, monkeypatch):
        monkeypatch.setenv("TAVILY_API_KEY", "environment-key")
        with pytest.raises(ConfigurationError, match="use_environment=False"):
            asyncio.run(search_web("q", provider="tavily"))

    def test_configured_key_reaches_the_backend(self, monkeypatch):
        monkeypatch.setenv("TAVILY_API_KEY", "environment-key")
        seen = []

        def handler(request):
            seen.append((request.headers["authorization"], json.loads(request.content)))
            return httpx.Response(
                200,
                json={
                    "query": "q",
                    "results": [
                        {
                            "url": "https://a.example",
                            "title": "A",
                            "content": "snippet",
                            "raw_content": "full page",
                            "score": 0.9,
                        }
                    ],
                },
            )

        async def run():
            async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
                config = {"tavily": {"api_key": "configured-key", "client": client}}
                return await search_web(
                    "q", max_results=1, provider="tavily", provider_config=config
                )

        out = asyncio.run(run())

        assert seen == [("Bearer configured-key", {"query": "q", "max_results": 1})]
        assert out[0]["url"] == "https://a.example"
        assert out[0]["content"] == "full page"
        assert out[0]["description"] == "snippet"


class TestSearch:
    def test_passes_search_options(self):
        inst = _fake_router()
        with patch(ROUTER_PATH, return_value=inst):
            asyncio.run(
                search_web(
                    "hello",
                    max_results=3,
                    include_domains=["docs.cognee.ai"],
                    exclude_domains=["example.com"],
                    timeout=20,
                )
            )
        inst.search.assert_awaited_once_with(
            "hello",
            max_results=3,
            include_domains=["docs.cognee.ai"],
            exclude_domains=["example.com"],
            timeout=20,
        )

    def test_maps_results(self):
        results = [
            SearchResult(
                url="https://one.example", title="One", description="d1", content="page one"
            ),
            SearchResult(url="https://two.example", title="Two", description="d2"),
        ]
        inst = _fake_router(search=AsyncMock(return_value=_search_response(*results)))
        with patch(ROUTER_PATH, return_value=inst):
            out = asyncio.run(search_web("q"))

        assert out[0]["content"] == "page one"
        assert out[1] == {
            "url": "https://two.example",
            "title": "Two",
            "content": "",
            "description": "d2",
            "published_date": None,
            "status_code": None,
            "error": None,
        }

    def test_search_and_add_skips_results_without_content(self):
        results = [
            SearchResult(url="https://one.example", title="One", content="page one"),
            SearchResult(url="https://two.example", title="Two", description="snippet only"),
        ]
        inst = _fake_router(search=AsyncMock(return_value=_search_response(*results)))
        mock_cognee = _mock_cognee()
        with patch(ROUTER_PATH, return_value=inst), patch(COGNEE_PATH, mock_cognee):
            result = asyncio.run(search_and_add("q", dataset_name="search_dataset"))

        mock_cognee.add.assert_awaited_once_with(
            "Source: https://one.example\nTitle: One\npage one", dataset_name="search_dataset"
        )
        mock_cognee.cognify.assert_awaited_once_with(datasets=["search_dataset"])
        assert result == "graph_result"

    def test_search_and_add_raises_when_nothing_has_content(self):
        results = [SearchResult(url="https://two.example", title="Two")]
        inst = _fake_router(search=AsyncMock(return_value=_search_response(*results)))
        with (
            patch(ROUTER_PATH, return_value=inst),
            patch(COGNEE_PATH, _mock_cognee()),
            pytest.raises(RuntimeError, match="No WebRouter search results"),
        ):
            asyncio.run(search_and_add("q"))


class TestExtract:
    def test_maps_documents_and_failures_in_input_order(self):
        response = ExtractResponse(
            provider="test",
            documents=[
                _document("https://x.example/a", content="body a", title="A"),
                _document("https://x.example/c", content="body c", title="C"),
            ],
            failures=[
                ExtractFailure(
                    url="https://x.example/b", error="Not Found", kind="target", status_code=404
                )
            ],
        )
        inst = _fake_router(extract=AsyncMock(return_value=response))
        urls = ["https://x.example/a", "https://x.example/b", "https://x.example/c"]
        with patch(ROUTER_PATH, return_value=inst):
            out = asyncio.run(extract_urls(urls, timeout=30))

        inst.extract.assert_awaited_once_with(urls, format="markdown", timeout=30)
        assert [r["url"] for r in out] == urls
        assert out[0]["content"] == "body a"
        assert out[0]["status_code"] == 200
        assert out[1] == {
            "url": "https://x.example/b",
            "title": None,
            "content": "",
            "description": None,
            "published_date": None,
            "status_code": 404,
            "error": "Not Found",
        }
        assert out[2]["title"] == "C"

    def test_all_failed_is_reported_per_url(self):
        failures = [ExtractFailure(url="https://bad.example", error="boom", kind="target")]
        error = ExtractFailedError("test", "nothing came back", failures)
        inst = _fake_router(extract=AsyncMock(side_effect=error))
        with patch(ROUTER_PATH, return_value=inst):
            out = asyncio.run(extract_urls(["https://bad.example"]))

        assert out[0]["content"] == ""
        assert out[0]["error"] == "boom"

    def test_extract_and_add_skips_failures_and_error_pages(self):
        response = ExtractResponse(
            provider="test",
            documents=[
                _document("https://missing.example", content="# 404", status_code=404),
                _document("https://good.example", content="good body", title="Good"),
            ],
            failures=[ExtractFailure(url="https://bad.example", error="boom", kind="target")],
        )
        inst = _fake_router(extract=AsyncMock(return_value=response))
        mock_cognee = _mock_cognee()
        urls = ["https://bad.example", "https://missing.example", "https://good.example"]
        with patch(ROUTER_PATH, return_value=inst), patch(COGNEE_PATH, mock_cognee):
            result = asyncio.run(extract_and_add(urls, dataset_name="mixed"))

        mock_cognee.add.assert_awaited_once_with(
            "Source: https://good.example\nTitle: Good\ngood body", dataset_name="mixed"
        )
        mock_cognee.cognify.assert_awaited_once_with(datasets=["mixed"])
        assert result == "graph_result"

    def test_extract_and_add_raises_when_nothing_has_content(self):
        failures = [ExtractFailure(url="https://bad.example", error="boom", kind="target")]
        error = ExtractFailedError("test", "nothing came back", failures)
        inst = _fake_router(extract=AsyncMock(side_effect=error))
        with (
            patch(ROUTER_PATH, return_value=inst),
            patch(COGNEE_PATH, _mock_cognee()),
            pytest.raises(RuntimeError, match="No extracted pages"),
        ):
            asyncio.run(extract_and_add(["https://bad.example"]))
