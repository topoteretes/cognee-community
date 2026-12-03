"""Unit and real DLT pipeline integration tests for QuickBooks Online connector.

Coverage:
1. Markdown card semantic rendering (Invoices, Bills, Credit Memos, Line Items, Memos).
2. Privacy boundary controls (include_private_notes opt-in/opt-out).
3. Input validation: entities allowlist and empty check.
4. Two-run real DLT pipeline tests:
   - Incremental sync with persistent LastUpdatedTime cursor.
   - CDC deletion tombstone emission and destination cleanup.
   - CDC failure fallback: fallback active ID sweep catches deletion when CDC fails.
   - Anti-corruption empty-sweep protection with existing known_ids.
   - Multi-company / realm isolation into the same destination dataset.
5. Client HTTP headers, exact QBO SQL query syntax with 'ORDERBY', and Retry-After backoff.
"""

from __future__ import annotations

import dlt
import pytest

from cognee_community_connector_quickbooks.client import (
    PRODUCTION_BASE_URL,
    SANDBOX_BASE_URL,
    QuickBooksAPIError,
    QuickBooksAuthError,
    QuickBooksClient,
    QuickBooksRateLimitError,
    _parse_retry_after,
)
from cognee_community_connector_quickbooks.quickbooks import (
    DOCUMENT_SOURCE_ATTR,
    PIPELINE_SCOPE_ATTR,
    _bill_to_card,
    _credit_memo_to_card,
    _format_currency,
    _invoice_to_card,
    quickbooks_source,
)
from tests.conftest import FakeQuickBooksClient

# ── 1. Semantic Card Rendering & Privacy Tests ────────────────────────────────


def test_format_currency():
    assert _format_currency(1234.5, "USD") == "$1,234.50 USD"
    assert _format_currency(-45.2, "GBP") == "-£45.20 GBP"
    assert _format_currency(0, "EUR") == "€0.00 EUR"
    assert _format_currency(100, "JPY") == "¥100.00 JPY"
    assert _format_currency(1234.5, None) == "1,234.50"
    assert _format_currency(-45.2, "") == "-45.20"
    assert _format_currency(None) == "0.00"
    assert _format_currency(None, "USD") == "$0.00 USD"


def test_invoice_to_card(sample_invoice):
    # Default: private notes excluded for privacy
    card = _invoice_to_card(sample_invoice, id_prefix="qb_test", include_private_notes=False)

    assert card["id"] == "qb_test:invoice:101"
    assert card["qbo_id"] == "101"
    assert card["title"] == "Invoice #INV-1001 - Acme Corp"
    assert "https://app.qbo.intuit.com/app/invoice?txnId=101" in card["url"]
    assert card["_deleted"] is False

    content = card["content"]
    assert "# Invoice #INV-1001: Acme Corp" in content
    assert "$4,500.00 USD" in content
    assert "Payment Status:** PAID" in content
    assert "## Customer Memo" in content
    assert "Annual software renewal terms." in content
    assert "Platform Subscription" in content
    assert "Dedicated Support" in content
    assert "## Private Notes" not in content

    # Opt-in: private notes included
    card_with_notes = _invoice_to_card(
        sample_invoice, id_prefix="qb_test", include_private_notes=True
    )
    assert "## Private Notes" in card_with_notes["content"]
    assert "Approved by CFO." in card_with_notes["content"]


def test_bill_to_card(sample_bill):
    card = _bill_to_card(sample_bill, id_prefix="qb_test", include_private_notes=False)
    assert card["id"] == "qb_test:bill:201"
    assert card["title"] == "Bill #BILL-500 - Cloudflare Inc"
    assert card["_deleted"] is False
    assert "## Notes" not in card["content"]

    card_with_notes = _bill_to_card(sample_bill, id_prefix="qb_test", include_private_notes=True)
    assert "## Notes" in card_with_notes["content"]
    assert "Enterprise DDoS and CDN" in card_with_notes["content"]


def test_credit_memo_to_card(sample_credit_memo):
    card = _credit_memo_to_card(
        sample_credit_memo, id_prefix="qb_test", include_private_notes=False
    )
    assert card["id"] == "qb_test:creditmemo:301"
    assert card["title"] == "Credit Memo #CM-10 - Acme Corp"
    # No CurrencyRef in fixture -> formats neutral number without inventing USD
    assert "250.00" in card["content"]
    assert "USD" not in card["content"]
    assert "## Line Items" in card["content"]
    assert "Service Outage Credit" in card["content"]
    assert "## Private Notes" not in card["content"]

    cad_card = _credit_memo_to_card(sample_credit_memo, id_prefix="qb_test", default_currency="CAD")
    assert "CA$250.00 CAD" in cad_card["content"]


# ── 2. Source Configuration & Input Validation ───────────────────────────────


def test_entities_validation():
    fake_client = FakeQuickBooksClient()

    # Empty entities list
    with pytest.raises(ValueError, match="entities must not be empty"):
        quickbooks_source(client=fake_client, entities=[])

    # Unrecognized entity name
    with pytest.raises(ValueError, match="Invalid entity/entities in selection"):
        quickbooks_source(client=fake_client, entities=["Invoice", "InvalidEntity"])


def test_source_attributes_and_scoping():
    fake_client = FakeQuickBooksClient(realm_id="realm_999")
    source = quickbooks_source(client=fake_client, entities=["Invoice"])

    assert getattr(source, DOCUMENT_SOURCE_ATTR) == "quickbooks"
    assert getattr(source, PIPELINE_SCOPE_ATTR) == "quickbooks_realm_999"


# ── 3. Real Persisted DLT Pipeline Two-Run Tests ──────────────────────────────


def test_incremental_sync_persisted_cursor_two_runs(sample_invoice, tmp_path):
    """Verify LastUpdatedTime watermark persists across real DLT pipeline runs."""
    inv1 = dict(sample_invoice)
    inv2 = dict(sample_invoice)
    inv2["Id"] = "102"
    inv2["DocNumber"] = "INV-1002"
    inv2["MetaData"] = {
        "CreateTime": "2024-04-02T10:00:00Z",
        "LastUpdatedTime": "2024-04-02T11:00:00Z",
    }

    fake_client = FakeQuickBooksClient(invoices=[inv1, inv2], realm_id="company_a")

    db_path = (tmp_path / "qb_inc.db").as_posix()
    pipeline = dlt.pipeline(
        pipeline_name="test_qb_persisted_cursor",
        destination=dlt.destinations.sqlalchemy(f"sqlite:///{db_path}"),
        pipelines_dir=str(tmp_path / "pipelines"),
    )

    # Run 1: Backfill
    pipeline.run(quickbooks_source(client=fake_client, entities=["Invoice"]))

    with (
        pipeline.sql_client() as sql_client,
        sql_client.execute_query(
            "SELECT id, _deleted FROM quickbooks_company_a_invoices WHERE _deleted = 0"
        ) as cur,
    ):
        rows1 = cur.fetchall()
        assert len(rows1) == 2

    # Update inv2 with newer timestamp, keeping unchanged inv1 in fake store
    inv2_updated = dict(inv2)
    inv2_updated["MetaData"] = {
        "CreateTime": "2024-04-02T10:00:00Z",
        "LastUpdatedTime": "2024-04-03T15:00:00Z",
    }
    fake_client.invoices = [inv1, inv2_updated]
    fake_client.fetched_ids.clear()

    # Run 2: Incremental run passes persisted cursor and skips unchanged inv1
    pipeline.run(quickbooks_source(client=fake_client, entities=["Invoice"]))

    assert fake_client.fetch_calls == [
        ("Invoice", None),
        ("Invoice", "2024-04-02T11:00:00Z"),
    ]
    assert fake_client.fetched_ids == ["102"]

    with (
        pipeline.sql_client() as sql_client,
        sql_client.execute_query(
            "SELECT id, _deleted FROM quickbooks_company_a_invoices WHERE _deleted = 0"
        ) as cur,
    ):
        rows2 = cur.fetchall()
        # Both records remain in destination table
        assert len(rows2) == 2


def test_cdc_deletion_two_run_pipeline(sample_invoice, tmp_path):
    """Verify CDC tombstone physically deletes rows in destination table on merge."""
    fake_client = FakeQuickBooksClient(
        invoices=[sample_invoice],
        cdc_records=[],
        realm_id="company_cdc",
    )

    db_path = (tmp_path / "qb_cdc.db").as_posix()
    pipeline = dlt.pipeline(
        pipeline_name="test_qb_cdc_pipeline",
        destination=dlt.destinations.sqlalchemy(f"sqlite:///{db_path}"),
        pipelines_dir=str(tmp_path / "pipelines"),
    )

    # Run 1: Load invoice 101
    pipeline.run(quickbooks_source(client=fake_client, entities=["Invoice"]))

    with (
        pipeline.sql_client() as sql_client,
        sql_client.execute_query("SELECT id FROM quickbooks_company_cdc_invoices") as cur,
    ):
        rows1 = cur.fetchall()
        assert len(rows1) == 1
        assert rows1[0][0] == "quickbooks:company_cdc:invoice:101"

    # Run 2: Invoice removed and reported deleted via CDC
    fake_client.invoices = []
    fake_client.cdc_records = [{"Id": "101", "status": "Deleted", "_entity_type": "Invoice"}]
    pipeline.run(quickbooks_source(client=fake_client, entities=["Invoice"]))

    with (
        pipeline.sql_client() as sql_client,
        sql_client.execute_query("SELECT id FROM quickbooks_company_cdc_invoices") as cur,
    ):
        rows2 = cur.fetchall()
        # DLT hard_delete removed the row on merge
        assert len(rows2) == 0


def test_cdc_failure_fallback_to_active_sweep_two_runs(sample_invoice, tmp_path):
    """Verify that 30-day CDC fault (3220) falls back to active ID sweep and catches deletes."""
    inv1 = dict(sample_invoice)
    inv2 = dict(sample_invoice)
    inv2["Id"] = "102"
    inv2["DocNumber"] = "INV-1002"

    fake_client = FakeQuickBooksClient(
        invoices=[inv1, inv2],
        cdc_records=[],
        realm_id="company_fallback",
    )

    db_path = (tmp_path / "qb_fallback.db").as_posix()
    pipeline = dlt.pipeline(
        pipeline_name="test_qb_fallback_pipeline",
        destination=dlt.destinations.sqlalchemy(f"sqlite:///{db_path}"),
        pipelines_dir=str(tmp_path / "pipelines"),
    )

    # Run 1: Initial load (invoices 101 and 102)
    pipeline.run(quickbooks_source(client=fake_client, entities=["Invoice"]))
    assert fake_client.active_id_calls == []  # Full walk used its own IDs

    with (
        pipeline.sql_client() as sql_client,
        sql_client.execute_query("SELECT id FROM quickbooks_company_fallback_invoices") as cur,
    ):
        assert len(cur.fetchall()) == 2

    # Run 2: Invoice 101 deleted (102 active), and CDC raises 30-day Unsupported Operation (500)
    fake_client.invoices = [inv2]
    fake_client.cdc_error = QuickBooksAPIError(
        "QuickBooks CDC fault (code 500)",
        fault_code="500",
        cdc_window_expired=True,
    )

    pipeline.run(quickbooks_source(client=fake_client, entities=["Invoice"]))
    assert fake_client.active_id_calls == ["Invoice"]

    with (
        pipeline.sql_client() as sql_client,
        sql_client.execute_query("SELECT id FROM quickbooks_company_fallback_invoices") as cur,
    ):
        # Fallback sweep caught invoice 101 deletion; only invoice 102 remains in destination
        rows = cur.fetchall()
        assert len(rows) == 1
        assert rows[0][0] == "quickbooks:company_fallback:invoice:102"


def test_cdc_non_window_error_raises_instead_of_sweeping(sample_invoice, tmp_path):
    """Verify 403/401/unexpected errors on /cdc raise rather than masking into a full sweep."""
    fake_client = FakeQuickBooksClient(
        invoices=[sample_invoice],
        realm_id="company_cdc_err",
    )

    db_path = (tmp_path / "qb_cdc_err.db").as_posix()
    pipeline = dlt.pipeline(
        pipeline_name="test_qb_cdc_err",
        destination=dlt.destinations.sqlalchemy(f"sqlite:///{db_path}"),
        pipelines_dir=str(tmp_path / "pipelines"),
    )
    pipeline.run(quickbooks_source(client=fake_client, entities=["Invoice"]))

    fake_client.cdc_error = QuickBooksAPIError("QuickBooks API returned error 403", status_code=403)
    with pytest.raises(Exception, match="error 403"):
        pipeline.run(quickbooks_source(client=fake_client, entities=["Invoice"]))
    assert fake_client.active_id_calls == []


def test_deleting_last_record_purges_it_via_active_sweep(sample_invoice, tmp_path):
    """Verify failed sweep preserves record, while confirmed empty sweep purges last record."""
    fake_client = FakeQuickBooksClient(
        invoices=[sample_invoice],
        realm_id="company_empty_sweep",
    )

    db_path = (tmp_path / "qb_empty_sweep.db").as_posix()
    pipeline = dlt.pipeline(
        pipeline_name="test_qb_empty_sweep_pipeline",
        destination=dlt.destinations.sqlalchemy(f"sqlite:///{db_path}"),
        pipelines_dir=str(tmp_path / "pipelines"),
    )

    # Run 1: Load invoice 101
    pipeline.run(quickbooks_source(client=fake_client, entities=["Invoice"]))

    with (
        pipeline.sql_client() as sql_client,
        sql_client.execute_query("SELECT id FROM quickbooks_company_empty_sweep_invoices") as cur,
    ):
        assert len(cur.fetchall()) == 1

    # Run 2: Active sweep query raises an API error -> record preserved
    fake_client.invoices = []
    fake_client.cdc_error = QuickBooksAPIError(
        "CDC fault (500)",
        fault_code="500",
        cdc_window_expired=True,
    )
    fake_client.active_ids_error = QuickBooksAPIError("QBO server error 503", status_code=503)
    with pytest.raises(Exception, match="QBO server error 503"):
        pipeline.run(quickbooks_source(client=fake_client, entities=["Invoice"]))

    with (
        pipeline.sql_client() as sql_client,
        sql_client.execute_query("SELECT id FROM quickbooks_company_empty_sweep_invoices") as cur,
    ):
        assert len(cur.fetchall()) == 1

    # Run 3: Sweep succeeds with empty active set -> last invoice is purged
    fake_client.active_ids_error = None
    pipeline.run(quickbooks_source(client=fake_client, entities=["Invoice"]))

    with (
        pipeline.sql_client() as sql_client,
        sql_client.execute_query("SELECT id FROM quickbooks_company_empty_sweep_invoices") as cur,
    ):
        assert len(cur.fetchall()) == 0


def test_multi_company_realm_isolation(sample_invoice, tmp_path):
    """Verify two companies use separate resource tables and deleting one never affects other."""
    client_a = FakeQuickBooksClient(invoices=[sample_invoice], realm_id="company_aaa")

    inv_b = dict(sample_invoice)
    inv_b["Id"] = "101"  # Same raw Id!
    inv_b["DocNumber"] = "INV-CORP-B"
    client_b = FakeQuickBooksClient(invoices=[inv_b], realm_id="company_bbb")

    db_path = (tmp_path / "qb_multi.db").as_posix()
    pipeline = dlt.pipeline(
        pipeline_name="test_qb_multi_company",
        destination=dlt.destinations.sqlalchemy(f"sqlite:///{db_path}"),
        pipelines_dir=str(tmp_path / "pipelines"),
    )

    pipeline.run(quickbooks_source(client=client_a, entities=["Invoice"]))
    pipeline.run(quickbooks_source(client=client_b, entities=["Invoice"]))

    with (
        pipeline.sql_client() as sql_client,
        sql_client.execute_query("SELECT id FROM quickbooks_company_aaa_invoices") as cur_a,
        sql_client.execute_query("SELECT id FROM quickbooks_company_bbb_invoices") as cur_b,
    ):
        rows_a = cur_a.fetchall()
        rows_b = cur_b.fetchall()
        assert [r[0] for r in rows_a] == ["quickbooks:company_aaa:invoice:101"]
        assert [r[0] for r in rows_b] == ["quickbooks:company_bbb:invoice:101"]

    # Delete company A's invoice; company B's table and rows remain untouched across re-sync
    client_a.invoices = []
    client_a.cdc_records = [{"Id": "101", "status": "Deleted", "_entity_type": "Invoice"}]
    pipeline.run(quickbooks_source(client=client_a, entities=["Invoice"]))
    pipeline.run(quickbooks_source(client=client_b, entities=["Invoice"]))

    with (
        pipeline.sql_client() as sql_client,
        sql_client.execute_query("SELECT id FROM quickbooks_company_aaa_invoices") as cur_a,
        sql_client.execute_query("SELECT id FROM quickbooks_company_bbb_invoices") as cur_b,
    ):
        assert len(cur_a.fetchall()) == 0
        assert [r[0] for r in cur_b.fetchall()] == ["quickbooks:company_bbb:invoice:101"]


# ── 4. Client Syntax & Backoff Tests ──────────────────────────────────────────


def test_client_headers_and_query_syntax():
    client = QuickBooksClient(
        realm_id="12345",
        client_id="cid",
        client_secret="csec",
        refresh_token="rtok",
        access_token="test_bearer_token",
    )

    headers = client._get_auth_headers()
    assert headers["Authorization"] == "Bearer test_bearer_token"
    assert headers["Accept"] == "application/json"
    assert headers["Content-Type"] == "application/json"


def test_parse_retry_after_valid_numbers():
    assert _parse_retry_after({"Retry-After": "5"}) == 5.0
    assert _parse_retry_after({"retry-after": "2.5"}) == 2.5
    assert _parse_retry_after({"Retry-After": 10}) == 10.0


def test_parse_retry_after_invalid_returns_none():
    assert _parse_retry_after({"Retry-After": "-1"}) is None
    assert _parse_retry_after({"Retry-After": "0"}) is None
    assert _parse_retry_after({"Retry-After": "nan"}) is None
    assert _parse_retry_after({"Retry-After": "inf"}) is None
    assert _parse_retry_after({"Retry-After": "invalid"}) is None
    assert _parse_retry_after({}) is None
    assert _parse_retry_after(None) is None
    assert _parse_retry_after({"other-header": "foo"}) is None


def test_client_rejects_absolute_url():
    """Verify QuickBooksClient rejects arbitrary absolute URLs to protect bearer token."""
    client = QuickBooksClient(
        realm_id="12345",
        access_token="secret_token",
    )
    with pytest.raises(ValueError, match="QuickBooks API requests must use a relative path"):
        client.request("GET", "https://malicious-site.com/steal_token")


def test_toggling_include_private_notes_forces_full_resync(sample_invoice, tmp_path):
    """Verify turning include_private_notes off forces a full pass and removes prior notes."""
    client = FakeQuickBooksClient(invoices=[sample_invoice], realm_id="company_notes_toggle")

    db_path = (tmp_path / "qb_notes.db").as_posix()
    pipeline = dlt.pipeline(
        pipeline_name="test_qb_notes_toggle",
        destination=dlt.destinations.sqlalchemy(f"sqlite:///{db_path}"),
        pipelines_dir=str(tmp_path / "pipelines"),
    )

    # Run 1: Sync with private notes enabled
    pipeline.run(quickbooks_source(client=client, entities=["Invoice"], include_private_notes=True))

    with (
        pipeline.sql_client() as sql_client,
        sql_client.execute_query(
            "SELECT content FROM quickbooks_company_notes_toggle_invoices"
        ) as cur,
    ):
        content1 = cur.fetchone()[0]
        assert "Approved by CFO." in content1

    # Run 2: Turn private notes off without modifying invoice timestamp -> forces full pass
    pipeline.run(
        quickbooks_source(client=client, entities=["Invoice"], include_private_notes=False)
    )

    assert client.fetch_calls[-1] == ("Invoice", None)
    with (
        pipeline.sql_client() as sql_client,
        sql_client.execute_query(
            "SELECT content FROM quickbooks_company_notes_toggle_invoices"
        ) as cur,
    ):
        content2 = cur.fetchone()[0]
        assert "Approved by CFO." not in content2


def test_rate_limit_429_stops_immediately_without_sleeping(monkeypatch):
    """Verify HTTP 429 raises QuickBooksRateLimitError immediately without sleeping."""
    client = QuickBooksClient(realm_id="12345", access_token="tok")

    class Resp429:
        def __init__(self):
            self.status_code = 429
            self.headers = {"Retry-After": "120"}
            self.text = "Too Many Requests"

    sleep_calls = []
    monkeypatch.setattr(
        "cognee_community_connector_quickbooks.client.time.sleep",
        lambda secs: sleep_calls.append(secs),
    )
    monkeypatch.setattr(client.session, "request", lambda *args, **kwargs: Resp429())

    with pytest.raises(QuickBooksRateLimitError) as exc_info:
        client.request("GET", "query")

    assert exc_info.value.retry_after == 120.0
    assert sleep_calls == []


def test_rate_limit_partial_progress_resumes_next_run(sample_invoice, tmp_path):
    """Verify 429 during fetch saves partial cursor/rows and resumes remaining items next run."""
    inv1 = dict(sample_invoice)
    inv2 = dict(sample_invoice)
    inv2["Id"] = "102"
    inv2["DocNumber"] = "INV-1002"
    inv2["MetaData"] = {
        "CreateTime": "2024-04-02T10:00:00Z",
        "LastUpdatedTime": "2024-04-02T11:00:00Z",
    }
    inv3 = dict(sample_invoice)
    inv3["Id"] = "103"
    inv3["DocNumber"] = "INV-1003"
    inv3["MetaData"] = {
        "CreateTime": "2024-04-03T10:00:00Z",
        "LastUpdatedTime": "2024-04-03T11:00:00Z",
    }

    # Rate limit after yielding 2 items on Run 1
    client = FakeQuickBooksClient(
        invoices=[inv1, inv2, inv3],
        realm_id="company_429",
        rate_limit_after=2,
    )

    db_path = (tmp_path / "qb_429.db").as_posix()
    pipeline = dlt.pipeline(
        pipeline_name="test_qb_429_resume",
        destination=dlt.destinations.sqlalchemy(f"sqlite:///{db_path}"),
        pipelines_dir=str(tmp_path / "pipelines"),
    )

    pipeline.run(quickbooks_source(client=client, entities=["Invoice"]))

    with (
        pipeline.sql_client() as sql_client,
        sql_client.execute_query(
            "SELECT qbo_id FROM quickbooks_company_429_invoices ORDER BY qbo_id"
        ) as cur,
    ):
        assert [r[0] for r in cur.fetchall()] == ["101", "102"]

    # Run 2: Rate limit lifted; resumes from inv2's cursor and loads inv3
    client.rate_limit_after = None
    pipeline.run(quickbooks_source(client=client, entities=["Invoice"]))

    assert client.fetch_calls[-1] == ("Invoice", "2024-04-02T11:00:00Z")
    with (
        pipeline.sql_client() as sql_client,
        sql_client.execute_query(
            "SELECT qbo_id FROM quickbooks_company_429_invoices ORDER BY qbo_id"
        ) as cur,
    ):
        assert [r[0] for r in cur.fetchall()] == ["101", "102", "103"]


def test_api_error_message_excludes_response_body(monkeypatch):
    """Verify QuickBooksAPIError includes status and fault code only, never raw body."""
    client = QuickBooksClient(realm_id="12345", access_token="tok", max_retries=0)

    class Resp400:
        status_code = 400
        text = '{"Fault": {"Error": [{"code": "2050", "Detail": "SENSITIVE_CUSTOMER_DATA"}]}}'

        def json(self):
            return {
                "Fault": {
                    "Error": [
                        {"code": "2050", "Message": "Bad", "Detail": "SENSITIVE_CUSTOMER_DATA"}
                    ]
                }
            }

    monkeypatch.setattr(client.session, "request", lambda *args, **kwargs: Resp400())

    with pytest.raises(QuickBooksAPIError) as exc_info:
        client.request("GET", "query")

    msg = str(exc_info.value)
    assert "400" in msg
    assert "2050" in msg
    assert "SENSITIVE_CUSTOMER_DATA" not in msg


def test_client_does_not_read_process_env(monkeypatch):
    """Verify QuickBooksClient requires explicit arguments and ignores process QB_* env vars."""
    monkeypatch.setenv("QB_REALM_ID", "env_realm")
    monkeypatch.setenv("QB_ACCESS_TOKEN", "env_token")
    monkeypatch.setenv("QB_SANDBOX", "false")

    with pytest.raises(ValueError, match="realm_id"):
        QuickBooksClient(realm_id="")

    client = QuickBooksClient(realm_id="explicit_realm", sandbox=False)
    assert client.api_base == f"{PRODUCTION_BASE_URL}/v3/company/explicit_realm"
    assert client.access_token is None
    with pytest.raises(QuickBooksAuthError, match="No access token"):
        client._get_auth_headers()

    sb_client = QuickBooksClient(realm_id="sb_realm", sandbox=True)
    assert sb_client.api_base == f"{SANDBOX_BASE_URL}/v3/company/sb_realm"


def test_cdc_fault_raises_quickbooks_api_error(monkeypatch):
    """Verify Intuit CDC Fault response raises QuickBooksAPIError with accurate expiry flag."""
    client = QuickBooksClient(realm_id="12345", access_token="tok")

    window_fault_payload = {
        "CDCResponse": [
            {
                "Fault": {
                    "Error": [
                        {
                            "Message": "Unsupported Operation",
                            "Detail": (
                                "Operation cdc with changedSince date 2020-01-01T00:00:00Z "
                                "which is older than fixed days is not supported."
                            ),
                            "code": "500",
                        }
                    ],
                    "type": "ValidationFault",
                }
            }
        ]
    }

    monkeypatch.setattr(client, "request", lambda method, path, params=None: window_fault_payload)

    with pytest.raises(QuickBooksAPIError, match="QuickBooks CDC fault") as exc_info:
        client.fetch_cdc(["Invoice"], changed_since="2020-01-01T00:00:00Z")
    assert exc_info.value.fault_code == "500"
    assert exc_info.value.cdc_window_expired is True

    other_fault_payload = {
        "CDCResponse": [
            {
                "Fault": {
                    "Error": [
                        {
                            "Message": "Authorization Failure",
                            "code": "5020",
                        }
                    ],
                }
            }
        ]
    }
    monkeypatch.setattr(client, "request", lambda method, path, params=None: other_fault_payload)
    with pytest.raises(QuickBooksAPIError) as other_exc:
        client.fetch_cdc(["Invoice"], changed_since="2026-01-01T00:00:00Z")
    assert other_exc.value.fault_code == "5020"
    assert other_exc.value.cdc_window_expired is False


def test_token_refresh_callback_invoked(monkeypatch):
    """Verify on_token_refreshed callback receives rotated credentials."""
    refreshed_tokens = []

    def callback(access, refresh):
        refreshed_tokens.append((access, refresh))

    client = QuickBooksClient(
        realm_id="12345",
        client_id="cid",
        client_secret="csec",
        refresh_token="old_refresh",
        on_token_refreshed=callback,
    )

    class DummyResponse:
        status_code = 200

        def json(self):
            return {
                "access_token": "new_access_token_123",
                "refresh_token": "new_refresh_token_456",
            }

    monkeypatch.setattr(client.session, "post", lambda *args, **kwargs: DummyResponse())

    new_token = client.refresh_access_token()
    assert new_token == "new_access_token_123"
    assert client.get_tokens() == ("new_access_token_123", "new_refresh_token_456")
    assert refreshed_tokens == [("new_access_token_123", "new_refresh_token_456")]


def test_fetch_all_rejects_malformed_cursor():
    """Verify malformed cursor timestamps fail fast before building QBO SQL."""
    client = QuickBooksClient(realm_id="12345", access_token="tok")
    with pytest.raises(ValueError, match="Invalid last_updated_time"):
        list(client.fetch_all("Invoice", last_updated_time="2024-01-01' OR 1=1"))


def test_missing_id_skipped_and_cdc_entity_filtered(sample_invoice, tmp_path):
    """Verify records without Id are skipped and CDC only applies matching entity tombstones."""
    bad_inv = {"DocNumber": "BAD-NO-ID", "TotalAmt": 10.0}
    inv1 = dict(sample_invoice)

    client = FakeQuickBooksClient(
        invoices=[bad_inv, inv1],
        cdc_records=[],
        realm_id="company_filter",
    )

    db_path = (tmp_path / "qb_filter.db").as_posix()
    pipeline = dlt.pipeline(
        pipeline_name="test_qb_filter",
        destination=dlt.destinations.sqlalchemy(f"sqlite:///{db_path}"),
        pipelines_dir=str(tmp_path / "pipelines"),
    )
    pipeline.run(quickbooks_source(client=client, entities=["Invoice"]))

    # Run 2: CDC reports a deleted Bill with Id=101; must NOT delete Invoice 101!
    client.cdc_records = [{"Id": "101", "status": "Deleted", "_entity_type": "Bill"}]
    pipeline.run(quickbooks_source(client=client, entities=["Invoice"]))

    with (
        pipeline.sql_client() as sql_client,
        sql_client.execute_query(
            "SELECT id FROM quickbooks_company_filter_invoices WHERE _deleted = 0"
        ) as cur,
    ):
        rows = cur.fetchall()
        assert len(rows) == 1
        assert rows[0][0] == "quickbooks:company_filter:invoice:101"


def test_check_active_guard_aborts_sync(sample_invoice, tmp_path):
    """Verify check_active callback can abort sync between yielded records."""
    client = FakeQuickBooksClient(invoices=[sample_invoice], realm_id="company_guard_cb")

    def revoked():
        raise RuntimeError("Credential revoked")

    db_path = (tmp_path / "qb_cb.db").as_posix()
    pipeline = dlt.pipeline(
        pipeline_name="test_qb_cb",
        destination=dlt.destinations.sqlalchemy(f"sqlite:///{db_path}"),
        pipelines_dir=str(tmp_path / "pipelines"),
    )
    with pytest.raises(Exception, match="Credential revoked"):
        pipeline.run(quickbooks_source(client=client, entities=["Invoice"], check_active=revoked))


def test_cdc_truncation_at_1000_falls_back_to_active_sweep(sample_invoice, tmp_path):
    """Verify CDC hitting Intuit's 1000-object cap triggers active ID sweep fallback."""
    inv1 = dict(sample_invoice)
    inv2 = dict(sample_invoice)
    inv2["Id"] = "102"
    inv2["DocNumber"] = "INV-1002"

    client = FakeQuickBooksClient(
        invoices=[inv1, inv2],
        cdc_records=[],
        realm_id="company_cdc_cap",
    )

    db_path = (tmp_path / "qb_cdc_cap.db").as_posix()
    pipeline = dlt.pipeline(
        pipeline_name="test_qb_cdc_cap",
        destination=dlt.destinations.sqlalchemy(f"sqlite:///{db_path}"),
        pipelines_dir=str(tmp_path / "pipelines"),
    )

    # Run 1: Load 101 and 102
    pipeline.run(quickbooks_source(client=client, entities=["Invoice"]))

    # Run 2: 102 deleted, but CDC returns 1000 unrelated changes (truncated before 102)
    client.invoices = [inv1]
    client.cdc_records = [
        {"Id": str(5000 + i), "status": "Updated", "_entity_type": "Invoice"} for i in range(1000)
    ]
    pipeline.run(quickbooks_source(client=client, entities=["Invoice"]))

    with (
        pipeline.sql_client() as sql_client,
        sql_client.execute_query("SELECT id FROM quickbooks_company_cdc_cap_invoices") as cur,
    ):
        rows = cur.fetchall()
        assert len(rows) == 1
        assert rows[0][0] == "quickbooks:company_cdc_cap:invoice:101"


def test_fetch_all_uses_keyset_pagination_without_offset_skip(monkeypatch):
    """Verify fetch_all pages by LastUpdatedTime cursor instead of shifting STARTPOSITION."""
    client = QuickBooksClient(realm_id="12345", access_token="tok")
    queries: list[str] = []

    pages = [
        [
            {"Id": "101", "MetaData": {"LastUpdatedTime": "2024-04-01T10:00:00Z"}},
            {"Id": "102", "MetaData": {"LastUpdatedTime": "2024-04-02T10:00:00Z"}},
        ],
        [
            {"Id": "102", "MetaData": {"LastUpdatedTime": "2024-04-02T10:00:00Z"}},
            {"Id": "103", "MetaData": {"LastUpdatedTime": "2024-04-03T10:00:00Z"}},
        ],
        [
            {"Id": "103", "MetaData": {"LastUpdatedTime": "2024-04-03T10:00:00Z"}},
        ],
    ]

    def fake_query(q):
        queries.append(q)
        return pages.pop(0)

    monkeypatch.setattr(client, "query", fake_query)
    items = list(client.fetch_all("Invoice", page_size=2))

    assert [i["Id"] for i in items] == ["101", "102", "103"]
    assert "ORDERBY MetaData.LastUpdatedTime" in queries[0]
    assert "ORDER BY" not in queries[0]
    assert "STARTPOSITION" not in queries[0]
    assert "WHERE MetaData.LastUpdatedTime >= '2024-04-02T10:00:00Z'" in queries[1]
    assert "ORDERBY MetaData.LastUpdatedTime" in queries[1]
    assert "STARTPOSITION" not in queries[1]
    assert "WHERE MetaData.LastUpdatedTime >= '2024-04-03T10:00:00Z'" in queries[2]


def test_fetch_active_ids_uses_keyset_id_pagination(monkeypatch):
    """Verify fetch_active_ids pages with QBO-valid MetaData.LastUpdatedTime keyset cursor."""
    client = QuickBooksClient(realm_id="12345", access_token="tok")
    queries: list[str] = []

    pages = [
        [
            {"Id": "101", "MetaData": {"LastUpdatedTime": "2024-04-01T10:00:00Z"}},
            {"Id": "102", "MetaData": {"LastUpdatedTime": "2024-04-02T10:00:00Z"}},
        ],
        [
            {"Id": "102", "MetaData": {"LastUpdatedTime": "2024-04-02T10:00:00Z"}},
            {"Id": "103", "MetaData": {"LastUpdatedTime": "2024-04-03T10:00:00Z"}},
        ],
        [{"Id": "103", "MetaData": {"LastUpdatedTime": "2024-04-03T10:00:00Z"}}],
    ]

    def fake_query(q):
        queries.append(q)
        return pages.pop(0)

    monkeypatch.setattr(client, "query", fake_query)
    ids = client.fetch_active_ids("Invoice", page_size=2)

    assert ids == {"101", "102", "103"}
    assert "ORDERBY MetaData.LastUpdatedTime MAXRESULTS 2" in queries[0]
    assert "WHERE MetaData.LastUpdatedTime >= '2024-04-02T10:00:00Z'" in queries[1]
    assert all("ORDER BY" not in q for q in queries)
    assert all("WHERE Id >" not in q for q in queries)
    assert all("STARTPOSITION" not in q for q in queries)


def test_401_retry_does_not_mask_downstream_api_error_as_auth_error(monkeypatch):
    """Verify 404/5xx/429 on retried call after successful refresh is NOT wrapped as AuthError."""
    client = QuickBooksClient(
        realm_id="12345",
        client_id="cid",
        client_secret="csec",
        refresh_token="rtok",
        access_token="expired_tok",
        max_retries=0,
    )

    class Resp:
        def __init__(self, status_code, text="", content=b"{}"):
            self.status_code = status_code
            self.text = text
            self.content = content

        def json(self):
            return {}

    responses = iter([Resp(401, "Unauthorized"), Resp(503, "Service Unavailable")])
    monkeypatch.setattr(client.session, "request", lambda *args, **kwargs: next(responses))
    monkeypatch.setattr(
        client, "refresh_access_token", lambda: setattr(client, "access_token", "new")
    )

    with pytest.raises(QuickBooksAPIError, match="server error 503"):
        client.request("GET", "query")


def test_401_refresh_failure_raises_auth_error(monkeypatch):
    """Verify failure during refresh_access_token on 401 raises QuickBooksAuthError."""
    client = QuickBooksClient(
        realm_id="12345",
        client_id="cid",
        client_secret="csec",
        refresh_token="rtok",
        access_token="expired_tok",
        max_retries=0,
    )

    class Resp401:
        status_code = 401
        text = "Unauthorized"
        content = b""

    monkeypatch.setattr(client.session, "request", lambda *args, **kwargs: Resp401())

    def fail_refresh():
        raise RuntimeError("invalid_grant")

    monkeypatch.setattr(client, "refresh_access_token", fail_refresh)

    with pytest.raises(QuickBooksAuthError, match="Authentication failed on 401 retry"):
        client.request("GET", "query")


def test_token_refresh_callback_failure_propagates(monkeypatch):
    """Verify failed on_token_refreshed persistence callback raises rather than hiding error."""

    def failing_save(access, refresh):
        raise OSError("Vault write failed")

    client = QuickBooksClient(
        realm_id="12345",
        client_id="cid",
        client_secret="csec",
        refresh_token="old_refresh",
        on_token_refreshed=failing_save,
    )

    class DummyResponse:
        status_code = 200

        def json(self):
            return {"access_token": "new_access", "refresh_token": "new_refresh"}

    monkeypatch.setattr(client.session, "post", lambda *args, **kwargs: DummyResponse())

    with pytest.raises(OSError, match="Vault write failed"):
        client.refresh_access_token()


def test_token_provider_acquires_and_refreshes_on_401_without_refresh_token(monkeypatch):
    """Verify external token_provider supplies initial token and refreshes on 401."""
    issued = iter(["short_tok_1", "short_tok_2"])
    provider_calls = 0

    def provider() -> str:
        nonlocal provider_calls
        provider_calls += 1
        return next(issued)

    client = QuickBooksClient(realm_id="12345", token_provider=provider, max_retries=0)
    seen_auth_headers: list[str] = []

    class Resp:
        def __init__(self, status_code: int, payload: dict):
            self.status_code = status_code
            self._payload = payload
            self.content = b"{}"
            self.text = "{}"

        def json(self):
            return self._payload

    def fake_request(method, url, headers=None, **kwargs):
        seen_auth_headers.append(headers["Authorization"])
        if len(seen_auth_headers) == 1:
            return Resp(401, {"Fault": {"Error": [{"code": "270"}]}})
        return Resp(200, {"QueryResponse": {"Invoice": [{"Id": "101"}]}})

    monkeypatch.setattr(client.session, "request", fake_request)

    rows = client.query("SELECT * FROM Invoice")
    assert rows == [{"Id": "101"}]
    assert provider_calls == 2
    assert seen_auth_headers == ["Bearer short_tok_1", "Bearer short_tok_2"]


def test_token_provider_passed_through_quickbooks_source_mid_sync_401(
    monkeypatch, sample_invoice, sample_bill, tmp_path
):
    """Verify quickbooks_source with token_provider survives mid-sync 401 across resources."""
    issued = iter(["tok_1", "tok_2"])
    provider_calls = 0

    def provider() -> str:
        nonlocal provider_calls
        provider_calls += 1
        return next(issued)

    class Resp:
        def __init__(self, status_code: int, payload: dict):
            self.status_code = status_code
            self._payload = payload
            self.content = b"{}"
            self.text = "{}"

        def json(self):
            return self._payload

    calls: list[tuple[str, str]] = []

    def fake_request(self, method, url, headers=None, params=None, **kwargs):
        auth = headers["Authorization"]
        query_str = (params or {}).get("query", "")
        calls.append((auth, query_str))
        if "FROM Invoice" in query_str:
            return Resp(200, {"QueryResponse": {"Invoice": [sample_invoice]}})
        if "FROM Bill" in query_str and auth == "Bearer tok_1":
            return Resp(401, {})
        if "FROM Bill" in query_str and auth == "Bearer tok_2":
            return Resp(200, {"QueryResponse": {"Bill": [sample_bill]}})
        raise AssertionError(f"Unexpected call auth={auth} query={query_str}")

    monkeypatch.setattr("requests.Session.request", fake_request)

    source = quickbooks_source(
        realm_id="realm_tp",
        entities=["Invoice", "Bill"],
        token_provider=provider,
    )
    db_path = (tmp_path / "qb_tp.db").as_posix()
    pipeline = dlt.pipeline(
        pipeline_name="test_qb_token_provider",
        destination=dlt.destinations.sqlalchemy(f"sqlite:///{db_path}"),
        pipelines_dir=str(tmp_path / "pipelines"),
    )
    pipeline.run(source)

    assert provider_calls == 2
    assert source.cognee_sync_stats["failed_auth"] == 0
    assert [c[0] for c in calls] == ["Bearer tok_1", "Bearer tok_1", "Bearer tok_2"]
    with (
        pipeline.sql_client() as sql_client,
        sql_client.execute_query("SELECT qbo_id FROM quickbooks_realm_tp_invoices") as cur_inv,
        sql_client.execute_query("SELECT qbo_id FROM quickbooks_realm_tp_bills") as cur_bill,
    ):
        assert [r[0] for r in cur_inv.fetchall()] == ["101"]
        assert [r[0] for r in cur_bill.fetchall()] == ["201"]


def test_static_access_token_initial_401_raises_auth_error(sample_invoice):
    """Verify initial 401 before any yielded records fails fast with QuickBooksAuthError."""
    from dlt.extract.exceptions import ResourceExtractionError

    client = FakeQuickBooksClient(
        invoices=[sample_invoice],
        realm_id="company_bad_tok",
        auth_error_after=0,
    )
    source = quickbooks_source(client=client, entities=["Invoice"])
    with pytest.raises(ResourceExtractionError, match="401") as exc_info:
        list(source.resources["quickbooks_company_bad_tok_invoices"])
    assert isinstance(exc_info.value.__cause__, QuickBooksAuthError)
    assert source.cognee_sync_stats["failed_auth"] == 1
    assert source.cognee_sync_stats["failed"] == 1


def test_static_access_token_mid_sync_expiry_saves_partial_progress_and_resumes(
    sample_invoice, tmp_path
):
    """Verify static access_token expiring mid-first-sync preserves rows & cursor to resume."""
    inv1 = dict(sample_invoice)
    inv2 = dict(sample_invoice)
    inv2["Id"] = "102"
    inv2["DocNumber"] = "INV-1002"
    inv2["MetaData"] = {
        "CreateTime": "2024-04-02T10:00:00Z",
        "LastUpdatedTime": "2024-04-02T11:00:00Z",
    }
    inv3 = dict(sample_invoice)
    inv3["Id"] = "103"
    inv3["DocNumber"] = "INV-1003"
    inv3["MetaData"] = {
        "CreateTime": "2024-04-03T10:00:00Z",
        "LastUpdatedTime": "2024-04-03T11:00:00Z",
    }

    # Static access token expires after yielding 2 records during big first sync
    client = FakeQuickBooksClient(
        invoices=[inv1, inv2, inv3],
        realm_id="company_mid_401",
        auth_error_after=2,
    )

    db_path = (tmp_path / "qb_mid_401.db").as_posix()
    pipeline = dlt.pipeline(
        pipeline_name="test_qb_mid_401_resume",
        destination=dlt.destinations.sqlalchemy(f"sqlite:///{db_path}"),
        pipelines_dir=str(tmp_path / "pipelines"),
    )

    source1 = quickbooks_source(client=client, entities=["Invoice"])
    pipeline.run(source1)

    assert source1.cognee_sync_stats["failed_auth"] == 1
    assert source1.cognee_sync_stats["failed"] == 1
    with (
        pipeline.sql_client() as sql_client,
        sql_client.execute_query(
            "SELECT qbo_id FROM quickbooks_company_mid_401_invoices ORDER BY qbo_id"
        ) as cur,
    ):
        assert [r[0] for r in cur.fetchall()] == ["101", "102"]

    # Run 2: Host supplies a fresh short-lived token; sync resumes from inv2 cursor to fetch inv3
    client.auth_error_after = None
    source2 = quickbooks_source(client=client, entities=["Invoice"])
    pipeline.run(source2)

    assert source2.cognee_sync_stats["failed_auth"] == 0
    assert client.fetch_calls[-1] == ("Invoice", "2024-04-02T11:00:00Z")
    with (
        pipeline.sql_client() as sql_client,
        sql_client.execute_query(
            "SELECT qbo_id FROM quickbooks_company_mid_401_invoices ORDER BY qbo_id"
        ) as cur,
    ):
        assert [r[0] for r in cur.fetchall()] == ["101", "102", "103"]


def test_static_access_token_multi_entity_expiry_preserves_prior_entity(
    sample_invoice, sample_bill, tmp_path
):
    """If Invoice syncs cleanly and Bill hits 401, Invoice rows/cursor are still committed."""
    client = FakeQuickBooksClient(
        invoices=[sample_invoice],
        bills=[sample_bill],
        realm_id="company_multi_401",
    )
    orig_fetch_all = client.fetch_all
    fail_bill = True

    def wrapped_fetch_all(entity_name, last_updated_time=None, page_size=100):
        if entity_name == "Bill" and fail_bill:
            client.fetch_calls.append((entity_name, last_updated_time))
            raise QuickBooksAuthError("QuickBooks authentication failed (401)")
        yield from orig_fetch_all(entity_name, last_updated_time, page_size)

    client.fetch_all = wrapped_fetch_all

    db_path = (tmp_path / "qb_multi_401.db").as_posix()
    pipeline = dlt.pipeline(
        pipeline_name="test_qb_multi_401",
        destination=dlt.destinations.sqlalchemy(f"sqlite:///{db_path}"),
        pipelines_dir=str(tmp_path / "pipelines"),
    )

    source1 = quickbooks_source(client=client, entities=["Invoice", "Bill"])
    pipeline.run(source1)

    assert source1.cognee_sync_stats["failed_auth"] == 1
    assert source1.cognee_sync_stats["failed"] == 1
    with (
        pipeline.sql_client() as sql_client,
        sql_client.execute_query("SELECT qbo_id FROM quickbooks_company_multi_401_invoices") as cur,
    ):
        assert [r[0] for r in cur.fetchall()] == ["101"]

    # Run 2: Fresh token; Invoice runs incrementally from cursor and Bill starts fresh (cursor None)
    fail_bill = False
    client.fetch_calls.clear()
    source2 = quickbooks_source(client=client, entities=["Invoice", "Bill"])
    pipeline.run(source2)

    assert ("Invoice", "2024-04-01T09:30:00Z") in client.fetch_calls
    assert ("Bill", None) in client.fetch_calls
    with (
        pipeline.sql_client() as sql_client,
        sql_client.execute_query("SELECT qbo_id FROM quickbooks_company_multi_401_bills") as cur,
    ):
        assert [r[0] for r in cur.fetchall()] == ["201"]


def test_malformed_json_responses_raise_structured_errors(monkeypatch):
    """Verify non-JSON 200 HTML/proxy responses raise QuickBooksAPIError / QuickBooksAuthError."""
    client = QuickBooksClient(
        realm_id="12345",
        client_id="cid",
        client_secret="csec",
        refresh_token="rtok",
        access_token="tok",
        max_retries=0,
    )

    class HtmlResp:
        status_code = 200
        content = b"<html>gateway</html>"
        text = "<html>gateway</html>"

        def json(self):
            raise ValueError("Expecting value")

    monkeypatch.setattr(client.session, "request", lambda *args, **kwargs: HtmlResp())
    with pytest.raises(QuickBooksAPIError, match="invalid JSON"):
        client.request("GET", "query")

    monkeypatch.setattr(client.session, "post", lambda *args, **kwargs: HtmlResp())
    with pytest.raises(QuickBooksAuthError, match="Invalid JSON response"):
        client.refresh_access_token()


def test_invalid_whitespace_bearer_token_rejected_without_echo():
    """Verify malformed whitespace/newline tokens fail validation without echoing secret."""
    secret = "tok_secret_value\nwith_newline"
    with pytest.raises(QuickBooksAuthError, match="invalid format") as exc_info:
        QuickBooksClient(realm_id="12345", access_token=secret)
    assert "tok_secret_value" not in str(exc_info.value)


def test_fetch_cdc_handles_null_containers_and_status_case(monkeypatch):
    """Verify JSON null CDCResponse/QueryResponse containers do not crash fetch_cdc."""
    client = QuickBooksClient(realm_id="12345", access_token="tok")

    monkeypatch.setattr(client, "request", lambda *args, **kwargs: {"CDCResponse": None})
    assert client.fetch_cdc(["Invoice"], changed_since="2024-04-01T00:00:00Z") == []

    monkeypatch.setattr(
        client,
        "request",
        lambda *args, **kwargs: {
            "CDCResponse": [
                {"QueryResponse": None},
                {"QueryResponse": [{"Invoice": [{"Id": "501", "Status": "Deleted"}]}]},
            ]
        },
    )
    recs = client.fetch_cdc(["Invoice"], changed_since="2024-04-01T00:00:00Z")
    assert recs == [{"Id": "501", "Status": "Deleted", "_entity_type": "Invoice"}]


def test_is_newer_timestamp_handles_dst_offsets():
    """Verify DST fall-back (-07:00 -> -08:00) advances cursor chronologically."""
    from cognee_community_connector_quickbooks.quickbooks import _is_newer_timestamp

    earlier = "2024-11-03T01:30:00-07:00"  # 08:30Z
    later = "2024-11-03T01:15:00-08:00"  # 09:15Z (chronologically newer, lexically smaller)
    assert _is_newer_timestamp(later, earlier) is True
    assert _is_newer_timestamp(earlier, later) is False


def test_sandbox_client_sets_sandbox_qbo_app_url(monkeypatch, sample_invoice):
    """Verify sandbox=True emits app.sandbox.qbo.intuit.com URL and False emits production."""
    sb_client = QuickBooksClient(realm_id="sb1", access_token="tok", sandbox=True)
    monkeypatch.setattr(sb_client, "fetch_all", lambda *args, **kwargs: iter([sample_invoice]))
    sb_rows = list(quickbooks_source(client=sb_client, entities=["Invoice"]))
    assert sb_rows[0]["url"].startswith("https://app.sandbox.qbo.intuit.com/app/invoice")

    prod_client = QuickBooksClient(realm_id="pr1", access_token="tok", sandbox=False)
    monkeypatch.setattr(prod_client, "fetch_all", lambda *args, **kwargs: iter([sample_invoice]))
    prod_rows = list(quickbooks_source(client=prod_client, entities=["Invoice"]))
    assert prod_rows[0]["url"].startswith("https://app.qbo.intuit.com/app/invoice")


def test_network_error_strips_url_and_query_params(monkeypatch):
    """Verify RequestException error messages keep only exception class, never URL/?query=."""
    import requests

    client = QuickBooksClient(
        realm_id="12345",
        client_id="cid",
        client_secret="csec",
        refresh_token="rtok",
        access_token="tok",
        max_retries=0,
    )

    def fail_request(*args, **kwargs):
        raise requests.ConnectionError(
            "HTTPSConnectionPool: Max retries for https://quickbooks.api.intuit.com/v3/company/12345/query?query=SELECT+*+FROM+Invoice"
        )

    monkeypatch.setattr(client.session, "request", fail_request)
    with pytest.raises(QuickBooksAPIError) as api_exc:
        client.request("GET", "query", params={"query": "SELECT * FROM Invoice"})
    assert str(api_exc.value) == "Network error (ConnectionError)."
    assert "?query=" not in str(api_exc.value)
    assert "SELECT" not in str(api_exc.value)

    def fail_refresh(*args, **kwargs):
        raise requests.Timeout("Read timed out connecting to https://oauth.platform.intuit.com")

    monkeypatch.setattr(client.session, "post", fail_refresh)
    with pytest.raises(QuickBooksAuthError) as auth_exc:
        client.refresh_access_token()
    assert str(auth_exc.value) == "Token refresh network error (Timeout)."
    assert "oauth.platform.intuit.com" not in str(auth_exc.value)


def test_quickbooks_source_rejects_raw_refresh_token_kwargs():
    """Verify quickbooks_source only accepts client, token_provider, or access_token."""
    with pytest.raises(TypeError):
        quickbooks_source(
            realm_id="12345",
            client_id="cid",
            client_secret="csec",
            refresh_token="rtok",
        )

    with pytest.raises(ValueError, match="token_provider"):
        quickbooks_source(realm_id="12345")


def test_cdc_changed_since_uses_prior_walk_start_and_handles_quiet_company(
    sample_invoice, tmp_path, monkeypatch
):
    """Verify CDC changedSince uses walk_started_at and skips /cdc proactively past 29 days."""
    from datetime import UTC, datetime, timedelta

    now = datetime.now(UTC)
    run1_start = (now - timedelta(days=2)).replace(microsecond=0)
    run2_start = (now - timedelta(days=1)).replace(microsecond=0)

    class FakeDatetime:
        current = run1_start

        @classmethod
        def now(cls, tz=None):
            return cls.current

        @classmethod
        def fromisoformat(cls, s):
            return datetime.fromisoformat(s)

    monkeypatch.setattr("cognee_community_connector_quickbooks.quickbooks.datetime", FakeDatetime)

    # Quiet company: latest invoice edit is 6 months old
    inv1 = dict(sample_invoice)
    inv1["MetaData"] = {
        "CreateTime": "2024-04-01T08:00:00Z",
        "LastUpdatedTime": "2024-04-01T09:30:00Z",
    }
    client = FakeQuickBooksClient(invoices=[inv1], realm_id="company_quiet")

    db_path = (tmp_path / "qb_quiet.db").as_posix()
    pipeline = dlt.pipeline(
        pipeline_name="test_qb_quiet",
        destination=dlt.destinations.sqlalchemy(f"sqlite:///{db_path}"),
        pipelines_dir=str(tmp_path / "pipelines"),
    )

    # Run 1: Syncs 2024 invoice; stores walk_started_at as cdc_since
    pipeline.run(quickbooks_source(client=client, entities=["Invoice"]))
    assert client.cdc_calls == []

    # Run 2: No entity edits at all -> CDC uses run1_start (2 days ago), NOT 2024!
    FakeDatetime.current = run2_start
    pipeline.run(quickbooks_source(client=client, entities=["Invoice"]))
    assert client.cdc_calls[-1] == (
        ["Invoice"],
        run1_start.isoformat().replace("+00:00", "Z"),
    )
    assert client.active_id_calls == []

    # Run 3: Advance 35 days past run2_start -> proactively skips /cdc and uses active ID sweep
    FakeDatetime.current = run2_start + timedelta(days=35)
    cdc_calls_before = len(client.cdc_calls)
    pipeline.run(quickbooks_source(client=client, entities=["Invoice"]))
    assert len(client.cdc_calls) == cdc_calls_before
    assert client.active_id_calls == ["Invoice"]
