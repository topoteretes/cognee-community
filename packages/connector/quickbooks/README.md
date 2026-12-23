# cognee-community-connector-quickbooks

A QuickBooks Online data-source connector for [cognee](https://github.com/topoteretes/cognee):
turn your financial ledgers and accounting records into AI memory — "ask my QuickBooks".

It exposes a `dlt` source you hand straight to `cognee.remember(...)`, integrating directly into
cognee's DLT ingestion subsystem (`resolve_dlt_sources` → `ingest_dlt_source` → `orphan_cleanup`).
Transactions (invoices, vendor bills, credit memos, and line items) are formatted into rich semantic
Markdown cards using **Document Mode** (`DOCUMENT_SOURCE_ATTR = "quickbooks"`), allowing cognee's
cognify pipeline to extract entities, relationships, and knowledge graph memories.

---

## Features

- 📑 **Dual-Layer Entity Extraction**: Ingests Invoices, Bills, Credit Memos, and customer/vendor notes as semantic markdown cards into Cognee's Knowledge Graph.
- ⏱️ **Incremental Sync**: Uses QuickBooks `MetaData.LastUpdatedTime` cursor to fetch only new or modified transactions on subsequent runs.
- 🗑️ **Resilient Forget-on-Delete**: Deletions upstream in QuickBooks emit `_deleted=True` tombstones via Change Data Capture (CDC) API, backed by active ID sweeps if CDC is unavailable or returns an incomplete delta.
- 🛡️ **Anti-Corruption Guardrails**: If an Intuit CDC query fails, times out, hits the 1,000-object cap, or an active-ID sweep fails, tombstone emission is aborted or deferred so live memory is never corrupted.
- 🏢 **Multi-Company & Realm Isolation**: Scoped via `PIPELINE_SCOPE_ATTR` (`resource_name` / `realm_id`) and realm-namespaced IDs (`quickbooks:<realm_id>:...`) so multiple companies never collide in the same dataset.
- 🔒 **Privacy Controls**: Internal `PrivateNotes` are excluded from ingestion by default, with an opt-in `include_private_notes=True` parameter. Sensitive credentials or bank details are never ingested.
- 🔐 **OAuth 2.0 Token Refresh & Safe Persistence**: Automatic bearer token refresh with `on_token_refreshed` callback to persist rotated refresh tokens into your secure vault or database.

---

## Installation

```bash
uv pip install cognee-community-connector-quickbooks
# Or install locally from this monorepo:
cd packages/connector/quickbooks && uv sync --all-extras
```

## QuickBooks Setup (First Refresh Token & Realm ID)

Before running your first sync, obtain your Intuit OAuth credentials (`Client ID`, `Client Secret`, initial `Refresh Token`) and Company/Sandbox `Realm ID`:
1. Follow the step-by-step setup instructions in [`examples/example.py`](examples/example.py) (module docstring).
2. Create an app in the [Intuit Developer Portal](https://developer.intuit.com/) with QuickBooks Online Accounting scope, grab your Sandbox `realmId` + keys under **Development -> Keys & credentials**, and generate your first refresh token in the [Intuit OAuth 2.0 Playground](https://developer.intuit.com/app/developer/playground).

---

## Usage

```python
import asyncio
import os
import cognee
from cognee_community_connector_quickbooks import QuickBooksClient, quickbooks_source

DATASET_NAME = "quickbooks_financial_memory"


def handle_token_refreshed(access_token: str, refresh_token: str) -> None:
    """Persist rotated OAuth refresh token to key vault or database."""
    print("QuickBooks rotated OAuth tokens. Persisting new refresh token...")
    # Example: vault.set("QB_REFRESH_TOKEN", refresh_token)


async def main():
    # 1. Refresh outside the DLT resource so rotated refresh tokens persist reliably
    client = QuickBooksClient(
        client_id=os.environ["QB_CLIENT_ID"],
        client_secret=os.environ["QB_CLIENT_SECRET"],
        refresh_token=os.environ["QB_REFRESH_TOKEN"],
        realm_id=os.environ["QB_REALM_ID"],
        sandbox=False,  # Set False for production
        on_token_refreshed=handle_token_refreshed,
    )
    client.refresh_access_token()

    # 2. Build dlt document source tagged for Cognee entity extraction
    source = quickbooks_source(
        client=client,
        entities=["Invoice", "Bill", "CreditMemo"],
        include_private_notes=False,  # Set True to ingest internal CFO/accountant notes
    )

    # 3. Ingest into Cognee memory
    await cognee.remember(
        source,
        dataset_name=DATASET_NAME,
        primary_key="id",
        write_disposition="merge",  # MANDATORY: prevents wiping data on incremental runs
        max_rows_per_table=0,  # MANDATORY: uncaps so orphan-cleanup sees the entire corpus
    )

    # 4. Query the financial knowledge graph
    answer = await cognee.search(
        query_text="Which customer invoices have outstanding balances and what are the payment terms?",
        query_type=cognee.SearchType.GRAPH_COMPLETION,
        datasets=[DATASET_NAME],
    )
    print("Answer:\n", answer)


if __name__ == "__main__":
    asyncio.run(main())
```

> **Important Ingestion Flags:**
> - `write_disposition="merge"` is required for incremental sync and hard-delete tombstones.
> - `max_rows_per_table=0` disables the row ceiling during DLT reads so `orphan_cleanup` reconciles against the complete corpus.
> - `sandbox=False` connects to the QuickBooks Online production API (defaults to `True` for Intuit developer sandbox).

---

## OAuth Refresh Token Rotation & External Token Services

Intuit rotates OAuth 2.0 refresh tokens upon usage, and Intuit access tokens expire after 60 minutes. `quickbooks_source` only accepts a pre-configured `client`, an external `token_provider`, or a short-lived `access_token` (so a rotated refresh token is never discarded inside the DLT source):

- **App-managed refresh tokens**: Construct `QuickBooksClient(..., on_token_refreshed=handle_token_refreshed)`, call `client.refresh_access_token()` outside DLT, and pass `client=client` to `quickbooks_source(...)` so rotated refresh tokens persist synchronously in your vault.
- **External token-broker / host service**: Pass `token_provider=<callable>` alongside `realm_id` so the connector pulls short-lived access tokens lazily and refreshes once on HTTP `401` without ever holding `client_secret` or `refresh_token`.
- **Static one-shot `access_token`**: Pass `access_token=...` and `realm_id=...`. If the short-lived static token expires partway through a large initial sync, already-fetched rows and the `MetaData.LastUpdatedTime` cursor are checkpointed and deletion sweeps are deferred so the next run resumes seamlessly instead of restarting from scratch. If the token is invalid before any records sync (`401` with 0 progress), `QuickBooksAuthError` raises immediately.

---

## Ingestion Architecture & Deletion Safety

1. **Document-Mode Routing**: The source is tagged with `cognee_document_source = "quickbooks"`. In `cognee.remember(...)`, this routes transactions through Document Mode into semantic chunks for LLM entity/relationship extraction.
2. **Two-Tier Deletion Reconciliation**:
   - Primary: Uses Intuit Change Data Capture (CDC) query for records modified or deleted within 30 days.
   - Secondary: If CDC is unavailable, returns an Intuit Fault (e.g. 30-day window expired), or reaches Intuit's 1,000-object cap, the connector falls back to a paginated `fetch_active_ids` sweep.
3. **Rate-Limit & Mid-Sync Expiry Preservation**: On HTTP `429` (or mid-sync `401` expiry after partial progress), the client stops immediately without sleeping under Cognee's DLT staging lock; partial records and the `LastUpdatedTime` cursor are saved so the next run resumes cleanly.

---

## Privacy & Field Allowlist

| Field / Object | Ingested | Details |
| :--- | :---: | :--- |
| **Invoice / Bill Numbers** | ✅ Yes | `DocNumber`, transaction dates, due dates |
| **Customer / Vendor Names** | ✅ Yes | Extracted from `CustomerRef` and `VendorRef` |
| **Line Items & Descriptions** | ✅ Yes | Quantity, unit price, item name, and line descriptions |
| **Memos & Payment Terms** | ✅ Yes | External `CustomerMemo` and status |
| **Private Notes** | ⚙️ Opt-in | Excluded by default; opt-in with `include_private_notes=True` |
| **Credit Card / Bank Account Info** | ❌ Never | Never ingested |

---

## Running Offline Tests

The test suite runs 100% offline without live network connections or QuickBooks credentials:

```bash
uv run pytest tests/ -v
```
