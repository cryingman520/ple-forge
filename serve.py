# Copyright 2026 PLE-Forge Contributors
#
# Licensed under the Apache License, Version 2.0 (the "License");
# you may not use this file except in compliance with the License.
# You may obtain a copy of the License at
#
#     http://www.apache.org/licenses/LICENSE-2.0
#
# Unless required by applicable law or agreed to in writing, software
# distributed under the License is distributed on an "AS IS" BASIS,
# WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
# See the License for the specific language governing permissions and
# limitations under the License.

"""PLE-Forge: Verifier-First, Ledger-Backed Engineering Agent Harness.

Features (each controlled via `submission.yaml` env flags for controlled
ablations):
- `ENABLE_ENG_TOOLS`: Serve-side `inspect_document` (PDF/XLSX/DOCX/DXF/IFC/ZIP)
  and `calc_units` (NumPy/SciPy/SymPy/Pint) that never pollute `/app`.
- `ENABLE_LEDGER`: Serve-side structured Engineering Ledger preserved verbatim
  across context compaction and passed to final peer review.
- `ENABLE_VERIFIER`: Independent read-only Principal Engineer auditor checking
  deliverable contracts, hard constraints (G=1 gate), numerical accuracy, and
  cross-document consistency, with up to `MAX_VERIFY_ROUNDS` repair cycles.
- `ENABLE_GUARDRAILS`: Repeated-failure / stuck-loop detector with diagnostic
  steering.
- `ENABLE_ADAPTIVE_EFFORT`: Phase-aware reasoning effort (explore -> solve ->
  verify) for Performance-Cost Pareto efficiency.
"""

from __future__ import annotations

import asyncio
import collections
import hashlib
import json
import os
import posixpath
import random
import re
import shlex
import sys
import time
import types
from typing import Any

import eng_tools
import openai
import prompts
import taskbridge

MODEL = os.environ.get("MODEL_NAME", "")
MAX_EFFORT_MODELS = ("claude", "glm", "gpt-6", "deepseek-v4")
NO_EFFORT_MODELS = ("gemma", "llama")
RESPONSES_MODELS = ("gpt-6",)
RESPONSES_ONLY = re.compile(
    r"/v1/responses|not supported.{0,80} in /v1/chat/completions"
)
CACHE_MARK = "claude" in MODEL.lower()
INCLUDE_TOOL_NAME = "claude" not in MODEL.lower()
IS_GPT_OSS = "gpt-oss" in MODEL.lower()


def _env_bool(name: str, default: bool = True) -> bool:
  raw = os.environ.get(name)
  if raw is None:
    return default
  return raw.strip().lower() not in ("0", "false", "no", "off", "")


def _resolve_effort(setting: str) -> str | None:
  if any(m in MODEL.lower() for m in NO_EFFORT_MODELS):
    return None
  val = (setting or "high").strip().lower()
  if val in ("none", "off", ""):
    return None
  if val == "auto":
    # "high" is Pareto-optimal across both Gemini 4 and Claude 5; "max" can
    # exhaust output token budgets on hidden thinking if MAX_OUTPUT_TOKENS <= 16k.
    return "high"
  if "gemini" in MODEL.lower() and val in ("max", "xhigh"):
    return "high"
  return val


ENABLE_ENG_TOOLS = _env_bool("ENABLE_ENG_TOOLS", True)
ENABLE_LEDGER = _env_bool("ENABLE_LEDGER", True)
ENABLE_VERIFIER = _env_bool("ENABLE_VERIFIER", True)
ENABLE_GUARDRAILS = _env_bool("ENABLE_GUARDRAILS", True)
ENABLE_PREMATURE_STOP_GUARD = _env_bool("ENABLE_PREMATURE_STOP_GUARD", True)
ENABLE_ADAPTIVE_EFFORT = _env_bool("ENABLE_ADAPTIVE_EFFORT", True)
ENABLE_CACHE_SAFE_COMPACT = _env_bool("ENABLE_CACHE_SAFE_COMPACT", True)
ENABLE_FRESH_REPAIR = _env_bool("ENABLE_FRESH_REPAIR", True)
ENABLE_EFFICIENCY_GUARD = _env_bool("ENABLE_EFFICIENCY_GUARD", True)
ENABLE_DOC_COVERAGE_AUDIT = _env_bool("ENABLE_DOC_COVERAGE_AUDIT", True)
FRESH_REPAIR_TOKEN_THRESHOLD = int(
    os.environ.get("FRESH_REPAIR_TOKEN_THRESHOLD", "160000")
)

MAX_VERIFY_ROUNDS = int(os.environ.get("MAX_VERIFY_ROUNDS", "2"))
MAX_AUDITOR_TURNS = int(os.environ.get("MAX_AUDITOR_TURNS", "14"))
MAX_WORKER_TURNS = int(os.environ.get("MAX_WORKER_TURNS", "120"))
MAX_REPAIR_TURNS = int(os.environ.get("MAX_REPAIR_TURNS", "25"))
VERIFY_MIN_TOOL_CALLS = int(os.environ.get("VERIFY_MIN_TOOL_CALLS", "4"))
EXPLORE_MAX_TURNS = int(os.environ.get("EXPLORE_MAX_TURNS", "4"))
PACING_TURN_1 = int(os.environ.get("PACING_TURN_1", "30"))
PACING_TURN_2 = int(os.environ.get("PACING_TURN_2", "60"))
PACING_TURN_3 = int(os.environ.get("PACING_TURN_3", "90"))

EFFORT_SOLVE = _resolve_effort(os.environ.get("EFFORT_SOLVE", "high"))
EFFORT_VERIFY = _resolve_effort(os.environ.get("EFFORT_VERIFY", "high"))
EFFORT_EXPLORE = (
    _resolve_effort(os.environ.get("EFFORT_EXPLORE", "medium"))
    if ENABLE_ADAPTIVE_EFFORT
    else EFFORT_SOLVE
)

COMPACT_AT_TOKENS = int(os.environ.get("COMPACT_AT_TOKENS", "140000"))
ESTIMATE_SKIP_KEYS = frozenset({
    "output_items",
    "thinking_blocks",
    "reasoning_content",
    "reasoning",
    "provider_specific_fields",
})
COMPACT_128K_MODELS = ("gpt-oss", "llama-4")
TOOL_RESULT_CHARS = 18_000
DIRECT_MCP_CHARS = 40_000
MAX_TOOLS = 128
KEEP_RECENT_RESULTS = 8
COMPACT_COOLDOWN_TURNS = int(os.environ.get("COMPACT_COOLDOWN_TURNS", "12"))
FALLBACK_TRIM_TARGET = 0.65
FALLBACK_KEEP_RECENT = 3
WRITE_PAYLOAD_MIN_CHARS = 2000
FINISH_MARGIN_SEC = 180
CHECK_SHARE = 0.20
MIN_VERIFY_SEC = 180
RETRY_WAITS = (5, 15, 30, 60, 90, 120, 120, 120)
MIN_OUTPUT = 1024
UNREAD_KEEP = 600
CONTEXT_MARGIN = 1024
MAX_PREMATURE_NUDGES = 5
MAX_EMPTY_NUDGES = 6
EARLY_BUILD_NUDGE_CALLS = 28
PREMATURE_HINT_RE = re.compile(
    r"^\s*(?:i need to|let me|now i(?:'ll| will)|next,? i(?:'ll| will)|"
    r"i(?:'ll| will) now|first,? i|looking at|checking|searching|reading)\b",
    re.I,
)
HARMONY_LEAK_RE = re.compile(r"<\|(?:channel|message|start|end|constrain)\|>")

CONTEXT_FULL = re.compile(
    r"context.?(length|window|size|limit)|maximum context|too many"
    r" tokens|prompt is too long|maximum prompt length"
    r"|(input|prompt|request|messages?)\b[^.]{0,40}(too long|exceed)"
    r"|exceed[^.]{0,40}(token|context)",
    re.I,
)
WINDOW_RE = re.compile(
    r"maximum context length (?:is |of )?(\d+)"
    r"|context (?:window|length|size)(?: limit)?(?: is| of)? (\d+)"
    r"|tokens? > (\d+) maximum|maximum number of tokens allowed \((\d+)\)"
    r"|maximum prompt length is (\d+)",
    re.I,
)
PROMPT_RE = re.compile(
    r"(\d+) input tokens|(\d+) in the messages|prompt is too long: (\d+)"
    r"|input token count \((\d+)\)|request contains (\d+) tokens",
    re.I,
)
UNSUPPORTED = re.compile(
    r"unsupported|unrecogni[sz]ed|unknown|not supported|does not support|not"
    r" (allowed|permitted)|extra (inputs|fields)|unexpected",
    re.I,
)
CALL_FIELDS = {"index", "id", "type", "function"}
FUNCTION_FIELDS = {"name", "arguments"}
DELTA_FIELDS = {
    "role",
    "content",
    "tool_calls",
    "function_call",
    "refusal",
    "audio",
    "annotations",
    "reasoning_content",
    "reasoning",
}
BAD_REQUEST = frozenset({
    "invalid_request_error",
    "context_length_exceeded",
    "invalid_value",
    "invalid_prompt",
})
TRIVIAL_NO_EXTRA_RE = re.compile(r"do not create any other files", re.I)
WRITE_TOOL_NAMES = frozenset({"write_file", "edit_file"})
READ_ONLY_MCP_MUTATING_RE = re.compile(
    r"(?:^|[_\-/])(send|delete|remove|create|update|write|post|edit|put|patch"
    r"|upload|reply|forward|archive|move|set|add|insert|append|draft|publish"
    r"|submit|mark|approve|reject|close|cancel|assign)(?:$|[_\-/])",
    re.I,
)
PROJECT_DOC_EXTS = frozenset({
    ".pdf",
    ".docx",
    ".xlsx",
    ".xlsm",
    ".csv",
    ".tsv",
    ".txt",
    ".md",
    ".dxf",
    ".ifc",
    ".json",
    ".yaml",
    ".yml",
    ".xml",
    ".eml",
})

client = openai.AsyncOpenAI(
    base_url=os.environ.get("MODEL_BASE_URL"),
    api_key=os.environ.get("MODEL_API_KEY") or "none",
    max_retries=0,
    timeout=900,
)


def tool_spec(
    name: str, description: str, required: list[str], **properties: Any
) -> dict[str, Any]:
  return {
      "type": "function",
      "function": {
          "name": name,
          "description": description,
          "parameters": {
              "type": "object",
              "properties": properties,
              "required": required,
          },
      },
  }


CORE_TOOLS = [
    tool_spec(
        "bash",
        "Run a bash command in the task container and return exit code and"
        " output. Each call starts a fresh shell in workdir; files persist.",
        ["command"],
        command={"type": "string"},
        timeout_sec={
            "type": "integer",
            "description": "Timeout in seconds (default 120, max 600).",
        },
    ),
    tool_spec(
        "read_file",
        "Read a UTF-8 text file from the task container.",
        ["path"],
        path={"type": "string"},
    ),
    tool_spec(
        "write_file",
        "Create or overwrite a file in the task container (parents created).",
        ["path", "content"],
        path={"type": "string"},
        content={"type": "string"},
        append={
            "type": "boolean",
            "description": "Append to the file instead of overwriting.",
        },
    ),
    tool_spec(
        "edit_file",
        "Replace exact text in a task container file. old_text must match once"
        " unless replace_all is true.",
        ["path", "old_text", "new_text"],
        path={"type": "string"},
        old_text={"type": "string"},
        new_text={"type": "string"},
        replace_all={"type": "boolean"},
    ),
]

ENG_TOOL_SPECS = [
    tool_spec(
        "inspect_document",
        "Inspect PDF, XLSX, DOCX, DXF, IFC, ZIP, CSV, text files, OR entire"
        " directories from the task container without creating temp files."
        " Supports: directory inventory/cross-file search, PDF pages/regex,"
        " XLSX values+formulas+error audit, DXF callouts+coords+layer geometry,"
        " IFC property sets (mode='psets'), and deep ZIP audit (CRC, 0-byte,"
        " wrapper-dir check, embedded XLSX formula scan).",
        ["path"],
        path={
            "type": "string",
            "description": "File or directory path in task container.",
        },
        mode={
            "type": "string",
            "description": (
                "One of: summary (default), search, pages (PDF), sheet (XLSX),"
                " audit (XLSX/ZIP/IFC/CSV), full (DOCX), text/layer (DXF),"
                " psets (IFC)."
            ),
        },
        query={
            "type": "string",
            "description": (
                "Case-insensitive regex/keyword for search/text/layer/psets."
            ),
        },
        pages={
            "type": "string",
            "description": "1-based PDF page spec, e.g. '1-4,10,12-15'.",
        },
        sheet={
            "type": "string",
            "description": "Excel worksheet name for sheet/search mode.",
        },
        refresh={
            "type": "boolean",
            "description": "Set true to re-read a file modified after caching.",
        },
    ),
    tool_spec(
        "calc_units",
        "Run a fast unit-safe Python calculation outside the task container"
        " with numpy (np), scipy, sympy (sp), math, and pint (ureg, Q_)"
        " pre-imported. Print results to stdout.",
        ["code"],
        code={"type": "string", "description": "Python snippet to execute."},
        timeout_sec={"type": "integer", "description": "Timeout (default 20s)."},
    ),
]

LEDGER_TOOL_SPEC = tool_spec(
    "ledger_update",
    "Maintain the structured Engineering Ledger (assets, hard/soft/objective"
    " constraints, deliverables, verified calculations, open questions)."
    " Stored outside /app and preserved across context compaction.",
    ["action"],
    action={
        "type": "string",
        "description": (
            "One of: get, upsert_asset, upsert_constraint, upsert_deliverable,"
            " upsert_calculation, set_open_questions, remove."
        ),
    },
    key={"type": "string", "description": "Path, constraint id, or calc name."},
    kind={
        "type": "string",
        "description": (
            "Constraint kind (hard/soft/objective), deliverable format, calc"
            " units, or section for remove."
        ),
    },
    status={
        "type": "string",
        "description": "pending, draft, verified, or violated.",
    },
    summary={"type": "string", "description": "Concise description or value."},
    value={"type": "string", "description": "Primary numeric/text value."},
    source={"type": "string", "description": "Source file/page/clause citation."},
    details={"type": "string", "description": "Extra evidence, facts, or notes."},
)

FINISH_TOOL_SPEC = tool_spec(
    "finish_task",
    "Call ONLY when all requested engineering deliverables have been created"
    " at their exact paths and verified. The harness verifies listed file"
    " paths exist and are non-empty before accepting completion.",
    ["summary"],
    summary={
        "type": "string",
        "description": (
            "Final engineering summary listing exact deliverable paths, key"
            " verified numbers with units/code citations, and MCP actions."
        ),
    },
    deliverables={
        "type": "array",
        "items": {"type": "string"},
        "description": "Exact container file paths of deliverables created.",
    },
)

MCP_DISCOVERY_TOOLS = [
    tool_spec(
        "mcp_find",
        "Search task MCP tools by keyword and return their parameter schemas.",
        ["query"],
        query={"type": "string"},
    ),
    tool_spec(
        "mcp_call",
        "Invoke one of the task's MCP tools.",
        ["tool", "arguments"],
        tool={"type": "string"},
        arguments={"type": "object"},
    ),
]


def clip(text: str, limit: int = TOOL_RESULT_CHARS) -> str:
  if len(text) <= limit:
    return text
  head = limit * 2 // 3
  return (
      f"{text[:head]}\n[... {len(text) - limit} characters cut ...]\n"
      f"{text[-(limit - head):]}"
  )


def parse_arguments(call: dict[str, Any]) -> dict[str, Any] | str:
  def reject(constant):
    raise ValueError(f"{constant} is not valid JSON")

  try:
    args = json.loads(call["arguments"] or "{}", parse_constant=reject)
    if not isinstance(args, dict):
      raise ValueError("the arguments must be a JSON object")
    call["arguments"] = (
        json.dumps(args, ensure_ascii=False)
        .encode("utf-8", "replace")
        .decode("utf-8")
    )
    return args
  except ValueError as exc:
    call["arguments"] = "{}"
    return (
        f"error: the arguments are not a valid JSON object ({exc}); send the"
        " call again"
    )


def unique_name(name: str, taken: Any) -> str:
  candidate, n = name[:64], 1
  while candidate in taken:
    n += 1
    candidate = f"{name[:63 - len(str(n))]}_{n}"
  return candidate


def visible(text: str) -> str:
  return re.sub(r"<think>.*?(</think>|$)", "", text or "", flags=re.S).strip()


def extra_fields(part: Any, known: set[str]) -> dict[str, Any]:
  fields = getattr(part, "model_extra", None) or {}
  return {k: v for k, v in fields.items() if k not in known and v is not None}


def thinking_blocks(
    blocks: list[dict[str, Any]], new: list[Any]
) -> list[dict[str, Any]]:
  out = [dict(b) for b in blocks]
  for b in new:
    if not isinstance(b, dict):
      continue
    last = out[-1] if out else None
    if (
        last is None
        or last.get("signature")
        or last.get("data")
        or b.get("data")
        or last.get("type") != b.get("type")
    ):
      out.append(dict(b))
      continue
    last["thinking"] = (last.get("thinking") or "") + (b.get("thinking") or "")
    if b.get("signature"):
      last["signature"] = b["signature"]
  return out


def merged(old: Any, new: Any, key: str = "") -> Any:
  if key == "thinking_blocks" and isinstance(new, list):
    return thinking_blocks(old if isinstance(old, list) else [], new)
  if isinstance(old, dict) and isinstance(new, dict):
    return {**old, **{k: merged(old.get(k), v, k) for k, v in new.items()}}
  if isinstance(old, list) and isinstance(new, list):
    return old + new
  return new


def signed(block: Any) -> bool:
  return isinstance(block, dict) and bool(
      block.get("signature") or block.get("data")
  )


def drop_thinking(
    message: dict[str, Any], unless: Any = lambda block: False
) -> dict[str, Any]:
  if isinstance(message.get("thinking_blocks"), list):
    message["thinking_blocks"] = [
        b for b in message["thinking_blocks"] if unless(b)
    ]
  fields = message.get("provider_specific_fields")
  if isinstance(fields, dict) and isinstance(
      fields.get("thinking_blocks"), list
  ):
    message["provider_specific_fields"] = {
        **fields,
        "thinking_blocks": [b for b in fields["thinking_blocks"] if unless(b)],
    }
  return message


def marked(messages: list[dict[str, Any]]) -> list[dict[str, Any]]:
  if not CACHE_MARK:
    return messages
  out = list(messages)
  for i in {0, len(out) - 1}:
    m, content = out[i], out[i].get("content")
    if isinstance(content, str) and content:
      out[i] = {
          **m,
          "content": [{
              "type": "text",
              "text": content,
              "cache_control": {"type": "ephemeral"},
          }],
      }
    else:
      out[i] = {**m, "cache_control": {"type": "ephemeral"}}
  return out


def response_input(messages: list[dict[str, Any]]) -> list[dict[str, Any]]:
  items = []
  for m in messages:
    if m["role"] == "tool":
      items.append({
          "type": "function_call_output",
          "call_id": m["tool_call_id"],
          "output": m["content"],
      })
    elif m["role"] != "assistant":
      items.append({"role": m["role"], "content": m["content"]})
    elif "output_items" in m:
      calls = iter(m.get("tool_calls") or [])
      for item in m["output_items"]:
        call = next(calls, None) if item.get("type") == "function_call" else None
        if call:
          item = {
              **item,
              "call_id": call["id"],
              "name": call["function"]["name"],
              "arguments": call["function"]["arguments"],
          }
        items.append(item)
    else:
      if m.get("content"):
        items.append({"role": "assistant", "content": m["content"]})
      items += [
          {
              "type": "function_call",
              "call_id": c["id"],
              "name": c["function"]["name"],
              "arguments": c["function"]["arguments"],
          }
          for c in m.get("tool_calls") or []
      ]
  return items


def chat_usage(usage: Any) -> Any:
  if usage is None:
    return None
  details = getattr(usage, "input_tokens_details", None)
  return types.SimpleNamespace(
      prompt_tokens=usage.input_tokens or 0,
      completion_tokens=usage.output_tokens or 0,
      prompt_tokens_details=types.SimpleNamespace(
          cached_tokens=getattr(details, "cached_tokens", 0) or 0
      ),
  )


class MCPServer(taskbridge.MCPClient):
  """Client wrapper for a task MCP server."""

  def __init__(self, session: taskbridge.Session, spec: dict[str, Any]):
    super().__init__(session, spec["url"], client="ple-forge")
    self.name = spec["name"]
    self.tools: list[dict[str, Any]] = []

  async def start(self) -> None:
    await self.initialize()
    self.tools = await self.list_tools()

  async def call(self, name: str, arguments: dict[str, Any]) -> str:
    result = await self.call_tool(name, arguments)
    parts = []
    content = (
        result.get("content") if isinstance(result.get("content"), list) else []
    )
    for item in content:
      kind = item.get("type") if isinstance(item, dict) else None
      if kind == "text":
        parts.append(str(item.get("text", "")))
      elif kind == "resource":
        parts.append(json.dumps(item.get("resource"))[:TOOL_RESULT_CHARS])
      elif kind == "resource_link":
        parts.append(json.dumps(item)[:TOOL_RESULT_CHARS])
      else:
        parts.append(f"[{kind or 'unknown'} content not shown]")
    if not parts and result.get("structuredContent") is not None:
      parts.append(json.dumps(result["structuredContent"]))
    text = "\n".join(parts) or "(no content)"
    return f"error: {text}" if result.get("isError") else text


class Reply:
  """Accumulates a streamed model reply and tool calls."""

  def __init__(self):
    self.text, self.reasoning, self.calls, self.usage, self.finish = (
        "",
        "",
        {},
        None,
        None,
    )
    self.extra: dict[str, Any] = {}
    self._by_index: dict[Any, int] = {}
    self._by_id: dict[str, int] = {}
    self._last: int | None = None

  def add_call(self, part: Any) -> None:
    index = getattr(part, "index", None)
    call_id = getattr(part, "id", None) or ""
    function = getattr(part, "function", None)
    name = (getattr(function, "name", None) or "") if function else ""
    key = self._by_index.get(index) if index is not None else None
    if key is not None and call_id and self.calls[key]["id"] not in ("", call_id):
      key = None
    if (
        key is not None
        and not call_id
        and name
        and self._another_call(self.calls[key], name)
    ):
      key = None
    if key is None and call_id:
      key = self._by_id.get(call_id)
    if (
        key is None
        and index is None
        and not call_id
        and self._last is not None
        and not (name and self._another_call(self.calls[self._last], name))
    ):
      key = self._last
    if key is None:
      key = len(self.calls)
      self.calls[key] = {
          "id": "",
          "name": "",
          "arguments": "",
          "extra": {},
          "function_extra": {},
      }
    if index is not None:
      self._by_index[index] = key
    if call_id:
      self._by_id[call_id] = key
    call = self.calls[key]
    call["id"] = call["id"] or call_id
    call["name"] = call["name"] or name
    call["arguments"] += (
        (getattr(function, "arguments", None) or "") if function else ""
    )
    call["extra"] = merged(call["extra"], extra_fields(part, CALL_FIELDS))
    if function:
      call["function_extra"] = merged(
          call["function_extra"], extra_fields(function, FUNCTION_FIELDS)
      )
    self._last = key

  @staticmethod
  def _another_call(call: dict[str, Any], name: str) -> bool:
    if not call["name"]:
      return False
    if name != call["name"]:
      return True
    try:
      return isinstance(json.loads(call["arguments"]), dict)
    except ValueError:
      return False

  def message(self) -> dict[str, Any]:
    empty_content: Any = "" if (IS_GPT_OSS and self.calls) else None
    message: dict[str, Any] = {
        **self.extra,
        "role": "assistant",
        "content": self.text or empty_content,
    }
    if self.calls:
      message["tool_calls"] = [
          {
              **c["extra"],
              "id": c["id"],
              "type": "function",
              "function": {
                  **c["function_extra"],
                  "name": c["name"],
                  "arguments": c["arguments"],
              },
          }
          for c in self.calls.values()
      ]
    if self.reasoning:
      message["reasoning_content"] = self.reasoning
    return drop_thinking(message, unless=signed)


class OutOfTime(Exception):  # pylint: disable=g-bad-exception-name
  pass


class CutOff(asyncio.TimeoutError):  # pylint: disable=g-bad-exception-name
  pass


class StreamBadRequest(openai.OpenAIError):  # pylint: disable=g-bad-exception-name
  pass


class StreamCut(openai.OpenAIError):  # pylint: disable=g-bad-exception-name
  pass


def stream_error(error: Any) -> openai.OpenAIError:
  def field(name: str) -> Any:
    return error.get(name) if isinstance(error, dict) else getattr(error, name, None)

  message = str(field("message") or "")
  named = {field("type"), field("code")} & BAD_REQUEST
  if named or CONTEXT_FULL.search(message):
    return StreamBadRequest(message)
  return StreamCut(f"the stream reported an error: {message}")


class LoopGuard:
  """Detects consecutive tool errors or repeated identical tool calls."""

  def __init__(self):
    self.recent_calls: collections.deque[str] = collections.deque(maxlen=8)
    self.fail_streak = 0

  def observe(self, name: str, args: dict[str, Any], result: str) -> str | None:
    sig = hashlib.sha256(
        f"{name}:{json.dumps(args, sort_keys=True)[:1000]}".encode()
    ).hexdigest()[:12]
    is_fail = (
        result.startswith("error:")
        or (name == "bash" and not result.startswith("exit code 0\n") and not result.startswith("exit code 0 "))
    )
    if is_fail:
      self.fail_streak += 1
    else:
      self.fail_streak = 0
    repeat_count = sum(1 for s in self.recent_calls if s == sig)
    self.recent_calls.append(sig)
    if repeat_count >= 2:
      return (
          "[HARNESS DIAGNOSTIC] You have repeated this exact tool call multiple"
          " times. Stop retrying the same command—inspect the underlying file,"
          " error trace, or assumption and switch approach."
      )
    if self.fail_streak >= 3:
      self.fail_streak = 0
      return (
          "[HARNESS DIAGNOSTIC] 3 consecutive tool failures detected. Pause and"
          " diagnose root cause (paths, installed packages, schema, or units)"
          " before running another command."
      )
    return None


class SharedRuntime:
  """Holds task-scoped MCP connections, document cache, ledger, and metrics."""

  def __init__(self, session: taskbridge.Session):
    self.session = session
    self.mcp: dict[str, tuple[MCPServer, dict[str, Any]]] = {}
    self.mcp_direct_tools: list[dict[str, Any]] = []
    self.mcp_catalog_mode = False
    self.mcp_catalog_summary = ""
    self.mcp_doc = ""
    self.inspector = eng_tools.DocumentInspector(session)
    self.ledger = eng_tools.EngineeringLedger(
        str(session.task.get("session") or "default")
    )
    self._finish_warned: set[str] = set()
    self.project_docs: list[str] = []
    self.template_docs: list[str] = []
    self.archive_docs: list[str] = []
    self.read_docs: set[str] = set()
    self.metrics: dict[str, Any] = {
        "started_at": time.monotonic(),
        "model": MODEL,
        "phases": {},
        "tool_calls": collections.Counter(),
        "verify_rounds": 0,
        "compactions": 0,
        "efficiency_nudges": 0,
        "finish_rejects": 0,
        "verdicts": [],
    }

  def record_usage(
      self, phase: str, prompt: int, completion: int, cached: int
  ) -> None:
    bucket = self.metrics["phases"].setdefault(
        phase, {"turns": 0, "input": 0, "output": 0, "cached": 0}
    )
    bucket["turns"] += 1
    bucket["input"] += prompt
    bucket["output"] += completion
    bucket["cached"] += cached

  @staticmethod
  def _format_grouped_mcp_catalog(
      servers: dict[str, list[str]],
  ) -> str:
    """Formats a large MCP tool list grouped by app/domain namespace."""
    lines: list[str] = []
    priority_re = re.compile(
        r"(?:^|_)(list|search|find|get|read|inbox|messages|send|create|write|draft|export)",
        re.I,
    )
    for srv_name, names in servers.items():
      groups: dict[str, list[str]] = {}
      prefix = f"{srv_name}__"
      for full_name in names:
        short = full_name[len(prefix) :] if full_name.startswith(prefix) else full_name
        tok = re.split(r"[_\-.]+", short, maxsplit=1)[0].lower() or "general"
        groups.setdefault(tok, []).append(full_name)
      # Merge single-tool prefixes into 'other' when there are many groups
      if len(groups) > 16:
        merged_groups: dict[str, list[str]] = {}
        for grp, gnames in groups.items():
          if len(gnames) == 1:
            merged_groups.setdefault("other", []).extend(gnames)
          else:
            merged_groups[grp] = gnames
        groups = merged_groups
      lines.append(
          f"  - Server `{srv_name}` ({len(names)} tools across {len(groups)} app group(s)):"
      )
      for grp, gnames in sorted(groups.items(), key=lambda kv: (-len(kv[1]), kv[0])):
        ordered = sorted(
            gnames, key=lambda n: (0 if priority_re.search(n) else 1, n)
        )
        shown = ordered[:8]
        more = f" (+{len(gnames) - len(shown)} more; use mcp_find({grp!r}))" if len(gnames) > len(shown) else ""
        lines.append(f"    * `{grp}` ({len(gnames)}): {', '.join(shown)}{more}")
    return "\n".join(lines)

  async def scan_workspace_docs(self) -> None:
    """Read-only startup inventory of active project docs, templates, and archives."""
    if not ENABLE_DOC_COVERAGE_AUDIT or not hasattr(self.session, "exec"):
      return
    scan_code = (
        "import json, os\n"
        f"root = {json.dumps(self.session.workdir)}\n"
        f"exts = set({json.dumps(sorted(PROJECT_DOC_EXTS))})\n"
        "skip_dirs = {'.git','__pycache__','node_modules','.venv','venv','output','submission','.apps_data','tools'}\n"
        "active, templates, archives = [], [], []\n"
        "for dp, dirs, files in os.walk(root):\n"
        "  dirs[:] = sorted(d for d in dirs if not d.startswith('.') and d.lower() not in skip_dirs)\n"
        "  for fn in sorted(files):\n"
        "    if fn.startswith('.'): continue\n"
        "    ext = os.path.splitext(fn)[1].lower()\n"
        "    if ext not in exts: continue\n"
        "    p = os.path.join(dp, fn)\n"
        "    rel = os.path.relpath(p, root)\n"
        "    low = rel.lower()\n"
        "    if any(k in low for k in ('archive','superseded','obsolete','old_rev')):\n"
        "      archives.append(p)\n"
        "    elif 'template' in low:\n"
        "      templates.append(p)\n"
        "    else:\n"
        "      active.append(p)\n"
        "    if len(active) + len(templates) + len(archives) >= 250:\n"
        "      break\n"
        "  if len(active) + len(templates) + len(archives) >= 250:\n"
        "    break\n"
        "print(json.dumps({'active': active, 'templates': templates, 'archives': archives}))\n"
    )
    try:
      res = await self.session.exec(f"python3 -c {shlex.quote(scan_code)}", 20)
      raw = (res.get("output") or "").strip()
      if not raw or not raw.startswith("{"):
        return
      data = json.loads(raw)
      self.project_docs = list(data.get("active") or [])
      self.template_docs = list(data.get("templates") or [])
      self.archive_docs = list(data.get("archives") or [])
      await self.session.log(
          f"workspace docs: active={len(self.project_docs)},"
          f" templates={len(self.template_docs)},"
          f" archive={len(self.archive_docs)}"
      )
    except Exception:  # pylint: disable=broad-exception-caught
      pass

  def mark_doc_read(self, target: str, is_bash: bool = False) -> None:
    """Records project documents inspected via read_file, inspect_document, or bash."""
    if not self.project_docs and not self.template_docs:
      return
    all_docs = self.project_docs + self.template_docs
    if not is_bash:
      full = self.resolve_path(target)
      base = posixpath.basename(full)
      for doc in all_docs:
        if doc == full or (base and posixpath.basename(doc) == base):
          self.read_docs.add(doc)
      return
    # For bash, credit explicit filename mentions or directory-loop readers
    bulk_reader = bool(
        re.search(
            r"\b(os\.walk|os\.listdir|glob\.glob|rglob|pdftotext|openpyxl|docx|fitz|pypdf|ezdxf|ifcopenshell)\b",
            target,
        )
    )
    for doc in all_docs:
      base = posixpath.basename(doc)
      if base and base in target:
        self.read_docs.add(doc)
      elif bulk_reader:
        parent = posixpath.basename(posixpath.dirname(doc))
        if parent and parent in target:
          self.read_docs.add(doc)

  def unread_project_docs(self) -> list[str]:
    return [d for d in self.project_docs if d not in self.read_docs]

  def render_doc_coverage(self) -> str:
    if not ENABLE_DOC_COVERAGE_AUDIT or not (self.project_docs or self.template_docs):
      return ""
    unread = self.unread_project_docs()
    read_cnt = len(self.project_docs) - len(unread)
    lines = [
        "## Workspace Document Coverage",
        f"- Active source documents: {read_cnt}/{len(self.project_docs)} directly opened"
        f" (templates: {len(self.template_docs)}, archive/superseded: {len(self.archive_docs)}).",
    ]
    if self.template_docs:
      lines.append(
          "- Submittal templates detected: "
          + ", ".join(f"`{p}`" for p in self.template_docs[:15])
      )
    if unread:
      lines.append(
          f"- Potentially UNREAD active source documents ({len(unread)} — check"
          " for missed binding clauses, errata, RFIs, or site overrides):"
      )
      for p in unread[:30]:
        lines.append(f"  - `{p}`")
    return "\n".join(lines)

  def _suggest_doc_path(self, raw_path: str) -> str:
    if not raw_path or raw_path.startswith("/"):
      return ""
    clean = raw_path.lstrip("./")
    base = posixpath.basename(clean)
    all_docs = self.project_docs + self.template_docs + self.archive_docs
    matches = [
        d for d in all_docs if d.endswith("/" + clean) or posixpath.basename(d) == base
    ]
    if len(matches) == 1:
      return f" (did you mean {matches[0]!r}?)"
    if 1 < len(matches) <= 4:
      return f" (matching paths: {', '.join(matches)})"
    return ""

  async def connect_mcp(self) -> None:
    for spec in self.session.mcp_servers:
      server = MCPServer(self.session, spec)
      try:
        await server.start()
      except (taskbridge.TaskError, RuntimeError, ValueError) as exc:
        await self.session.log(f"MCP server {server.name} unavailable: {exc}")
        continue
      for t in server.tools:
        name = re.sub(r"[^A-Za-z0-9_-]", "_", f"{server.name}__{t['name']}")
        self.mcp[unique_name(name, self.mcp)] = (server, t)
      await self.session.log(
          f"MCP server {server.name}: {len(server.tools)} tools"
      )
    if not self.mcp:
      return
    functions = [
        {
            "type": "function",
            "function": {
                "name": name,
                "description": (t.get("description") or t["name"])[:1024],
                "parameters": (
                    {
                        k: v
                        for k, v in (t.get("inputSchema") or {}).items()
                        if k != "$schema"
                    }
                    or {"type": "object", "properties": {}}
                ),
            },
        }
        for name, (_, t) in self.mcp.items()
    ]
    base_count = len(CORE_TOOLS) + len(ENG_TOOL_SPECS) + 1
    if (
        len(json.dumps(functions)) <= DIRECT_MCP_CHARS
        and base_count + len(functions) <= MAX_TOOLS
    ):
      self.mcp_direct_tools = functions
      self.mcp_doc = prompts.MCP_DIRECT + prompts.MCP_WORKFLOW_RULE
    else:
      self.mcp_catalog_mode = True
      servers: dict[str, list[str]] = {}
      for name, (server, _) in self.mcp.items():
        servers.setdefault(server.name, []).append(name)
      self.mcp_catalog_summary = self._format_grouped_mcp_catalog(servers)
      self.mcp_doc = (
          prompts.MCP_CATALOG.format(catalog=self.mcp_catalog_summary)
          + prompts.MCP_WORKFLOW_RULE
      )

  def build_tools(
      self, read_only: bool = False, include_finish: bool = False
  ) -> list[dict[str, Any]]:
    tools = [
        t
        for t in CORE_TOOLS
        if not read_only or t["function"]["name"] not in WRITE_TOOL_NAMES
    ]
    if ENABLE_ENG_TOOLS:
      tools += list(ENG_TOOL_SPECS)
    if ENABLE_LEDGER and not read_only:
      tools.append(LEDGER_TOOL_SPEC)
    if include_finish and not read_only:
      tools.append(FINISH_TOOL_SPEC)
    if self.mcp_direct_tools:
      tools += list(self.mcp_direct_tools)
    elif self.mcp_catalog_mode:
      tools += list(MCP_DISCOVERY_TOOLS)
    return tools

  def find_mcp(self, query: str) -> str:
    q_clean = (query or "").strip()
    if q_clean in ("", "*", "all", "list") and self.mcp_catalog_summary:
      return clip(
          "MCP App Groups (pass an app keyword such as 'email', 'slack', 'word',"
          " 'excel', 'pdf', 'calendar', or 'drive' to inspect schemas):\n"
          + self.mcp_catalog_summary
      )
    words = [w for w in re.split(r"[^a-z0-9]+", q_clean.lower()) if w]

    def score(item):
      name, (_, t) = item
      text = f"{name} {t.get('description') or ''}".lower()
      return (
          (q_clean == name) * 100
          + sum(w in name.lower() for w in words) * 3
          + sum(w in text for w in words)
      )

    best = [
        item
        for item in sorted(self.mcp.items(), key=score, reverse=True)[:10]
        if score(item) > 0
    ]
    if not best:
      hint = (
          f"\nAvailable groups:\n{self.mcp_catalog_summary[:2000]}"
          if self.mcp_catalog_summary
          else ""
      )
      return f"no tool matches {query!r}; check tool names in the system prompt.{hint}"
    found = [
        f"{name}: {(t.get('description') or '')[:400]}\nparameters:"
        f" {json.dumps(t.get('inputSchema') or {})}"
        for name, (_, t) in best
    ]
    while len(found) > 1 and len("\n\n".join(found)) > TOOL_RESULT_CHARS:
      found.pop()
    return "\n\n".join(found)

  def resolve_path(self, path: str) -> str:
    return (
        path
        if path.startswith("/")
        else posixpath.join(self.session.workdir, path)
    )

  async def execute_tool(
      self,
      name: str,
      args: dict[str, Any],
      read_only: bool,
      finish_margin: float,
  ) -> str:
    self.metrics["tool_calls"][name] += 1
    await self.session.log(f"{name} {json.dumps(args, ensure_ascii=False)[:400]}")
    if read_only and name in WRITE_TOOL_NAMES:
      return f"error: {name} is disabled in read-only auditor mode"
    try:
      if name == "mcp_call":
        target = str(args.get("tool", ""))
        mcp_args = args.get("arguments") or {}
        mcp_args = json.loads(mcp_args) if isinstance(mcp_args, str) else mcp_args
        if target not in self.mcp:
          return f"error: no tool named {target!r}; use mcp_find"
        if read_only and READ_ONLY_MCP_MUTATING_RE.search(target):
          return (
              f"error: mutating MCP tool {target!r} is blocked in read-only"
              " auditor mode"
          )
        server, t = self.mcp[target]
        return clip(await server.call(t["name"], mcp_args))
      if name in self.mcp:
        if read_only and READ_ONLY_MCP_MUTATING_RE.search(name):
          return (
              f"error: mutating MCP tool {name!r} is blocked in read-only"
              " auditor mode"
          )
        server, t = self.mcp[name]
        return clip(await server.call(t["name"], args))
      if name == "mcp_find":
        return self.find_mcp(str(args.get("query", "")))
      if name == "inspect_document" and ENABLE_ENG_TOOLS:
        raw_p = str(args.get("path", ""))
        try:
          out_doc = await self.inspector.inspect(
              path=raw_p,
              mode=str(args.get("mode", "summary")),
              query=str(args.get("query", "")),
              pages=str(args.get("pages", "")),
              sheet=str(args.get("sheet", "")),
              refresh=bool(args.get("refresh", read_only)),
          )
        except taskbridge.TaskError as exc:
          return f"error: {exc}{self._suggest_doc_path(raw_p)}"
        if not out_doc.startswith("error:"):
          self.mark_doc_read(raw_p, is_bash=False)
        return clip(out_doc)
      if name == "calc_units" and ENABLE_ENG_TOOLS:
        return clip(
            await eng_tools.run_calc_units(
                code=str(args.get("code", "")),
                timeout_sec=int(args.get("timeout_sec") or 20),
            )
        )
      if name == "ledger_update" and ENABLE_LEDGER:
        return clip(self.ledger.update(args))
      if name == "finish_task":
        paths = args.get("deliverables") or []
        if isinstance(paths, str):
          paths = [paths]
        missing: list[str] = []
        existing: list[str] = []
        for raw_p in paths:
          p = self.resolve_path(str(raw_p).strip())
          if not p:
            continue
          chk = await self.session.exec(
              f"test -s {shlex.quote(p)} && echo OK || echo MISSING", 30
          )
          if "OK" not in (chk.get("output") or ""):
            missing.append(p)
          else:
            existing.append(p)
        if missing:
          self.metrics["finish_rejects"] += 1
          return (
              "error: finish_task REJECTED — these declared deliverables are"
              f" missing or empty: {', '.join(missing)}. Create and verify"
              " them before calling finish_task again."
          )
        # Automated pre-flight audit on declared ZIP / XLSX / IFC / CSV deliverables.
        if ENABLE_ENG_TOOLS:
          critical_issues: list[str] = []
          first_time_warnings: list[str] = []
          for p in existing:
            ext = posixpath.splitext(p)[1].lower()
            if ext not in (".zip", ".xlsx", ".xlsm", ".ifc", ".csv", ".tsv"):
              continue
            audit = await self.inspector.inspect(p, mode="audit", refresh=True)
            if (
                audit.startswith("error:")
                or "CORRUPT entry" in audit
                or "[CRITICAL]" in audit
                or (
                    "formula_errors=" in audit
                    and "formula_errors=0" not in audit
                )
            ):
              critical_issues.append(f"{p}:\n{audit[:1500]}")
            elif "[WARNING]" in audit and p not in self._finish_warned:
              self._finish_warned.add(p)
              first_time_warnings.append(f"{p}:\n{audit[:1200]}")
          if critical_issues:
            self.metrics["finish_rejects"] += 1
            return (
                "error: finish_task REJECTED — automated deliverable integrity"
                " audit found CRITICAL defect(s):\n\n"
                + "\n\n".join(critical_issues)
                + "\n\nFix every defect above and call finish_task again."
            )
          if first_time_warnings:
            self.metrics["finish_rejects"] += 1
            return (
                "error: finish_task PAUSED — automated deliverable audit"
                " flagged a structural warning:\n\n"
                + "\n\n".join(first_time_warnings)
                + "\n\nVerify whether this layout/sheet structure matches task"
                " requirements. Fix if needed, or call finish_task again if"
                " intentionally required."
            )
        return "ACCEPTED: deliverables verified on disk."
      if name == "bash":
        cap = int(self.session.limits.get("exec_timeout_sec") or 600)
        left = self.session.time_left()
        if left is not None:
          cap = min(cap, max(1, int(left - finish_margin)))
        cmd_str = str(args["command"])
        result = await self.session.exec(
            cmd_str,
            taskbridge.positive_int(args.get("timeout_sec"), 120, cap),
        )
        if result.get("exit_code") == 0:
          self.mark_doc_read(cmd_str, is_bash=True)
        if not read_only:
          # A shell script may create/update files; prevent stale cache reads.
          self.inspector._cache.clear()  # pylint: disable=protected-access
        note = " (timed out)" if result.get("timed_out") else ""
        return clip(
            f"exit code {result['exit_code']}{note}\n"
            f"{result['output'] or '(no output)'}"
        )
      if name == "read_file":
        raw_p = str(args["path"])
        try:
          data = await self.session.read_file(self.resolve_path(raw_p))
        except taskbridge.TaskError as exc:
          return f"error: {exc}{self._suggest_doc_path(raw_p)}"
        self.mark_doc_read(raw_p, is_bash=False)
        if b"\0" in data[:8192]:
          return (
              f"{args['path']} is a binary file ({len(data)} bytes); use"
              " inspect_document (PDF/XLSX/DOCX/DXF/ZIP) or bash."
          )
        return clip(data.decode("utf-8", "replace") or "(empty file)")
      if name == "write_file":
        full = self.resolve_path(str(args["path"]))
        size = await self.session.write_file(
            full, str(args["content"]), append=bool(args.get("append", False))
        )
        self.inspector._cache.pop(full, None)  # pylint: disable=protected-access
        return f"{args['path']} now holds {size} bytes"
      if name == "edit_file":
        full = self.resolve_path(str(args["path"]))
        text = (await self.session.read_file(full)).decode("utf-8")
        old_text = str(args["old_text"])
        new_text = str(args["new_text"])
        replace_all = bool(args.get("replace_all", False))
        count = text.count(old_text) if old_text else 0
        if count == 0:
          return f"error: old_text was not found in {args['path']}"
        if count > 1 and not replace_all:
          return (
              f"error: old_text occurs {count} times in {args['path']}; add"
              " context or set replace_all=true"
          )
        await self.session.write_file(
            full, text.replace(old_text, new_text, -1 if replace_all else 1)
        )
        self.inspector._cache.pop(full, None)  # pylint: disable=protected-access
        return (
            f"replaced {count if replace_all else 1} occurrence(s) in"
            f" {args['path']}"
        )
      return f"error: there is no tool named {name}"
    except taskbridge.TaskError as exc:
      return f"error: {exc}"
    except (
        AttributeError,
        KeyError,
        TypeError,
        ValueError,
        RuntimeError,
    ) as exc:
      return f"error: {type(exc).__name__}: {exc}"


class RoleAgent:
  """Runs one streaming tool-calling conversation (Worker or Auditor)."""

  def __init__(
      self,
      runtime: SharedRuntime,
      phase: str,
      system_prompt: str,
      read_only: bool = False,
      initial_effort: str | None = None,
      target_effort: str | None = None,
      update_final: bool = False,
      include_finish: bool = False,
      require_finish_guard: bool = False,
  ):
    self.rt = runtime
    self.session = runtime.session
    self.phase = phase
    self.read_only = read_only
    self.tools = runtime.build_tools(
        read_only=read_only, include_finish=include_finish
    )
    self.messages: list[dict[str, Any]] = [
        {"role": "system", "content": system_prompt}
    ]
    self.prompt_tokens = 0
    self._last_measured_len = 0
    self.output_ceiling = int(os.environ.get("MAX_OUTPUT_TOKENS", "32000"))
    self.context_window: int | None = None
    self.max_output = self.output_ceiling
    self.token_limit = "max_completion_tokens"
    self.effort_supported = True
    self.current_effort = initial_effort
    self.target_effort = target_effort
    self.responses = MODEL.lower().startswith(RESPONSES_MODELS)
    self.update_final = update_final
    self.require_finish_guard = require_finish_guard
    self.guard = LoopGuard()
    self.tool_call_count = 0
    self.turn_count = 0
    self.write_events = 0
    self.early_build_nudged = False
    self.pacing_stage = 0
    self.initial_stage_left: float | None = None
    self.exited_on_empty = False
    self.py_scripts_written: set[str] = set()
    self.large_heredoc_writes = 0
    self.write_file_py_calls = 0
    self.large_write_file_calls = 0
    self._compact_cooldown_until = 0
    self.edit_file_uses = 0
    self.efficiency_nudge_stage = 0

  def _effort_kwargs(self, effort_override: str | None = None) -> dict[str, Any]:
    if not self.effort_supported:
      return {}
    eff = (
        _resolve_effort(effort_override)
        if effort_override is not None
        else self.current_effort
    )
    if not eff:
      return {}
    return {"reasoning_effort": eff}

  def _maybe_promote_effort(self, tool_names: list[str]) -> None:
    if self.current_effort == self.target_effort or not self.target_effort:
      return
    mutating = any(
        n in ("write_file", "edit_file", "calc_units", "mcp_call")
        or n in self.rt.mcp
        for n in tool_names
    )
    if mutating or self.turn_count >= EXPLORE_MAX_TURNS:
      self.current_effort = self.target_effort

  def _downshift_effort(self) -> bool:
    ladder = (
        {"max": "high", "high": "medium", "medium": "low"}
        if IS_GPT_OSS
        else {"max": "high", "high": "medium"}
    )
    nxt = ladder.get(self.current_effort or "")
    if not nxt:
      return False
    self.current_effort = nxt
    self.target_effort = nxt
    return True

  def _track_writes(self, name: str, args: dict[str, Any]) -> None:
    if name == "edit_file":
      self.write_events += 1
      self.edit_file_uses += 1
    elif name in ("write_file", "mcp_call") or name in self.rt.mcp:
      self.write_events += 1
      if name == "write_file":
        p = str(args.get("path") or "")
        content_len = len(str(args.get("content") or ""))
        if p.endswith(".py"):
          self.py_scripts_written.add(posixpath.basename(p))
          self.write_file_py_calls += 1
          if content_len > 2500:
            self.large_write_file_calls += 1
    elif name == "bash":
      cmd = str(args.get("command") or "")
      if re.search(
          r"(?:>|>>|\btee\b|\bzip\b|\.save\(|\.write|to_excel|to_csv|open\([^)]*['\"][wa])",
          cmd,
      ):
        self.write_events += 1
      m_py = re.search(
          r"(?:<<\s*['\"]?\w+['\"]?\s*>\s*|>\s*|\btee\s+)([^\s;&|]+\.py)\b",
          cmd,
      )
      if m_py:
        self.py_scripts_written.add(posixpath.basename(m_py.group(1)))
        if len(cmd) > 1200:
          self.large_heredoc_writes += 1

  def _check_efficiency_guard(self) -> str | None:
    if not ENABLE_EFFICIENCY_GUARD or self.read_only or not self.require_finish_guard:
      return None
    n_scripts = len(self.py_scripts_written)
    if (
        self.efficiency_nudge_stage == 0
        and (
            (n_scripts >= 3 and self.edit_file_uses == 0)
            or self.large_heredoc_writes >= 2
            or (self.write_file_py_calls >= 4 and self.edit_file_uses == 0)
            or self.large_write_file_calls >= 4
        )
    ):
      self.efficiency_nudge_stage = 1
      self.rt.metrics["efficiency_nudges"] += 1
      sample = ", ".join(sorted(self.py_scripts_written)[:6])
      return (
          f"[EFFICIENCY GUARD] You have written/rewritten {n_scripts} Python"
          f" script(s) ({sample}; write_file_py={self.write_file_py_calls},"
          f" bash_heredoc={self.large_heredoc_writes}) with excessive full-file"
          " rewrites. Stop creating or overwriting whole scripts—maintain ONE"
          " consolidated solver using targeted edit_file patches, and execute"
          " it now to generate the actual requested deliverables."
      )
    if (
        self.efficiency_nudge_stage == 1
        and (
            n_scripts >= 6
            or self.large_heredoc_writes >= 5
            or self.write_file_py_calls >= 8
            or self.large_write_file_calls >= 7
        )
    ):
      self.efficiency_nudge_stage = 2
      self.rt.metrics["efficiency_nudges"] += 1
      return (
          f"[EFFICIENCY GUARD] Script sprawl detected ({n_scripts} .py files,"
          f" {self.write_file_py_calls} write_file .py calls,"
          f" {self.large_heredoc_writes} large bash rewrites). Stop writing new"
          " scripts—patch your existing script with edit_file, generate and"
          " audit all required deliverables immediately, then call finish_task."
      )
    return None

  def _log_heartbeat(self, reply: Reply, called_names: list[str]) -> None:
    u = reply.usage
    p_tok = getattr(u, "prompt_tokens", 0) or 0 if u else self.prompt_tokens
    c_tok = getattr(u, "completion_tokens", 0) or 0 if u else 0
    cached = (
        getattr(getattr(u, "prompt_tokens_details", None), "cached_tokens", 0)
        or 0
        if u
        else 0
    )
    print(
        f"[turn={self.turn_count} phase={self.phase} effort={self.current_effort}"
        f" in={p_tok} cached={cached} out={c_tok} finish={reply.finish}"
        f" writes={self.write_events} tools={','.join(called_names[:5]) or 'none'}]",
        file=sys.stderr,
        flush=True,
    )

  def current_prompt_tokens(self) -> int:
    if (
        self.prompt_tokens > 0
        and 0 < self._last_measured_len <= len(self.messages)
    ):
      delta = self._estimate_messages_tokens(
          self.messages[self._last_measured_len :]
      )
      return self.prompt_tokens + delta
    return self.estimate_prompt_tokens()

  async def _maybe_compact(self, reserve_sec: float) -> None:
    cur = (
        self.current_prompt_tokens()
        if ENABLE_CACHE_SAFE_COMPACT
        else max(self.prompt_tokens, self.estimate_prompt_tokens())
    )
    if cur > self.compact_at():
      # v0.6: after a fallback trim or failed summary, give the (now rewritten)
      # prefix time to re-warm the KV cache instead of re-trimming every turn.
      if (
          ENABLE_CACHE_SAFE_COMPACT
          and self.turn_count < self._compact_cooldown_until
          and cur < int(self.compact_at() * 1.15)
      ):
        return
      await self.compact(reserve_sec=reserve_sec)

  async def run_prompt(
      self,
      user_content: str,
      reserve_sec: float,
      max_turns: int | None = None,
  ) -> str:
    await self._maybe_compact(reserve_sec)
    self.messages.append({"role": "user", "content": user_content})
    if self.initial_stage_left is None:
      left0 = self.session.time_left()
      if left0 is not None:
        self.initial_stage_left = max(1.0, left0 - reserve_sec)
    nudges, premature_nudges, head = 0, 0, ""
    empty_nudge_active = False
    stage_turns = 0
    while True:
      if max_turns is not None and stage_turns >= max_turns:
        return await self.finish(
            f"Reached the {max_turns}-turn budget for {self.phase}.",
            reserve_sec,
        )
      left = self.session.time_left()
      if left is not None and left < reserve_sec:
        return await self.finish("Time budget for this stage is almost up.", reserve_sec)
      try:
        reply = await self.complete(reserve=reserve_sec, head=head)
      except (OutOfTime, CutOff):
        return await self.finish("Time budget for this stage is almost up.", reserve_sec)

      self.turn_count += 1
      stage_turns += 1
      arguments = [parse_arguments(call) for call in reply.calls.values()]
      called_names = [call["name"] for call in reply.calls.values()]
      self._log_heartbeat(reply, called_names)
      is_harmony_leak = bool(
          not reply.calls and HARMONY_LEAK_RE.search(reply.text or "")
      )
      if (reply.text or reply.calls) and not is_harmony_leak:
        self.messages.append(reply.message())
      text = "" if is_harmony_leak else visible(head + reply.text)
      if self.update_final and text and not PREMATURE_HINT_RE.search(text):
        self.session.final_message = text

      if not reply.calls:
        if visible(reply.text) and not is_harmony_leak and reply.finish == "length":
          nudges, head, empty_nudge_active = 0, head + reply.text, False
          self.messages.append({
              "role": "user",
              "content": (
                  f"Your reply was cut off at the {self.max_output}-token"
                  " output limit. Continue where it stopped, and write long"
                  " deliverables to files via write_file."
              ),
          })
          await self._maybe_compact(reserve_sec)
          continue
        if text:
          empty_nudge_active = False
          is_premature = (
              self.require_finish_guard
              and premature_nudges < MAX_PREMATURE_NUDGES
              and (
                  PREMATURE_HINT_RE.search(text)
                  or len(text) < 350
                  or self.write_events == 0
              )
          )
          if is_premature:
            premature_nudges += 1
            await self.session.log(
                f"premature-stop-guard[{self.phase}]: blocked early exit"
                f" #{premature_nudges} (writes={self.write_events},"
                f" text={text[:120]!r})"
            )
            self.messages.append({
                "role": "user",
                "content": (
                    "[PREMATURE STOP GUARD] You paused with a status/planning"
                    " message instead of calling tools or finishing"
                    " deliverables. Continue executing immediately using your"
                    " tools. Do NOT stop until every required deliverable"
                    " exists on disk and is verified, then call finish_task."
                ),
            })
            await self._maybe_compact(reserve_sec)
            continue
          return text or (self.session.final_message if self.update_final else "")
        if nudges >= MAX_EMPTY_NUDGES:
          self.exited_on_empty = True
          return text or (self.session.final_message if self.update_final else "")
        nudges += 1
        extra_hint = ""
        if is_harmony_leak:
          extra_hint = (
              " Your previous turn emitted raw channel tags as plain text"
              " instead of a structured function call. Invoke a proper tool"
              " call directly."
          )
        elif (reply.finish == "length" or nudges >= 2) and self._downshift_effort():
          await self.session.log(
              f"effort[{self.phase}]: downshifted to {self.current_effort}"
              f" after empty turn #{nudges} (finish={reply.finish})"
          )
          extra_hint = (
              " Your previous turn produced no visible output or tool call"
              " during internal reasoning. Keep reasoning concise and emit one"
              " direct tool call now (e.g., inspect_document, bash, write_file,"
              " or finish_task)."
          )
        nudge_text = (
            f"Continue the task with your next concrete tool call (retry {nudges})."
            + extra_hint
        )
        # Never stack consecutive user nudge messages (breaks Harmony/OpenAI templates).
        if empty_nudge_active and self.messages and self.messages[-1]["role"] == "user":
          self.messages[-1]["content"] = nudge_text
        else:
          self.messages.append({"role": "user", "content": nudge_text})
          empty_nudge_active = True
        await self._maybe_compact(reserve_sec)
        continue

      nudges, head, empty_nudge_active = 0, "", False
      finish_accepted_summary: str | None = None
      for call, args in zip(reply.calls.values(), arguments):
        self.tool_call_count += 1
        if isinstance(args, dict):
          self._track_writes(call["name"], args)
        result = (
            await self.rt.execute_tool(
                call["name"], args, self.read_only, reserve_sec
            )
            if isinstance(args, dict)
            else args
        )
        if call["name"] == "finish_task" and result.startswith("ACCEPTED:"):
          finish_accepted_summary = (
              str(args.get("summary") or "").strip()
              if isinstance(args, dict)
              else ""
          )
        if reply.finish == "length" and isinstance(args, str):
          result += (
              f" Your reply hit the {self.max_output}-token output limit; write"
              " large files in parts."
          )
        if ENABLE_GUARDRAILS and isinstance(args, dict):
          diag = self.guard.observe(call["name"], args, result)
          if diag:
            result += "\n\n" + diag
        eff_diag = self._check_efficiency_guard()
        if eff_diag:
          result += "\n\n" + eff_diag
        tool_msg: dict[str, Any] = {
            "role": "tool",
            "tool_call_id": call["id"],
            "content": result,
        }
        if INCLUDE_TOOL_NAME:
          tool_msg["name"] = call["name"]
        self.messages.append(tool_msg)
      if finish_accepted_summary is not None:
        final_txt = (
            finish_accepted_summary
            or text
            or (self.session.final_message if self.update_final else "")
        )
        if self.update_final and final_txt:
          self.session.final_message = final_txt
        return final_txt
      if (
          not self.read_only
          and not self.early_build_nudged
          and self.require_finish_guard
          and self.write_events == 0
          and self.tool_call_count >= EARLY_BUILD_NUDGE_CALLS
      ):
        self.early_build_nudged = True
        self.messages[-1]["content"] += (
            "\n\n[MILESTONE] You have completed extensive inspection without"
            " writing deliverables yet. Start coding your reproducible solver"
            " and generating draft deliverables now so you have time to verify"
            " and refine them."
        )
      self._maybe_promote_effort(called_names)
      left = self.session.time_left()
      if (
          not self.read_only
          and self.require_finish_guard
          and self.pacing_stage < 3
      ):
        stage_frac = (
            max(0.0, (left - reserve_sec) / self.initial_stage_left)
            if left is not None and self.initial_stage_left
            else 1.0
        )
        if self.pacing_stage < 1 and (
            self.turn_count >= PACING_TURN_1 or stage_frac <= 0.60
        ):
          self.pacing_stage = 1
          unread = (
              self.rt.unread_project_docs()
              if ENABLE_DOC_COVERAGE_AUDIT
              else []
          )
          unread_note = ""
          if unread:
            sample_u = ", ".join(posixpath.basename(u) for u in unread[:8])
            more_u = f" (+{len(unread) - 8} more)" if len(unread) > 8 else ""
            unread_note = (
                f" Note: {len(unread)} active project doc(s) have not been"
                f" opened directly yet ({sample_u}{more_u})—verify none hold"
                " binding constraints, errata, or RFIs before locking design."
            )
          self.messages[-1]["content"] += (
              f"\n\n[PACING CHECKPOINT 1 — turn {self.turn_count}] Transition"
              " from exploratory analysis to assembling the actual requested"
              " deliverable files at their exact paths. Save key verified"
              " parameters and code limits via ledger_update so they are never"
              f" re-read or lost.{unread_note}"
          )
        elif self.pacing_stage < 2 and (
            self.turn_count >= PACING_TURN_2 or stage_frac <= 0.30
        ):
          self.pacing_stage = 2
          self.messages[-1]["content"] += (
              f"\n\n[PACING CHECKPOINT 2 — turn {self.turn_count}] Finalize"
              " your consolidated solver, generate and audit every requested"
              " deliverable (use inspect_document mode='audit' for"
              " ZIP/XLSX/IFC/CSV), verify any constraint register cites exact"
              " project filenames and covers every binding requirement, and"
              " prepare to call finish_task."
          )
        elif self.pacing_stage < 3 and (
            self.turn_count >= PACING_TURN_3 or stage_frac <= 0.15
        ):
          self.pacing_stage = 3
          self.messages[-1]["content"] += (
              f"\n\n[PACING CHECKPOINT 3 — turn {self.turn_count}] URGENT"
              " WRAP-UP: Stop writing new exploratory scripts. Package your"
              " verified deliverables now, run final pre-flight audits, and"
              " call finish_task within the next 10-15 turns so peer review"
              " can run cleanly."
          )
      if left is not None:
        step_left = max(0, int((left - reserve_sec) // 60))
        self.messages[-1]["content"] += f"\n[{step_left} minutes left in stage]"
      await self._maybe_compact(reserve_sec)

  async def finish(self, why: str, reserve_sec: float) -> str:
    self.messages.append({
        "role": "user",
        "content": (
            f"{why} Stop calling tools now and reply with your concise final"
            " summary: deliverables produced (exact paths), key verified"
            " numbers, and compliance status."
        ),
    })
    left = self.session.time_left()
    wrap_reserve = (
        0.0
        if left is None
        else max(0.0, left - max(5.0, taskbridge.time_share(left, 30)))
    )
    try:
      text = visible(
          (await self.complete(tool_choice="none", reserve=wrap_reserve, head="")).text
      )
    except (CutOff, openai.OpenAIError, OutOfTime):
      text = ""
    if self.update_final and text:
      self.session.final_message = text
    return text or (self.session.final_message if self.update_final else "")

  async def complete(
      self,
      tool_choice: str = "auto",
      reserve: float = FINISH_MARGIN_SEC,
      head: str | None = None,
  ) -> Reply:
    waits = iter(RETRY_WAITS)
    while True:
      try:
        reply = await self.stream(self.messages, tool_choice, reserve, head)
        if reply.finish is None:
          raise StreamCut("the stream ended without a finish reason")
        await self.record(reply)
        return reply
      except openai.APIStatusError as exc:
        if exc.status_code == 400 and await self.remedy(str(exc), reserve):
          continue
        if not (exc.status_code in (408, 409, 429) or exc.status_code >= 500):
          raise
        failure: Exception = exc
      except StreamBadRequest as exc:
        if await self.remedy(str(exc), reserve):
          continue
        raise
      except (openai.APIError, StreamCut) as exc:
        failure = exc
      wait = next(waits, None)
      if wait is None:
        raise failure
      wait = wait + random.uniform(0.5, 3.5)
      left = self.session.time_left()
      if left is not None and left - wait < reserve:
        await self.session.log(
            f"model call failed ({str(failure)[:240]}); no time to wait {wait:.0f}s"
        )
        raise OutOfTime(str(failure)[:240]) from failure
      await self.session.log(
          f"model call failed ({str(failure)[:240]}); retry in {wait:.1f}s"
      )
      await asyncio.sleep(wait)

  async def remedy(self, error: str, reserve_sec: float) -> bool:
    if CONTEXT_FULL.search(error):
      sent, measured = self.max_output, self.learn_context(error)
      if measured and self.room() >= MIN_OUTPUT and self.output_limit() < sent:
        return True
      return bool(
          await self.compact(force=True, reserve_sec=reserve_sec)
          or (not measured and self.output_limit() < sent)
          or self.cut_unread()
      )
    return (
        self.use_responses(error)
        or self.use_max_tokens(error)
        or self.drop_effort(error)
        or self.shrink_output(error)
    )

  def use_responses(self, error: str) -> bool:
    if self.responses or not RESPONSES_ONLY.search(error):
      return False
    self.responses = True
    return True

  def use_max_tokens(self, error: str) -> bool:
    if (
        self.token_limit != "max_completion_tokens"
        or "max_completion_tokens" not in error
        or not UNSUPPORTED.search(error)
    ):
      return False
    self.token_limit = "max_tokens"
    return True

  def drop_effort(self, error: str) -> bool:
    if not self.effort_supported or not re.search(
        r"reasoning[._]effort|thinking", error, re.I
    ):
      return False
    if self.current_effort != self.target_effort and self.target_effort:
      self.current_effort = self.target_effort
      return True
    self.effort_supported = False
    return True

  def shrink_output(self, error: str) -> bool:
    if UNSUPPORTED.search(error):
      return False
    limit = re.search(r"(\d+)\s*\(exclusive\)", error)
    stated = re.search(
        r"at most (\d+)|(\d+), which is the maximum|maximum (?:allowed )?"
        r"(?:number of )?(?:output|completion) tokens (?:is |of )?(\d+)",
        error,
        re.I,
    )
    if limit:
      new = int(limit.group(1)) - 1
    elif stated:
      new = int(next(g for g in stated.groups() if g))
    elif re.search(
        r"max_?(completion_)?tokens|maxOutputTokens|output tokens", error, re.I
    ):
      new = self.max_output // 2
    else:
      return False
    if new >= self.max_output or new < MIN_OUTPUT:
      return False
    self.output_ceiling = new
    return True

  def learn_context(self, error: str) -> bool:
    window, prompt = WINDOW_RE.search(error), PROMPT_RE.search(error)
    if window:
      self.context_window = int(next(g for g in window.groups() if g))
    if prompt:
      self.prompt_tokens = int(next(g for g in prompt.groups() if g))
    return bool(prompt and self.context_window)

  def room(self) -> int | None:
    return (
        self.context_window - self.prompt_tokens - CONTEXT_MARGIN
        if self.context_window
        else None
    )

  def output_limit(self) -> int:
    room = self.room()
    return (
        self.output_ceiling
        if room is None
        else max(MIN_OUTPUT, min(self.output_ceiling, room))
    )

  def compact_at(self) -> int:
    default_cap = COMPACT_AT_TOKENS
    if (
        not self.context_window
        and any(m in MODEL.lower() for m in COMPACT_128K_MODELS)
    ):
      default_cap = min(default_cap, 92_000)
    if not self.context_window:
      return default_cap
    room = min(self.output_ceiling, self.context_window // 2)
    return max(
        self.context_window // 4,
        min(default_cap, self.context_window - room - CONTEXT_MARGIN),
    )

  @staticmethod
  def _estimate_messages_tokens(messages: list[dict[str, Any]]) -> int:
    skip = (
        ESTIMATE_SKIP_KEYS if ENABLE_CACHE_SAFE_COMPACT else {"output_items"}
    )
    return (
        sum(
            len(
                json.dumps(
                    {k: v for k, v in m.items() if k not in skip},
                    ensure_ascii=False,
                )
            )
            for m in messages
        )
        // 4
    )

  def estimate_prompt_tokens(self) -> int:
    return self._estimate_messages_tokens(self.messages)

  async def stream(
      self,
      messages: list[dict[str, Any]],
      tool_choice: str,
      reserve: float,
      head: str | None = None,
      max_output_override: int | None = None,
      effort_override: str | None = None,
      use_tools: bool = True,
  ) -> Reply:
    left = self.session.time_left()
    self.max_output = self.output_limit()
    if max_output_override is not None:
      self.max_output = max(MIN_OUTPUT, min(self.max_output, max_output_override))
    reply = Reply()

    async def read():
      if self.responses:
        await self.respond(
            reply,
            messages,
            tool_choice,
            effort_override=effort_override,
            use_tools=use_tools,
        )
        return
      stream = await client.chat.completions.create(
          model=MODEL,
          messages=marked(messages),
          **(
              {"tools": self.tools, "tool_choice": tool_choice}
              if use_tools
              else {}
          ),
          stream=True,
          stream_options={"include_usage": True},
          **self._effort_kwargs(effort_override),
          **{self.token_limit: self.max_output},
      )
      async for chunk in stream:
        reply.usage = chunk.usage or reply.usage
        if not chunk.choices:
          continue
        choice = chunk.choices[0]
        if choice is None:
          continue
        reply.finish = choice.finish_reason or reply.finish
        delta = choice.delta
        if delta is None:
          continue
        reply.text += getattr(delta, "content", None) or ""
        reply.reasoning += (
            getattr(delta, "reasoning_content", None)
            or getattr(delta, "reasoning", None)
            or ""
        )
        reply.extra = merged(reply.extra, extra_fields(delta, DELTA_FIELDS))
        for part in getattr(delta, "tool_calls", None) or []:
          reply.add_call(part)

    try:
      await asyncio.wait_for(
          read(), None if left is None else max(1.0, left - reserve)
      )
    except (asyncio.TimeoutError, asyncio.CancelledError) as exc:
      if head is not None and self.update_final:
        self.session.final_message = (
            visible(head + reply.text) or self.session.final_message
        )
      if isinstance(exc, asyncio.CancelledError):
        raise
      raise CutOff() from None
    except openai.APIError as exc:
      said = {
          "message": getattr(exc, "message", None) or str(exc),
          "type": getattr(exc, "type", None),
          "code": getattr(exc, "code", None),
      }
      if isinstance(exc, openai.APIStatusError) or isinstance(
          stream_error(said), StreamCut
      ):
        raise
      raise StreamBadRequest(said["message"]) from exc
    for n, call in reply.calls.items():
      call["id"] = call["id"] or f"call_{n}_{len(self.messages)}"
      call["name"] = call["name"].split("<|")[0].strip()
    return reply

  async def respond(
      self,
      reply: Reply,
      messages: list[dict[str, Any]],
      tool_choice: str,
      effort_override: str | None = None,
      use_tools: bool = True,
  ) -> None:
    effort = self._effort_kwargs(effort_override).get("reasoning_effort")
    stream = await client.responses.create(
        model=MODEL,
        input=response_input(messages),
        **(
            {
                "tools": [
                    {"type": "function", **t["function"], "strict": False}
                    for t in self.tools
                ],
                "tool_choice": tool_choice,
            }
            if use_tools
            else {}
        ),
        stream=True,
        store=False,
        include=["reasoning.encrypted_content"],
        max_output_tokens=self.max_output,
        **({"reasoning": {"effort": effort}} if effort else {}),
    )
    async for event in stream:
      kind = getattr(event, "type", "")
      if kind == "response.output_text.delta":
        reply.text += event.delta or ""
      elif kind in ("error", "response.failed"):
        raise stream_error(
            getattr(getattr(event, "response", None), "error", None) or event
        )
      elif kind in ("response.completed", "response.incomplete"):
        done = event.response
        items = [i.model_dump(exclude_none=True) for i in done.output or []]
        reply.extra = {"output_items": items}
        reply.text = "".join(
            part.get("text", "")
            for item in items
            if item.get("type") == "message"
            for part in item.get("content") or []
            if part.get("type") == "output_text"
        )
        for item in items:
          if item.get("type") == "function_call":
            reply.calls[len(reply.calls)] = {
                "id": item.get("call_id") or "",
                "name": item.get("name") or "",
                "arguments": item.get("arguments") or "",
                "extra": {},
                "function_extra": {},
            }
        reply.usage = chat_usage(done.usage)
        reason = getattr(done.incomplete_details, "reason", None)
        if kind == "response.completed":
          reply.finish = "tool_calls" if reply.calls else "stop"
        else:
          reply.finish = reason if reason == "content_filter" else "length"

  async def record(self, reply: Reply) -> None:
    if reply.usage is None:
      self.prompt_tokens = self.estimate_prompt_tokens()
      self._last_measured_len = len(self.messages)
      return
    self.prompt_tokens = reply.usage.prompt_tokens or 0
    self._last_measured_len = len(self.messages)
    await self.report(reply)

  async def report(self, reply: Reply) -> None:
    usage = reply.usage
    if usage is None:
      return
    cached = (
        getattr(
            getattr(usage, "prompt_tokens_details", None), "cached_tokens", 0
        )
        or 0
    )
    p_tok = usage.prompt_tokens or 0
    c_tok = usage.completion_tokens or 0
    self.rt.record_usage(self.phase, p_tok, c_tok, cached)
    await self.session.usage(MODEL, p_tok, c_tok, cached)

  def unread(self) -> list[dict[str, Any]]:
    last = max(
        (n for n, m in enumerate(self.messages) if m["role"] == "assistant"),
        default=0,
    )
    return [m for m in self.messages[last:] if m["role"] == "tool"]

  def _trim_old_tool_results(
      self,
      force: bool,
      target_tokens: int | None = None,
      keep_recent: int = KEEP_RECENT_RESULTS,
      size_hint: int | None = None,
  ) -> list[int]:
    unread = {id(m) for m in self.unread()}
    results = [
        (n, m) for n, m in enumerate(self.messages) if m["role"] == "tool"
    ]
    cuts: list[int] = []
    size = (
        size_hint
        if size_hint is not None
        else max(
            self.estimate_prompt_tokens(), self.prompt_tokens if force else 0
        )
    )
    for n, m in results if force else results[:-keep_recent]:
      if target_tokens is not None and size <= target_tokens:
        break
      if "[... trimmed to save context" in m["content"]:
        continue
      if len(m["content"]) > 600 and id(m) not in unread:
        size -= (len(m["content"]) - 400) // 4
        m["content"] = (
            m["content"][:400]
            + "\n[... trimmed to save context; re-run tool if needed ...]"
        )
        cuts.append(n)
    return cuts

  def _trim_old_write_payloads(self, keep_tail: int = 6) -> int:
    """Replaces huge old `write_file` contents with a short placeholder.

    Full-script `write_file` payloads (often 20k+ tokens each) are the bulk of
    long-context growth, and trimming only tool *results* never reclaims them.
    The files themselves stay on disk. Returns the estimated tokens saved.
    """
    saved_chars = 0
    limit = max(0, len(self.messages) - keep_tail)
    for m in self.messages[:limit]:
      if m.get("role") != "assistant":
        continue
      for call in m.get("tool_calls") or []:
        fn = call.get("function") or {}
        if fn.get("name") != "write_file":
          continue
        raw = fn.get("arguments") or ""
        if len(raw) < WRITE_PAYLOAD_MIN_CHARS:
          continue
        try:
          args = json.loads(raw)
        except ValueError:
          continue
        content = args.get("content")
        if not isinstance(content, str) or len(content) < WRITE_PAYLOAD_MIN_CHARS:
          continue
        args["content"] = (
            f"[{len(content)} chars written to {args.get('path', 'file')};"
            " omitted to save context — read the file from disk if needed]"
        )
        new_raw = json.dumps(args, ensure_ascii=False)
        saved_chars += max(0, len(raw) - len(new_raw))
        fn["arguments"] = new_raw
    return saved_chars // 4

  @staticmethod
  def _render_transcript(
      messages: list[dict[str, Any]],
      tool_chars: int = 1200,
      text_chars: int = 2500,
  ) -> str:
    """Renders chat messages as plain text for a tool-free summary request."""
    lines: list[str] = []
    first_user = True
    for m in messages:
      role = m.get("role")
      content = m.get("content")
      if isinstance(content, list):
        content = " ".join(
            str(p.get("text", "")) for p in content if isinstance(p, dict)
        )
      content = str(content or "")
      if role == "system":
        continue
      if role == "user":
        limit = 20_000 if first_user else text_chars * 2
        first_user = False
        lines.append(f"[USER] {content[:limit]}")
      elif role == "assistant":
        calls = []
        for c in m.get("tool_calls") or []:
          fn = c.get("function") or {}
          calls.append(
              f"{fn.get('name', '?')}({str(fn.get('arguments', ''))[:400]})"
          )
        tail = f" TOOL_CALLS: {'; '.join(calls)}" if calls else ""
        lines.append(f"[ASSISTANT] {content[:text_chars]}{tail}")
      elif role == "tool":
        lines.append(f"[TOOL RESULT] {clip(content, tool_chars)}")
    return "\n".join(lines)

  async def _request_notes(
      self, cut: int, reserve_sec: float
  ) -> tuple[str, str | None]:
    """Asks the model for handoff notes; falls back to a tool-free transcript."""
    for label in ("cached-prefix", "transcript"):
      try:
        if label == "cached-prefix":
          notes = await self.stream(
              self.messages[:cut]
              + [{"role": "user", "content": prompts.SUMMARY_PROMPT}],
              "none",
              reserve_sec,
              max_output_override=12000,
              effort_override="low",
          )
        else:
          transcript = self._render_transcript(self.messages[:cut])
          notes = await self.stream(
              [{
                  "role": "user",
                  "content": (
                      "Below is the transcript of an engineering agent's earlier"
                      f" work.\n\n{transcript}\n\n{prompts.SUMMARY_PROMPT}"
                  ),
              }],
              "none",
              reserve_sec,
              max_output_override=12000,
              effort_override="low",
              use_tools=False,
          )
      except (openai.APIError, StreamCut, asyncio.TimeoutError) as exc:
        await self.session.log(
            f"context[{self.phase}]: {label} notes failed ({str(exc)[:180]})"
        )
        continue
      await self.report(notes)
      text = visible(notes.text)
      if notes.finish is not None and text:
        return text, notes.finish
      await self.session.log(
          f"context[{self.phase}]: {label} notes empty (finish={notes.finish},"
          f" reasoning_chars={len(notes.reasoning)}, calls={len(notes.calls)})"
      )
    return "", None

  async def _atomic_summarize(self, reserve_sec: float) -> bool:
    cut = len(self.messages) - 6
    while cut > 3 and self.messages[cut]["role"] == "tool":
      cut -= 1
    if cut < 10:
      return False
    before_tok = self.current_prompt_tokens()
    text, finish = await self._request_notes(cut, reserve_sec)
    if finish is None or not text:
      return False
    if finish == "length":
      text += "\n[notes truncated at output limit]"
    ledger_snapshot = (
        self.rt.ledger.render_compact() if ENABLE_LEDGER else ""
    )
    handoff = "Your compacted notes on earlier turns:\n" + text
    if ledger_snapshot:
      handoff += "\n\n" + ledger_snapshot
    self.messages = (
        self.messages[:2]
        + [{"role": "user", "content": handoff}]
        + self.messages[cut:]
    )
    self.rt.metrics["compactions"] += 1
    self.prompt_tokens = 0
    self._last_measured_len = 0
    after_est = self.estimate_prompt_tokens()
    msg = (
        f"context[{self.phase}]: atomic compacted {cut - 2} messages"
        f" (before~{before_tok}, after_est~{after_est},"
        f" ledger={'yes' if ledger_snapshot else 'no'})"
    )
    print(f"[{msg}]", file=sys.stderr, flush=True)
    await self.session.log(msg)
    return True

  async def compact(
      self, force: bool = False, reserve_sec: float = FINISH_MARGIN_SEC
  ) -> bool:
    # Cache-safe atomic compaction (v0.3): for proactive compaction, NEVER
    # nibble-trim earlier tool outputs in-place turn after turn (which busts
    # KV prompt caches every turn). Instead perform ONE atomic summarization
    # pass so the prefix stays immutable for the next 40-60 turns.
    if ENABLE_CACHE_SAFE_COMPACT and not force:
      if await self._atomic_summarize(reserve_sec):
        return True
      # Fallback only when message history is too short to summarize or
      # summarization failed. v0.6: reclaim context in ONE shot (old write_file
      # payloads + old tool results down to ~65% of the threshold) and then
      # cool down, instead of nibbling one result per turn (cache thrash).
      saved = self._trim_old_write_payloads()
      target = int(self.compact_at() * FALLBACK_TRIM_TARGET)
      cuts = self._trim_old_tool_results(
          force=False,
          target_tokens=target,
          keep_recent=FALLBACK_KEEP_RECENT,
          size_hint=max(0, self.current_prompt_tokens() - saved),
      )
      self._compact_cooldown_until = self.turn_count + (
          COMPACT_COOLDOWN_TURNS if (cuts or saved) else 6
      )
      if cuts or saved:
        self.prompt_tokens = 0
        self._last_measured_len = 0
        msg = (
            f"context[{self.phase}]: fallback batch-trimmed {len(cuts)} old"
            f" tool results + ~{saved} tokens of write_file payloads"
            f" (cooldown {COMPACT_COOLDOWN_TURNS} turns)"
        )
        print(f"[{msg}]", file=sys.stderr, flush=True)
        await self.session.log(msg)
        return True
      return False

    # Force mode (HTTP 400 overflow recovery) or legacy ablation mode:
    target = int(self.compact_at() * 0.70) if self.context_window else None
    cuts = self._trim_old_tool_results(force=force, target_tokens=target)
    if cuts:
      self.prompt_tokens = 0
      self._last_measured_len = 0
      await self.session.log(
          f"context[{self.phase}]: trimmed {len(cuts)} old tool results"
      )
      est = self.estimate_prompt_tokens()
      if (
          not force
          or not self.context_window
          or est <= self.compact_at()
      ):
        return True

    if await self._atomic_summarize(reserve_sec):
      return True
    return bool(cuts)

  def cut_unread(self) -> bool:
    unread = [m for m in self.unread() if len(m["content"]) > 2 * UNREAD_KEEP]
    if not unread:
      return False
    share = None
    if self.context_window:
      rest = (
          self.estimate_prompt_tokens()
          - sum(len(m["content"]) for m in unread) // 4
      )
      share = (self.compact_at() - rest) * 4 // len(unread)
    for m in unread:
      size = len(m["content"])
      keep = size // 2 if share is None or share >= size - 100 else share
      m["content"] = clip(m["content"], max(UNREAD_KEEP, keep))
    self.prompt_tokens = 0
    self._last_measured_len = 0
    return True


async def solve(session: taskbridge.Session) -> str:
  """Orchestrates Worker + Independent Engineering Auditor for a PLE task."""
  print(
      f"ple-forge: workdir={session.workdir} model={MODEL}"
      f" mcp={len(session.mcp_servers)} eng_tools={ENABLE_ENG_TOOLS}"
      f" ledger={ENABLE_LEDGER} verifier={ENABLE_VERIFIER}"
      f" adaptive_effort={ENABLE_ADAPTIVE_EFFORT}"
      f" cache_safe_compact={ENABLE_CACHE_SAFE_COMPACT}"
      f" fresh_repair={ENABLE_FRESH_REPAIR}"
      f" efficiency_guard={ENABLE_EFFICIENCY_GUARD}"
      f" doc_coverage={ENABLE_DOC_COVERAGE_AUDIT}",
      file=sys.stderr,
      flush=True,
  )
  rt = SharedRuntime(session)
  await rt.connect_mcp()

  total = session.time_left()
  finish_margin = (
      FINISH_MARGIN_SEC
      if total is None
      else min(FINISH_MARGIN_SEC, max(total, 0.0) / 4.0)
  )
  is_trivial = bool(TRIVIAL_NO_EXTRA_RE.search(session.instruction))
  if ENABLE_DOC_COVERAGE_AUDIT and not is_trivial:
    await rt.scan_workspace_docs()

  # Reserve a slice for independent auditing on non-trivial timed tasks.
  if ENABLE_VERIFIER and not is_trivial and total is not None and total > 900:
    worker_reserve = max(finish_margin, total * CHECK_SHARE)
  else:
    worker_reserve = finish_margin

  worker_system = prompts.WORKER_SYSTEM.format(
      workdir=session.workdir,
      minutes=int(total / 60) if total else "unlimited",
      eng_tools_doc=prompts.ENG_TOOLS_DOC if ENABLE_ENG_TOOLS else "",
      ledger_doc=prompts.LEDGER_DOC if ENABLE_LEDGER else "",
      mcp_doc=rt.mcp_doc,
  )
  worker = RoleAgent(
      runtime=rt,
      phase="worker",
      system_prompt=worker_system,
      read_only=False,
      initial_effort=EFFORT_EXPLORE if not is_trivial else EFFORT_SOLVE,
      target_effort=EFFORT_SOLVE,
      update_final=True,
      include_finish=ENABLE_PREMATURE_STOP_GUARD and not is_trivial,
      require_finish_guard=ENABLE_PREMATURE_STOP_GUARD and not is_trivial,
  )

  worker_max_turns = (
      MAX_WORKER_TURNS if (MAX_WORKER_TURNS > 0 and not is_trivial) else None
  )
  summary = await worker.run_prompt(
      session.instruction, reserve_sec=worker_reserve, max_turns=worker_max_turns
  )

  # Run independent fresh-context Principal Engineer audit on real tasks.
  should_verify = (
      ENABLE_VERIFIER
      and MAX_VERIFY_ROUNDS > 0
      and not is_trivial
      and worker.tool_call_count >= VERIFY_MIN_TOOL_CALLS
  )
  if should_verify:
    for r_idx in range(1, MAX_VERIFY_ROUNDS + 1):
      left = session.time_left()
      if left is not None and left < finish_margin + MIN_VERIFY_SEC:
        await session.log("verifier: skipped (insufficient remaining time)")
        break
      rt.metrics["verify_rounds"] = r_idx
      # Clear document cache so the auditor reads freshly written deliverables.
      rt.inspector._cache.clear()  # pylint: disable=protected-access
      auditor_system = prompts.AUDITOR_SYSTEM.format(
          workdir=session.workdir,
          mcp_auditor_note=(
              prompts.AUDITOR_MCP_NOTE if rt.mcp else ""
          ),
      )
      auditor = RoleAgent(
          runtime=rt,
          phase=f"auditor_{r_idx}",
          system_prompt=auditor_system,
          read_only=True,
          initial_effort=EFFORT_VERIFY,
          target_effort=EFFORT_VERIFY,
          update_final=False,
          include_finish=False,
          require_finish_guard=False,
      )
      ledger_block = rt.ledger.render_compact() if ENABLE_LEDGER else ""
      doc_cov_block = rt.render_doc_coverage()
      audit_prompt = (
          f"## Original Engineering Task\n{session.instruction}\n\n"
          + (f"{doc_cov_block}\n\n" if doc_cov_block else "")
          + (f"{ledger_block}\n\n" if ledger_block else "")
          + f"## Engineer's Delivery Summary (Round {r_idx})\n{summary}"
      )
      audit_reserve = (
          finish_margin
          if left is None
          else max(finish_margin, left * 0.45)
      )
      verdict = await auditor.run_prompt(
          audit_prompt,
          reserve_sec=audit_reserve,
          max_turns=MAX_AUDITOR_TURNS,
      )
      cleaned = verdict.strip("*_` .!\r\n\t").upper()
      rt.metrics["verdicts"].append(cleaned[:200])
      await session.log(f"auditor[{r_idx}] verdict: {verdict[:1000]}")
      if cleaned in ("", "PASS") or cleaned.startswith("PASS\n"):
        break
      left = session.time_left()
      if left is not None and left < finish_margin + MIN_VERIFY_SEC:
        break
      is_short_ctx_model = IS_GPT_OSS or any(
          m in MODEL.lower() for m in COMPACT_128K_MODELS
      )
      use_fresh_repair = ENABLE_FRESH_REPAIR and (
          is_short_ctx_model
          or worker.exited_on_empty
          or worker.current_prompt_tokens() > FRESH_REPAIR_TOKEN_THRESHOLD
      )
      repair_max_turns = MAX_REPAIR_TURNS if MAX_REPAIR_TURNS > 0 else None
      if use_fresh_repair:
        fix_prompt = (
            f"## Original Engineering Task\n{session.instruction}\n\n"
            + (f"{doc_cov_block}\n\n" if doc_cov_block else "")
            + (f"{ledger_block}\n\n" if ledger_block else "")
            + f"## Previous Delivery Summary (Round {r_idx})\n{summary}\n\n"
            + "## Independent Principal Engineer Audit Defects\n"
            f"{verdict}\n\n"
            "Existing workspace files and scripts are already on disk in"
            f" `{session.workdir}`. Fix every `[CRITICAL]` and `[MAJOR]`"
            " defect surgically, verify each fix with tools/code (e.g."
            " `inspect_document(..., mode='audit')`), and call `finish_task`"
            " with your updated summary."
        )
        repair_agent = RoleAgent(
            runtime=rt,
            phase=f"repair_{r_idx}",
            system_prompt=worker_system,
            read_only=False,
            initial_effort=EFFORT_SOLVE,
            target_effort=EFFORT_SOLVE,
            update_final=True,
            include_finish=ENABLE_PREMATURE_STOP_GUARD,
            require_finish_guard=ENABLE_PREMATURE_STOP_GUARD,
        )
        await session.log(
            f"repair[{r_idx}]: using fresh surgical context"
            f" (short_ctx={is_short_ctx_model}, prev_empty={worker.exited_on_empty},"
            f" prev_tokens={worker.current_prompt_tokens()})"
        )
        summary = (
            await repair_agent.run_prompt(
                fix_prompt,
                reserve_sec=finish_margin,
                max_turns=repair_max_turns,
            )
            or summary
        )
      else:
        fix_prompt = (
            f"An independent Principal Engineer peer-reviewed your deliverables"
            f" (Audit Round {r_idx}) and flagged these specific defects:\n\n"
            f"{verdict}\n\n"
            "Fix every `[CRITICAL]` and `[MAJOR]` issue surgically using"
            " `edit_file` where possible, verify each fix with code/tools,"
            " update the ledger if used, and call `finish_task` with your"
            " updated summary."
        )
        worker.phase = f"repair_{r_idx}"
        worker.current_effort = EFFORT_SOLVE
        await session.log(
            f"repair[{r_idx}]: reusing KV-cached worker context"
            f" (prev_tokens={worker.current_prompt_tokens()})"
        )
        summary = (
            await worker.run_prompt(
                fix_prompt,
                reserve_sec=finish_margin,
                max_turns=repair_max_turns,
            )
            or summary
        )

  elapsed = round(time.monotonic() - rt.metrics["started_at"], 1)
  unread_final = rt.unread_project_docs()
  metrics_summary = {
      "elapsed_sec": elapsed,
      "model": MODEL,
      "verify_rounds": rt.metrics["verify_rounds"],
      "compactions": rt.metrics["compactions"],
      "efficiency_nudges": rt.metrics["efficiency_nudges"],
      "finish_rejects": rt.metrics["finish_rejects"],
      "mcp_tools": len(rt.mcp),
      "doc_coverage": {
          "active_total": len(rt.project_docs),
          "active_read": len(rt.project_docs) - len(unread_final),
          "templates": len(rt.template_docs),
      },
      "phases": rt.metrics["phases"],
      "tool_calls": dict(rt.metrics["tool_calls"]),
  }
  await session.log(f"[METRICS] {json.dumps(metrics_summary, ensure_ascii=False)}")
  return summary or session.final_message


if __name__ == "__main__":
  taskbridge.run(solve)
