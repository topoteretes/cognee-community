from dataclasses import dataclass
from typing import Any

import cognee
from cognee.shared.logging_utils import get_logger
from web_router import AsyncWebRouter, ExtractFailedError

logger = get_logger("WebRouterTask")


@dataclass
class WebRouterDocument:
    """Typed representation of a single extracted page or search result."""

    url: str
    title: str | None = None
    content: str = ""
    description: str | None = None
    published_date: str | None = None
    status_code: int | None = None
    error: str | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "url": self.url,
            "title": self.title,
            "content": self.content,
            "description": self.description,
            "published_date": self.published_date,
            "status_code": self.status_code,
            "error": self.error,
        }


def _date(value: Any) -> str | None:
    return value.isoformat() if hasattr(value, "isoformat") else value


def _build_router(provider: str, provider_config: dict[str, dict[str, Any]] | None):
    # use_environment=False: only the credentials passed in provider_config are used, never keys
    # that happen to be in the process environment. With none, WebRouter runs its keyless backends.
    return AsyncWebRouter(provider, provider_config=provider_config, use_environment=False)


def _is_usable(doc: dict) -> bool:
    """A page is ingested only if it has content and the target did not return an HTTP error."""
    return bool(doc.get("content")) and (doc.get("status_code") or 200) < 400


def _format_for_cognee(documents: list[dict]) -> str:
    return "\n\n".join(
        f"Source: {doc['url']}\nTitle: {doc.get('title') or ''}\n{doc['content']}"
        for doc in documents
    )


async def search_web(
    query: str,
    max_results: int = 5,
    include_domains: list[str] | None = None,
    exclude_domains: list[str] | None = None,
    timeout: float | None = None,
    provider: str = "auto",
    provider_config: dict[str, dict[str, Any]] | None = None,
) -> list[dict]:
    """Search the web with WebRouter and return structured results.

    Parameters
    ----------
    query : str
        Search query.
    max_results : int
        Maximum number of results.
    include_domains, exclude_domains : Optional[List[str]]
        Domain allow/deny lists.
    timeout : Optional[float]
        Overall timeout in seconds.
    provider : str
        ``auto`` (the default) routes to an available backend; a backend name such as
        ``tavily`` or ``exa`` pins one.
    provider_config : Optional[dict]
        Per-backend settings, e.g. ``{"tavily": {"api_key": "..."}}``. Without it only the
        keyless backends are used; keys in the environment are not read.

    Returns
    -------
    List[dict]
        Result dicts with keys ``url``, ``title``, ``content`` (page text, empty when the
        backend returned only a snippet), ``description``, ``published_date``,
        ``status_code`` and ``error``.
    """
    kwargs: dict[str, Any] = {"max_results": max_results}
    if include_domains:
        kwargs["include_domains"] = include_domains
    if exclude_domains:
        kwargs["exclude_domains"] = exclude_domains
    if timeout is not None:
        kwargs["timeout"] = timeout

    logger.info(f"Running WebRouter search (max_results={max_results}, provider={provider})")
    async with _build_router(provider, provider_config) as router:
        try:
            response = await router.search(query, **kwargs)
        except Exception as e:
            logger.error(f"WebRouter search failed: {type(e).__name__}")
            raise

    results = [
        WebRouterDocument(
            url=item.url,
            title=item.title or None,
            content=item.content or "",
            description=item.description or None,
            published_date=_date(item.published_date),
        ).to_dict()
        for item in response.results
    ]
    logger.info(f"WebRouter search returned {len(results)} results via {response.provider}")
    return results


async def search_and_add(
    query: str,
    max_results: int = 5,
    include_domains: list[str] | None = None,
    exclude_domains: list[str] | None = None,
    timeout: float | None = None,
    provider: str = "auto",
    provider_config: dict[str, dict[str, Any]] | None = None,
    dataset_name: str = "webrouter_search",
) -> Any:
    """Search the web with WebRouter and add each result page's text to cognee.

    Results without page text are skipped. Parameters mirror :func:`search_web`.
    """
    results = await search_web(
        query=query,
        max_results=max_results,
        include_domains=include_domains,
        exclude_domains=exclude_domains,
        timeout=timeout,
        provider=provider,
        provider_config=provider_config,
    )

    usable = [doc for doc in results if _is_usable(doc)]
    if not usable:
        raise RuntimeError("No WebRouter search results returned any content to ingest.")

    await cognee.add(_format_for_cognee(usable), dataset_name=dataset_name)
    result = await cognee.cognify(datasets=[dataset_name])

    logger.info(f"Added {len(usable)} WebRouter search results to cognee dataset '{dataset_name}'")
    return result


async def extract_urls(
    urls: list[str],
    timeout: float | None = None,
    provider: str = "auto",
    provider_config: dict[str, dict[str, Any]] | None = None,
) -> list[dict]:
    """Extract a list of URLs into markdown with WebRouter.

    Parameters
    ----------
    urls : List[str]
        URLs to extract.
    timeout : Optional[float]
        Overall timeout in seconds.
    provider, provider_config
        As in :func:`search_web`.

    Returns
    -------
    List[dict]
        One dict per input URL, in input order, with the same keys as :func:`search_web`.
        A URL that fails has empty ``content`` and the reason in ``error``.
    """
    kwargs: dict[str, Any] = {"format": "markdown"}
    if timeout is not None:
        kwargs["timeout"] = timeout

    logger.info(f"Extracting {len(urls)} URLs with WebRouter (provider={provider})")
    async with _build_router(provider, provider_config) as router:
        try:
            response = await router.extract(list(urls), **kwargs)
            documents, failures = response.documents, response.failures
        except ExtractFailedError as e:
            # Raised when no URL came back; report each URL's reason instead.
            documents, failures = [], list(e.url_failures)

    failed = {failure.url: failure for failure in failures}
    remaining = iter(documents)  # WebRouter returns documents in the order they were asked for
    results = []
    for position, url in enumerate(urls):
        failure = failed.get(url)
        if failure is not None:
            # Log the position, not the URL: URLs can carry tokens in their query string.
            logger.error(f"Failed to extract URL #{position}: {failure.kind}")
            results.append(
                WebRouterDocument(
                    url=url, status_code=failure.status_code, error=failure.error
                ).to_dict()
            )
            continue
        document = next(remaining, None)
        if document is None:
            results.append(WebRouterDocument(url=url, error="No document returned.").to_dict())
            continue
        results.append(
            WebRouterDocument(
                url=url,
                title=document.title or None,
                content=document.content or "",
                published_date=_date(document.published_date),
                status_code=document.status_code,
            ).to_dict()
        )
    return results


async def extract_and_add(
    urls: list[str],
    timeout: float | None = None,
    provider: str = "auto",
    provider_config: dict[str, dict[str, Any]] | None = None,
    dataset_name: str = "webrouter",
) -> Any:
    """Extract a list of URLs with WebRouter and add the markdown to a cognee dataset.

    Pages with content and a non-error HTTP status are combined into a single text
    document, passed to ``cognee.add`` and cognified in ``dataset_name``. Parameters
    mirror :func:`extract_urls`.
    """
    pages = await extract_urls(
        urls=urls, timeout=timeout, provider=provider, provider_config=provider_config
    )

    usable = [doc for doc in pages if _is_usable(doc)]
    if not usable:
        raise RuntimeError("No extracted pages returned any content to ingest.")

    await cognee.add(_format_for_cognee(usable), dataset_name=dataset_name)
    result = await cognee.cognify(datasets=[dataset_name])

    logger.info(f"Added {len(usable)} extracted pages to cognee dataset '{dataset_name}'")
    return result
