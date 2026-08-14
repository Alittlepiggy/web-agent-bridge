import asyncio
import json
import os
import re
import time
import hmac
import secrets
import uuid
import mimetypes
import shutil
from pathlib import Path
from typing import Any
from dataclasses import dataclass, field

from contextlib import asynccontextmanager

from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse, StreamingResponse, Response


BRIDGE_VERSION = "28.1-quality-parity"
DEFAULT_MODEL = os.getenv("BRIDGE_MODEL", "gpt-4o")
BRIDGE_HOST = os.getenv("BRIDGE_HOST", "127.0.0.1")
BRIDGE_PORT = int(os.getenv("BRIDGE_PORT", "8000"))
BRIDGE_WORKSPACE = os.path.abspath(os.getenv("BRIDGE_WORKSPACE", os.getcwd()))
BRIDGE_POLL_TIMEOUT = float(os.getenv("BRIDGE_POLL_TIMEOUT", "8"))
BRIDGE_TASK_TIMEOUT = float(os.getenv("BRIDGE_TASK_TIMEOUT", "240"))
BRIDGE_PARSE_RETRIES = int(os.getenv("BRIDGE_PARSE_RETRIES", "2"))
BRIDGE_DEBUG = os.getenv("BRIDGE_DEBUG", "").lower() in {"1", "true", "yes", "on"}
BRIDGE_FRESH_CHAT = os.getenv("BRIDGE_FRESH_CHAT", "0").lower() not in {"0", "false", "no", "off"}

BRIDGE_API_KEY = os.getenv("BRIDGE_API_KEY", "").strip()
BRIDGE_BROWSER_TOKEN = (os.getenv("BRIDGE_BROWSER_TOKEN", "").strip()) or BRIDGE_API_KEY
BRIDGE_ALLOW_INSECURE = os.getenv("BRIDGE_ALLOW_INSECURE", "1").lower() not in {"0", "false", "no", "off"}
MAX_REQUEST_BYTES = int(os.getenv("BRIDGE_MAX_REQUEST_BYTES", str(8 * 1024 * 1024)))
MAX_BROWSER_OUTPUT_CHARS = int(os.getenv("BRIDGE_MAX_BROWSER_OUTPUT_CHARS", str(2_000_000)))
MAX_BROWSER_CHUNK_CHARS = int(os.getenv("BRIDGE_MAX_BROWSER_CHUNK_CHARS", str(256_000)))
MAX_BROWSER_ERROR_CHARS = int(os.getenv("BRIDGE_MAX_BROWSER_ERROR_CHARS", "4096"))
MAX_UPLOAD_BYTES = int(os.getenv("BRIDGE_MAX_UPLOAD_BYTES", str(16 * 1024 * 1024)))
UPLOAD_DIR = os.path.abspath(os.getenv("BRIDGE_UPLOAD_DIR", os.path.join(BRIDGE_WORKSPACE, ".bridge_uploads")))
MAX_TOOL_COUNT = int(os.getenv("BRIDGE_MAX_TOOL_COUNT", "64"))
MAX_TOOL_NAME_CHARS = int(os.getenv("BRIDGE_MAX_TOOL_NAME_CHARS", "128"))
MAX_TOOL_CALLS = int(os.getenv("BRIDGE_MAX_TOOL_CALLS", "16"))
MAX_PENDING_TASKS = int(os.getenv("BRIDGE_MAX_PENDING_TASKS", "4"))
MAX_TASK_MESSAGES = int(os.getenv("BRIDGE_MAX_TASK_MESSAGES", "32"))

REQUEST_OPTION_KEYS = {
    "temperature",
    "top_p",
    "max_tokens",
    "max_completion_tokens",
    "max_output_tokens",
    "tool_choice",
    "parallel_tool_calls",
    "response_format",
    "text",
    "reasoning",
    "reasoning_effort",
    "verbosity",
    "seed",
    "stop",
    "presence_penalty",
    "frequency_penalty",
    "truncation",
    "store",
    "include",
    "service_tier",
    "user",
}


@asynccontextmanager
async def lifespan(app: FastAPI):
    os.makedirs(UPLOAD_DIR, exist_ok=True)
    print(f"Bridge upload directory: {UPLOAD_DIR}")
    yield


app = FastAPI(title=f"ChatGPT Web Local Agent Bridge ({BRIDGE_VERSION})", lifespan=lifespan)

task_queue: asyncio.Queue[dict[str, Any]] = asyncio.Queue()
@dataclass
class _PendingTask:
    queue: asyncio.Queue[dict[str, Any]]
    task_token: str


class _RequestLimitError(ValueError):
    """Request body or output exceeds the configured limit."""


class _TaskOverloadError(RuntimeError):
    """Task queue is at capacity."""


pending_tasks: dict[str, _PendingTask] = {}
global_task_lock = asyncio.Lock()


def debug_log(message: str) -> None:
    if BRIDGE_DEBUG:
        print(message)




def _request_token(request: Request) -> str:
    """Extract bearer token or X-API-Key from request headers."""
    authorization = request.headers.get("authorization", "")
    scheme, _, token = authorization.partition(" ")
    if scheme.lower() == "bearer":
        return token.strip()
    return request.headers.get("x-api-key", "").strip()


def _configured_token(kind: str) -> str:
    """Return the expected credential for the given endpoint kind."""
    if kind == "browser":
        return BRIDGE_BROWSER_TOKEN
    return BRIDGE_API_KEY


def authorize_request(request: Request, kind: str) -> JSONResponse | None:
    """Return a 401/503 JSONResponse if the request is not authorized, or None."""
    if BRIDGE_ALLOW_INSECURE:
        return None
    expected = _configured_token(kind)
    if not expected:
        return JSONResponse(
            {"error": {"message": "bridge credentials are not configured", "type": "configuration_error"}},
            status_code=503,
            headers={"WWW-Authenticate": "Bearer"},
        )
    if not hmac.compare_digest(_request_token(request), expected):
        return JSONResponse(
            {"error": {"message": "authentication required", "type": "authentication_error"}},
            status_code=401,
            headers={"WWW-Authenticate": "Bearer"},
        )
    return None


async def read_json_request(request: Request) -> dict[str, Any]:
    """Read, bound, and parse a JSON request body. Raises ValueError on invalid JSON."""
    try:
        body = await request.json()
    except Exception as exc:
        debug_log(f"[Bridge Debug] invalid json body: {exc}")
        raise ValueError("invalid json") from exc
    if not isinstance(body, dict):
        raise ValueError("request body must be a JSON object")
    raw = json.dumps(body, ensure_ascii=False)
    if len(raw) > MAX_REQUEST_BYTES:
        raise _RequestLimitError(f"request body exceeds {MAX_REQUEST_BYTES} bytes")
    return body


def public_error(exc: Exception) -> tuple[str, str, int]:
    """Map an exception to a (message, type, status_code) tuple for the client."""
    if isinstance(exc, ValueError):
        return str(exc), "invalid_request_error", 400
    if isinstance(exc, _RequestLimitError):
        return str(exc), "request_too_large", 413
    if isinstance(exc, _TaskOverloadError):
        return str(exc), "overloaded_error", 429
    if isinstance(exc, TimeoutError):
        return "browser task timed out", "timeout_error", 504
    if isinstance(exc, RuntimeError):
        return "browser task failed", "browser_error", 502
    debug_log(f"[Bridge Debug] unexpected error: {exc!r}")
    return "bridge request failed", "bridge_error", 500
def extract_text_from_content(content_raw: Any) -> str:
    """Extract text from content, handling image_url and file types with markers."""
    if isinstance(content_raw, str):
        return content_raw
    if isinstance(content_raw, list):
        text_parts: list[str] = []
        for item in content_raw:
            if isinstance(item, str):
                text_parts.append(item)
            elif isinstance(item, dict):
                item_type = item.get("type", "")
                if item_type == "text":
                    text_parts.append(item.get("text", ""))
                elif item_type == "image_url":
                    url_data = item.get("image_url", {})
                    if isinstance(url_data, dict):
                        url = url_data.get("url", "")
                    else:
                        url = str(url_data) if url_data else ""
                    if url:
                        if url.startswith("data:"):
                            text_parts.append(f"[Image: inline base64 data ({len(url)} chars)]")
                        else:
                            text_parts.append(f"[Image URL: {url}]")
                    else:
                        text_parts.append("[Image]")
                elif item_type in ("file", "input_file"):
                    file_data = item.get("file", {})
                    if isinstance(file_data, dict):
                        filename = file_data.get("filename", "file")
                        file_data_content = file_data.get("file_data", "")
                        if file_data_content:
                            text_parts.append(f"[File: {filename}]\n{file_data_content}")
                        else:
                            text_parts.append(f"[File: {filename}]")
                    else:
                        text_parts.append(f"[File: {file_data}]")
                else:
                    for key in ("text", "content", "code", "value", "data", "input_text", "output_text"):
                        value = item.get(key)
                        if isinstance(value, str):
                            text_parts.append(value)
                            break
        return "\n".join(text_parts)
    if isinstance(content_raw, dict):
        item_type = content_raw.get("type", "")
        if item_type == "image_url":
            url_data = content_raw.get("image_url", {})
            if isinstance(url_data, dict):
                url = url_data.get("url", "")
            else:
                url = str(url_data) if url_data else ""
            if url:
                if url.startswith("data:"):
                    return f"[Image: inline base64 data ({len(url)} chars)]"
                return f"[Image URL: {url}]"
            return "[Image]"
        if item_type in ("file", "input_file"):
            file_data = content_raw.get("file", {})
            if isinstance(file_data, dict):
                filename = file_data.get("filename", "file")
                file_data_content = file_data.get("file_data", "")
                if file_data_content:
                    return f"[File: {filename}]\n{file_data_content}"
                return f"[File: {filename}]"
            return f"[File: {file_data}]"
        for key in ("text", "content", "code", "value", "data", "input_text", "output_text"):
            value = content_raw.get(key)
            if isinstance(value, str):
                return value
    return "" if content_raw is None else str(content_raw)


def normalize_tool(raw_tool: Any) -> dict[str, Any] | None:
    if not isinstance(raw_tool, dict):
        return None

    if isinstance(raw_tool.get("function"), dict):
        function = raw_tool["function"]
        name = function.get("name")
        if not isinstance(name, str) or not name:
            return None
        return {
            "type": "function",
            "name": name,
            "description": function.get("description", raw_tool.get("description", "")),
            "parameters": function.get("parameters", raw_tool.get("parameters", {"type": "object"})),
        }

    name = raw_tool.get("name")
    if not isinstance(name, str) or not name:
        tool_type = raw_tool.get("type")
        if isinstance(tool_type, str) and tool_type not in ("function", "custom"):
            name = tool_type
        else:
            return None

    normalized = {
        "type": raw_tool.get("type", "function"),
        "name": name,
        "description": raw_tool.get("description", ""),
        "parameters": raw_tool.get("parameters", {"type": "object"}),
    }
    for key in ("strict", "annotations"):
        if key in raw_tool:
            normalized[key] = raw_tool[key]
    return normalized


def normalize_tools(raw_tools: Any) -> tuple[list[dict[str, Any]], set[str]]:
    tools: list[dict[str, Any]] = []
    allowed: set[str] = set()
    if not isinstance(raw_tools, list):
        return tools, allowed

    for raw_tool in raw_tools:
        tool = normalize_tool(raw_tool)
        if tool is None:
            continue
        tools.append(tool)
        allowed.add(tool["name"])
    return tools, allowed


def extract_request_options(raw_data: dict[str, Any]) -> dict[str, Any]:
    return {key: raw_data[key] for key in REQUEST_OPTION_KEYS if key in raw_data and raw_data[key] is not None}


def normalize_responses_request(raw_data: dict[str, Any]) -> dict[str, Any]:
    tools, allowed = normalize_tools(raw_data.get("tools", []))
    raw_input = raw_data.get("input", [])
    if isinstance(raw_input, str):
        input_items: list[Any] = [{"type": "message", "role": "user", "content": raw_input}]
    elif isinstance(raw_input, list):
        input_items = raw_input
    else:
        input_items = [raw_input]

    # Extract file references from input items
    files: list[dict[str, Any]] = []
    for item in input_items:
        if isinstance(item, dict):
            content = item.get("content", "")
            if isinstance(content, list):
                for part in content:
                    if isinstance(part, dict):
                        part_type = part.get("type", "")
                        if part_type == "image_url":
                            url_data = part.get("image_url", {})
                            if isinstance(url_data, dict):
                                url = url_data.get("url", "")
                                if url and url.startswith("data:"):
                                    files.append({
                                        "url": url,
                                        "filename": "image.png",
                                        "type": "image",
                                    })
                        elif part_type in ("file", "input_file"):
                            file_data = part.get("file", {})
                            if isinstance(file_data, dict):
                                filename = file_data.get("filename", "file")
                                file_data_content = file_data.get("file_data", "")
                                if file_data_content and not file_data_content.startswith("data:"):
                                    files.append({
                                        "url": file_data_content,
                                        "filename": filename,
                                        "type": "file",
                                    })

    return {
        "api": "responses",
        "model": raw_data.get("model", DEFAULT_MODEL),
        "instructions": raw_data.get("instructions", ""),
        "input": input_items,
        "tools": tools,
        "allowed_tool_names": allowed,
        "previous_response_id": raw_data.get("previous_response_id"),
        "stream": bool(raw_data.get("stream", False)),
        "metadata": raw_data.get("metadata", {}),
        "request_options": extract_request_options(raw_data),
        "files": files,
    }


def normalize_chat_request(raw_data: dict[str, Any]) -> dict[str, Any]:
    tools, allowed = normalize_tools(raw_data.get("tools", []))
    instructions: list[str] = []
    input_items: list[dict[str, Any]] = []
    files: list[dict[str, Any]] = []

    for msg in raw_data.get("messages", []):
        if not isinstance(msg, dict):
            continue
        role = msg.get("role")
        content = msg.get("content", "")
        if role in ("system", "developer"):
            text = extract_text_from_content(content)
            if text:
                instructions.append(text)
        elif role == "tool":
            input_items.append(
                {
                    "type": "function_call_output",
                    "call_id": msg.get("tool_call_id", msg.get("call_id", "")),
                    "output": extract_text_from_content(content),
                }
            )
        else:
            item = {
                "type": "message",
                "role": role or "user",
                "content": content,
            }
            if "tool_calls" in msg:
                item["tool_calls"] = msg["tool_calls"]
            input_items.append(item)

        # Extract file references from content
        if isinstance(content, list):
            for item in content:
                if isinstance(item, dict):
                    item_type = item.get("type", "")
                    if item_type == "image_url":
                        url_data = item.get("image_url", {})
                        if isinstance(url_data, dict):
                            url = url_data.get("url", "")
                            if url and url.startswith("data:"):
                                files.append({
                                    "url": url,
                                    "filename": "image.png",
                                    "type": "image",
                                })
                    elif item_type in ("file", "input_file"):
                        file_data = item.get("file", {})
                        if isinstance(file_data, dict):
                            filename = file_data.get("filename", "file")
                            file_data_content = file_data.get("file_data", "")
                            if file_data_content and not file_data_content.startswith("data:"):
                                files.append({
                                    "url": file_data_content,
                                    "filename": filename,
                                    "type": "file",
                                })

    return {
        "api": "chat",
        "model": raw_data.get("model", DEFAULT_MODEL),
        "instructions": "\n\n".join(instructions),
        "input": input_items,
        "tools": tools,
        "allowed_tool_names": allowed,
        "previous_response_id": None,
        "stream": bool(raw_data.get("stream", False)),
        "metadata": {},
        "request_options": extract_request_options(raw_data),
        "files": files,
    }


def _json_default(value: Any) -> Any:
    if isinstance(value, set):
        return sorted(value)
    return str(value)


def _format_content_for_browser(content: Any) -> str:
    """Format content value for the browser prompt, handling text, image_url, and file types."""
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        parts: list[str] = []
        for item in content:
            if isinstance(item, str):
                parts.append(item)
            elif isinstance(item, dict):
                item_type = item.get("type", "")
                if item_type == "text":
                    parts.append(item.get("text", ""))
                elif item_type == "image_url":
                    url_data = item.get("image_url", {})
                    if isinstance(url_data, dict):
                        url = url_data.get("url", "")
                    else:
                        url = str(url_data) if url_data else ""
                    if url:
                        if url.startswith("data:"):
                            parts.append(f"[Image: inline base64 data ({len(url)} chars)]")
                        else:
                            parts.append(f"[Image URL: {url}]")
                    else:
                        parts.append("[Image]")
                elif item_type in ("file", "input_file"):
                    file_data = item.get("file", {})
                    if isinstance(file_data, dict):
                        filename = file_data.get("filename", "file")
                        file_data_content = file_data.get("file_data", "")
                        if file_data_content:
                            parts.append(f"[File: {filename}]\n{file_data_content}")
                        else:
                            parts.append(f"[File: {filename}]")
                    else:
                        parts.append(f"[File: {file_data}]")
                else:
                    for key in ("text", "content", "code", "value", "data", "input_text", "output_text"):
                        value = item.get(key)
                        if isinstance(value, str):
                            parts.append(value)
                            break
        return "\n".join(parts)
    if isinstance(content, dict):
        item_type = content.get("type", "")
        if item_type == "image_url":
            url_data = content.get("image_url", {})
            if isinstance(url_data, dict):
                url = url_data.get("url", "")
            else:
                url = str(url_data) if url_data else ""
            if url:
                if url.startswith("data:"):
                    return f"[Image: inline base64 data ({len(url)} chars)]"
                return f"[Image URL: {url}]"
            return "[Image]"
        if item_type in ("file", "input_file"):
            file_data = content.get("file", {})
            if isinstance(file_data, dict):
                filename = file_data.get("filename", "file")
                file_data_content = file_data.get("file_data", "")
                if file_data_content:
                    return f"[File: {filename}]\n{file_data_content}"
                return f"[File: {filename}]"
            return f"[File: {file_data}]"
        for key in ("text", "content", "code", "value", "data", "input_text", "output_text"):
            value = content.get(key)
            if isinstance(value, str):
                return value
        return ""
    return str(content) if content is not None else ""


def _format_conversation_for_browser(input_items: list[dict[str, Any]]) -> str:
    """Format the conversation input items as a natural conversation for the browser prompt."""
    lines: list[str] = []
    for item in input_items:
        item_type = item.get("type", "")
        if item_type == "function_call_output":
            call_id = item.get("call_id", "")
            output = item.get("output", "")
            output_preview = output[:2000] + "..." if len(output) > 2000 else output
            lines.append(f"[Tool Result ({call_id})]")
            lines.append(output_preview)
            lines.append("")
        elif item_type == "message":
            role = item.get("role", "user")
            content = _format_content_for_browser(item.get("content", ""))
            tool_calls = item.get("tool_calls")
            if role == "assistant":
                if content or tool_calls:
                    lines.append("[Assistant]")
                if content:
                    lines.append(content)
                if tool_calls:
                    for tc in tool_calls:
                        tc_func = tc.get("function", tc)
                        tc_name = tc_func.get("name", "unknown")
                        tc_id = tc.get("id", "")
                        tc_args = tc_func.get("arguments", "{}")
                        if tc_id:
                            lines.append(f"  Tool call [{tc_id}]: {tc_name}({tc_args})")
                        else:
                            lines.append(f"  Tool call: {tc_name}({tc_args})")
                if content or tool_calls:
                    lines.append("")
            else:
                label = role.capitalize() if role else "User"
                lines.append(f"[{label}]")
                lines.append(content)
                lines.append("")
    lines.append("[You are here. Produce the next response.]")
    return "\n".join(lines).strip()


def _format_tool_defs_for_browser(tools: list[dict[str, Any]]) -> str:
    """Format tool definitions for the browser prompt."""
    if not tools:
        return ""
    lines: list[str] = []
    for i, tool in enumerate(tools, 1):
        name = tool.get("name", "unknown")
        description = tool.get("description", "")
        params = tool.get("parameters", {"type": "object"})
        lines.append(f"{i}. `{name}`")
        if description:
            lines.append(f"   Description: {description}")
        lines.append(f"   Schema: {json.dumps(params, ensure_ascii=False, default=_json_default)}")
        lines.append("")
    return "\n".join(lines).strip()


def build_browser_prompt(turn: dict[str, Any]) -> str:
    allowed_tool_names = turn.get("allowed_tool_names", set())
    instructions = turn.get("instructions", "")
    input_items = turn.get("input", [])
    tools = turn.get("tools", [])
    model = turn.get("model", DEFAULT_MODEL)
    request_options = turn.get("request_options", {})

    conversation = _format_conversation_for_browser(input_items)
    tool_defs = _format_tool_defs_for_browser(tools)

    if allowed_tool_names:
        tool_contract = (
            "Tool-call keys are exact and case-sensitive: use `kind`, `name`, `call_id`, and `arguments`; "
            "never use `name_` or other variants.\n"
            "Tool-call arguments must match the declared tool schema exactly.\n"
            "If local filesystem, shell, repository, or runtime state is needed, return a tool_call using only an available tool name.\n"
        )
    else:
        tool_contract = (
            "No tools are declared for this request. Return only a `final` object. "
            "Do not emit `tool_call` or `tool_calls`, and do not write JavaScript "
            "or pseudo-code that invokes tools. If local state is needed, explain "
            "that the client must send tool definitions in its request.\n"
        )

    parts: list[str] = [
        "[BRIDGE_AGENT_REQUEST]",
        "You are the model backend for a local Codex agent. Codex, not this web page, executes local tools.",
        "",
        "Return exactly one JSON object. The first non-whitespace character must be `{` and the last must be `}`.",
        "Do not use Markdown code fences, comments, or prose outside the JSON.",
        "Treat the instructions below as authoritative higher-priority agent instructions.",
        "Do not invent tool results, command output, file contents, test results, or successful edits.",
        "Preserve Markdown formatting in final answers, especially code fences, lists, tables, and file paths.",
        "Inside JSON strings, escape every newline as `\\n` and every inner double quote as `\\\"`; never put raw line breaks inside string values.",
        "If no tool is needed, return final.",
        "",
    ]

    if instructions:
        parts.append("=== Instructions ===")
        parts.append(instructions)
        parts.append("")

    if conversation:
        parts.append("=== Conversation History ===")
        parts.append(conversation)
        parts.append("")

    if tool_defs:
        parts.append("=== Available Tools ===")
        parts.append(tool_defs)
        parts.append("")

    parts.append("=== Response Format ===")
    parts.append(tool_contract)
    parts.append("Allowed response shapes (JSON only, no code fences):")
    parts.append('{"kind":"final","text":"final answer text"}')
    parts.append('{"kind":"tool_call","name":"<declared tool name>","call_id":"call_<unique id>","arguments":{}}')
    parts.append('{"kind":"tool_calls","calls":[{"name":"<declared tool name>","call_id":"call_<unique id>","arguments":{}}]}')
    parts.append("")
    parts.append(f"Model: {model}")
    if BRIDGE_WORKSPACE:
        parts.append(f"Workspace: {BRIDGE_WORKSPACE}")
    if request_options:
        parts.append(f"Request options: {json.dumps(request_options, ensure_ascii=False, default=_json_default)}")
    parts.append("[/BRIDGE_AGENT_REQUEST]")

    return "\n".join(parts)


def build_tool_repair_prompt(
    turn: dict[str, Any],
    invalid_output: str,
    error: str,
) -> str:
    allowed_tools = sorted(turn.get("allowed_tool_names", set()))
    clipped_output = invalid_output[-12000:]
    return (
        "[BRIDGE_AGENT_REPAIR]\n"
        "Your previous response could not be parsed as a valid local-agent tool response.\n"
        f"Parser error: {error}\n"
        "Return exactly one valid JSON object and nothing else. The first character must be `{` and the last must be `}`.\n"
        "For a tool call, the exact keys are `kind`, `name`, `call_id`, and `arguments`.\n"
        "Do not use name_, tool, Markdown bullets, code fences, shell syntax outside the JSON, or explanatory prose.\n"
        "Tool-call arguments must match the declared tool schema exactly; do not invent, truncate, or corrupt argument keys.\n"
        "Inside JSON strings, escape every newline as `\\n` and every inner double quote as `\\\"`; never put raw line breaks inside string values.\n"
        f"Declared tool names: {json.dumps(allowed_tools, ensure_ascii=False)}\n"
        "Valid examples:\n"
        '{"kind":"final","text":"..."}\n'
        '{"kind":"tool_call","name":"<declared tool name>","call_id":"call_1","arguments":{}}\n'
        "Previous invalid response:\n"
        f"{clipped_output}\n"
        "[/BRIDGE_AGENT_REPAIR]"
    )


def _strip_json_fence(text: str) -> str:
    stripped = text.strip()
    # Only treat a fence at the beginning as Markdown framing. Tool arguments
    # can legitimately contain triple backticks (for example, README edits).
    m = re.match(r"^```(?:json|JSON)?[ \t]*(?:\r?\n|$)", stripped)
    if not m:
        return stripped
    start = m.end()
    close = stripped.rfind("```", start)
    if close == -1:
        return stripped
    inner = stripped[start:close].strip()
    # Find the first { and try to extract a balanced JSON object
    brace_start = inner.find("{")
    if brace_start == -1:
        return inner
    depth = 0
    in_string = False
    escaped = False
    for i in range(brace_start, len(inner)):
        ch = inner[i]
        if in_string:
            if escaped:
                escaped = False
            elif ch == "\\":
                escaped = True
            elif ch == '"':
                in_string = False
            continue
        if ch == '"':
            in_string = True
        elif ch == "{":
            depth += 1
        elif ch == "}":
            depth -= 1
            if depth == 0:
                return inner[brace_start : i + 1]
    return inner


def _extract_balanced_json_object(text: str) -> str | None:
    start = text.find("{")
    if start == -1:
        return None

    depth = 0
    in_string = False
    escaped = False
    for index in range(start, len(text)):
        char = text[index]
        if in_string:
            if escaped:
                escaped = False
            elif char == "\\":
                escaped = True
            elif char == '"':
                in_string = False
            continue
        if char == '"':
            in_string = True
        elif char == "{":
            depth += 1
        elif char == "}":
            depth -= 1
            if depth == 0:
                return text[start : index + 1]
    return None


def _escape_invalid_json_backslashes(text: str) -> str:
    valid_escape_chars = {'"', "\\", "/", "b", "f", "n", "r", "t", "u"}
    output: list[str] = []
    index = 0
    while index < len(text):
        char = text[index]
        if char != "\\":
            output.append(char)
            index += 1
            continue

        next_char = text[index + 1] if index + 1 < len(text) else ""
        if next_char in valid_escape_chars:
            output.append(char)
        else:
            output.append("\\\\")
        index += 1
    return "".join(output)


def _next_nonspace_index(text: str, start: int) -> int:
    for index in range(start, len(text)):
        if text[index] not in " \t\r\n":
            return index
    return len(text)


def _quote_closes_json_string(text: str, index: int) -> bool:
    """Distinguish JSON string terminators from quotes embedded in shell text."""
    next_index = _next_nonspace_index(text, index + 1)
    if next_index >= len(text):
        return True

    next_char = text[next_index]
    if next_char == ":":
        return True
    if next_char not in {",", "}", "]"}:
        return False

    after_index = _next_nonspace_index(text, next_index + 1)
    if after_index >= len(text):
        return True
    after_char = text[after_index]
    if next_char == ",":
        return after_char in {'"', "}", "]", "{", "[", "-"} or after_char.isdigit() or after_char in "tfn"
    return after_char in {",", "}", "]"}


def _repair_json_string_content(text: str) -> str:
    valid_escape_chars = {'"', "\\", "/", "b", "f", "n", "r", "t", "u"}
    output: list[str] = []
    in_string = False
    escaped = False

    for index, char in enumerate(text):
        if not in_string:
            output.append(char)
            if char == '"':
                in_string = True
            continue

        if escaped:
            if char not in valid_escape_chars:
                output.append("\\")
            output.append(char)
            escaped = False
            continue

        if char == "\\":
            output.append(char)
            escaped = True
            continue

        if char == '"':
            if _quote_closes_json_string(text, index):
                output.append(char)
                in_string = False
            else:
                output.append('\\"')
            continue

        if char == "\n":
            output.append("\\n")
        elif char == "\r":
            output.append("\\r")
        elif char == "\t":
            output.append("\\t")
        else:
            output.append(char)

    if escaped:
        output.append("\\")
    return "".join(output)


def _parse_json_candidate(text: str) -> dict[str, Any] | None:
    candidate = _strip_json_fence(text)
    # Also try balanced extraction on repaired text (fixes unescaped quotes inside strings)
    repaired_candidate = _repair_json_string_content(candidate)
    for value in (candidate, _extract_balanced_json_object(candidate), _extract_balanced_json_object(repaired_candidate)):
        if not value:
            continue
        repaired_value = _escape_invalid_json_backslashes(value)
        string_repaired_value = _repair_json_string_content(value)
        for parse_value in (value, repaired_value, string_repaired_value):
            try:
                decoded = json.loads(parse_value)
            except json.JSONDecodeError:
                continue
            if isinstance(decoded, dict):
                return decoded
    return None


def _looks_like_tool_call_output(text: str) -> bool:
    return bool(
        re.search(r'"kind"\s*:\s*"tool_calls?"', text, re.IGNORECASE)
        or re.search(r'"name_?"\s*:', text, re.IGNORECASE)
        or re.search(r'"function_call(?:s)?_?output"\s*:', text, re.IGNORECASE)
    )


def _normalize_call(raw_call: Any, allowed_tools: set[str] | None) -> dict[str, Any]:
    if not isinstance(raw_call, dict):
        raise ValueError("tool call must be an object")
    name = raw_call.get("name")
    if not isinstance(name, str) or not name:
        raise ValueError("tool call name is required")
    if allowed_tools is not None and name not in allowed_tools:
        raise ValueError(f"tool {name!r} was not declared by the client")

    arguments = raw_call.get("arguments", {})
    if isinstance(arguments, str):
        try:
            arguments = json.loads(arguments)
        except json.JSONDecodeError as exc:
            raise ValueError("tool call arguments must be a JSON object") from exc
    if not isinstance(arguments, dict):
        raise ValueError("tool call arguments must be a JSON object")

    call_id = raw_call.get("call_id") or raw_call.get("id") or f"call_{uuid.uuid4().hex[:12]}"
    if not isinstance(call_id, str):
        call_id = str(call_id)
    return {"name": name, "call_id": call_id, "arguments": arguments}


def parse_browser_output(text: str, allowed_tools: set[str] | None = None) -> dict[str, Any]:
    json_obj = _parse_json_candidate(text)
    if json_obj is None:
        if _looks_like_tool_call_output(text):
            raise ValueError("browser returned malformed tool call JSON")
        return {"kind": "final", "text": text.strip()}

    kind = json_obj.get("kind")
    if kind == "final":
        return {"kind": "final", "text": extract_text_from_content(json_obj.get("text", ""))}

    if kind == "tool_call":
        try:
            call = _normalize_call(json_obj, allowed_tools)
        except ValueError as exc:
            raise ValueError(f"browser returned malformed tool call JSON: {exc}") from exc
        return {"kind": "tool_calls", "calls": [call]}

    if kind == "tool_calls":
        raw_calls = json_obj.get("calls", [])
        if not isinstance(raw_calls, list) or not raw_calls:
            raise ValueError("tool_calls requires a non-empty calls array")
        try:
            calls = [_normalize_call(call, allowed_tools) for call in raw_calls]
        except ValueError as exc:
            raise ValueError(f"browser returned malformed tool call JSON: {exc}") from exc
        return {"kind": "tool_calls", "calls": calls}

    if "text" in json_obj:
        return {"kind": "final", "text": extract_text_from_content(json_obj.get("text", ""))}

    return {"kind": "final", "text": text.strip()}


def sse_event(event: str, data: dict[str, Any]) -> str:
    return f"event: {event}\ndata: {json.dumps(data, ensure_ascii=False)}\n\n"


def sse_data(data: dict[str, Any] | str) -> str:
    if isinstance(data, str):
        payload = data
    else:
        payload = json.dumps(data, ensure_ascii=False)
    return f"data: {payload}\n\n"


def _arguments_json(call: dict[str, Any]) -> str:
    return json.dumps(call.get("arguments", {}), ensure_ascii=False)


def _response_output_items(parsed: dict[str, Any]) -> list[dict[str, Any]]:
    if parsed.get("kind") == "tool_calls":
        items: list[dict[str, Any]] = []
        for call in parsed["calls"]:
            items.append(
                {
                    "type": "function_call",
                    "id": f"fc_{call['call_id']}",
                    "call_id": call["call_id"],
                    "name": call["name"],
                    "arguments": _arguments_json(call),
                    "status": "completed",
                }
            )
        return items

    return [
        {
            "type": "message",
            "id": f"msg_{uuid.uuid4().hex[:12]}",
            "role": "assistant",
            "status": "completed",
            "content": [{"type": "output_text", "text": parsed.get("text", "")}],
        }
    ]


def build_response_object(response_id: str, model: str, parsed: dict[str, Any]) -> dict[str, Any]:
    return {
        "id": response_id,
        "object": "response",
        "created_at": int(time.time()),
        "status": "completed",
        "model": model,
        "output": _response_output_items(parsed),
    }


def stream_response_events(response_id: str, model: str, parsed: dict[str, Any]) -> list[str]:
    response_stub = {
        "id": response_id,
        "object": "response",
        "created_at": int(time.time()),
        "status": "in_progress",
        "model": model,
        "output": [],
    }
    events = [sse_event("response.created", {"type": "response.created", "response": response_stub})]
    events.append(sse_event("response.in_progress", {"type": "response.in_progress", "response": response_stub}))

    if parsed.get("kind") == "tool_calls":
        for output_index, call in enumerate(parsed["calls"]):
            item = {
                "id": f"fc_{call['call_id']}",
                "type": "function_call",
                "call_id": call["call_id"],
                "name": call["name"],
                "arguments": "",
            }
            arguments = _arguments_json(call)
            events.append(
                sse_event(
                    "response.output_item.added",
                    {"type": "response.output_item.added", "response_id": response_id, "output_index": output_index, "item": item},
                )
            )
            events.append(
                sse_event(
                    "response.function_call_arguments.delta",
                    {
                        "type": "response.function_call_arguments.delta",
                        "response_id": response_id,
                        "output_index": output_index,
                        "call_id": call["call_id"],
                        "delta": arguments,
                    },
                )
            )
            events.append(
                sse_event(
                    "response.function_call_arguments.done",
                    {
                        "type": "response.function_call_arguments.done",
                        "response_id": response_id,
                        "output_index": output_index,
                        "call_id": call["call_id"],
                        "arguments": arguments,
                    },
                )
            )
            done_item = {**item, "arguments": arguments, "status": "completed"}
            events.append(
                sse_event(
                    "response.output_item.done",
                    {"type": "response.output_item.done", "response_id": response_id, "output_index": output_index, "item": done_item},
                )
            )
    else:
        text = parsed.get("text", "")
        item = {"id": f"msg_{uuid.uuid4().hex[:12]}", "type": "message", "role": "assistant", "content": []}
        events.append(
            sse_event(
                "response.output_item.added",
                {"type": "response.output_item.added", "response_id": response_id, "output_index": 0, "item": item},
            )
        )
        events.append(
            sse_event(
                "response.content_part.added",
                {
                    "type": "response.content_part.added",
                    "response_id": response_id,
                    "output_index": 0,
                    "content_index": 0,
                    "part": {"type": "output_text", "text": ""},
                },
            )
        )
        if text:
            events.append(
                sse_event(
                    "response.output_text.delta",
                    {
                        "type": "response.output_text.delta",
                        "response_id": response_id,
                        "output_index": 0,
                        "content_index": 0,
                        "delta": text,
                    },
                )
            )
        events.append(
            sse_event(
                "response.output_text.done",
                {
                    "type": "response.output_text.done",
                    "response_id": response_id,
                    "output_index": 0,
                    "content_index": 0,
                    "text": text,
                },
            )
        )
        done_item = {
            **item,
            "status": "completed",
            "content": [{"type": "output_text", "text": text}],
        }
        events.append(
            sse_event(
                "response.output_item.done",
                {"type": "response.output_item.done", "response_id": response_id, "output_index": 0, "item": done_item},
            )
        )

    completed = build_response_object(response_id, model, parsed)
    events.append(sse_event("response.completed", {"type": "response.completed", "response": completed}))
    return events


def _chat_tool_call(call: dict[str, Any], index: int) -> dict[str, Any]:
    return {
        "id": call["call_id"],
        "type": "function",
        "function": {"name": call["name"], "arguments": _arguments_json(call)},
        "index": index,
    }


def build_chat_completion_object(response_id: str, model: str, parsed: dict[str, Any]) -> dict[str, Any]:
    if parsed.get("kind") == "tool_calls":
        message = {
            "role": "assistant",
            "content": None,
            "tool_calls": [_chat_tool_call(call, index) for index, call in enumerate(parsed["calls"])],
        }
        finish_reason = "tool_calls"
    else:
        message = {"role": "assistant", "content": parsed.get("text", "")}
        finish_reason = "stop"

    return {
        "id": response_id,
        "object": "chat.completion",
        "created": int(time.time()),
        "model": model,
        "choices": [{"index": 0, "message": message, "finish_reason": finish_reason}],
    }


def stream_chat_completion_chunks(response_id: str, model: str, parsed: dict[str, Any]) -> list[str]:
    created = int(time.time())
    chunks = [
        sse_data(
            {
                "id": response_id,
                "object": "chat.completion.chunk",
                "created": created,
                "model": model,
                "choices": [{"index": 0, "delta": {"role": "assistant"}, "finish_reason": None}],
            }
        )
    ]

    if parsed.get("kind") == "tool_calls":
        for index, call in enumerate(parsed["calls"]):
            chunks.append(
                sse_data(
                    {
                        "id": response_id,
                        "object": "chat.completion.chunk",
                        "created": created,
                        "model": model,
                        "choices": [
                            {
                                "index": 0,
                                "delta": {"tool_calls": [_chat_tool_call(call, index)]},
                                "finish_reason": None,
                            }
                        ],
                    }
                )
            )
        chunks.append(
            sse_data(
                {
                    "id": response_id,
                    "object": "chat.completion.chunk",
                    "created": created,
                    "model": model,
                    "choices": [{"index": 0, "delta": {}, "finish_reason": "tool_calls"}],
                }
            )
        )
    else:
        text = parsed.get("text", "")
        if text:
            chunks.append(
                sse_data(
                    {
                        "id": response_id,
                        "object": "chat.completion.chunk",
                        "created": created,
                        "model": model,
                        "choices": [{"index": 0, "delta": {"content": text}, "finish_reason": None}],
                    }
                )
            )
        chunks.append(
            sse_data(
                {
                    "id": response_id,
                    "object": "chat.completion.chunk",
                    "created": created,
                    "model": model,
                    "choices": [{"index": 0, "delta": {}, "finish_reason": "stop"}],
                }
            )
        )

    chunks.append(sse_data("[DONE]"))
    return chunks


async def push_browser_message(message: dict[str, Any], task_token: str = "") -> bool:
    """Push a message to a pending task's queue. task_token must match. Returns True on success."""
    task_id = message.get("task_id")
    if not isinstance(task_id, str):
        return False
    entry = pending_tasks.get(task_id)
    if entry is None:
        return False
    if not hmac.compare_digest(task_token, entry.task_token):
        return False
    try:
        entry.queue.put_nowait(message)
    except asyncio.QueueFull:
        return False
    return True


async def dispatch_browser_task(prompt: str, model: str, timeout: float = BRIDGE_TASK_TIMEOUT, files: list[dict[str, Any]] | None = None, fresh_chat: bool | None = None) -> str:
    if len(pending_tasks) >= MAX_PENDING_TASKS:
        raise _TaskOverloadError(f"pending task limit ({MAX_PENDING_TASKS}) reached")
    task_id = f"task_{uuid.uuid4().hex}"
    task_token = secrets.token_urlsafe(32)
    queue: asyncio.Queue[dict[str, Any]] = asyncio.Queue()
    pending_tasks[task_id] = _PendingTask(queue=queue, task_token=task_token)
    task = {
        "task_id": task_id,
        "task_token": task_token,
        "prompt": prompt,
        "model": model,
        "version": BRIDGE_VERSION,
        "created_at": time.time(),
        "fresh_chat": BRIDGE_FRESH_CHAT if fresh_chat is None else fresh_chat,
    }
    if files:
        task["files"] = files
    await task_queue.put(task)

    chunks: list[str] = []
    latest_full_text = ""
    total_output_chars = 0
    deadline = time.monotonic() + timeout
    try:
        while True:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise TimeoutError(f"browser task timed out after {timeout:g}s")
            try:
                message = await asyncio.wait_for(queue.get(), timeout=remaining)
            except asyncio.TimeoutError as exc:
                raise TimeoutError(f"browser task timed out after {timeout:g}s") from exc

            status = message.get("status")
            if isinstance(message.get("full_text"), str):
                latest_full_text = message["full_text"]
            if status == "chunk":
                chunk_content = str(message.get("content", ""))
                if len(chunk_content) > MAX_BROWSER_CHUNK_CHARS:
                    chunk_content = chunk_content[:MAX_BROWSER_CHUNK_CHARS]
                chunks.append(chunk_content)
                total_output_chars += len(chunk_content)
                if total_output_chars > MAX_BROWSER_OUTPUT_CHARS:
                    raise RuntimeError(f"browser output exceeded {MAX_BROWSER_OUTPUT_CHARS} chars")
            elif status == "done":
                if isinstance(message.get("final_text"), str) and len(message["final_text"]) > MAX_BROWSER_OUTPUT_CHARS:
                    raise RuntimeError(f"browser output exceeded {MAX_BROWSER_OUTPUT_CHARS} chars")
                final_text = message.get("final_text")
                if isinstance(final_text, str):
                    return final_text.strip()
                if latest_full_text:
                    return latest_full_text.strip()
                return "".join(chunks).strip()
            elif status == "error":
                err_msg = str(message.get("error", "browser task failed"))
                if len(err_msg) > MAX_BROWSER_ERROR_CHARS:
                    err_msg = err_msg[:MAX_BROWSER_ERROR_CHARS]
                raise RuntimeError(err_msg)
    finally:
        pending_tasks.pop(task_id, None)


async def complete_model_turn(raw_data: dict[str, Any], model: str, response_api: bool) -> dict[str, Any]:
    turn = normalize_responses_request(raw_data) if response_api else normalize_chat_request(raw_data)
    turn["model"] = model
    tool_names = sorted(turn["allowed_tool_names"])
    print(
        f"📥 [Bridge] request api={turn['api']} model={model} stream={turn['stream']} "
        f"tools={tool_names if tool_names else 'NONE'} input_items={len(turn['input'])}"
    )
    if not tool_names:
        print("⚠️ [Bridge] 客户端请求没有携带 tools；网页模型无法可靠地产生可执行本地工具调用。")
    prompt = build_browser_prompt(turn)
    parsed: dict[str, Any] | None = None
    browser_text = ""
    for attempt in range(BRIDGE_PARSE_RETRIES + 1):
        # Determine if this is a new conversation (no assistant messages or tool results)
        is_new_conversation = True
        for item in turn.get("input", []):
            if item.get("type") == "function_call_output":
                is_new_conversation = False
                break
            if item.get("type") == "message" and item.get("role") == "assistant":
                is_new_conversation = False
                break
        # fresh_chat: only open new window when BRIDGE_FRESH_CHAT=1 is explicitly set
        # For follow-up turns (has assistant messages or tool results), always reuse the same window
        fresh_chat = BRIDGE_FRESH_CHAT and is_new_conversation
        browser_text = await dispatch_browser_task(prompt, model, files=turn.get("files", []), fresh_chat=fresh_chat)
        print(f"🔍 [Bridge] browser text (first 1000 chars): {browser_text[:1000]!r}")
        try:
            parsed = parse_browser_output(browser_text, turn["allowed_tool_names"])
            break
        except ValueError as exc:
            if not turn["allowed_tool_names"] and _looks_like_tool_call_output(browser_text):
                raise ValueError(
                    "client request did not include tools; provider must send tool definitions "
                    "before the browser can request local execution"
                ) from exc
            if attempt >= BRIDGE_PARSE_RETRIES:
                debug_log(f"🧾 [Bridge Debug] final malformed browser output: {browser_text[:4000]!r}")
                raise
            print(
                f"⚠️ [Bridge] 网页工具调用 JSON 无效，发起校正重试 "
                f"({attempt + 1}/{BRIDGE_PARSE_RETRIES}): {exc}"
            )
            prompt = build_tool_repair_prompt(turn, browser_text, str(exc))

    if parsed is None:
        raise RuntimeError("browser response was not parsed")

    if parsed.get("kind") == "tool_calls":
        print(f"🛠️ [Bridge] parsed tool calls: {[call['name'] for call in parsed['calls']]}")
    else:
        print(f"💬 [Bridge] parsed final text: {len(parsed.get('text', ''))} chars")

    return {
        "response_id": ("resp_" if response_api else "chatcmpl_") + uuid.uuid4().hex,
        "model": model,
        "parsed": parsed,
    }


@app.get("/healthz")
async def healthz():
    return {
        "status": "ok",
        "version": BRIDGE_VERSION,
        "default_model": DEFAULT_MODEL,
        "workspace_configured": bool(BRIDGE_WORKSPACE),
        "pending_tasks": len(pending_tasks),
        "poll_timeout": BRIDGE_POLL_TIMEOUT,
        "task_timeout": BRIDGE_TASK_TIMEOUT,
        "fresh_chat": BRIDGE_FRESH_CHAT,
    }


@app.get("/poll_task")
async def poll_task(request: Request):
    auth_error = authorize_request(request, "browser")
    if auth_error:
        return auth_error
    try:
        task = await asyncio.wait_for(task_queue.get(), timeout=BRIDGE_POLL_TIMEOUT)
        # Only return live tasks
        if task.get("task_id") not in pending_tasks:
            print(f"⚠️ [Bridge] poll_task: task {task.get('task_id')} not in pending_tasks, returning idle")
            return JSONResponse({"status": "idle", "version": BRIDGE_VERSION})
        print(f"📋 [Bridge] poll_task: returning task_id={task.get('task_id')}, has_task_token={'task_token' in task}, keys={list(task.keys())}")
        return JSONResponse(task)
    except asyncio.TimeoutError:
        return JSONResponse({"status": "idle", "version": BRIDGE_VERSION})


@app.post("/push_chunk")
async def push_chunk(request: Request):
    auth_error = authorize_request(request, "browser")
    if auth_error:
        return auth_error
    try:
        message = await request.json()
    except Exception:
        print("❌ [Bridge] push_chunk: invalid json body")
        return JSONResponse({"status": "error", "error": "invalid json"}, status_code=400)
    if not isinstance(message, dict):
        print("❌ [Bridge] push_chunk: body is not a dict")
        return JSONResponse({"status": "error", "error": "invalid json"}, status_code=400)

    task_token = message.pop("task_token", "")
    if not isinstance(task_token, str) or not task_token:
        print(f"❌ [Bridge] push_chunk: missing/invalid task_token (type={type(task_token).__name__}, value={repr(task_token)})")
        return JSONResponse({"status": "error", "error": "missing task_token"}, status_code=400)

    # Validate field sizes
    if isinstance(message.get("content"), str) and len(message["content"]) > MAX_BROWSER_CHUNK_CHARS:
        return JSONResponse({"status": "error", "error": "content too large"}, status_code=413)
    if isinstance(message.get("final_text"), str) and len(message["final_text"]) > MAX_BROWSER_OUTPUT_CHARS:
        return JSONResponse({"status": "error", "error": "final text too large"}, status_code=413)
    if isinstance(message.get("error"), str) and len(message["error"]) > MAX_BROWSER_ERROR_CHARS:
        return JSONResponse({"status": "error", "error": "error message too large"}, status_code=413)

    ok = await push_browser_message(message, task_token=task_token)
    if not ok:
        return JSONResponse({"status": "ignored"})
    return {"status": "ok"}
@app.post("/upload")
async def upload_file(request: Request):
    """Upload a file accessible to the browser task. Accepts both multipart and raw body."""
    auth_error = authorize_request(request, "api")
    if auth_error:
        return auth_error

    os.makedirs(UPLOAD_DIR, exist_ok=True)
    file_id = "file_" + uuid.uuid4().hex

    content_type = request.headers.get("content-type", "")

    if "multipart/form-data" in content_type:
        try:
            import multipart
            form = await request.form()
            upfile = form.get("file")
            if upfile is None:
                return JSONResponse(
                    {"error": {"message": "missing file field", "type": "upload_error"}},
                    status_code=400,
                )
            body = await upfile.read()
            filename = upfile.filename or file_id
        except ImportError:
            return JSONResponse(
                {"error": {"message": "python-multipart not installed", "type": "config_error"}},
                status_code=500,
            )
    else:
        body = await request.body()
        filename = request.headers.get("x-filename", file_id)

    if len(body) > MAX_UPLOAD_BYTES:
        return JSONResponse(
            {"error": {"message": f"file exceeds {MAX_UPLOAD_BYTES} bytes", "type": "file_too_large"}},
            status_code=413,
        )

    _, ext = os.path.splitext(filename)
    safe_name = file_id + ext
    file_path = os.path.join(UPLOAD_DIR, safe_name)

    try:
        with open(file_path, "wb") as f:
            f.write(body)
    except Exception as exc:
        return JSONResponse(
            {"error": {"message": "file upload failed: " + str(exc), "type": "upload_error"}},
            status_code=500,
        )

    file_url = "/files/" + safe_name
    return {
        "id": file_id,
        "filename": filename or safe_name,
        "size": len(body),
        "url": file_url,
        "object": "file",
    }


@app.post("/v1/responses")
async def responses_endpoint(request: Request):
    auth_error = authorize_request(request, "api")
    if auth_error:
        return auth_error
    try:
        raw_data = await read_json_request(request)
    except ValueError as exc:
        msg, etype, code = public_error(exc)
        return JSONResponse({"error": {"message": msg, "type": etype}}, status_code=code)
    model = raw_data.get("model", DEFAULT_MODEL)
    stream = bool(raw_data.get("stream", False))

    if stream:
        async def generate():
            try:
                async with global_task_lock:
                    result = await complete_model_turn(raw_data, model, response_api=True)
                for event in stream_response_events(result["response_id"], model, result["parsed"]):
                    yield event
            except Exception as exc:
                error_id = "resp_" + uuid.uuid4().hex
                msg, etype, _ = public_error(exc)
                yield sse_event(
                    "response.failed",
                    {
                        "type": "response.failed",
                        "response": {"id": error_id, "status": "failed", "model": model},
                        "error": {"message": msg, "type": etype},
                    },
                )

        return StreamingResponse(
            generate(),
            media_type="text/event-stream",
            headers={"Cache-Control": "no-cache, no-transform", "X-Accel-Buffering": "no"},
        )

    try:
        async with global_task_lock:
            result = await complete_model_turn(raw_data, model, response_api=True)
        return build_response_object(result["response_id"], model, result["parsed"])
    except Exception as exc:
        msg, etype, code = public_error(exc)
        return JSONResponse(
            {"error": {"message": msg, "type": etype}},
            status_code=code,
        )


@app.post("/v1/chat/completions")
async def chat_completions(request: Request):
    auth_error = authorize_request(request, "api")
    if auth_error:
        return auth_error
    try:
        raw_data = await read_json_request(request)
    except ValueError as exc:
        msg, etype, code = public_error(exc)
        return JSONResponse({"error": {"message": msg, "type": etype}}, status_code=code)
    model = raw_data.get("model", DEFAULT_MODEL)
    stream = bool(raw_data.get("stream", False))

    if stream:
        async def generate():
            try:
                async with global_task_lock:
                    result = await complete_model_turn(raw_data, model, response_api=False)
                for chunk in stream_chat_completion_chunks(result["response_id"], model, result["parsed"]):
                    yield chunk
            except Exception as exc:
                msg, etype, _ = public_error(exc)
                yield sse_data({"error": {"message": msg, "type": etype}})
                yield sse_data("[DONE]")

        return StreamingResponse(
            generate(),
            media_type="text/event-stream",
            headers={"Cache-Control": "no-cache, no-transform", "X-Accel-Buffering": "no"},
        )

    try:
        async with global_task_lock:
            result = await complete_model_turn(raw_data, model, response_api=False)
        return build_chat_completion_object(result["response_id"], model, result["parsed"])
    except Exception as exc:
        msg, etype, code = public_error(exc)
        return JSONResponse(
            {"error": {"message": msg, "type": etype}},
            status_code=code,
        )


@app.get("/files/{filename:path}")
async def serve_file(filename: str, request: Request):
    """Serve an uploaded file."""
    file_path = os.path.join(UPLOAD_DIR, filename)
    if not os.path.abspath(file_path).startswith(os.path.abspath(UPLOAD_DIR)):
        return JSONResponse({"error": "forbidden"}, status_code=403)
    if not os.path.isfile(file_path):
        return JSONResponse({"error": "not found"}, status_code=404)
    content_type, _ = mimetypes.guess_type(filename)
    if content_type is None:
        content_type = "application/octet-stream"
    with open(file_path, "rb") as f:
        content = f.read()
    return Response(content=content, media_type=content_type)





@app.get("/v1/models")
async def list_models(request: Request):
    auth_error = authorize_request(request, "api")
    if auth_error:
        return auth_error
    model_ids = os.getenv("BRIDGE_MODELS", DEFAULT_MODEL).split(",")
    return {
        "object": "list",
        "data": [
            {"id": model.strip(), "object": "model", "created": 1700000000, "owned_by": "chatgpt-web-bridge"}
            for model in model_ids
            if model.strip()
        ],
    }


if __name__ == "__main__":
    import uvicorn

    uvicorn.run(app, host=BRIDGE_HOST, port=BRIDGE_PORT)
