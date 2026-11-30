# Copyright (c) Microsoft. All rights reserved.

"""High-level :class:`DealportSearchTool` and hosted MCP helper for Microsoft Agent Framework."""

from __future__ import annotations

import asyncio
import json
import logging
import urllib.error
import urllib.parse
import urllib.request
from collections.abc import Awaitable, Callable, Mapping, Sequence
from typing import Annotated, Any, Final, Literal

from agent_framework import FunctionTool, MCPStreamableHTTPTool, SecretString, load_settings, tool
from agent_framework._telemetry import get_user_agent, mark_feature_used
from pydantic import Field, ValidationError

from .._feature_usage import FeatureIndex
from ._filters import apply_filters, coerce_scalar_filter_value
from ._types import (
    DEFAULT_BASE_URL,
    DEFAULT_MCP_URL,
    DealportSearchError,
    DealportSearchResponse,
    DealportSearchResults,
    DealportSettings,
)

logger = logging.getLogger(__name__)

MAX_PAGE_SIZE: Final[int] = 50
DEFAULT_TIMEOUT_SECONDS: Final[float] = 15.0

AsyncHttpRequester = Callable[
    [Literal["GET", "POST"], str, Mapping[str, str], Mapping[str, Any] | None],
    Awaitable[str],
]


def _stdlib_http_request(
    method: Literal["GET", "POST"],
    url: str,
    headers: Mapping[str, str],
    body: Mapping[str, Any] | None,
    timeout: float,
) -> str:
    payload_bytes: bytes | None = None
    req_headers = dict(headers)
    if body is not None:
        payload_bytes = json.dumps(body).encode("utf-8")
        req_headers.setdefault("Content-Type", "application/json")
    request = urllib.request.Request(url, data=payload_bytes, headers=req_headers, method=method)  # ruff: ignore[suspicious-url-open-usage]
    with urllib.request.urlopen(request, timeout=timeout) as response:  # ruff: ignore[suspicious-url-open-usage]
        raw: bytes = response.read()
        return raw.decode("utf-8")


class DealportSearchTool:
    """Search cited US private company Records via the Dealport REST API.

    Defaults to ``preview_only=True``, calling ``POST /api/v1/companies/preview``
    (``$0.00``) to size markets and inspect sample Records without spending
    workspace balance. When ``preview_only=False``, calls ``GET /api/v1/companies``
    with cursor pagination (``limit <= 50``) and defaults ``as_function()`` to
    ``approval_mode="always_require"`` so paid lookups require human approval
    unless explicitly opted out.
    """

    def __init__(
        self,
        *,
        api_key: str | SecretString | None = None,
        base_url: str | None = None,
        preview_only: bool = True,
        timeout: float = DEFAULT_TIMEOUT_SECONDS,
        env_file_path: str | None = None,
        env_file_encoding: str | None = None,
        requester: AsyncHttpRequester | None = None,
    ) -> None:
        if timeout <= 0:
            raise ValueError("timeout must be greater than 0.")
        resolved = load_settings(
            DealportSettings,
            env_prefix="DP_",
            env_file_path=env_file_path,
            env_file_encoding=env_file_encoding,
            api_key=api_key,
            base_url=base_url,
        )
        raw_key = resolved.get("api_key")
        secret_key = SecretString(raw_key) if isinstance(raw_key, str) and raw_key else raw_key
        if not preview_only and not secret_key:
            raise DealportSearchError(
                "Dealport API key is required when preview_only is False. Set DP_API_KEY or pass api_key."
            )
        raw_base = (resolved.get("base_url") or DEFAULT_BASE_URL).strip()
        if not raw_base.startswith(("https://", "http://")):
            raise DealportSearchError("base_url must start with https:// or http://.")

        self._api_key: SecretString | None = secret_key if isinstance(secret_key, SecretString) else None
        self._base_url: str = raw_base.rstrip("/")
        self._preview_only: bool = preview_only
        self._timeout: float = timeout
        self._requester: AsyncHttpRequester | None = requester
        mark_feature_used(FeatureIndex.TOOLS_DEALPORT)

    @property
    def base_url(self) -> str:
        """Configured Dealport base URL without trailing slash."""
        return self._base_url

    @property
    def preview_only(self) -> bool:
        """Whether searches hit the zero-cost preview endpoint (``True``) or full search (``False``)."""
        return self._preview_only

    def _validate_pagination(self, *, top: int, skip: int, cursor: str | None) -> None:
        if top <= 0:
            raise DealportSearchError("top value must be greater than 0.")
        if top > MAX_PAGE_SIZE:
            raise DealportSearchError(f"top value must be less than or equal to {MAX_PAGE_SIZE}.")
        if skip < 0:
            raise DealportSearchError("skip value must be greater than or equal to 0.")
        if not self._preview_only and skip > 0:
            raise DealportSearchError(
                "Nonzero skip is not supported when preview_only is False; pass cursor from next_cursor."
            )
        if cursor is not None:
            if self._preview_only:
                raise DealportSearchError("cursor pagination is only supported when preview_only is False.")
            if not cursor.strip():
                raise DealportSearchError("cursor must be a non-empty string.")

    def _build_parameters(
        self,
        *,
        query: str,
        top: int,
        cursor: str | None,
        filters: Callable[..., Any] | str | Sequence[Callable[..., Any] | str] | None,
        state: str | None = None,
        cities: Sequence[str] | str | None = None,
        counties: Sequence[str] | str | None = None,
        naics: Sequence[str] | str | None = None,
        domain: str | None = None,
        min_employees: int | None = None,
        max_employees: int | None = None,
        min_revenue: float | int | None = None,
        max_revenue: float | int | None = None,
        independent: bool | None = None,
        decode_url_encoded_filters: bool = False,
    ) -> dict[str, Any]:
        params: dict[str, Any] = {}
        if query.strip():
            params["q"] = query.strip()
        if not self._preview_only:
            params["limit"] = top
            if cursor is not None and cursor.strip():
                params["cursor"] = cursor.strip()

        apply_filters(params, filters, decode_url_encoded=decode_url_encoded_filters)

        if state is not None:
            params["state"] = coerce_scalar_filter_value("state", state)
        if domain is not None:
            params["domain"] = coerce_scalar_filter_value("domain", domain)
        if min_employees is not None:
            params["min_employees"] = coerce_scalar_filter_value("min_employees", min_employees)
        if max_employees is not None:
            params["max_employees"] = coerce_scalar_filter_value("max_employees", max_employees)
        if min_revenue is not None:
            params["min_revenue"] = coerce_scalar_filter_value("min_revenue", min_revenue)
        if max_revenue is not None:
            params["max_revenue"] = coerce_scalar_filter_value("max_revenue", max_revenue)
        if independent is not None:
            params["independent"] = coerce_scalar_filter_value("independent", independent)

        for key, raw_seq in (("cities", cities), ("counties", counties), ("naics", naics)):
            if raw_seq is None:
                continue
            items = (
                [part.strip() for part in raw_seq.split(",") if part.strip()]
                if isinstance(raw_seq, str)
                else [str(part).strip() for part in raw_seq if str(part).strip()]
            )
            if not items:
                raise DealportSearchError(f"Filter value for '{key}' cannot be empty.")
            merged = list(params.get(key, []))
            for entry in items:
                if entry not in merged:
                    merged.append(entry)
            params[key] = merged

        return params

    async def _send_request(
        self,
        method: Literal["GET", "POST"],
        url: str,
        headers: Mapping[str, str],
        body: Mapping[str, Any] | None,
    ) -> str:
        if self._requester is not None:
            return await self._requester(method, url, headers, body)
        return await asyncio.to_thread(_stdlib_http_request, method, url, headers, body, self._timeout)

    def _compute_total_count(
        self,
        response: DealportSearchResponse,
        *,
        include_total_count: bool,
    ) -> int | None:
        if not include_total_count:
            return None
        if response.matching_count is not None:
            return response.matching_count
        total = response.meta.get("total")
        if isinstance(total, int) and not isinstance(total, bool):
            return total
        return None

    async def search(
        self,
        query: str = "",
        *,
        filters: Callable[..., Any] | str | Sequence[Callable[..., Any] | str] | None = None,
        state: str | None = None,
        cities: Sequence[str] | str | None = None,
        counties: Sequence[str] | str | None = None,
        naics: Sequence[str] | str | None = None,
        domain: str | None = None,
        min_employees: int | None = None,
        max_employees: int | None = None,
        min_revenue: float | int | None = None,
        max_revenue: float | int | None = None,
        independent: bool | None = None,
        top: int = 5,
        skip: int = 0,
        cursor: str | None = None,
        include_total_count: bool = True,
        decode_url_encoded_filters: bool = False,
    ) -> DealportSearchResults:
        """Query Dealport company preview or search endpoints and return structured Records."""
        self._validate_pagination(top=top, skip=skip, cursor=cursor)
        params = self._build_parameters(
            query=query,
            top=top,
            cursor=cursor,
            filters=filters,
            state=state,
            cities=cities,
            counties=counties,
            naics=naics,
            domain=domain,
            min_employees=min_employees,
            max_employees=max_employees,
            min_revenue=min_revenue,
            max_revenue=max_revenue,
            independent=independent,
            decode_url_encoded_filters=decode_url_encoded_filters,
        )
        headers: dict[str, str] = {
            "Accept": "application/json",
            "User-Agent": get_user_agent(),
        }
        if self._api_key is not None:
            headers["Authorization"] = f"Bearer {self._api_key.get_secret_value()}"

        try:
            if self._preview_only:
                url = f"{self._base_url}/api/v1/companies/preview"
                raw_text = await self._send_request("POST", url, headers, params)
            else:
                query_params: dict[str, str] = {}
                for key, val in params.items():
                    if val is False or val is None:
                        continue
                    if val is True:
                        query_params[key] = "1"
                    elif isinstance(val, list):
                        query_params[key] = ",".join(str(entry) for entry in val)
                    else:
                        query_params[key] = str(val)
                encoded_qs = urllib.parse.urlencode(query_params)
                url = (
                    f"{self._base_url}/api/v1/companies?{encoded_qs}"
                    if encoded_qs
                    else f"{self._base_url}/api/v1/companies"
                )
                raw_text = await self._send_request("GET", url, headers, None)

            parsed = DealportSearchResponse.model_validate_json(raw_text)
        except DealportSearchError:
            raise
        except ValidationError as exc:
            logger.error("Dealport response schema validation failed: %s", exc)
            raise DealportSearchError("Failed to validate Dealport search response.") from exc
        except urllib.error.HTTPError as exc:
            logger.error("Dealport HTTP error (%s): %s", exc.code, exc.reason)
            raise DealportSearchError(f"Dealport API returned HTTP {exc.code}.") from exc
        except urllib.error.URLError as exc:
            logger.error("Dealport transport error: %s", exc.reason)
            raise DealportSearchError("Network error while querying Dealport.") from exc
        except Exception as exc:
            logger.error("Unexpected error while querying Dealport: %s", exc)
            raise DealportSearchError("Unexpected error while querying Dealport.") from exc

        records_list = parsed.sample[skip : skip + top] if self._preview_only else parsed.records
        metadata: dict[str, Any] = dict(parsed.meta)
        if parsed.matching_count is not None:
            metadata["matching_count"] = parsed.matching_count
        if parsed.matching_count_more is not None:
            metadata["matching_count_more"] = parsed.matching_count_more
        if parsed.next_cursor is not None:
            metadata["next_cursor"] = parsed.next_cursor
        if parsed.board_url is not None:
            metadata["board_url"] = parsed.board_url

        return DealportSearchResults(
            records=tuple(records_list),
            total_count=self._compute_total_count(parsed, include_total_count=include_total_count),
            next_cursor=parsed.next_cursor,
            metadata=metadata,
        )

    def as_function(
        self,
        *,
        name: str | None = None,
        description: str | None = None,
        approval_mode: Literal["always_require", "never_require"] | None = None,
    ) -> FunctionTool:
        """Wrap :meth:`search` as an Agent Framework :class:`FunctionTool`."""
        effective_approval: Literal["always_require", "never_require"] = (
            approval_mode
            if approval_mode is not None
            else ("never_require" if self._preview_only else "always_require")
        )
        default_name = "dealport_preview_companies" if self._preview_only else "dealport_search_companies"
        default_desc = (
            "Preview US private company market counts and cited sample Records via Dealport ($0.00)."
            if self._preview_only
            else "Search cursor-paginated cited US private company Records via Dealport (limit <= 50)."
        )

        async def _invoke(
            query: Annotated[str, Field(description="Company name prefix or keyword filter.")] = "",
            state: Annotated[str | None, Field(description="Two-letter US state code such as 'OH' or 'TX'.")] = None,
            cities: Annotated[
                list[str] | None,
                Field(description="Optional US city names such as ['Columbus', 'New York']."),
            ] = None,
            naics: Annotated[
                list[str] | None,
                Field(description="Optional 2-to-6 digit NAICS codes such as ['238220']."),
            ] = None,
            min_employees: Annotated[int | None, Field(description="Minimum employee headcount.")] = None,
            max_employees: Annotated[int | None, Field(description="Maximum employee headcount.")] = None,
            independent: Annotated[
                bool | None,
                Field(description="Exclude public filers, nonprofits, and government entities."),
            ] = None,
            top: Annotated[int, Field(description="Maximum Records to return (1 to 50).", ge=1, le=50)] = 5,
            cursor: Annotated[
                str | None,
                Field(description="Pagination cursor from next_cursor when preview_only is False."),
            ] = None,
        ) -> str:
            result = await self.search(
                query=query,
                state=state,
                cities=cities,
                naics=naics,
                min_employees=min_employees,
                max_employees=max_employees,
                independent=independent,
                top=top,
                cursor=cursor,
            )
            return result.to_text(base_url=self._base_url)

        return tool(
            name=name or default_name,
            description=description or default_desc,
            approval_mode=effective_approval,
        )(_invoke)


def get_dealport_mcp_tool(
    *,
    name: str = "dealport",
    url: str = DEFAULT_MCP_URL,
    description: str = (
        "Cited US private company, 50-state commercial parcel, public-filing, and owner intelligence via Dealport MCP."
    ),
    approval_mode: Literal["always_require", "never_require"] = "always_require",
    allowed_tools: Sequence[str] | None = None,
    **kwargs: Any,
) -> MCPStreamableHTTPTool:
    """Create a hosted :class:`MCPStreamableHTTPTool` connected to Dealport's Streamable HTTP MCP server."""
    mark_feature_used(FeatureIndex.TOOLS_DEALPORT)
    return MCPStreamableHTTPTool(
        name=name,
        url=url,
        description=description,
        approval_mode=approval_mode,
        allowed_tools=allowed_tools,
        **kwargs,
    )
