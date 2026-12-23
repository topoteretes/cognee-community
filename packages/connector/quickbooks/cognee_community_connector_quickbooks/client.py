"""QuickBooks Online API client with OAuth 2.0 refresh, query pagination, and CDC support."""

from __future__ import annotations

import math
import re
import time
from collections.abc import Callable, Iterator
from typing import Any

import requests
from requests.auth import HTTPBasicAuth

SANDBOX_BASE_URL = "https://sandbox-quickbooks.api.intuit.com"
PRODUCTION_BASE_URL = "https://quickbooks.api.intuit.com"
TOKEN_ENDPOINT = "https://oauth.platform.intuit.com/oauth2/v1/tokens/bearer"

DEFAULT_MAX_RETRIES = 3
DEFAULT_BACKOFF_FACTOR = 1.5


def _validate_bearer_token(value: str, label: str = "access token") -> str:
    """Validate and strip bearer token without echoing secret material in errors."""
    token = value.strip() if isinstance(value, str) else ""
    if (
        not token
        or not token.isascii()
        or not token.isprintable()
        or any(ch.isspace() for ch in token)
    ):
        raise QuickBooksAuthError(f"The QuickBooks {label} is empty or has an invalid format.")
    return token


def _parse_retry_after(headers: Any) -> float | None:
    """Extract Retry-After header delay in seconds if valid and finite, else None."""
    if not headers or not hasattr(headers, "get"):
        return None

    header_val = headers.get("Retry-After") or headers.get("retry-after")
    if header_val is None:
        return None

    try:
        val = float(header_val)
        if math.isnan(val) or math.isinf(val) or val <= 0:
            return None
        return val
    except (TypeError, ValueError):
        return None


def _extract_fault_details(resp: Any) -> tuple[str | None, bool]:
    """Extract Intuit Fault code/OAuth error key and CDC window-expiry flag safely."""
    try:
        payload = resp.json()
    except Exception:
        return None, False

    if not isinstance(payload, dict):
        return None, False

    fault = payload.get("Fault")
    if isinstance(fault, dict):
        errors = fault.get("Error")
        if isinstance(errors, list) and errors and isinstance(errors[0], dict):
            code = errors[0].get("code")
            code_str = str(code) if code is not None else None
            msg = str(errors[0].get("Message") or "")
            detail = str(errors[0].get("Detail") or "")
            is_cdc_window = _is_cdc_window_fault(code_str, msg, detail)
            return code_str, is_cdc_window

    oauth_err = payload.get("error")
    if oauth_err is not None:
        return str(oauth_err), False

    return None, False


def _extract_fault_code(resp: Any) -> str | None:
    """Extract Intuit Fault error code or OAuth error key without exposing response body."""
    code, _ = _extract_fault_details(resp)
    return code


def _is_cdc_window_fault(code: str | None, message: str, detail: str) -> bool:
    """Detect Intuit's CDC >30-day changedSince rejection (Fault code 500 Unsupported Operation)."""
    msg_lower = message.lower()
    detail_lower = detail.lower()
    if code == "500" and ("unsupported" in msg_lower or "fixed days" in detail_lower):
        return True
    return "changedsince" in detail_lower and "older" in detail_lower


class QuickBooksError(Exception):
    """Base exception for QuickBooks connector."""


class QuickBooksAuthError(QuickBooksError):
    """Raised when authentication or token refresh fails."""


class QuickBooksRateLimitError(QuickBooksError):
    """Raised when QuickBooks API returns HTTP 429 rate limit."""

    def __init__(self, message: str, retry_after: float | None = None):
        super().__init__(message)
        self.retry_after = retry_after


class QuickBooksAPIError(QuickBooksError):
    """Raised when QuickBooks API returns a server or request error."""

    def __init__(
        self,
        message: str,
        status_code: int | None = None,
        fault_code: str | None = None,
        cdc_window_expired: bool = False,
    ):
        super().__init__(message)
        self.status_code = status_code
        self.fault_code = fault_code
        self.cdc_window_expired = cdc_window_expired


class QuickBooksClient:
    """HTTP client for QuickBooks Online Accounting API v3 with Bearer OAuth 2.0."""

    def __init__(
        self,
        realm_id: str,
        client_id: str | None = None,
        client_secret: str | None = None,
        refresh_token: str | None = None,
        access_token: str | None = None,
        sandbox: bool = True,
        session: requests.Session | None = None,
        max_retries: int = DEFAULT_MAX_RETRIES,
        on_token_refreshed: Callable[[str, str], None] | None = None,
        token_provider: Callable[[], str] | None = None,
    ):
        self.realm_id = realm_id
        self.client_id = client_id
        self.client_secret = client_secret
        self.refresh_token = refresh_token
        self.access_token = (
            _validate_bearer_token(access_token) if access_token is not None else None
        )
        self.on_token_refreshed = on_token_refreshed
        self.token_provider = token_provider
        self.sandbox = bool(sandbox)
        self.max_retries = max_retries

        if not self.realm_id:
            raise ValueError("QuickBooks realm_id (Company ID) is required.")

        base_host = SANDBOX_BASE_URL if self.sandbox else PRODUCTION_BASE_URL
        self.api_base = f"{base_host}/v3/company/{self.realm_id}"
        self.session = session or requests.Session()

    def refresh_access_token(self) -> str:
        """Exchange refresh_token for a new bearer access_token."""
        if not (self.client_id and self.client_secret and self.refresh_token):
            raise QuickBooksAuthError(
                "client_id, client_secret, and refresh_token are required to refresh access token."
            )

        payload = {
            "grant_type": "refresh_token",
            "refresh_token": self.refresh_token,
        }
        headers = {
            "Accept": "application/json",
            "Content-Type": "application/x-www-form-urlencoded",
        }

        try:
            resp = self.session.post(
                TOKEN_ENDPOINT,
                data=payload,
                headers=headers,
                auth=HTTPBasicAuth(self.client_id, self.client_secret),
                timeout=30,
            )
        except requests.RequestException as exc:
            raise QuickBooksAuthError(
                f"Token refresh network error ({type(exc).__name__})."
            ) from exc

        if resp.status_code != 200:
            fault_code = _extract_fault_code(resp)
            suffix = f" (error {fault_code})" if fault_code else ""
            raise QuickBooksAuthError(f"OAuth refresh failed ({resp.status_code}){suffix}")

        try:
            data = resp.json()
        except ValueError as exc:
            raise QuickBooksAuthError("Invalid JSON response during OAuth refresh.") from exc

        if not isinstance(data, dict):
            raise QuickBooksAuthError("Unexpected OAuth token refresh payload format.")

        new_access = data.get("access_token")
        new_refresh = data.get("refresh_token")

        if not new_access:
            raise QuickBooksAuthError(
                "QuickBooks did not return access_token in token refresh response."
            )

        self.access_token = _validate_bearer_token(new_access)
        if new_refresh:
            self.refresh_token = new_refresh

        if self.on_token_refreshed:
            self.on_token_refreshed(self.access_token, self.refresh_token or "")

        return self.access_token

    def _acquire_token_from_provider(self) -> str:
        """Fetch a fresh short-lived access token from an external token-owning service."""
        if self.token_provider is None:
            raise QuickBooksAuthError("No token_provider configured.")
        token = self.token_provider()
        if not isinstance(token, str) or not token.strip():
            raise QuickBooksAuthError("token_provider returned an empty access token.")
        self.access_token = _validate_bearer_token(token, label="provided access token")
        return self.access_token

    def _get_auth_headers(self) -> dict[str, str]:
        if not self.access_token:
            if self.token_provider is not None:
                self._acquire_token_from_provider()
            elif self.refresh_token:
                self.refresh_access_token()

        if not self.access_token:
            raise QuickBooksAuthError(
                "No access token available. Provide access_token, token_provider, or refresh_token."
            )

        return {
            "Authorization": f"Bearer {self.access_token}",
            "Accept": "application/json",
            "Content-Type": "application/json",
        }

    def request(
        self,
        method: str,
        path_or_url: str,
        params: dict[str, Any] | None = None,
        data: Any = None,
        json: Any = None,
        retried_auth: bool = False,
    ) -> dict[str, Any]:
        """Send authenticated request to QuickBooks V3 API with retry logic."""
        if path_or_url.startswith(("http://", "https://")):
            raise ValueError("QuickBooks API requests must use a relative path.")
        url = f"{self.api_base}/{path_or_url.lstrip('/')}"
        headers = self._get_auth_headers()

        for attempt in range(self.max_retries + 1):
            try:
                resp = self.session.request(
                    method=method,
                    url=url,
                    headers=headers,
                    params=params,
                    data=data,
                    json=json,
                    timeout=30,
                )
            except requests.RequestException as exc:
                if attempt == self.max_retries:
                    raise QuickBooksAPIError(f"Network error ({type(exc).__name__}).") from exc
                time.sleep(DEFAULT_BACKOFF_FACTOR**attempt)
                continue

            # Automatic token re-authentication on 401
            if resp.status_code == 401:
                refresh_fn = (
                    self._acquire_token_from_provider
                    if self.token_provider is not None
                    else (self.refresh_access_token if self.refresh_token else None)
                )
                if not retried_auth and refresh_fn is not None:
                    try:
                        refresh_fn()
                    except Exception as refresh_exc:
                        detail = (
                            str(refresh_exc)
                            if isinstance(refresh_exc, QuickBooksAuthError)
                            else type(refresh_exc).__name__
                        )
                        raise QuickBooksAuthError(
                            f"Authentication failed on 401 retry: {detail}"
                        ) from refresh_exc
                    return self.request(
                        method=method,
                        path_or_url=path_or_url,
                        params=params,
                        data=data,
                        json=json,
                        retried_auth=True,
                    )
                fault_code = _extract_fault_code(resp)
                suffix = f" (fault code {fault_code})" if fault_code else ""
                raise QuickBooksAuthError(f"QuickBooks authentication failed (401){suffix}")

            # Stop immediately on 429 so we never sleep inside Cognee's DLT staging lock
            if resp.status_code == 429:
                retry_after = _parse_retry_after(resp.headers)
                raise QuickBooksRateLimitError(
                    "QuickBooks API rate limit (429) reached.",
                    retry_after=retry_after,
                )

            # Server error retry
            if resp.status_code in (500, 502, 503, 504):
                if attempt == self.max_retries:
                    fault_code, cdc_window_expired = _extract_fault_details(resp)
                    suffix = f" (fault code {fault_code})" if fault_code else ""
                    raise QuickBooksAPIError(
                        f"QuickBooks server error {resp.status_code}{suffix}",
                        status_code=resp.status_code,
                        fault_code=fault_code,
                        cdc_window_expired=cdc_window_expired,
                    )
                time.sleep(DEFAULT_BACKOFF_FACTOR**attempt)
                continue

            if not (200 <= resp.status_code < 300):
                fault_code, cdc_window_expired = _extract_fault_details(resp)
                suffix = f" (fault code {fault_code})" if fault_code else ""
                raise QuickBooksAPIError(
                    f"QuickBooks API returned error {resp.status_code}{suffix}",
                    status_code=resp.status_code,
                    fault_code=fault_code,
                    cdc_window_expired=cdc_window_expired,
                )

            if not getattr(resp, "content", None) and not getattr(resp, "text", None):
                return {}
            try:
                payload = resp.json()
            except ValueError as exc:
                raise QuickBooksAPIError(
                    f"QuickBooks API returned invalid JSON (HTTP {resp.status_code}).",
                    status_code=resp.status_code,
                ) from exc
            if not isinstance(payload, dict):
                raise QuickBooksAPIError(
                    f"QuickBooks API returned unexpected payload type (HTTP {resp.status_code}).",
                    status_code=resp.status_code,
                )
            return payload

        raise QuickBooksAPIError("Max retries exceeded.")

    def get_tokens(self) -> tuple[str | None, str | None]:
        """Return current (access_token, refresh_token) tuple."""
        return self.access_token, self.refresh_token

    def query(self, query_str: str) -> list[dict[str, Any]]:
        """Run a QuickBooks Online query (SQL-like syntax)."""
        data = self.request("GET", "query", params={"query": query_str})
        query_response = data.get("QueryResponse", {})
        for _key, val in query_response.items():
            if isinstance(val, list):
                return val
        return []

    def _paginate_keyset(
        self,
        entity_name: str,
        last_updated_time: str | None = None,
        page_size: int = 1000,
    ) -> Iterator[dict[str, Any]]:
        """Paginate through entities using QBO SQL keyset paging on MetaData.LastUpdatedTime."""
        if last_updated_time and not re.fullmatch(r"[0-9T:\-.+Z]+", last_updated_time):
            raise ValueError(f"Invalid last_updated_time cursor format: {last_updated_time!r}")

        clamped_page_size = min(max(page_size, 1), 1000)
        cursor = last_updated_time
        same_ts_offset = 1
        seen_ids: set[str] = set()

        while True:
            pos_clause = f"STARTPOSITION {same_ts_offset} " if same_ts_offset > 1 else ""
            if cursor:
                q = (
                    f"SELECT * FROM {entity_name} "
                    f"WHERE MetaData.LastUpdatedTime >= '{cursor}' "
                    f"ORDERBY MetaData.LastUpdatedTime "
                    f"{pos_clause}MAXRESULTS {clamped_page_size}"
                )
            else:
                q = (
                    f"SELECT * FROM {entity_name} "
                    f"ORDERBY MetaData.LastUpdatedTime "
                    f"{pos_clause}MAXRESULTS {clamped_page_size}"
                )

            items = self.query(q)
            if not items:
                break

            yielded_new = False
            for item in items:
                item_id = str(item.get("Id") or "").strip()
                if item_id:
                    if item_id in seen_ids:
                        continue
                    seen_ids.add(item_id)
                yielded_new = True
                yield item

            if len(items) < clamped_page_size:
                break

            last_ts = (items[-1].get("MetaData") or {}).get("LastUpdatedTime")
            if last_ts and last_ts != cursor:
                cursor = last_ts
                same_ts_offset = 1
            else:
                if not yielded_new and same_ts_offset > 1:
                    break
                same_ts_offset += len(items)

    def fetch_all(
        self,
        entity_name: str,
        last_updated_time: str | None = None,
        page_size: int = 1000,
    ) -> Iterator[dict[str, Any]]:
        """Paginate through entities using keyset paging on MetaData.LastUpdatedTime."""
        yield from self._paginate_keyset(
            entity_name=entity_name,
            last_updated_time=last_updated_time,
            page_size=page_size,
        )

    def fetch_active_ids(self, entity_name: str, page_size: int = 1000) -> set[str]:
        """Fetch all currently active entity IDs via MetaData.LastUpdatedTime keyset paging."""
        active_ids: set[str] = set()
        for item in self._paginate_keyset(entity_name=entity_name, page_size=page_size):
            raw_id = item.get("Id")
            if raw_id is not None and str(raw_id).strip():
                active_ids.add(str(raw_id).strip())
        return active_ids

    def fetch_cdc(self, entities: list[str], changed_since: str) -> list[dict[str, Any]]:
        """Query Change Data Capture (CDC) endpoint for modified and deleted items.

        Returns list of entity records, including deleted records with status="Deleted".
        Raises QuickBooksAPIError if Intuit returns a CDC Fault (e.g. 30-day window expired).
        """
        entities_param = ",".join(entities)
        data = self.request(
            "GET", "cdc", params={"entities": entities_param, "changedSince": changed_since}
        )
        cdc_response = data.get("CDCResponse") or []

        records: list[dict[str, Any]] = []
        for container in cdc_response:
            if not isinstance(container, dict):
                continue
            fault = container.get("Fault")
            if fault:
                errors = fault.get("Error") or []
                err_item = errors[0] if isinstance(errors, list) and errors else {}
                code = str(err_item.get("code") or "") or None
                msg = str(err_item.get("Message") or "")
                detail = str(err_item.get("Detail") or "")
                err_text = f"QuickBooks CDC fault (code {code})" if code else "QuickBooks CDC fault"
                raise QuickBooksAPIError(
                    err_text,
                    fault_code=code,
                    cdc_window_expired=_is_cdc_window_fault(code, msg, detail),
                )

            query_response = container.get("QueryResponse") or []
            for qr in query_response:
                if not isinstance(qr, dict):
                    continue
                for key, val in qr.items():
                    if isinstance(val, list):
                        for item in val:
                            if isinstance(item, dict):
                                item["_entity_type"] = key
                                records.append(item)

        return records
