from __future__ import annotations

import copy
import logging
import re
import time
from collections.abc import Collection, Iterable, Mapping
from functools import lru_cache

from app.core.anthropic.model_registry import get_anthropic_model_registry
from app.core.anthropic.pricing import DEFAULT_PRICING_MODELS as ANTHROPIC_PRICING_MODELS
from app.core.openai.model_registry import get_model_registry
from app.core.providers.gemini_models import get_gemini_model_registry
from app.core.types import JsonValue
from app.core.usage.pricing import DEFAULT_PRICING_MODELS

UNKNOWN = "unknown"
ROLES = frozenset({"assistant", "developer", "function", "system", "tool", "user"})
TOOL_TYPES = frozenset(
    {
        "apply_patch",
        "code_interpreter",
        "computer",
        "computer_use_preview",
        "custom",
        "file_search",
        "function",
        "image_generation",
        "local_shell",
        "mcp",
        "namespace",
        "shell",
        "tool_search",
        "web_search",
        "web_search_preview",
    }
)
CLIENTS = frozenset(
    {
        "AsyncOpenAI",
        "Bun",
        "Go-http-client",
        "OpenAI",
        "axios",
        "claude-cli",
        "codex-tui",
        "codex_cli_rs",
        "codex_exec",
        "codex_vscode",
        "curl",
        "node",
        "opencode",
        "python-httpx",
        "python-requests",
        "undici",
    }
)
FIELDS = frozenset(
    {
        "arguments",
        "audio",
        "background",
        "call_id",
        "client_metadata",
        "content",
        "conversation",
        "description",
        "effort",
        "file_id",
        "format",
        "frequency_penalty",
        "function",
        "id",
        "image_url",
        "include",
        "include_obfuscation",
        "include_usage",
        "input",
        "instructions",
        "json_schema",
        "logit_bias",
        "logprobs",
        "max_completion_tokens",
        "max_output_tokens",
        "max_tokens",
        "messages",
        "metadata",
        "modalities",
        "model",
        "n",
        "name",
        "output",
        "parallel_tool_calls",
        "parameters",
        "presence_penalty",
        "previous_response_id",
        "prompt",
        "prompt_cache_key",
        "prompt_cache_retention",
        "reasoning",
        "reasoning_effort",
        "response_format",
        "role",
        "safety_identifier",
        "schema",
        "seed",
        "service_tier",
        "size",
        "stop",
        "store",
        "stream",
        "stream_options",
        "strict",
        "summary",
        "temperature",
        "text",
        "tool_call_id",
        "tool_calls",
        "tool_choice",
        "tools",
        "top_logprobs",
        "top_p",
        "truncation",
        "type",
        "user",
        "verbosity",
    }
)
INCLUDES = frozenset(
    {
        "code_interpreter_call.outputs",
        "computer_call_output.output.image_url",
        "file_search_call.results",
        "message.input_image.image_url",
        "message.output_text.logprobs",
        "reasoning.encrypted_content",
        "web_search_call.action.sources",
        "web_search_call.results",
    }
)
_MODEL_NAMES = frozenset({"model", "normalized_model", "requested_alias", "requested_model", "response_model"})
_TEXT_NAMES = frozenset({"error", "message", "selection_error_message"})
_PLACEHOLDER = re.compile(r"(?:(?<!\w)(\w+)(?:=|:? )['\"]?)?%[-+ #0-9.]*[a-zA-Z]")
_MODEL_VENDORS = frozenset({"anthropic", "deepseek", "google", "models", "moonshotai", "openai", "z-ai"})
_MODEL_FAMILY = re.compile(r"abliterated|claude|codex|deepseek|gemini|glm|gpt|kimi|[ko]\d")
_WHOLE_MODELS = frozenset({"deepseek-flash-floor", "gpt-4o-transcribe", "gpt-4o-mini-transcribe", "kimi-for-coding"})
_ADDRESS_LOGGERS = ("httpx", "uvicorn")
_MAX_LISTED = 12
_MAX_MODEL_CHARS = 80
_MODEL_BREAK = re.compile(r"[-._/:\[\]]")
_MODEL_NUMBER = re.compile(r"[a-z]?\d{1,2}[a-z]?|\d{3}b|0\d{3}|1\d{3}|20\d\d|20\d{6}")
_MODEL_WORDS = frozenset(
    {
        "abliteration",
        "deepseek",
        "fable",
        "fast",
        "flash",
        "glm",
        "haiku",
        "helium",
        "high",
        "image",
        "kimi",
        "latest",
        "low",
        "max",
        "medium",
        "mini",
        "minimal",
        "nano",
        "none",
        "opus",
        "preview",
        "pro",
        "sonnet",
        "thinking",
        "turbo",
        "xhigh",
    }
)


def known_word(value: object, known: Collection[str]) -> str:
    return value if isinstance(value, str) and value in known else UNKNOWN


def known_words(values: Iterable[object], known: Collection[str]) -> str:
    words = sorted({known_word(value, known) for value in values})
    return ",".join(words[:_MAX_LISTED]) or "-"


def known_path(path: str | None) -> str:
    parts = [part for part in re.split(r"[.\[\]]+", path or "") if part][:_MAX_LISTED]
    return ".".join(part if part.isdecimal() and len(part) < 7 else known_word(part, FIELDS) for part in parts) or "-"


@lru_cache(maxsize=1)
def _registry_words(_minute: int) -> frozenset[str]:
    models = {
        *get_model_registry().get_models_with_fallback(),
        *get_anthropic_model_registry().get_models_with_fallback(),
        *get_gemini_model_registry().model_ids(),
        *DEFAULT_PRICING_MODELS,
        *ANTHROPIC_PRICING_MODELS,
    }
    return _MODEL_WORDS.union(*(_MODEL_BREAK.split(model.lower()) for model in models))


@lru_cache(maxsize=4096)
def _is_known_model(name: str, minute: int) -> bool:
    lowered = name.lower()
    vendor, slash, rest = lowered.partition("/")
    if slash and vendor in _MODEL_VENDORS:
        lowered = rest
    if lowered in _WHOLE_MODELS:
        return True
    parts = [part for part in _MODEL_BREAK.split(lowered) if part]
    if not parts or not _MODEL_FAMILY.fullmatch(parts[0]):
        return False
    words = _registry_words(minute)
    return all(part in words or _MODEL_NUMBER.fullmatch(part) for part in parts)


def known_model(name: str | None) -> str:
    if not name or len(name) > _MAX_MODEL_CHARS:
        return UNKNOWN
    return name if _is_known_model(name, int(time.monotonic()) // 60) else UNKNOWN


@lru_cache(maxsize=1024)
def _model_places(template: str) -> tuple[tuple[int, ...], tuple[int, ...]]:
    names = [match.group(1) or "" for match in _PLACEHOLDER.finditer(template.replace("%%", ""))]
    models = tuple(index for index, name in enumerate(names) if name in _MODEL_NAMES)
    texts = tuple(index for index, name in enumerate(names) if name in _TEXT_NAMES) if models else ()
    return models, texts


def _without_query(arg: object) -> object:
    if isinstance(arg, (int, float, type(None))):
        return arg
    text = str(arg)
    path, mark, _ = text.partition("?")
    return path if mark else arg


class KnownWordsFilter(logging.Filter):
    def filter(self, record: logging.LogRecord) -> bool | logging.LogRecord:
        try:
            return self._with_known_words(record)
        except Exception:
            withheld = copy.copy(record)
            withheld.msg, withheld.args = "A log line was withheld", None
            return withheld

    def _with_known_words(self, record: logging.LogRecord) -> bool | logging.LogRecord:
        if record.name == "asyncio" and record.levelno >= logging.ERROR:
            first_line = copy.copy(record)
            first_line.msg, first_line.args = record.getMessage().partition("\n")[0], None
            return first_line
        if record.name.startswith(_ADDRESS_LOGGERS) and isinstance(record.args, tuple):
            shortened = copy.copy(record)
            shortened.args = tuple(_without_query(arg) for arg in record.args)
            return shortened
        if (
            not record.args
            or not isinstance(record.args, tuple)
            or not isinstance(record.msg, str)
            or "model" not in record.msg
        ):
            return True
        models, texts = _model_places(record.msg)
        args = list(record.args)
        renamed = [
            (index, str(args[index]))
            for index in models
            if index < len(args) and args[index] not in (None, "", "-") and known_model(str(args[index])) == UNKNOWN
        ]
        if not renamed:
            return True
        for index in (place for place in texts if place < len(args)):
            for _, name in renamed:
                args[index] = str(args[index]).replace(name, UNKNOWN)
        for index, _ in renamed:
            args[index] = UNKNOWN
        cleaned = copy.copy(record)
        cleaned.args = tuple(args)
        return cleaned


def payload_shape(payload: Mapping[str, JsonValue] | None) -> str:
    if payload is None:
        return "-"
    include = payload.get("include")
    items = payload.get("input")
    messages = items if isinstance(items, list) else payload.get("messages")
    turns = [item for item in messages if isinstance(item, dict)] if isinstance(messages, list) else []
    tools = payload.get("tools")
    tool_types = [tool.get("type") for tool in tools if isinstance(tool, dict)] if isinstance(tools, list) else []
    model = payload.get("model")
    return (
        f"model={known_model(model if isinstance(model, str) else None)} keys={known_words(payload, FIELDS)} "
        f"include={known_words(include, INCLUDES) if isinstance(include, list) else '-'} "
        f"roles={known_words([turn['role'] for turn in turns if 'role' in turn], ROLES)} "
        f"tools={known_words(tool_types, TOOL_TYPES)} "
        f"input={type(items).__name__}/{len(items) if isinstance(items, list) else '-'}"
    )
