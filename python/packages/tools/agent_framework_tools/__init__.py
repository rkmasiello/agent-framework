# Copyright (c) Microsoft. All rights reserved.

"""Built-in tools for the Microsoft Agent Framework."""

from __future__ import annotations

import importlib.metadata

try:
    __version__ = importlib.metadata.version(__name__)
except importlib.metadata.PackageNotFoundError:
    __version__ = "0.0.0"

from .dealport import (
    DEFAULT_BASE_URL as DEALPORT_DEFAULT_BASE_URL,
)
from .dealport import (
    DEFAULT_MCP_URL as DEALPORT_DEFAULT_MCP_URL,
)
from .dealport import (
    DealportCompanyRecord,
    DealportSearchError,
    DealportSearchResponse,
    DealportSearchResults,
    DealportSearchTool,
    DealportSettings,
    get_dealport_mcp_tool,
)

__all__ = [
    "DEALPORT_DEFAULT_BASE_URL",
    "DEALPORT_DEFAULT_MCP_URL",
    "DealportCompanyRecord",
    "DealportSearchError",
    "DealportSearchResponse",
    "DealportSearchResults",
    "DealportSearchTool",
    "DealportSettings",
    "__version__",
    "get_dealport_mcp_tool",
]
