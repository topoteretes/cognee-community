"""DLT source for QuickBooks Online (invoices, bills, credit memos, and financial notes).

Ingests financial ledgers into Cognee using Document Mode:
1. Formats transactions and line-item memos into semantic Markdown cards for LLM entity
   extraction and Knowledge Graph memory.
2. Supports incremental sync using QuickBooks `MetaData.LastUpdatedTime` cursor.
3. Supports resilient forget-on-delete: combines CDC API and confirmed active-ID sweeps to ensure
   stale records are never left behind if CDC fails or returns incomplete results.
4. Includes anti-corruption guardrails: if sweeps fail unexpectedly, deletion tombstone
   emission is aborted immediately to protect existing graph state.
5. Realm and resource isolation: uses `PIPELINE_SCOPE_ATTR` and realm-namespaced IDs to avoid
   cross-company state or cursor collision.
"""

from __future__ import annotations

import re
from collections.abc import Callable, Iterator
from datetime import UTC, datetime, timedelta
from typing import Any

from cognee.shared.logging_utils import get_logger
from cognee.tasks.ingestion import dlt_utils
from cognee.tasks.ingestion.dlt_utils import DOCUMENT_SOURCE_ATTR, PIPELINE_SCOPE_ATTR

from .client import (
    QuickBooksAPIError,
    QuickBooksAuthError,
    QuickBooksClient,
    QuickBooksRateLimitError,
)

logger = get_logger("quickbooks_connector")

DEFAULT_ID_PREFIX = "quickbooks"
QUICKBOOKS_SOURCE_NAME = "quickbooks"
INVOICES_SUFFIX = "invoices"
BILLS_SUFFIX = "bills"
MEMOS_SUFFIX = "memos"
CDC_MAX_OBJECTS = 1000
CDC_MAX_LOOKBACK_DAYS = 29

SUPPORTED_ENTITIES = ("Invoice", "Bill", "CreditMemo")

_EXTRA_HINT = (
    'The QuickBooks connector requires "dlt" and "requests": '
    'pip install "cognee-community-connector-quickbooks"'
)


CURRENCY_SYMBOLS: dict[str, str] = {
    "USD": "$",
    "CAD": "CA$",
    "EUR": "€",
    "GBP": "£",
    "JPY": "¥",
    "AUD": "A$",
    "CHF": "CHF ",
    "INR": "₹",
}


def _format_currency(amount: float | int | None, currency: str | None = None) -> str:
    """Format an amount and optional currency for human-readable display."""
    curr = currency.upper().strip() if currency else ""
    sym = CURRENCY_SYMBOLS.get(curr, f"{curr} ") if curr else ""
    suffix = f" {curr}" if curr else ""
    if amount is None:
        return f"{sym}0.00{suffix}".strip()
    try:
        val = float(amount)
        if val < 0:
            return f"-{sym}{abs(val):,.2f}{suffix}".strip()
        return f"{sym}{val:,.2f}{suffix}".strip()
    except (ValueError, TypeError):
        return f"{amount}{suffix}".strip()


def _get_nested(obj: dict[str, Any], *keys: str, default: Any = "") -> Any:
    """Safely traverse nested dictionary keys."""
    current: Any = obj
    for k in keys:
        if isinstance(current, dict):
            current = current.get(k)
        else:
            return default
    return current if current is not None else default


SANDBOX_APP_URL = "https://app.sandbox.qbo.intuit.com"
PRODUCTION_APP_URL = "https://app.qbo.intuit.com"


def _is_newer_timestamp(candidate: str, current: str | None) -> bool:
    """Compare Intuit ISO-8601 timestamps chronologically across DST offsets."""
    if current is None:
        return True
    try:
        cand_dt = datetime.fromisoformat(candidate)
        curr_dt = datetime.fromisoformat(current)
        if cand_dt.tzinfo is None:
            cand_dt = cand_dt.replace(tzinfo=UTC)
        if curr_dt.tzinfo is None:
            curr_dt = curr_dt.replace(tzinfo=UTC)
        return cand_dt > curr_dt
    except ValueError:
        return candidate > current


def _is_within_cdc_window(since: str, days: int = CDC_MAX_LOOKBACK_DAYS) -> bool:
    """Return False when changedSince is older than Intuit's 30-day CDC look-back window."""
    try:
        since_dt = datetime.fromisoformat(since)
        if since_dt.tzinfo is None:
            since_dt = since_dt.replace(tzinfo=UTC)
        return (datetime.now(UTC) - since_dt) <= timedelta(days=days)
    except ValueError:
        return True


def _qbo_app_base(sandbox: bool = False) -> str:
    return SANDBOX_APP_URL if sandbox else PRODUCTION_APP_URL


def _invoice_to_card(
    invoice: dict[str, Any],
    id_prefix: str = DEFAULT_ID_PREFIX,
    include_private_notes: bool = False,
    default_currency: str | None = None,
    sandbox: bool = False,
) -> dict[str, Any]:
    """Render a QuickBooks Invoice into a semantic Markdown card."""
    raw_id = str(invoice.get("Id", ""))
    doc_num = invoice.get("DocNumber") or raw_id
    customer_name = _get_nested(invoice, "CustomerRef", "name") or "Unknown Customer"
    currency = _get_nested(invoice, "CurrencyRef", "value") or default_currency
    total_amt = invoice.get("TotalAmt", 0.0)
    balance = invoice.get("Balance", 0.0)
    txn_date = invoice.get("TxnDate", "")
    due_date = invoice.get("DueDate", "")
    customer_memo = _get_nested(invoice, "CustomerMemo", "value") or ""
    private_note = invoice.get("PrivateNote") or ""

    balance_val = float(balance or 0)
    status = (
        "PAID" if balance_val <= 0.0 else f"OPEN (Balance: {_format_currency(balance, currency)})"
    )

    lines: list[str] = [
        f"# Invoice #{doc_num}: {customer_name}",
        "- **Entity:** Invoice",
        f"- **Customer:** {customer_name}",
        f"- **Total Amount:** {_format_currency(total_amt, currency)}",
        f"- **Payment Status:** {status}",
        f"- **Transaction Date:** {txn_date or 'N/A'}",
        f"- **Due Date:** {due_date or 'N/A'}",
    ]

    if customer_memo:
        lines.extend(["", "## Customer Memo", customer_memo])

    if include_private_notes and private_note:
        lines.extend(["", "## Private Notes", private_note])

    # Extract sales line items
    raw_lines = invoice.get("Line") or []
    item_rows: list[str] = []
    for line in raw_lines:
        detail_type = line.get("DetailType", "")
        amt = line.get("Amount")
        desc = line.get("Description") or ""

        if detail_type == "SalesItemLineDetail":
            item_detail = line.get("SalesItemLineDetail", {})
            item_name = _get_nested(item_detail, "ItemRef", "name") or desc or "Item"
            unit_price = item_detail.get("UnitPrice")
            qty = item_detail.get("Qty", 1)

            entry = f"- **{item_name}**"
            if unit_price is not None:
                entry += f" - {qty} @ {_format_currency(unit_price, currency)}"
            if amt is not None:
                entry += f" (Total: {_format_currency(amt, currency)})"
            if desc and desc != item_name:
                entry += f" — *{desc}*"
            item_rows.append(entry)
        elif detail_type == "SubTotalLineDetail":
            continue
        elif desc or amt:
            fallback_label = desc or "Line item"
            item_rows.append(f"- {fallback_label}: {_format_currency(amt, currency)}")

    if item_rows:
        lines.extend(["", "## Line Items", *item_rows])

    return {
        "id": f"{id_prefix}:invoice:{raw_id}",
        "qbo_id": raw_id,
        "title": f"Invoice #{doc_num} - {customer_name}",
        "url": f"{_qbo_app_base(sandbox)}/app/invoice?txnId={raw_id}",
        "content": "\n".join(lines),
        "_deleted": False,
    }


def _bill_to_card(
    bill: dict[str, Any],
    id_prefix: str = DEFAULT_ID_PREFIX,
    include_private_notes: bool = False,
    default_currency: str | None = None,
    sandbox: bool = False,
) -> dict[str, Any]:
    """Render a QuickBooks Vendor Bill into a semantic Markdown card."""
    raw_id = str(bill.get("Id", ""))
    doc_num = bill.get("DocNumber") or raw_id
    vendor_name = _get_nested(bill, "VendorRef", "name") or "Unknown Vendor"
    currency = _get_nested(bill, "CurrencyRef", "value") or default_currency
    total_amt = bill.get("TotalAmt", 0.0)
    balance = bill.get("Balance", 0.0)
    txn_date = bill.get("TxnDate", "")
    due_date = bill.get("DueDate", "")
    ap_account = _get_nested(bill, "APAccountRef", "name") or ""
    private_note = bill.get("PrivateNote") or ""

    balance_val = float(balance or 0)
    status = (
        "PAID" if balance_val <= 0.0 else f"UNPAID (Balance: {_format_currency(balance, currency)})"
    )

    lines: list[str] = [
        f"# Vendor Bill #{doc_num}: {vendor_name}",
        "- **Entity:** Vendor Bill",
        f"- **Vendor:** {vendor_name}",
        f"- **Total Amount:** {_format_currency(total_amt, currency)}",
        f"- **Status:** {status}",
        f"- **Bill Date:** {txn_date or 'N/A'}",
        f"- **Due Date:** {due_date or 'N/A'}",
    ]
    if ap_account:
        lines.append(f"- **A/P Account:** {ap_account}")

    if include_private_notes and private_note:
        lines.extend(["", "## Notes", private_note])

    raw_lines = bill.get("Line") or []
    item_rows: list[str] = []
    for line in raw_lines:
        detail_type = line.get("DetailType", "")
        amt = line.get("Amount")
        desc = line.get("Description") or ""

        if detail_type in ("AccountBasedExpenseLineDetail", "ItemBasedExpenseLineDetail"):
            detail_obj = line.get(detail_type, {})
            acct_or_item = (
                _get_nested(detail_obj, "AccountRef", "name")
                or _get_nested(detail_obj, "ItemRef", "name")
                or desc
                or "Expense Line"
            )
            entry = f"- **{acct_or_item}**: {_format_currency(amt, currency)}"
            if desc and desc != acct_or_item:
                entry += f" ({desc})"
            item_rows.append(entry)
        elif desc or amt:
            item_rows.append(f"- {desc or 'Expense'}: {_format_currency(amt, currency)}")

    if item_rows:
        lines.extend(["", "## Line Items", *item_rows])

    return {
        "id": f"{id_prefix}:bill:{raw_id}",
        "qbo_id": raw_id,
        "title": f"Bill #{doc_num} - {vendor_name}",
        "url": f"{_qbo_app_base(sandbox)}/app/bill?txnId={raw_id}",
        "content": "\n".join(lines),
        "_deleted": False,
    }


def _credit_memo_to_card(
    memo: dict[str, Any],
    id_prefix: str = DEFAULT_ID_PREFIX,
    include_private_notes: bool = False,
    default_currency: str | None = None,
    sandbox: bool = False,
) -> dict[str, Any]:
    """Render a QuickBooks Credit Memo into a semantic Markdown card."""
    raw_id = str(memo.get("Id", ""))
    doc_num = memo.get("DocNumber") or raw_id
    party_name = _get_nested(memo, "CustomerRef", "name") or "Unknown Party"
    currency = _get_nested(memo, "CurrencyRef", "value") or default_currency
    total_amt = memo.get("TotalAmt", 0.0)
    remaining_credit = memo.get("RemainingCredit", 0.0)
    txn_date = memo.get("TxnDate", "")
    customer_memo = _get_nested(memo, "CustomerMemo", "value") or ""
    private_note = memo.get("PrivateNote") or ""

    lines: list[str] = [
        f"# Credit Memo #{doc_num}: {party_name}",
        "- **Entity:** Credit Memo",
        f"- **Customer/Party:** {party_name}",
        f"- **Total Credit:** {_format_currency(total_amt, currency)}",
        f"- **Remaining Credit:** {_format_currency(remaining_credit, currency)}",
        f"- **Date:** {txn_date or 'N/A'}",
    ]

    if customer_memo:
        lines.extend(["", "## Memo", customer_memo])

    if include_private_notes and private_note:
        lines.extend(["", "## Private Notes", private_note])

    # Extract credit memo line items
    raw_lines = memo.get("Line") or []
    item_rows: list[str] = []
    for line in raw_lines:
        detail_type = line.get("DetailType", "")
        amt = line.get("Amount")
        desc = line.get("Description") or ""

        if detail_type == "SalesItemLineDetail":
            item_detail = line.get("SalesItemLineDetail", {})
            item_name = _get_nested(item_detail, "ItemRef", "name") or desc or "Item"
            unit_price = item_detail.get("UnitPrice")
            qty = item_detail.get("Qty", 1)

            entry = f"- **{item_name}**"
            if unit_price is not None:
                entry += f" - {qty} @ {_format_currency(unit_price, currency)}"
            if amt is not None:
                entry += f" (Total: {_format_currency(amt, currency)})"
            if desc and desc != item_name:
                entry += f" — *{desc}*"
            item_rows.append(entry)
        elif detail_type == "SubTotalLineDetail":
            continue
        elif desc or amt:
            fallback_label = desc or "Line item"
            item_rows.append(f"- {fallback_label}: {_format_currency(amt, currency)}")

    if item_rows:
        lines.extend(["", "## Line Items", *item_rows])

    return {
        "id": f"{id_prefix}:creditmemo:{raw_id}",
        "qbo_id": raw_id,
        "title": f"Credit Memo #{doc_num} - {party_name}",
        "url": f"{_qbo_app_base(sandbox)}/app/creditmemo?txnId={raw_id}",
        "content": "\n".join(lines),
        "_deleted": False,
    }


def quickbooks_source(
    realm_id: str | None = None,
    access_token: str | None = None,
    token_provider: Callable[[], str] | None = None,
    sandbox: bool = True,
    entities: list[str] | None = None,
    id_prefix: str | None = None,
    client: QuickBooksClient | None = None,
    resource_name: str | None = None,
    include_private_notes: bool = False,
    full_refresh: bool = False,
    check_active: Callable[[], None] | None = None,
    default_currency: str | None = None,
):
    """Return a dlt source yielding QuickBooks Online transactions for ``cognee.remember``.

    Note on OAuth tokens:
        Never pass long-lived ``refresh_token`` credentials into the DLT source — refreshed
        tokens would not be persisted across runs. Instead, either pass a pre-configured
        ``client`` (with ``on_token_refreshed`` handled before sync), an external
        ``token_provider``, or a short-lived ``access_token`` alongside ``realm_id``.

    Args:
        realm_id: QuickBooks Online Company ID (required unless ``client`` is supplied).
        access_token: Optional short-lived bearer token when using ``realm_id`` directly.
        token_provider: Optional callable returning a fresh bearer access token when an
            external service manages OAuth refresh centrally.
        sandbox: Use Intuit developer sandbox if True, production if False.
        entities: List of entities to sync, e.g. ["Invoice", "Bill", "CreditMemo"].
        id_prefix: Namespace prefix for document IDs (default: "quickbooks:<realm_id>").
        client: Pre-configured QuickBooksClient instance (for OAuth refresh persistence or tests).
        resource_name: Unique scope and table prefix for multi-account isolation
            (default: "quickbooks_<realm_id>").
        include_private_notes: Whether to ingest internal private notes (default: False).
            Changing this flag across runs automatically triggers a full pass so previously
            synced records are re-rendered to add or remove private notes.
        full_refresh: If True, bypasses watermark cursor and runs full sync & sweep reconciliation.
        check_active: Optional host callback checked via ``dlt_utils.guarded_rows`` between items.
        default_currency: Optional ISO currency fallback when Intuit omits ``CurrencyRef``
            (e.g. single-currency companies without multicurrency enabled).

    Returns:
        dlt source tagged with document mode for Cognee entity extraction.
    """
    try:
        import dlt
    except ImportError as exc:
        raise ImportError(_EXTRA_HINT) from exc

    if getattr(dlt_utils, "DOCUMENT_SYNC_VERSION", 0) < 1:
        raise RuntimeError(
            "QuickBooks sync requires a Cognee build with table-scoped DLT document "
            "cleanup (DOCUMENT_SYNC_VERSION >= 1). Upgrade Cognee before syncing."
        )

    # Validate entities allowlist deterministically
    if entities is None:
        sync_entities = list(SUPPORTED_ENTITIES)
    else:
        if not entities:
            raise ValueError(
                f"entities must not be empty. Valid options: {list(SUPPORTED_ENTITIES)}."
            )
        unknown = [e for e in entities if e not in SUPPORTED_ENTITIES]
        if unknown:
            raise ValueError(
                f"Invalid entity/entities in selection: {unknown}. "
                f"Valid options: {list(SUPPORTED_ENTITIES)}."
            )
        sync_entities = list(dict.fromkeys(entities))

    if client is not None:
        active_client = client
    else:
        if not realm_id:
            raise ValueError("QuickBooks realm_id (Company ID) is required.")
        if not (access_token or token_provider):
            raise ValueError(
                "Provide client, token_provider, or access_token so OAuth refresh tokens "
                "are managed outside the DLT source."
            )
        active_client = QuickBooksClient(
            realm_id=realm_id,
            access_token=access_token,
            sandbox=sandbox,
            token_provider=token_provider,
        )

    resolved_realm = getattr(active_client, "realm_id", None) or realm_id or "default"
    resolved_sandbox = bool(getattr(active_client, "sandbox", False))
    effective_prefix = id_prefix or f"{DEFAULT_ID_PREFIX}:{resolved_realm}"
    scope_name = resource_name or f"quickbooks_{resolved_realm}"
    table_prefix = (
        re.sub(r"[^a-zA-Z0-9_]+", "_", scope_name).strip("_").lower() or DEFAULT_ID_PREFIX
    )
    sync_stats: dict[str, int] = {
        "scanned": 0,
        "skipped": 0,
        "failed": 0,
        "failed_auth": 0,
        "failed_rate_limit": 0,
        "deleted": 0,
    }
    source_rows_yielded = 0
    auth_expired = False

    def _save_partial_state(
        state: dict[str, Any],
        known_ids: set[str],
        current_sync_ids: set[str],
        newest_updated: str | None,
        *,
        mark_private_notes: bool,
    ) -> None:
        known_ids.update(current_sync_ids)
        state["known_ids"] = sorted(known_ids)
        if newest_updated:
            state["last_updated_time"] = newest_updated
        if mark_private_notes:
            state["include_private_notes"] = bool(include_private_notes)

    def _sync_resource(
        entity_name: str,
        table_name: str,
        to_card_fn: Any,
    ):
        @dlt.resource(
            name=table_name,
            primary_key="id",
            write_disposition="merge",
            columns={
                "id": {"data_type": "text"},
                "qbo_id": {"data_type": "text"},
                "title": {"data_type": "text"},
                "url": {"data_type": "text"},
                "content": {"data_type": "text"},
                "_deleted": {"data_type": "bool", "hard_delete": True},
            },
        )
        def resource_func() -> Iterator[dict[str, Any]]:
            def _iter_rows() -> Iterator[dict[str, Any]]:
                state = dlt.current.resource_state()
                prev_private_notes = state.get("include_private_notes")
                notes_flag_changed = prev_private_notes is not None and bool(
                    prev_private_notes
                ) != bool(include_private_notes)
                last_updated = (
                    None if (full_refresh or notes_flag_changed) else state.get("last_updated_time")
                )
                prev_cdc_since = (
                    None
                    if (full_refresh or notes_flag_changed)
                    else (state.get("cdc_since") or last_updated)
                )
                known_ids = set(state.get("known_ids", []))
                walk_started_at = (
                    datetime.now(UTC).replace(microsecond=0).isoformat().replace("+00:00", "Z")
                )

                current_sync_ids: set[str] = set()
                newest_updated = last_updated
                records_fetched = 0

                def _handle_interrupted_sync(
                    exc: QuickBooksRateLimitError | QuickBooksAuthError,
                    stage: str,
                    *,
                    mark_private_notes: bool,
                ) -> None:
                    nonlocal auth_expired
                    if isinstance(exc, QuickBooksRateLimitError):
                        sync_stats["failed_rate_limit"] += 1
                        _save_partial_state(
                            state,
                            known_ids,
                            current_sync_ids,
                            newest_updated,
                            mark_private_notes=mark_private_notes,
                        )
                        logger.warning(
                            "QuickBooks %s hit rate limit during %s (%s); saved partial "
                            "progress (%d record(s), cursor=%s), deferring remainder to next sync.",
                            entity_name,
                            stage,
                            exc,
                            records_fetched,
                            newest_updated,
                        )
                        return

                    sync_stats["failed"] += 1
                    sync_stats["failed_auth"] += 1
                    # Preserve already-yielded rows & cursor so a finite access_token expiring
                    # mid-sync resumes cleanly next run; fail loudly only when no work completed.
                    if records_fetched == 0 and source_rows_yielded == 0 and not auth_expired:
                        raise exc
                    auth_expired = True
                    if records_fetched > 0 or last_updated is not None:
                        _save_partial_state(
                            state,
                            known_ids,
                            current_sync_ids,
                            newest_updated,
                            mark_private_notes=mark_private_notes,
                        )
                    logger.warning(
                        "QuickBooks %s access token expired during %s (%s); saved partial "
                        "progress (%d record(s), cursor=%s) for next sync.",
                        entity_name,
                        stage,
                        exc,
                        records_fetched,
                        newest_updated,
                    )

                try:
                    if auth_expired:
                        sync_stats["failed"] += 1
                        sync_stats["failed_auth"] += 1
                        logger.warning(
                            "QuickBooks %s skipped: access token expired earlier in this sync.",
                            entity_name,
                        )
                        return

                    nonlocal source_rows_yielded
                    try:
                        for item in active_client.fetch_all(
                            entity_name, last_updated_time=last_updated
                        ):
                            sync_stats["scanned"] += 1
                            raw_id = str(item.get("Id") or "").strip()
                            if not raw_id:
                                sync_stats["skipped"] += 1
                                logger.warning(
                                    "QuickBooks %s: skipping record missing Id field.",
                                    entity_name,
                                )
                                continue
                            card = to_card_fn(
                                item,
                                id_prefix=effective_prefix,
                                include_private_notes=include_private_notes,
                                default_currency=default_currency,
                                sandbox=resolved_sandbox,
                            )
                            current_sync_ids.add(raw_id)
                            records_fetched += 1
                            source_rows_yielded += 1

                            meta = item.get("MetaData") or {}
                            last_mod = meta.get("LastUpdatedTime")
                            if last_mod and _is_newer_timestamp(last_mod, newest_updated):
                                newest_updated = last_mod

                            yield card
                    except (QuickBooksRateLimitError, QuickBooksAuthError) as exc:
                        _handle_interrupted_sync(
                            exc,
                            "fetch",
                            mark_private_notes=records_fetched > 0,
                        )
                        return

                    # ── Deletion reconciliation ─────────────────────────────────
                    # Two-tier reconciliation:
                    # 1. Primary: Attempt CDC query when cursor is present
                    cdc_succeeded = False
                    cdc_deleted_ids: set[str] = set()

                    if last_updated:
                        if prev_cdc_since and not _is_within_cdc_window(prev_cdc_since):
                            logger.warning(
                                "QuickBooks %s CDC window (%s) exceeds %d days; skipping CDC "
                                "and falling back to active ID sweep.",
                                entity_name,
                                prev_cdc_since,
                                CDC_MAX_LOOKBACK_DAYS,
                            )
                            cdc_succeeded = False
                        else:
                            try:
                                cdc_records = active_client.fetch_cdc(
                                    [entity_name], changed_since=prev_cdc_since or last_updated
                                )
                                if len(cdc_records) >= CDC_MAX_OBJECTS:
                                    logger.warning(
                                        "QuickBooks %s CDC returned %d object(s) "
                                        "(Intuit's %d cap; falling back to active ID sweep).",
                                        entity_name,
                                        len(cdc_records),
                                        CDC_MAX_OBJECTS,
                                    )
                                    cdc_succeeded = False
                                else:
                                    for cdc_item in cdc_records:
                                        item_type = cdc_item.get("_entity_type")
                                        if item_type and item_type.lower() != entity_name.lower():
                                            continue
                                        cdc_status = cdc_item.get("status") or cdc_item.get(
                                            "Status"
                                        )
                                        if cdc_status == "Deleted":
                                            del_id = str(cdc_item.get("Id") or "").strip()
                                            if not del_id:
                                                continue
                                            cdc_deleted_ids.add(del_id)
                                            if del_id in known_ids:
                                                sync_stats["deleted"] += 1
                                            doc_id = (
                                                f"{effective_prefix}:{entity_name.lower()}:{del_id}"
                                            )
                                            yield {
                                                "id": doc_id,
                                                "_deleted": True,
                                            }
                                    cdc_succeeded = True
                            except (QuickBooksRateLimitError, QuickBooksAuthError) as exc:
                                _handle_interrupted_sync(exc, "CDC", mark_private_notes=True)
                                return
                            except QuickBooksAPIError as cdc_exc:
                                if not getattr(cdc_exc, "cdc_window_expired", False):
                                    raise
                                logger.warning(
                                    "QuickBooks CDC window exceeded 30 days (fault %s); falling "
                                    "back to active ID sweep.",
                                    cdc_exc.fault_code,
                                )
                                cdc_succeeded = False

                    # 2. Deletion sweep: Full walk already fetched all active IDs; incremental
                    # fallback after 30-day CDC expiry or 1000-object cap uses fetch_active_ids.
                    if not last_updated:
                        active_ids = current_sync_ids
                    elif not cdc_succeeded:
                        try:
                            active_ids = active_client.fetch_active_ids(entity_name)
                        except (QuickBooksRateLimitError, QuickBooksAuthError) as exc:
                            _handle_interrupted_sync(
                                exc,
                                "active ID sweep",
                                mark_private_notes=True,
                            )
                            return

                    if not last_updated or not cdc_succeeded:
                        deleted_ids = known_ids - active_ids
                        sync_stats["deleted"] += len(deleted_ids)
                        for d_id in sorted(deleted_ids):
                            yield {
                                "id": f"{effective_prefix}:{entity_name.lower()}:{d_id}",
                                "_deleted": True,
                            }
                        state["known_ids"] = sorted(active_ids)
                    else:
                        # Incremental CDC path succeeded: add newly seen IDs, then remove deleted
                        known_ids.update(current_sync_ids)
                        known_ids.difference_update(cdc_deleted_ids)
                        state["known_ids"] = sorted(known_ids)

                    if newest_updated:
                        state["last_updated_time"] = newest_updated
                    state["cdc_since"] = walk_started_at
                    state["include_private_notes"] = bool(include_private_notes)

                    logger.info(
                        "QuickBooks %s: synced %d record(s), cursor advanced to %s",
                        entity_name,
                        records_fetched,
                        newest_updated,
                    )

                except Exception as exc:
                    logger.error("QuickBooks %s sync failed: %s. Aborting.", entity_name, exc)
                    raise

            rows = _iter_rows()
            if check_active is not None:
                yield from dlt_utils.guarded_rows(rows, check_active)
            else:
                yield from rows

        return resource_func

    resources = []
    if "Invoice" in sync_entities:
        resources.append(
            _sync_resource("Invoice", f"{table_prefix}_{INVOICES_SUFFIX}", _invoice_to_card)
        )
    if "Bill" in sync_entities:
        resources.append(_sync_resource("Bill", f"{table_prefix}_{BILLS_SUFFIX}", _bill_to_card))
    if "CreditMemo" in sync_entities:
        resources.append(
            _sync_resource("CreditMemo", f"{table_prefix}_{MEMOS_SUFFIX}", _credit_memo_to_card)
        )

    @dlt.source(name=QUICKBOOKS_SOURCE_NAME)
    def _quickbooks():
        return resources

    source = _quickbooks()
    # Tag source for Cognee Document Mode (routes through cognify Knowledge Graph pipeline)
    setattr(source, DOCUMENT_SOURCE_ATTR, QUICKBOOKS_SOURCE_NAME)
    # Scope pipeline state per realm / resource_name
    setattr(source, PIPELINE_SCOPE_ATTR, scope_name)
    source.cognee_sync_stats = sync_stats
    return source
