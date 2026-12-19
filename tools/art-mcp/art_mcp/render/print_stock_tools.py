"""Print Projection stock discovery and validation tools (adapters over
``print_stock_ops``)."""

import json

from mcp.server.mcpserver import MCPServer
from mcp.types import CallToolResult, TextContent

from art_mcp.render import print_stock_ops as ops
from art_mcp.render.adapter import as_tool_errors
from art_mcp.render.session import RenderSession


def _json_result(data: dict) -> CallToolResult:
    return CallToolResult(
        content=[TextContent(type="text", text=json.dumps(data, separators=(",", ":")))],
        structured_content=data,
    )


def register(server: MCPServer, session: RenderSession) -> None:
    @server.tool()
    def list_print_stocks() -> CallToolResult:
        """List built-in Print Projection stocks (4 derived spectral stocks + agx_neutral_v1)
        with id, name, medium, model_type, default_view, allowed_views, method, approximation,
        file, sha256, available, unavailable_reason, license and attribution."""
        with as_tool_errors():
            return _json_result(ops.list_print_stocks(session))

    @server.tool()
    def validate_print_stock(path: str, image: str | None = None) -> CallToolResult:
        """Validate a local custom art.print-stock v1 JSON file inside an authorized root
        (or beside the specified open `image`) and return its metadata and lowercase sha256
        digest for `[Print Projection] StockSHA256`."""
        with as_tool_errors():
            return _json_result(ops.validate_print_stock(session, path, image=image))
