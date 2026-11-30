# Copyright (c) Microsoft. All rights reserved.

from __future__ import annotations

import asyncio
import json
import urllib.error
import urllib.parse
from collections.abc import Mapping
from email.message import Message
from typing import Any, Literal
from unittest.mock import patch

import pytest

from agent_framework_tools.dealport import (
    DEFAULT_BASE_URL,
    DEFAULT_MCP_URL,
    DealportCompanyRecord,
    DealportSearchError,
    DealportSearchResponse,
    DealportSearchTool,
    get_dealport_mcp_tool,
)


class _RecordingRequester:
    def __init__(self, payload: dict[str, Any] | str) -> None:
        self.payload = payload if isinstance(payload, str) else json.dumps(payload)
        self.calls: list[tuple[Literal["GET", "POST"], str, dict[str, str], dict[str, Any] | None]] = []

    async def __call__(
        self,
        method: Literal["GET", "POST"],
        url: str,
        headers: Mapping[str, str],
        body: Mapping[str, Any] | None,
    ) -> str:
        self.calls.append((method, url, dict(headers), dict(body) if body is not None else None))
        await asyncio.sleep(0)
        return self.payload


async def test_preview_search_sample_city_translation_and_keyless_default(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("DP_API_KEY", raising=False)
    monkeypatch.delenv("DP_BASE_URL", raising=False)
    payload = {
        "matching_count": 142,
        "matching_count_more": False,
        "board_url": "https://app.dealport.com/companies/find?state=NY",
        "sample": [
            {
                "id": "cmp_001",
                "name": "Empire Commercial HVAC Inc",
                "domain": "empirehvac.example.com",
                "city": "New York",
                "state": "NY",
                "naics": ["238220", "333415"],
            },
            {
                "id": "cmp_002",
                "name": "Hudson Mechanical Systems",
                "city": "New York",
                "state": "NY",
                "summary": "Filed NY mechanical contractor, 28 employees, independent business.",
            },
            {
                "id": "cmp_003",
                "name": "Extra Sample Excluded By Top",
                "city": "New York",
                "state": "NY",
            },
        ],
    }
    recorder = _RecordingRequester(payload)
    tool_instance = DealportSearchTool(requester=recorder)
    assert tool_instance.preview_only is True
    assert tool_instance.base_url == DEFAULT_BASE_URL

    results = await tool_instance.search(
        "Empire",
        filters=[
            "lambda x: x.state == 'ny'",
            "lambda x: x.city == 'New+York'",
            "lambda x: x.naics == '238220%2C333415'",
            "lambda x: x.min_employees == 15",
            "lambda x: x.min_revenue == 1500000.5",
            "lambda x: x.independent == 'true'",
        ],
        top=2,
        include_total_count=True,
        decode_url_encoded_filters=True,
    )

    assert len(results.records) == 2
    assert (
        results.records[0].format_summary()
        == "Empire Commercial HVAC Inc | New York | NY | NAICS 238220, 333415 | empirehvac.example.com"
    )
    assert results.records[1].format_summary() == "Filed NY mechanical contractor, 28 employees, independent business."
    assert results.total_count == 142
    assert results.metadata == {
        "matching_count": 142,
        "matching_count_more": False,
        "board_url": "https://app.dealport.com/companies/find?state=NY",
    }

    assert len(recorder.calls) == 1
    method, url, headers, body = recorder.calls[0]
    assert method == "POST"
    assert url == "https://app.dealport.com/api/v1/companies/preview"
    assert "Authorization" not in headers
    assert body == {
        "q": "Empire",
        "state": "NY",
        "cities": ["New York"],
        "naics": ["238220", "333415"],
        "min_employees": 15,
        "min_revenue": 1500000.5,
        "independent": True,
    }


async def test_assigned_callable_and_function_filters(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("DP_API_KEY", "dp_test_key")
    recorder = _RecordingRequester({"matching_count": 12, "sample": []})

    state_filter = lambda x: x.state == "OH"  # noqa: E731
    city_filter, county_filter = (
        lambda x: x.city == "New Albany",
        lambda x: x.county == "Franklin",
    )

    def employee_filter(x: Any) -> bool:
        """Filter minimum headcount."""
        return x.min_employees == 20 and x.independent == True  # noqa: E712

    tool_instance = DealportSearchTool(requester=recorder)
    await tool_instance.search(
        "",
        filters=[
            state_filter,
            city_filter,
            county_filter,
            employee_filter,
            lambda x: x.domain == "acme+co.example.com",
        ],
    )

    _, _, headers, body = recorder.calls[0]
    assert headers["Authorization"] == "Bearer dp_test_key"
    assert body == {
        "state": "OH",
        "cities": ["New Albany"],
        "counties": ["Franklin"],
        "min_employees": 20,
        "independent": True,
        "domain": "acme+co.example.com",
    }


@pytest.mark.parametrize(
    "bad_filter",
    [
        "",
        "not valid python ===",
        "lambda x: x.unsupported_field == 'OH'",
        "lambda x: x.state != 'OH'",
        "lambda x: x.state == 'OH' or x.state == 'TX'",
        "lambda x: not (x.state == 'OH')",
        "lambda x: True",
        "lambda x: x.min_employees == -5",
        "lambda x: x.independent == 'maybe'",
        123,
    ],
)
async def test_invalid_filters_rejected_without_sending_request(bad_filter: Any) -> None:
    recorder = _RecordingRequester({"data": []})
    tool_instance = DealportSearchTool(api_key="dp_test_key", preview_only=False, requester=recorder)
    with pytest.raises(DealportSearchError):
        await tool_instance.search("HVAC", filters=bad_filter)
    assert recorder.calls == []


async def test_paid_search_array_naics_cursor_and_none_total() -> None:
    payload = {
        "data": [
            {
                "id": "cmp_900",
                "name": "Summit Roofing Partners",
                "city": "Columbus",
                "state": "OH",
                "naics": ["238160", "236220"],
            }
        ],
        "next_cursor": "25",
    }
    recorder = _RecordingRequester(payload)
    company_filter = (  # noqa: E731
        lambda x: x.state == "oh" and x.city == "Columbus, Dublin" and x.naics == "238160,236220"
    )

    tool_instance = DealportSearchTool(
        api_key="dp_test_key",
        base_url="https://app.dealport.com/",
        preview_only=False,
        requester=recorder,
    )
    results = await tool_instance.search(
        "Summit",
        filters=company_filter,
        top=25,
        cursor="25",
        include_total_count=True,
    )

    assert len(results.records) == 1
    assert results.records[0].id == "cmp_900"
    assert results.records[0].naics == ["238160", "236220"]
    assert results.records[0].resolve_link(tool_instance.base_url) == "https://app.dealport.com/records/cmp_900"
    assert results.total_count is None
    assert results.next_cursor == "25"
    assert results.metadata == {"next_cursor": "25"}

    method, url, _, body = recorder.calls[0]
    assert method == "GET"
    assert body is None
    parsed_url = urllib.parse.urlparse(url)
    assert f"{parsed_url.scheme}://{parsed_url.netloc}{parsed_url.path}" == "https://app.dealport.com/api/v1/companies"
    assert dict(urllib.parse.parse_qsl(parsed_url.query)) == {
        "q": "Summit",
        "limit": "25",
        "cursor": "25",
        "state": "OH",
        "cities": "Columbus,Dublin",
        "naics": "238160,236220",
    }


@pytest.mark.parametrize(
    ("preview_only", "top", "skip", "cursor", "expected_msg"),
    [
        (True, 0, 0, None, "top value must be greater than 0"),
        (True, 51, 0, None, "top value must be less than or equal to 50"),
        (False, 51, 0, None, "top value must be less than or equal to 50"),
        (True, 5, -1, None, "skip value must be greater than or equal to 0"),
        (False, 5, 10, None, "Nonzero skip is not supported when preview_only is False"),
        (True, 5, 0, "25", "cursor pagination is only supported when preview_only is False"),
        (False, 5, 0, "   ", "cursor must be a non-empty string"),
    ],
)
async def test_option_bounds_and_cursor_validation(
    preview_only: bool,
    top: int,
    skip: int,
    cursor: str | None,
    expected_msg: str,
) -> None:
    recorder = _RecordingRequester({"data": []})
    tool_instance = DealportSearchTool(api_key="dp_test_key", preview_only=preview_only, requester=recorder)
    with pytest.raises(DealportSearchError, match=expected_msg):
        await tool_instance.search("HVAC", top=top, skip=skip, cursor=cursor)
    assert recorder.calls == []


def test_paid_mode_requires_api_key(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("DP_API_KEY", raising=False)
    with pytest.raises(DealportSearchError, match="Dealport API key is required"):
        DealportSearchTool(preview_only=False)


async def test_as_function_and_approval_defaults() -> None:
    recorder = _RecordingRequester({
        "matching_count": 3,
        "matching_count_more": False,
        "sample": [{"id": "cmp_1", "name": "Acme Industrial", "city": "Dayton", "state": "OH", "naics": ["332710"]}],
    })
    preview_tool = DealportSearchTool(requester=recorder).as_function()
    assert preview_tool.name == "dealport_preview_companies"
    assert preview_tool.approval_mode == "never_require"
    rendered = await preview_tool.invoke(query="Acme", state="OH", top=1)
    text = rendered[0].text if isinstance(rendered, list) and rendered else str(rendered)
    assert text is not None
    assert "matching_count=3" in text
    assert "Acme Industrial | Dayton | OH | NAICS 332710" in text

    paid_tool = DealportSearchTool(api_key="dp_test_key", preview_only=False, requester=recorder).as_function()
    assert paid_tool.name == "dealport_search_companies"
    assert paid_tool.approval_mode == "always_require"


async def test_transport_and_validation_errors() -> None:
    async def bad_http(
        method: Literal["GET", "POST"],
        url: str,
        headers: Mapping[str, str],
        body: Mapping[str, Any] | None,
    ) -> str:
        await asyncio.sleep(0)
        raise urllib.error.HTTPError(url, 402, "Payment Required", Message(), None)

    tool_instance = DealportSearchTool(requester=bad_http)
    with pytest.raises(DealportSearchError, match="HTTP 402"):
        await tool_instance.search("HVAC")

    bad_json_tool = DealportSearchTool(requester=_RecordingRequester("not-json"))
    with pytest.raises(DealportSearchError, match="Failed to validate"):
        await bad_json_tool.search("HVAC")


def test_record_aliases_and_mcp_helper() -> None:
    record = DealportCompanyRecord.model_validate({
        "id": "cmp_1",
        "name": "Acme Industrial",
        "city": "Dayton",
        "state": "OH",
        "naics_codes": ["332710"],
        "record_url": "https://dealport.com/custom",
    })
    assert record.resolve_link() == "https://dealport.com/custom"
    assert record.format_summary() == "Acme Industrial | Dayton | OH | NAICS 332710"

    resp = DealportSearchResponse.model_validate({"sample_companies": [record.model_dump()]})
    assert resp.records == [record]

    with patch("agent_framework_tools.dealport._tool.MCPStreamableHTTPTool") as mock_mcp:
        get_dealport_mcp_tool(allowed_tools=["preview_companies"])
        mock_mcp.assert_called_once()
        assert mock_mcp.call_args.kwargs["url"] == DEFAULT_MCP_URL
        assert mock_mcp.call_args.kwargs["approval_mode"] == "always_require"
        assert mock_mcp.call_args.kwargs["allowed_tools"] == ["preview_companies"]
