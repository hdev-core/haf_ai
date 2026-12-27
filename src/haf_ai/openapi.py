"""The OpenAPI document served at GET /: what haf_api_node's Swagger UI and /status-api read.

haf_api_node lists an app on both pages by its container's `io.hive.swagger.url` label, and
Swagger UI loads that URL as an OpenAPI document. HAF AI is an MCP server, not a REST API, so
the document describes the one JSON-RPC endpoint (POST /mcp) plus /health, /version and the
citation resolver's redirect (/go/@author/permlink, used only when the operator turns it on), with
one ready-to-send example per tool. It is built from the server's own tool list, so a tool
added or changed in code shows up here without a second copy to keep in step.
"""

from __future__ import annotations

import json
from typing import Any

from . import __version__

# The route haf_api_node gives the module (Caddy and Varnish strip it): where Swagger UI on
# the node must send its requests. The only server listed: on the node `/mcp` is not HAF AI.
NODE_PREFIX = "/haf-ai-api"
# The protocol version the examples name; the server also answers the newer ones.
EXAMPLE_PROTOCOL = "2025-06-18"

# Example values for argument names the tools share; any other required argument gets a
# placeholder of its type.
_EXAMPLE_VALUES: dict[str, Any] = {
    "url": "https://hive.blog/hive5/@hiveio/hive-5-celebrating-our-5th-anniversary-as-hive",
    "account": "hiveio",
    "author": "hiveio",
    "permlink": "hive-5-celebrating-our-5th-anniversary-as-hive",
    "ids": ["hiveio/hive-5-celebrating-our-5th-anniversary-as-hive"],
    "query": "how resource credits work",
}
_PLACEHOLDERS: dict[str, Any] = {
    "string": "",
    "integer": 1,
    "number": 1,
    "boolean": False,
    "array": [],
    "object": {},
}


def _example_arguments(schema: dict[str, Any]) -> dict[str, Any]:
    properties = schema.get("properties") or {}
    arguments: dict[str, Any] = {}
    for name in schema.get("required") or []:
        prop = properties.get(name) or {}
        if name in _EXAMPLE_VALUES:
            arguments[name] = _EXAMPLE_VALUES[name]
        elif "default" in prop:
            arguments[name] = prop["default"]
        elif prop.get("enum"):
            arguments[name] = prop["enum"][0]
        else:
            kind = prop.get("type")
            arguments[name] = _PLACEHOLDERS.get(kind if isinstance(kind, str) else "", "")
    return arguments


def _rpc(method: str, params: dict[str, Any] | None = None) -> dict[str, Any]:
    message: dict[str, Any] = {"jsonrpc": "2.0", "id": 1, "method": method}
    if params is not None:
        message["params"] = params
    return message


def build_spec(tools: list[Any], git_hash: str) -> dict[str, Any]:
    """The document, from `await mcp.list_tools()`."""
    examples: dict[str, Any] = {
        "tools_list": {"summary": "List the tools", "value": _rpc("tools/list")},
    }
    schemas: dict[str, Any] = {}
    lines = []
    for tool in tools:
        # The first paragraph, unwrapped (a docstring sentence can span lines).
        summary = " ".join((tool.description or "").strip().split("\n\n", 1)[0].split())
        lines.append(f"- `{tool.name}`: {summary}")
        schemas[f"{tool.name}_arguments"] = tool.input_schema
        examples[tool.name] = {
            "summary": f"Call {tool.name}",
            "value": _rpc(
                "tools/call",
                {"name": tool.name, "arguments": _example_arguments(tool.input_schema)},
            ),
        }
    description = (
        "A read-only [MCP](https://modelcontextprotocol.io) server that gives AI assistants "
        "citable access to Hive content on this node. Connect an MCP client to `/mcp` "
        "(Streamable HTTP, stateless, JSON responses). This page sends single JSON-RPC "
        "requests to it; each tool's arguments are listed under Schemas.\n\n"
        "Tools:\n" + "\n".join(lines) + "\n\n"
        "Limits per client: tool calls and searches (`search_posts` and `similar_posts` "
        "together) per minute. A limited call answers with a tool result whose "
        "`isError` is true and whose `structuredContent.error` has code `rate_limited` and "
        "`retry_after_s`."
    )
    return {
        "openapi": "3.1.0",
        "info": {
            "title": "HAF AI",
            # The build's hash, as /status-api shows it for the image and the sibling apps'
            # documents carry; the package version beside it.
            "version": git_hash,
            "x-haf-ai-version": __version__,
            "description": description,
            "license": {"name": "MIT", "identifier": "MIT"},
        },
        "servers": [{"url": NODE_PREFIX, "description": "haf_api_node"}],
        "paths": {
            "/mcp": {
                "post": {
                    "summary": "Send one MCP JSON-RPC request",
                    "operationId": "mcp",
                    "parameters": [
                        {
                            "name": "MCP-Protocol-Version",
                            "in": "header",
                            "required": False,
                            "schema": {"type": "string", "default": EXAMPLE_PROTOCOL},
                        }
                    ],
                    "requestBody": {
                        "required": True,
                        "content": {
                            "application/json": {
                                "schema": {"$ref": "#/components/schemas/JsonRpcRequest"},
                                "examples": examples,
                            }
                        },
                    },
                    "responses": {
                        "200": {
                            "description": "The JSON-RPC response (also for a tool error "
                            "or a rate limit)",
                            "content": {
                                "application/json": {
                                    "schema": {"$ref": "#/components/schemas/JsonRpcResponse"}
                                }
                            },
                        },
                        "202": {"description": "A notification, accepted (no body)"},
                        "406": {"description": "Accept does not include application/json"},
                        "413": {"description": "The body is over the size limit"},
                    },
                }
            },
            "/health": {
                "get": {
                    "summary": "Liveness (an upstream being down does not fail it)",
                    "operationId": "health",
                    "responses": {"200": {"description": "Serving"}},
                }
            },
            "/go/@{author}/{permlink}": {
                "get": {
                    "summary": "Citation link: counts the click and redirects to the post on the operator's front end",
                    "description": (
                        "Post links take this form when HAF_AI_RESOLVER_URL is set. The redirect"
                        " goes only to HAF_AI_FRONTEND_URL. Clicks on links this server signed are"
                        " counted per day and client; HAF AI stores no address or post (the node's"
                        " web server access log, if on, records the request like any other)."
                    ),
                    "operationId": "go",
                    "parameters": [
                        {"name": "author", "in": "path", "required": True,
                         "schema": {"type": "string", "pattern": "^[a-z][a-z0-9.-]{1,15}$"}},
                        {"name": "permlink", "in": "path", "required": True,
                         "schema": {"type": "string", "pattern": "^[a-z0-9][a-z0-9_.-]{0,255}$"}},
                        {"name": "c", "in": "query", "required": False,
                         "description": "The client the link was returned to (one of a fixed list)",
                         "schema": {"type": "string"}},
                        {"name": "s", "in": "query", "required": False,
                         "description": "This server's signature of the post and c; unsigned clicks are not counted",
                         "schema": {"type": "string", "pattern": "^[A-Za-z0-9_-]{12}$"}},
                    ],
                    "responses": {
                        "302": {"description": "To the post on the front end (Location header)"},
                        "404": {"description": "Not a post id this server would link"},
                    },
                }
            },
            "/version": {
                "get": {
                    "summary": "The build's git hash",
                    "operationId": "version",
                    "responses": {
                        "200": {
                            "description": "The hash, as a JSON string",
                            "content": {"application/json": {"schema": {"type": "string"}}},
                        }
                    },
                }
            },
        },
        "components": {
            "schemas": {
                "JsonRpcRequest": {
                    "type": "object",
                    "required": ["jsonrpc", "method"],
                    "properties": {
                        "jsonrpc": {"const": "2.0"},
                        "id": {"type": ["integer", "string"]},
                        "method": {"type": "string"},
                        "params": {"type": "object"},
                    },
                },
                "JsonRpcResponse": {
                    "type": "object",
                    "properties": {
                        "jsonrpc": {"const": "2.0"},
                        "id": {"type": ["integer", "string", "null"]},
                        "result": {"type": "object"},
                        "error": {"type": "object"},
                    },
                },
                **schemas,
            }
        },
    }


def encode(spec: dict[str, Any]) -> bytes:
    return json.dumps(spec, separators=(",", ":")).encode()
