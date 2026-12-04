# -*- coding: utf-8 -*-
"""Local MCP (Model Context Protocol) stdio server over QuickKV's shared app layer.

Zero network exposure: communicates exclusively over stdin/stdout JSON-RPC 2.0,
and reuses the exact same target resolution, ownership locks, idempotency, and
user authorization policy as the ``qkv`` CLI.
"""
import copy
import json
import sys

from app.handlers import build_default_dispatcher
from cli.client import execute_command
from core.config import VERSION


MCP_PROTOCOL_VERSION = "2024-11-05"


def op_to_tool_name(op):
    return "qkv_" + op.replace(".", "_")


def build_mcp_tools(dispatcher=None):
    disp = dispatcher or build_default_dispatcher()
    tools = []
    name_to_op = {}
    for spec in disp.list_specs():
        tool_name = op_to_tool_name(spec.op)
        name_to_op[tool_name] = spec.op
        schema = copy.deepcopy(spec.params_schema) if isinstance(spec.params_schema, dict) else {"type": "object", "properties": {}}
        props = schema.setdefault("properties", {})
        props.setdefault("_profile", {"type": "string", "description": "可选：覆盖目标资料库（名称/ID/绝对路径）"})
        props.setdefault("_data_root", {"type": "string", "description": "可选：指定隔离资料库绝对路径"})
        props.setdefault("_mode", {"type": "string", "enum": ["auto", "ipc", "offline"], "description": "可选：执行模式"})
        props.setdefault("_request_id", {"type": "string", "description": "可选：幂等请求 ID（超时重试时复用）"})
        if spec.destructive or spec.op in ("word.batch", "profile.migrate", "comp.catalog.apply"):
            props.setdefault("confirmation_id", {"type": "string", "description": "高影响操作经用户亲自审批后获得的一次性确认单 ID"})
        tools.append({
            "name": tool_name,
            "description": spec.summary + (" [需桌面端运行]" if spec.online_only else ""),
            "inputSchema": schema,
        })
    return tools, name_to_op


class McpServer:
    def __init__(
        self,
        *,
        default_mode=None,
        profile_selector=None,
        data_root=None,
        timeout_ms=5000,
        read_only=None,
        local_root=None,
        program_root=None,
        registry_dir=None,
        socket_factory=None,
        ownership_factory=None,
        dispatcher=None,
    ):
        self.default_mode = default_mode
        self.profile_selector = profile_selector
        self.data_root = data_root
        self.timeout_ms = timeout_ms
        self.read_only = read_only
        self.local_root = local_root
        self.program_root = program_root
        self.registry_dir = registry_dir
        self.socket_factory = socket_factory
        self.ownership_factory = ownership_factory
        self.dispatcher = dispatcher or build_default_dispatcher()
        self.tools, self.name_to_op = build_mcp_tools(self.dispatcher)

    def handle_message(self, message):
        """Process a single JSON-RPC 2.0 message and return a response dict or None."""
        if not isinstance(message, dict):
            return {
                "jsonrpc": "2.0",
                "id": None,
                "error": {"code": -32600, "message": "Invalid Request"},
            }
        req_id = message.get("id")
        method = message.get("method")
        params = message.get("params") or {}

        # Notifications carry no id and expect no reply.
        if req_id is None and isinstance(method, str) and method.startswith("notifications/"):
            return None

        if method == "initialize":
            return {
                "jsonrpc": "2.0",
                "id": req_id,
                "result": {
                    "protocolVersion": MCP_PROTOCOL_VERSION,
                    "capabilities": {"tools": {"listChanged": False}},
                    "serverInfo": {"name": "quickkv", "version": VERSION},
                },
            }

        if method == "ping":
            return {"jsonrpc": "2.0", "id": req_id, "result": {}}

        if method == "tools/list":
            return {"jsonrpc": "2.0", "id": req_id, "result": {"tools": self.tools}}

        if method == "tools/call":
            tool_name = params.get("name")
            raw_args = dict(params.get("arguments") or {})
            op = self.name_to_op.get(tool_name)
            if op is None:
                return {
                    "jsonrpc": "2.0",
                    "id": req_id,
                    "error": {"code": -32602, "message": f"Unknown tool: {tool_name}"},
                }
            profile_override = raw_args.pop("_profile", self.profile_selector)
            data_root_override = raw_args.pop("_data_root", self.data_root)
            mode_override = raw_args.pop("_mode", self.default_mode)
            request_id = raw_args.pop("_request_id", None)

            envelope = execute_command(
                op,
                raw_args,
                mode=mode_override,
                profile_selector=profile_override,
                data_root=data_root_override,
                request_id=request_id,
                timeout_ms=self.timeout_ms,
                read_only=self.read_only,
                local_root=self.local_root,
                program_root=self.program_root,
                registry_dir=self.registry_dir,
                socket_factory=self.socket_factory,
                ownership_factory=self.ownership_factory,
                dispatcher=self.dispatcher,
            )
            return {
                "jsonrpc": "2.0",
                "id": req_id,
                "result": {
                    "content": [
                        {"type": "text", "text": json.dumps(envelope, ensure_ascii=False)}
                    ],
                    "structuredContent": envelope,
                    "isError": not bool(envelope.get("ok")),
                },
            }

        return {
            "jsonrpc": "2.0",
            "id": req_id,
            "error": {"code": -32601, "message": f"Method not found: {method}"},
        }


def _read_message(stream):
    """Read either newline-delimited JSON or Content-Length framed JSON-RPC."""
    while True:
        first = stream.readline()
        if not first:
            return None, None
        stripped = first.strip()
        if not stripped:
            continue
        if stripped.startswith("{") or stripped.startswith("["):
            return json.loads(stripped), "ndjson"
        if stripped.lower().startswith("content-length:"):
            length = int(stripped.split(":", 1)[1].strip())
            while True:
                hdr = stream.readline()
                if not hdr or not hdr.strip():
                    break
            body = stream.read(length)
            return json.loads(body), "lsp"
        raise ValueError(f"Unsupported framing header: {stripped[:64]}")


def _write_message(stream, payload, framing):
    encoded = json.dumps(payload, ensure_ascii=False, separators=(",", ":"))
    if framing == "lsp":
        raw = encoded.encode("utf-8")
        stream.write(f"Content-Length: {len(raw)}\r\n\r\n{encoded}")
    else:
        stream.write(encoded + "\n")
    stream.flush()


def run_mcp_stdio_server(
    *,
    default_mode=None,
    profile_selector=None,
    data_root=None,
    timeout_ms=5000,
    read_only=None,
    in_stream=None,
    out_stream=None,
):
    server = McpServer(
        default_mode=default_mode,
        profile_selector=profile_selector,
        data_root=data_root,
        timeout_ms=timeout_ms,
        read_only=read_only,
    )
    reader = in_stream if in_stream is not None else sys.stdin
    writer = out_stream if out_stream is not None else sys.stdout

    while True:
        try:
            message, framing = _read_message(reader)
        except Exception as exc:
            _write_message(
                writer,
                {"jsonrpc": "2.0", "id": None, "error": {"code": -32700, "message": f"Parse error: {exc}"}},
                "ndjson",
            )
            continue
        if message is None:
            break
        response = server.handle_message(message)
        if response is not None:
            _write_message(writer, response, framing)
    return 0
