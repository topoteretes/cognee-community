"""Exercise dataset isolation with the real Qdrant local engine, without a server."""

from uuid import uuid4

import pytest
from cognee_community_vector_adapter_qdrant.qdrant_adapter import IndexSchema, QDrantAdapter
from contract_suite import FakeEmbeddingEngine
from qdrant_client import models

COLLECTION = "Entity_name"


@pytest.fixture
def adapters(tmp_path):
    return [
        QDrantAdapter(
            url=None,
            api_key=None,
            embedding_engine=FakeEmbeddingEngine(),
            qdrant_path=str(tmp_path / "qdrant"),
            database_name=dataset,
        )
        for dataset in ("dataset-a", "dataset-b")
    ]


@pytest.mark.asyncio
@pytest.mark.parametrize("delete_method", ["delete_data_points", "prune"])
async def test_shared_entity_survives_other_dataset_write_and_deletion(adapters, delete_method):
    a, b = adapters
    point_id = uuid4()
    await a.create_collection(COLLECTION)
    for adapter, text in ((a, "Alice in A"), (b, "Alice in B")):
        point = IndexSchema(id=point_id, text=text)
        # Repeated ingestion must remain an upsert within each dataset.
        await adapter.create_data_points(COLLECTION, [point])
        await adapter.create_data_points(COLLECTION, [point])

    for adapter, text in ((a, "Alice in A"), (b, "Alice in B")):
        records = await adapter.retrieve(COLLECTION, [str(point_id), str(uuid4())])
        assert len(records) == 1
        assert str(records[0].id) == str(point_id)
        assert records[0].payload["text"] == text
        for include_payload in (False, True):
            hits = await adapter.search(
                COLLECTION, query_text=text, include_payload=include_payload
            )
            assert len(hits) == 1
            assert str(hits[0].id) == str(point_id)
            if include_payload:
                assert hits[0].payload["id"] == str(point_id)
                assert hits[0].payload["text"] == text
            else:
                assert hits[0].payload is None

    if delete_method == "prune":
        await a.prune()
    else:
        await a.delete_data_points(COLLECTION, [str(point_id)])
    assert await a.retrieve(COLLECTION, [str(point_id)]) == []
    assert await a.search(COLLECTION, query_text="Alice") == []
    remaining = await b.retrieve(COLLECTION, [str(point_id)])
    assert len(remaining) == 1
    assert remaining[0].payload["text"] == "Alice in B"


async def seed_legacy(adapter, point_id):
    client = adapter.get_qdrant_client()
    try:
        await client.upsert(
            COLLECTION,
            [
                models.PointStruct(
                    id=str(point_id),
                    vector={"text": (await adapter.embed_data(["legacy Alice"]))[0]},
                    payload={
                        "id": str(point_id),
                        "text": "legacy Alice",
                        "database_name": adapter.database_name,
                    },
                )
            ],
        )
    finally:
        await client.close()


@pytest.mark.asyncio
async def test_legacy_reads_and_deletes_are_dataset_scoped(adapters):
    a, b = adapters
    point_id = uuid4()
    await a.create_collection(COLLECTION)
    await seed_legacy(b, point_id)
    assert await a.retrieve(COLLECTION, [str(point_id)]) == []
    await a.delete_data_points(COLLECTION, [str(point_id)])
    assert len(await b.retrieve(COLLECTION, [str(point_id)])) == 1
    await b.delete_data_points(COLLECTION, [str(point_id)])
    assert await b.retrieve(COLLECTION, [str(point_id)]) == []


@pytest.mark.asyncio
async def test_reingestion_migrates_only_owned_legacy_points(adapters):
    a, b = adapters
    point_id = uuid4()
    await a.create_collection(COLLECTION)
    await seed_legacy(b, point_id)
    await a.create_data_points(COLLECTION, [IndexSchema(id=point_id, text="Alice in A")])
    assert (await b.retrieve(COLLECTION, [str(point_id)]))[0].payload["text"] == "legacy Alice"
    await b.create_data_points(COLLECTION, [IndexSchema(id=point_id, text="Alice in B")])
    client = b.get_qdrant_client()
    try:
        assert await client.retrieve(COLLECTION, [str(point_id)]) == []
        assert (await client.count(COLLECTION)).count == 2
    finally:
        await client.close()
    for adapter in (a, b):
        assert len(await adapter.search(COLLECTION, query_text="Alice")) == 1


@pytest.mark.asyncio
async def test_empty_ids_do_not_delete_points(adapters):
    a, _ = adapters
    await a.create_collection(COLLECTION)
    point_id = uuid4()
    await a.create_data_points(COLLECTION, [IndexSchema(id=point_id, text="Alice")])
    assert await a.retrieve(COLLECTION, []) == []
    await a.delete_data_points(COLLECTION, [])
    assert len(await a.retrieve(COLLECTION, [str(point_id)])) == 1


@pytest.mark.asyncio
async def test_retrieve_from_a_missing_collection_returns_no_rows(adapters):
    a, _ = adapters
    assert await a.retrieve("DatasetRoute_text", [str(uuid4())]) == []
    assert await a.retrieve("DatasetRoute_text", [str(uuid4())], include_vector=True) == []


class _RacingClient:
    """A client whose collection appears between the existence check and the create."""

    def __init__(self, exists_after_failure: bool):
        self.exists = [False, exists_after_failure]
        self.payload_indexes = 0

    async def collection_exists(self, collection_name):
        return self.exists.pop(0)

    async def create_collection(self, **kwargs):
        raise RuntimeError("409 Conflict: collection already exists")

    async def create_payload_index(self, **kwargs):
        self.payload_indexes += 1

    async def close(self):
        pass


@pytest.mark.asyncio
async def test_create_collection_tolerates_a_concurrent_create(adapters, monkeypatch):
    a, _ = adapters
    client = _RacingClient(exists_after_failure=True)
    monkeypatch.setattr(a, "get_qdrant_client", lambda: client)

    await a.create_collection(COLLECTION)

    assert client.payload_indexes == 1


@pytest.mark.asyncio
async def test_create_collection_raises_when_the_collection_was_not_created(adapters, monkeypatch):
    a, _ = adapters
    monkeypatch.setattr(a, "get_qdrant_client", lambda: _RacingClient(exists_after_failure=False))

    with pytest.raises(RuntimeError):
        await a.create_collection(COLLECTION)


async def _write(adapter, collection, text):
    await adapter.create_collection(collection)
    point = IndexSchema(id=uuid4(), text=text)
    await adapter.create_data_points(collection, [point])
    return str(point.id)


@pytest.mark.asyncio
async def test_delete_collection_removes_only_this_datasets_rows(adapters):
    a, b = adapters
    edges = "EdgeType_relationship_name"
    a_edge = await _write(a, edges, "works at")
    b_edge = await _write(b, edges, "founded in")
    a_entity = await _write(a, COLLECTION, "Alice")

    await a.delete_collection(edges)

    assert await a.retrieve(edges, [a_edge]) == []
    # The other dataset's rows, and this dataset's other collections, are untouched.
    assert [str(row.id) for row in await b.retrieve(edges, [b_edge])] == [b_edge]
    assert [str(row.id) for row in await a.retrieve(COLLECTION, [a_entity])] == [a_entity]
    assert await b.has_collection(edges)

    # Once no dataset has a row left, the physical collection goes too.
    await b.delete_collection(edges)
    assert not await b.has_collection(edges)
    assert await a.has_collection(COLLECTION)


@pytest.mark.asyncio
async def test_delete_collection_of_a_missing_collection_is_not_an_error(adapters):
    a, _ = adapters
    await a.delete_collection("EdgeType_relationship_name")


@pytest.mark.asyncio
async def test_stored_vector_size_reads_only_this_datasets_collections(adapters):
    a, b = adapters
    assert await a.get_stored_vector_size() is None

    await _write(a, COLLECTION, "Alice")

    assert await a.get_stored_vector_size() == FakeEmbeddingEngine().get_vector_size()
    # The collection exists, but this dataset holds nothing in it.
    assert await b.get_stored_vector_size() is None


@pytest.mark.asyncio
async def test_search_raises_when_the_model_width_differs_from_the_stored_one(adapters, tmp_path):
    from cognee.exceptions import CogneeConfigurationError

    a, _ = adapters
    await _write(a, COLLECTION, "Alice")
    wider = QDrantAdapter(
        url=None,
        api_key=None,
        embedding_engine=FakeEmbeddingEngine(vector_size=16),
        qdrant_path=str(tmp_path / "qdrant"),
        database_name="dataset-a",
    )

    with pytest.raises(CogneeConfigurationError, match="8-dimensional"):
        await wider.search(COLLECTION, query_text="Alice")

    # The model that built the store still searches it.
    assert len(await a.search(COLLECTION, query_text="Alice")) == 1
