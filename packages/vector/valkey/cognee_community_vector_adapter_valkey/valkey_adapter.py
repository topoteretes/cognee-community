from __future__ import annotations

import asyncio
import json
import threading
from typing import Any, List, Optional

from cognee.infrastructure.databases.exceptions import MissingQueryParameterError
from cognee.infrastructure.databases.vector import VectorDBInterface
from cognee.infrastructure.databases.vector.embeddings.EmbeddingEngine import (
    EmbeddingEngine,
)
from cognee.infrastructure.databases.vector.models.ScoredResult import ScoredResult
from cognee.infrastructure.engine import DataPoint
from cognee.infrastructure.engine.utils import parse_id
from cognee.shared.logging_utils import get_logger
from glide import (
    BackoffStrategy,
    GlideClient,
    GlideClientConfiguration,
    NodeAddress,
    ft,
    glide_json,
)
from glide_shared.commands.server_modules.ft_options.ft_create_options import (
    DataType,
    DistanceMetricType,
    FtCreateOptions,
    TagField,
    VectorAlgorithm,
    VectorField,
    VectorFieldAttributesHnsw,
    VectorType,
)
from glide_shared.commands.server_modules.ft_options.ft_search_options import (
    FtSearchOptions,
    ReturnField,
)
from glide_shared.exceptions import RequestError
from glide_shared.exceptions import TimeoutError as GlideTimeoutError

from .exceptions import CollectionNotFoundError, ValkeyVectorEngineInitializationError
from .utils import (
    _build_scored_results_from_ft,
    _parse_host_port,
    _serialize_for_json,
    _to_float32_bytes,
)

logger = get_logger("ValkeyAdapter")


class IndexSchema(DataPoint):
    """Minimal data point written by index_data_points: one indexed text field."""

    text: str

    metadata: dict = {"index_fields": ["text"]}
    belongs_to_set: List[str] = []


class ValkeyAdapter(VectorDBInterface):
    """Valkey vector database adapter using ValkeyGlide for vector similarity search.

    This adapter provides an implementation of the `VectorDBInterface` for Valkey,
    enabling vector storage, retrieval, and similarity search using Valkey's
    full-text and vector indexing capabilities.
    """

    name = "Valkey"
    url: str | None
    api_key: str | None = None
    embedding_engine: EmbeddingEngine | None = None

    def __init__(
        self,
        url: str | None,
        api_key: str | None = None,
        database_name: str = "cognee",
        embedding_engine: EmbeddingEngine | None = None,
        vector_db_host: str = "",
        vector_db_port: str = "",
        **kwargs,
    ) -> None:
        """Initialize the Valkey adapter.

        Args:
            url (str): Connection string for your Valkey instance like valkey://localhost:6379.
            embedding_engine: Engine for generating embeddings.
            api_key: Optional API key. Ignored for Valkey.
            vector_db_host/vector_db_port: passed by cognee >= 1.5.0 to every
                registered adapter; used when no VECTOR_DB_URL is configured.
                cognee also passes vector_db_username/vector_db_password, which
                land in **kwargs — this adapter connects without auth.

        Raises:
            ValkeyVectorEngineInitializationError: If required parameters are missing.
        """

        if not embedding_engine:
            raise ValkeyVectorEngineInitializationError(
                "Embedding engine is required. Provide 'embedding_engine' to the Valkey adapter."
            )

        self.url = url
        if url:
            self._host, self._port = _parse_host_port(url)
        else:
            # _parse_host_port("") silently yields localhost:6379; prefer the
            # host/port cognee actually configured before falling back to it.
            self._host, self._port = _parse_host_port("")
            if vector_db_host:
                self._host = vector_db_host
            if vector_db_port:
                self._port = int(vector_db_port)
        self.database_name = database_name
        self.embedding_engine = embedding_engine
        self._client: GlideClient | None = None
        self._connected = False
        self.VECTOR_DB_LOCK = asyncio.Lock()
        self._glide_loop: asyncio.AbstractEventLoop | None = None
        self._glide_thread: threading.Thread | None = None
        self._glide_gate: asyncio.Lock | None = None

    # -------------------- glide I/O loop --------------------
    #
    # All glide commands run on a dedicated event loop in a background
    # thread. cognee's pipeline interleaves vector writes with long
    # SYNCHRONOUS work (e.g. embedded graph engines) on the caller's loop;
    # while that loop is blocked, glide's per-request timer still fires, so
    # in-flight commands come back as "TimeoutError: timed out" even though
    # the server answered instantly. On a private loop that runs nothing but
    # glide I/O, requests complete on time regardless of what the pipeline
    # loop is doing — callers merely observe the result a little later.

    def _ensure_glide_loop(self) -> asyncio.AbstractEventLoop:
        if self._glide_loop is not None and self._glide_loop.is_running():
            return self._glide_loop
        loop = asyncio.new_event_loop()
        thread = threading.Thread(target=loop.run_forever, name="valkey-glide-io", daemon=True)
        thread.start()
        self._glide_loop = loop
        self._glide_thread = thread
        # Serialize commands on the I/O loop: multiple concurrent in-flight
        # commands on one Glide client have been observed to stall client-side
        # until the request timer fires (requests only reach the server at the
        # timeout moment), while sequential commands complete in milliseconds.
        # The gate is awaited exclusively on this loop.
        self._glide_gate = asyncio.Lock()
        return loop

    async def _run_glide(self, coro):
        """Run a glide coroutine on the adapter's dedicated I/O loop.

        Commands are serialized via the loop's gate; see _ensure_glide_loop.
        """
        loop = self._ensure_glide_loop()
        gate = self._glide_gate

        async def _serialized():
            async with gate:
                return await coro

        return await asyncio.wrap_future(asyncio.run_coroutine_threadsafe(_serialized(), loop))

    # -------------------- lifecycle --------------------

    async def get_connection(self) -> GlideClient:
        """Establish and return an asynchronous Glide client connection to the Valkey server.

        If a connection already exists and is marked as active, it will be reused.
        Otherwise, a new connection is created using the configured host and port.

        Returns:
            GlideClient: An active Glide client instance for executing Valkey commands.

        Behavior:
            - Uses a backoff reconnect strategy with 3 retries and exponential delay.
            - Disables TLS by default (set `use_tls=True` in configuration if needed).
            - Sets a request timeout of 5000 ms.
        """

        if self._connected and self._client is not None:
            return self._client

        cfg = GlideClientConfiguration(
            [NodeAddress(self._host, self._port)],
            client_name="cognee_vector_store_client",
            client_info_tag="cognee-community",
            use_tls=False,
            # Documents carry full embedding vectors (tens of KB each); a slow
            # CI runner needs headroom or bulk writes hit "TimeoutError: timed
            # out" mid-pipeline.
            request_timeout=30000,
            reconnect_strategy=BackoffStrategy(num_of_retries=3, factor=1000, exponent_base=2),
        )
        # Create the client on the dedicated I/O loop so its internal
        # reader/writer tasks (and request timers) live there too.
        self._client = await self._run_glide(GlideClient.create(cfg))
        self._connected = True

        return self._client

    async def close(self) -> None:
        """Close the active Glide client connection to the Valkey server.

        If a client connection exists, attempts to close it gracefully.
        Any exceptions during closure are suppressed to avoid breaking cleanup logic.

        After closing:
            - The internal client reference is set to None.
            - The connection state flag (`_connected`) is reset to False.

        Returns:
            None

        """

        if self._client is not None:
            try:
                await self._run_glide(self._client.close())
            except Exception as e:
                logger.error("Failed to close Valkey client: %e", e)
                pass
        self._client = None
        self._connected = False
        # Deliberately keep the glide I/O loop thread alive: cognee's engine
        # cache closes idle engines while other coroutines may still have
        # commands submitted to this loop — stopping it would strand their
        # futures and hang those callers forever. The daemon thread is reused
        # on reconnect and exits with the process.

    # -------------------- helpers --------------------

    def _index_name(self, collection: str) -> str:
        return f"index:{collection}"

    def _key_prefix(self, collection: str) -> str:
        return f"vdb:{collection}:"

    def _key(self, collection: str, pid: str) -> str:
        return f"{self._key_prefix(collection)}{pid}"

    def _ensure_dims(self) -> int:
        dims = self.embedding_engine.get_dimensions()
        return int(dims)

    async def embed_data(self, data: list[str]) -> list[list[float]]:
        """Embed text data using the embedding engine.

        Args:
            data: List of text strings to embed.

        Returns:
            List of embedding vectors as lists of floats.

        Raises:
            Exception: If embedding generation fails.
        """
        return await self.embedding_engine.embed_text(data)

    # -------------------- VectorDBInterface methods --------------------

    async def has_collection(self, collection_name: str) -> bool:
        """Check if a collection (index) exists.

        Args:
            collection_name: Name of the collection to check.

        Returns:
            True if collection exists, False otherwise.
        """
        client = await self.get_connection()
        try:
            await self._run_glide(ft.info(client, self._index_name(collection_name)))
            return True
        except Exception as e:
            logger.warning("Valkey index check failed for '%s': %s", collection_name, e)
            return False

    async def create_collection(
        self,
        collection_name: str,
        payload_schema: Any | None = None,
    ) -> None:
        """Create a new collection (Valkey index) with vector search capabilities.

        Args:
            collection_name: Name of the collection to create.
            payload_schema: Schema for payload data (not used).

        Raises:
            Exception: If collection creation fails.
        """
        async with self.VECTOR_DB_LOCK:
            try:
                if await self.has_collection(collection_name):
                    logger.info(f"Collection {collection_name} already exists")
                    return

                fields = [
                    TagField("id"),
                    # Index belongs_to_set as a comma-separated tag scalar. valkey-search does
                    # not reliably index multi-element JSON arrays via "$.belongs_to_set[*]"
                    # (single-element works, multi-element does not), so create_data_points
                    # stores the set names as a single comma-joined string and we declare the
                    # separator here so each name becomes its own tag.
                    TagField("$.belongs_to_set", alias="belongs_to_set", separator=","),
                    VectorField(
                        name="vector",
                        algorithm=VectorAlgorithm.HNSW,
                        attributes=VectorFieldAttributesHnsw(
                            dimensions=self.embedding_engine.get_vector_size(),
                            distance_metric=DistanceMetricType.COSINE,
                            type=VectorType.FLOAT32,
                        ),
                    ),
                ]
                prefixes = [self._key_prefix(collection_name)]
                options = FtCreateOptions(DataType.JSON, prefixes)
                index = self._index_name(collection_name)

                ok = await self._run_glide(ft.create(self._client, index, fields, options))
                if ok not in (b"OK", "OK"):
                    raise Exception(f"FT.CREATE failed for index '{index}': {ok!r}")

            except Exception as e:
                logger.error(f"Error creating collection {collection_name}: {str(e)}")
                raise e

    async def create_data_points(
        self,
        collection_name: str,
        data_points: list[DataPoint],
    ) -> None:
        """Create data points in the collection.

        Args:
            collection_name: Name of the target collection.
            data_points: List of DataPoint objects to insert.

        Raises:
            CollectionNotFoundError: If the collection doesn't exist.
            Exception: If data point creation fails.
        """
        client = await self.get_connection()
        assert self._client is not None

        try:
            if not await self.has_collection(collection_name):
                raise CollectionNotFoundError(f"Collection {collection_name} not found!")

            if not data_points:
                # Nothing to write; embedding an empty batch would error
                # (providers reject empty input arrays).
                return

            # Embed the data points
            data_to_embed = [
                DataPoint.get_embeddable_data(data_point) for data_point in data_points
            ]
            data_vectors = await self.embed_data(data_to_embed)

            # Serialize writes: concurrent in-flight commands on a single
            # Glide client have been observed (locally and in CI) to stall
            # until the request timer fires — requests only reach the server
            # at the timeout moment — while sequential commands complete in
            # milliseconds. One in-flight JSON.SET at a time is fast enough
            # (local: 500 documents in <1s) and never trips the stall.
            write_semaphore = asyncio.Semaphore(1)

            async def _write_document(data_point, embedding):
                payload = _serialize_for_json(data_point.model_dump())

                doc_data = {
                    "id": str(data_point.id),
                    "vector": embedding,
                    # Store belongs_to_set as a comma-separated string so the TAG field
                    # (declared with separator=",") indexes each set name individually.
                    # Commas inside a name would corrupt the split, but node-set names do
                    # not contain commas in practice.
                    "belongs_to_set": ",".join(
                        str(x) for x in (getattr(data_point, "belongs_to_set", None) or [])
                    ),
                    "payload_data": json.dumps(payload),  # Store as JSON string
                }

                # Retry on glide timeouts: when another pipeline task blocks
                # the event loop with long synchronous work (e.g. an embedded
                # graph engine), in-flight glide requests can hit their
                # client-side timer even though the server is healthy. The
                # write is an idempotent JSON.SET, so retrying is safe.
                for attempt in range(4):
                    try:
                        async with write_semaphore:
                            await self._run_glide(
                                glide_json.set(
                                    client,
                                    self._key(collection_name, str(data_point.id)),
                                    "$",
                                    json.dumps(doc_data),
                                )
                            )
                        break
                    except GlideTimeoutError:
                        if attempt == 3:
                            raise
                        await asyncio.sleep(0.5 * (attempt + 1))

            await asyncio.gather(
                *[
                    _write_document(data_point, embedding)
                    for data_point, embedding in zip(data_points, data_vectors, strict=False)
                ]
            )

        except RequestError as e:
            # Helpful guidance if JSON vector arrays aren't supported by the deployed module
            logger.error(f"JSON.SET failed: {e}")
            raise e

        except Exception as e:
            logger.error(f"Error creating data points: {str(e)}")
            raise e

    async def create_vector_index(self, index_name: str, index_property_name: str):
        await self.create_collection(f"{index_name}_{index_property_name}")

    async def index_data_points(
        self, index_name: str, index_property_name: str, data_points: List[DataPoint]
    ):
        """Index data points into the per-field collection created by create_vector_index.

        Without this override the interface default is a no-op and cognify
        would silently store nothing searchable.
        """
        await self.create_data_points(
            f"{index_name}_{index_property_name}",
            [
                IndexSchema(
                    id=data_point.id,
                    text=getattr(data_point, data_point.metadata["index_fields"][0]),
                    belongs_to_set=(data_point.belongs_to_set or []),
                )
                for data_point in data_points
            ],
        )

    async def retrieve(
        self,
        collection_name: str,
        data_point_ids: list[str],
        *,
        include_vector: bool = False,
    ) -> list[ScoredResult]:
        """Retrieve data points by their IDs.

        Args:
            collection_name: Name of the collection to retrieve from.
            data_point_ids: List of data point IDs to retrieve.

        Returns:
            The found rows as ScoredResult (id, payload, score 0).
        """
        client = await self.get_connection()
        assert self._client is not None

        try:
            results = []
            for data_id in data_point_ids:
                key = self._key(collection_name, data_id)
                raw_doc = await self._run_glide(glide_json.get(client, key, "$"))
                if raw_doc:
                    doc = json.loads(raw_doc)
                    payload_str = doc[0]["payload_data"]
                    try:
                        payload = json.loads(payload_str)
                    except json.JSONDecodeError:
                        # Keep the row findable by id even when its payload is unreadable.
                        payload = {"id": str(data_id), "payload_data": payload_str}
                    if include_vector and isinstance(payload, dict):
                        payload["vector"] = doc[0].get("vector")
                    # cognee reads ``row.id`` / ``row.payload`` off retrieve() results.
                    results.append(
                        ScoredResult(id=parse_id(str(data_id)), payload=payload, score=0)
                    )

            return results

        except Exception as e:
            logger.error(f"Error retrieving data points: {str(e)}")
            return []

    async def search(
        self,
        collection_name: str,
        query_text: str | None = None,
        query_vector: list[float] | None = None,
        limit: int | None = 15,
        with_vector: bool = False,
        include_payload: bool = False,
        node_name: Optional[List[str]] = None,
        node_name_filter_operator: str = "OR",
    ) -> list[ScoredResult]:
        """Search for similar vectors in the collection.

        Args:
            collection_name: Name of the collection to search.
            query_text: Text query to search for (will be embedded).
            query_vector: Pre-computed query vector.
            limit: Maximum number of results to return.
            with_vector: Whether to include vectors in results.
            include_payload: Whether to include payloads in results.

        Returns:
            List of ScoredResult objects sorted by similarity.

        Raises:
            MissingQueryParameterError: If neither query_text nor query_vector is provided.
            Exception: If search execution fails.
        """
        client = await self.get_connection()
        assert self._client is not None

        if query_text is None and query_vector is None:
            raise MissingQueryParameterError()

        if not await self.has_collection(collection_name):
            logger.warning(
                f"Collection '{collection_name}' not found in ValkeyAdapter.search; returning []."
            )
            return []

        if limit is None:
            info = await self._run_glide(ft.info(client, self._index_name(collection_name)))
            limit = info["num_docs"]

        if limit <= 0:
            return []

        try:
            # Get the query vector
            if query_vector is None:
                [vec] = await self.embed_data([query_text])
            else:
                vec = query_vector
            vec_bytes = _to_float32_bytes(vec)

            # Set return fields
            return_fields = [
                ReturnField("$.id", alias="id"),
                ReturnField("__vector_score", alias="score"),
            ]
            if include_payload:
                return_fields.append(ReturnField("$.payload_data", alias="payload_data"))
            if with_vector:
                return_fields.append(ReturnField("$.vector", alias="vector"))

            # Build an optional pre-filter on the belongs_to_set tag field so that only
            # data points whose belongs_to_set contains ANY ("OR") or ALL ("AND") of the
            # provided node_name values are considered. When node_name is falsy, match all ("*").
            prefilter = "*"
            if node_name:

                def _escape_tag(value: str) -> str:
                    # Escape RediSearch/Valkey tag query special characters.
                    escaped = []
                    for ch in str(value):
                        if ch in {"|", "{", "}", "(", ")", " ", "\\", "-", "@", ":"}:
                            escaped.append("\\" + ch)
                        else:
                            escaped.append(ch)
                    return "".join(escaped)

                names = [_escape_tag(name) for name in node_name]
                if node_name_filter_operator == "AND":
                    # AND: every name must be present (space-separated clauses are intersected).
                    prefilter = " ".join(f"@belongs_to_set:{{{name}}}" for name in names)
                else:
                    # OR: any name may match. valkey-search does not honor an in-brace
                    # "{a|b}" union, so use query-level union of separate tag clauses.
                    prefilter = " | ".join(f"@belongs_to_set:{{{name}}}" for name in names)
                prefilter = f"({prefilter})"

            vector_param_name = "query_vector"
            query = f"{prefilter}=>[KNN {limit} @vector ${vector_param_name}]"
            query_options = FtSearchOptions(
                params={vector_param_name: vec_bytes}, return_fields=return_fields
            )

            # Execute the search
            raw_results = await self._run_glide(
                ft.search(
                    client=client,
                    index_name=self._index_name(collection_name),
                    query=query,
                    options=query_options,
                )
            )

            scored_results = _build_scored_results_from_ft(raw_results)
            return scored_results

        except Exception as e:
            logger.error(f"Error during search: {str(e)}")
            raise e

    async def batch_search(
        self,
        collection_name: str,
        query_texts: list[str],
        limit: int | None,
        with_vectors: bool = False,
        score_threshold: float | None = None,
        max_concurrency: int = 1,
        include_payload: bool = False,
        node_name: Optional[List[str]] = None,
    ) -> list[list[ScoredResult]]:
        """Perform batch search for multiple queries.

        Args:
            collection_name: Name of the collection to search.
            query_texts: List of text queries to search for.
            limit: Maximum number of results per query.
            with_vectors: Whether to include vectors in results.
            score_threshold: optional distance cutoff (lower = more similar);
                None (default) returns unfiltered results. cognee core calls
                batch_search without this argument and expects unfiltered
                distance lists — absolute distances depend on the embedding
                model, so any fixed default would silently drop valid results.
            max_concurrency: maximum number of concurrent searches. Defaults
                to 1: concurrent commands on a single Glide client have been
                observed to stall until the request timeout, while sequential
                per-query searches complete in milliseconds.
            include_payload: Whether to include payloads in results.

        Returns:
            List of search results for each query.
        """
        if not query_texts:
            # Embedding an empty batch would error (providers reject empty
            # input arrays); an empty query list has no results by definition.
            return []

        if not await self.has_collection(collection_name):
            logger.warning(
                f"Collection '{collection_name}' not found in ValkeyAdapter.search; returning []."
            )
            return []

        # Embed all queries at once
        vectors = await self.embed_data(query_texts)

        # Execute searches in parallel
        semaphore = asyncio.Semaphore(max_concurrency)

        async def limited_search(vector):
            async with semaphore:
                return await self.search(
                    collection_name=collection_name,
                    query_vector=vector,
                    limit=limit,
                    with_vector=with_vectors,
                    include_payload=include_payload,
                    node_name=node_name,
                )

        tasks = [limited_search(vector) for vector in vectors]
        results = await asyncio.gather(*tasks)

        if score_threshold is None:
            return list(results)

        # Filter results by the requested score threshold
        return [
            [result for result in result_group if result.score < score_threshold]
            for result_group in results
        ]

    async def delete_data_points(
        self,
        collection_name: str,
        data_point_ids: list[str],
    ) -> dict[str, int]:
        """Delete data points by their IDs.

        Args:
            collection_name: Name of the collection to delete from.
            data_point_ids: List of data point IDs to delete.

        Returns:
            Dictionary containing the number of deleted documents.

        Raises:
            Exception: If deletion fails.
        """
        client = await self.get_connection()
        assert self._client is not None

        ids = [self._key(collection_name, id) for id in data_point_ids]

        try:
            deleted_count = await self._run_glide(client.delete(ids))
            logger.info(f"Deleted {deleted_count} data points from collection {collection_name}")
            return {"deleted": deleted_count}
        except Exception as e:
            logger.error(f"Error deleting data points: {str(e)}")
            raise e

    async def prune(self):
        """Remove all collections and data from Valkey.

        This method drops all existing indices and clears the internal cache.

        Raises:
            Exception: If pruning fails.
        """
        client = await self.get_connection()
        assert self._client is not None
        try:
            all_indexes = await self._run_glide(ft.list(client))
            for index in all_indexes:
                await self._run_glide(ft.dropindex(client, index))
                logger.info(f"Dropped index {index}")

        except Exception as e:
            logger.error(f"Error during prune: {str(e)}")
            raise e
