"""Minimal MCP Apps host for the demo (stand-in for ext-apps ``examples/basic-host``).

The browser page plays the host role of the ext-apps protocol (``ui/initialize``,
``ui/notifications/tool-input`` / ``tool-result``, proxied ``tools/call``, ``size-changed``);
this Python side is the host's MCP client: it talks to the ``case-review`` server over
Streamable HTTP with ``mcp.Client`` and enforces ``_meta.ui.visibility`` (a view may only call
tools visible to ``app``; the model side only sees tools visible to ``model``).

    python -m advanced.case_review.server --root . --port 8765        # terminal 1
    python -m advanced.case_review.demo_host --mcp http://127.0.0.1:8765/mcp --port 8766
    # open http://127.0.0.1:8766/
"""

from __future__ import annotations

import argparse
from pathlib import Path
from typing import Any

from mcp import Client

UI_MIME = "text/html;profile=mcp-app"


def _visibility(tool: Any) -> list[str]:
    ui = (tool.meta or {}).get("ui") or {}
    return list(ui.get("visibility") or ["model", "app"])


def build_app(mcp_url: str) -> Any:
    from starlette.applications import Starlette
    from starlette.requests import Request
    from starlette.responses import FileResponse, JSONResponse
    from starlette.routing import Route

    async def index(_: Request) -> FileResponse:
        return FileResponse(Path(__file__).with_name("demo_host.html"))

    async def tools(_: Request) -> JSONResponse:
        async with Client(mcp_url) as client:
            listed = (await client.list_tools()).tools
        return JSONResponse({"tools": [{"name": t.name, "visibility": _visibility(t),
                                        "resourceUri": ((t.meta or {}).get("ui") or {})
                                        .get("resourceUri")} for t in listed]})

    async def resource(request: Request) -> JSONResponse:
        uri = request.query_params.get("uri", "")
        if not uri.startswith("ui://"):
            return JSONResponse({"error": "only ui:// resources"}, status_code=400)
        async with Client(mcp_url) as client:
            content = (await client.read_resource(uri)).contents[0]
        if content.mime_type != UI_MIME:  # hosts must not render other MIME types
            return JSONResponse({"error": f"unexpected MIME {content.mime_type}"}, status_code=502)
        return JSONResponse({"uri": uri, "mimeType": content.mime_type, "text": content.text})

    async def call(request: Request) -> JSONResponse:
        body = await request.json()
        name, caller = body.get("name"), body.get("caller")
        async with Client(mcp_url) as client:
            listed = {t.name: t for t in (await client.list_tools()).tools}
            if name not in listed or caller not in _visibility(listed[name]):
                return JSONResponse({"error": f"tool {name!r} is not visible to {caller!r}"},
                                    status_code=403)
            result = await client.call_tool(name, body.get("arguments") or {})
        return JSONResponse(result.model_dump(by_alias=True, exclude_none=True, mode="json"))

    return Starlette(routes=[Route("/", index), Route("/api/tools", tools),
                             Route("/api/resource", resource),
                             Route("/api/call", call, methods=["POST"])])


def main() -> None:
    parser = argparse.ArgumentParser(description="minimal MCP Apps host for case-review")
    parser.add_argument("--mcp", default="http://127.0.0.1:8765/mcp")
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=8766)
    args = parser.parse_args()
    import uvicorn

    print(f"MCP Apps demo host: http://{args.host}:{args.port}/  (server {args.mcp})")
    uvicorn.run(build_app(args.mcp), host=args.host, port=args.port)


if __name__ == "__main__":
    main()
