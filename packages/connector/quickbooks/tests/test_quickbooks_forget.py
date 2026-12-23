"""End-to-end through cognee: QuickBooks changes reach cognee's graph and forget on delete.

Runs ``cognee.remember(...)`` against ``FakeQuickBooksClient`` with mocked LLM and
embeddings so no network or API key is needed.
"""

from __future__ import annotations

import importlib

import cognee
import pytest
import pytest_asyncio
from cognee.infrastructure.databases.graph import get_graph_engine
from cognee.infrastructure.databases.vector.embeddings.LiteLLMEmbeddingEngine import (
    LiteLLMEmbeddingEngine,
)
from cognee.infrastructure.llm import LLMGateway
from cognee.modules.data.methods import get_dataset_data, get_datasets_by_name
from cognee.modules.users.methods import get_default_user

from cognee_community_connector_quickbooks import quickbooks_source
from tests.conftest import FakeQuickBooksClient

add_data_points_module = importlib.import_module("cognee.tasks.storage.add_data_points")

try:
    from cognee.infrastructure.databases.vector.embeddings.EmbeddingEngine import EmbeddingResult
except ImportError:
    EmbeddingResult = None

DATASET = "quickbooks_forget_test"
ALPHA = "Alphacorp"
BRAVO = "Bravocorp"
TOKENS = (ALPHA, BRAVO)


def _with_required(model, **values):
    """Build a cognee data model, filling any extra required text fields."""
    for field_name, field in model.model_fields.items():
        if field.is_required() and field_name not in values:
            values[field_name] = "mock"
    return model(**values)


async def _mock_structured_output(
    text_input=None, system_prompt=None, response_model=str, **_kwargs
):
    """Extract one entity named after whichever token appears in the chunk text."""
    from cognee.shared.data_models import KnowledgeGraph, SummarizedContent
    from cognee.shared.data_models import Node as KGNode

    if response_model is str:
        return "Mocked answer."
    if response_model == SummarizedContent:
        return SummarizedContent(summary="Mock summary", description="Mock summary")
    if response_model == KnowledgeGraph:
        name = next((t for t in TOKENS if text_input and t in text_input), None)
        nodes = (
            [
                _with_required(
                    KGNode, id=name, name=name, type="Company", description=f"{name} entity"
                )
            ]
            if name
            else []
        )
        return _with_required(KnowledgeGraph, nodes=nodes, edges=[])
    return response_model()


async def _graph_has(token: str) -> bool:
    nodes, _ = await (await get_graph_engine()).get_graph_data()
    token = token.lower()
    return any(
        token in str(value).lower() for _nid, props in nodes for value in (props or {}).values()
    )


async def _stored_documents() -> int:
    user = await get_default_user()
    datasets = await get_datasets_by_name([DATASET], user.id)
    return len(await get_dataset_data(datasets[0].id))


@pytest.fixture(scope="session")
def cognee_root(tmp_path_factory):
    return tmp_path_factory.mktemp("cognee")


@pytest_asyncio.fixture
async def clean_environment(cognee_root, tmp_path, monkeypatch):
    pytest.importorskip("dlt")
    pytest.importorskip("ladybug")

    monkeypatch.setenv("COGNEE_SKIP_CONNECTION_TEST", "true")
    monkeypatch.setenv("DLT_DATA_DIR", str(tmp_path / "dlt"))
    cognee.config.data_root_directory(str(cognee_root / "data"))
    cognee.config.system_root_directory(str(cognee_root / "system"))
    cognee.config.set_relational_db_config({"db_provider": "sqlite"})

    async def _noop_index(*_a, **_k):
        return None

    monkeypatch.setattr(add_data_points_module, "index_data_points", _noop_index)
    monkeypatch.setattr(add_data_points_module, "index_graph_edges", _noop_index)
    monkeypatch.setattr(LLMGateway, "acreate_structured_output", _mock_structured_output)

    async def _mock_embed_text(self, text):
        vectors = [[0.0] * self.get_vector_size() for _ in text]
        return EmbeddingResult(vectors, tokens=0) if EmbeddingResult else vectors

    monkeypatch.setattr(LiteLLMEmbeddingEngine, "embed_text", _mock_embed_text)

    await cognee.prune.prune_data()
    await cognee.prune.prune_system(metadata=True)
    yield
    await cognee.prune.prune_data()
    await cognee.prune.prune_system(metadata=True)


@pytest.mark.asyncio
async def test_deleted_invoice_leaves_cognee_graph(clean_environment, sample_invoice):
    inv1 = dict(sample_invoice)
    inv1["Id"] = "101"
    inv1["DocNumber"] = "INV-1001"
    inv1["CustomerRef"] = {"value": "1", "name": ALPHA}

    inv2 = dict(sample_invoice)
    inv2["Id"] = "102"
    inv2["DocNumber"] = "INV-1002"
    inv2["CustomerRef"] = {"value": "2", "name": BRAVO}

    client = FakeQuickBooksClient(invoices=[inv1, inv2], realm_id="qb_forget_realm")

    await cognee.remember(
        quickbooks_source(client=client, entities=["Invoice"]),
        dataset_name=DATASET,
        primary_key="id",
        write_disposition="merge",
        max_rows_per_table=0,
        self_improvement=False,
    )

    assert await _graph_has(ALPHA)
    assert await _graph_has(BRAVO)
    assert await _stored_documents() == 2

    # Delete inv2 in QuickBooks and report via CDC
    client.invoices = [inv1]
    client.cdc_records = [{"Id": "102", "status": "Deleted", "_entity_type": "Invoice"}]

    await cognee.remember(
        quickbooks_source(client=client, entities=["Invoice"]),
        dataset_name=DATASET,
        primary_key="id",
        write_disposition="merge",
        max_rows_per_table=0,
        self_improvement=False,
    )

    assert await _graph_has(ALPHA), "surviving invoice must remain in graph"
    assert not await _graph_has(BRAVO), "deleted invoice must leave graph"
    assert await _stored_documents() == 1
