# Copyright (c) Microsoft. All rights reserved.

"""Typed models and errors for the Dealport search tool."""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass, field
from typing import Any, TypedDict

from agent_framework import SecretString
from pydantic import AliasChoices, BaseModel, Field

DEFAULT_BASE_URL = "https://app.dealport.com"
DEFAULT_MCP_URL = "https://app.dealport.com/api/mcp"


class DealportSearchError(Exception):
    """Raised when Dealport search configuration, filters, or transport fail."""


class DealportSettings(TypedDict, total=False):
    """Environment-backed settings for :class:`DealportSearchTool`.

    Resolved via :func:`agent_framework.load_settings` with prefix ``DP_``:
    ``DP_API_KEY`` and ``DP_BASE_URL``.
    """

    api_key: SecretString | None
    base_url: str | None


class DealportCompanyRecord(BaseModel):
    """A cited US company Record returned by Dealport."""

    id: str = ""
    name: str = ""
    domain: str | None = None
    city: str | None = None
    state: str | None = None
    naics: str | list[str] | None = Field(
        default=None,
        validation_alias=AliasChoices("naics", "naics_codes"),
    )
    summary: str | None = None
    record_url: str | None = None

    def format_summary(self) -> str:
        """Format a concise single-line summary for agent tool output."""
        if self.summary:
            return self.summary
        parts: list[str] = [part for part in (self.name, self.city, self.state) if part]
        if isinstance(self.naics, str):
            clean_naics = self.naics.strip()
            if clean_naics:
                parts.append(f"NAICS {clean_naics}")
        elif isinstance(self.naics, list):
            codes = [code.strip() for code in self.naics if isinstance(code, str) and code.strip()]
            if codes:
                parts.append(f"NAICS {', '.join(codes)}")
        if self.domain:
            parts.append(self.domain)
        return " | ".join(parts)

    def resolve_link(self, base_url: str = DEFAULT_BASE_URL) -> str:
        """Return the canonical Dealport Record URL."""
        if self.record_url:
            return self.record_url
        clean_base = base_url.rstrip("/")
        if self.id:
            return f"{clean_base}/records/{self.id}"
        return clean_base


class DealportSearchResponse(BaseModel):
    """Normalized response from Dealport company preview or search endpoints."""

    data: list[DealportCompanyRecord] = Field(default_factory=list)
    sample: list[DealportCompanyRecord] = Field(
        default_factory=list,
        validation_alias=AliasChoices("sample", "sample_companies"),
    )
    matching_count: int | None = None
    matching_count_more: bool | None = None
    next_cursor: str | None = None
    board_url: str | None = None
    meta: dict[str, Any] = Field(default_factory=dict)

    @property
    def records(self) -> list[DealportCompanyRecord]:
        """Return company Records from paid search (``data``) or preview (``sample``)."""
        return self.data if self.data else self.sample


@dataclass(frozen=True)
class DealportSearchResults:
    """Structured result returned by :meth:`DealportSearchTool.search`."""

    records: tuple[DealportCompanyRecord, ...]
    total_count: int | None = None
    next_cursor: str | None = None
    metadata: Mapping[str, Any] = field(default_factory=dict)

    def to_text(self, *, base_url: str = DEFAULT_BASE_URL) -> str:
        """Render search results as concise, cited plain text for LLM consumption."""
        header_parts: list[str] = []
        if self.total_count is not None:
            more_suffix = "+" if self.metadata.get("matching_count_more") is True else ""
            header_parts.append(f"matching_count={self.total_count}{more_suffix}")
        if self.next_cursor:
            header_parts.append(f"next_cursor={self.next_cursor}")
        board_url = self.metadata.get("board_url")
        if isinstance(board_url, str) and board_url:
            header_parts.append(f"board_url={board_url}")

        lines: list[str] = []
        if header_parts:
            lines.append("Dealport search (" + ", ".join(header_parts) + "):")
        if not self.records:
            lines.append("No company Records returned.")
            return "\n".join(lines)
        for idx, record in enumerate(self.records, start=1):
            link = record.resolve_link(base_url)
            lines.append(f"{idx}. {record.format_summary()} ({link})")
        return "\n".join(lines)
