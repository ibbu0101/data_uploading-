"""Which AI the troubleshooter talks to: Anthropic (Claude), OpenAI (Codex / GPT) or Gemini.

The troubleshooter's loop (src/ai/agent.py) is the same for every provider. It keeps one
conversation in Claude's message shape and calls `model.respond(...)`; each provider class here
translates that conversation to its own official SDK and translates the answer back into the
same small shape (text and tool_use blocks, a stop reason, tokens used).

Keys are registered from the console (AI API Configuration) and kept in a file only this user
can read (`ai.providers_file`, under secrets/, 0600), or come from the usual environment
variables. They are never returned by the API, printed, logged or put in an error message.
"""

from __future__ import annotations

import json
import logging
import os
import re
import threading
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from types import SimpleNamespace
from typing import Any

from src.core.timeutil import utc_now

logger = logging.getLogger(__name__)

FALLBACK_BETA = "server-side-fallback-2026-07-01"


@dataclass(frozen=True)
class Provider:
    id: str
    label: str
    key_slot: str  # Providers with the same slot share one key (both OpenAI entries).
    key_label: str
    env_vars: tuple[str, ...]  # Read when no key was registered in the console.
    default_model: str
    sdk: str  # Python module of the official SDK.
    sdk_package: str  # What to pip install.
    key_help: str


PROVIDERS: dict[str, Provider] = {p.id: p for p in (
    Provider("anthropic", "Anthropic (Claude)", "anthropic", "Anthropic API key",
             ("ANTHROPIC_API_KEY",), "claude-opus-5-5", "anthropic", "anthropic",
             "console.anthropic.com → API keys"),
    Provider("openai_codex", "OpenAI (Codex / GPT)", "openai", "OpenAI API key",
             ("OPENAI_API_KEY",), "gpt-5-codex", "openai", "openai",
             "platform.openai.com → API keys"),
    Provider("chatgpt", "ChatGPT / OpenAI API", "openai", "OpenAI API key",
             ("OPENAI_API_KEY",), "gpt-5", "openai", "openai",
             "platform.openai.com → API keys"),
    Provider("gemini", "Google (Gemini)", "gemini", "Gemini API key",
             ("GEMINI_API_KEY", "GOOGLE_API_KEY"), "gemini-2.5-pro", "google.genai",
             "google-genai", "aistudio.google.com → Get API key"),
)}


class ProviderError(Exception):
    """A provider problem in plain words. The message never contains a key."""


# ---------------------------------------------------------------------- keys never leak

_KEY_SHAPES = re.compile(r"(sk-[A-Za-z0-9_\-*]{6,}|AIza[0-9A-Za-z_\-]{20,}|key=[^&\s]+)")


def scrub(text: str, *keys: str | None) -> str:
    """Remove keys, and anything shaped like one, from a message meant for people or logs."""
    for key in keys:
        if key and len(key) >= 4:
            text = text.replace(key, "[hidden]")
    return _KEY_SHAPES.sub("[hidden]", text)


# ---------------------------------------------------------------------- the registry

class ProviderRegistry:
    """Registered keys, the chosen model per provider and which provider is active."""

    def __init__(self, path: Path, default_provider: str = "anthropic",
                 default_models: dict[str, str] | None = None,
                 environ: dict[str, str] | None = None) -> None:
        self.path = path
        self._default = default_provider if default_provider in PROVIDERS else "anthropic"
        self._default_models = default_models or {}
        self._environ = os.environ if environ is None else environ
        self._lock = threading.RLock()

    # The file: {"active": id, "keys": {slot: {"key", "saved_at"}}, "models": {id: model}}
    def _load(self) -> dict:
        try:
            data = json.loads(self.path.read_text(encoding="utf-8"))
            return data if isinstance(data, dict) else {}
        except FileNotFoundError:
            return {}
        except (OSError, ValueError):
            logger.warning("The AI provider file %s cannot be read; using defaults", self.path)
            return {}

    def _save(self, data: dict) -> None:
        from src.peakai.pack import write_private_bytes

        write_private_bytes(self.path, json.dumps(data, indent=1).encode("utf-8"))

    @staticmethod
    def provider(provider_id: str) -> Provider:
        found = PROVIDERS.get(provider_id)
        if found is None:
            raise ProviderError(f"Unknown AI provider: {provider_id}. Choose one of: "
                                + ", ".join(PROVIDERS))
        return found

    def active_id(self) -> str:
        with self._lock:
            active = self._load().get("active")
        return active if active in PROVIDERS else self._default

    def model_for(self, provider_id: str) -> str:
        provider = self.provider(provider_id)
        with self._lock:
            chosen = (self._load().get("models") or {}).get(provider_id)
        return chosen or self._default_models.get(provider_id) or provider.default_model

    def key_for(self, provider_id: str) -> tuple[str | None, str]:
        """(key, where it came from: "saved" | "environment" | "none"). Never shown to anyone."""
        provider = self.provider(provider_id)
        with self._lock:
            saved = ((self._load().get("keys") or {}).get(provider.key_slot) or {}).get("key")
        if saved:
            return saved, "saved"
        for name in provider.env_vars:
            if self._environ.get(name):
                return self._environ[name], "environment"
        return None, "none"

    def register(self, provider_id: str, api_key: str | None = None,
                 model: str | None = None) -> None:
        """Save or replace a key and/or the model. An empty key leaves the saved key alone."""
        provider = self.provider(provider_id)
        api_key = (api_key or "").strip()
        model = (model or "").strip()
        if api_key and (len(api_key) < 8 or any(ch.isspace() for ch in api_key)):
            raise ProviderError("That does not look like an API key. Paste the whole key.")
        with self._lock:
            data = self._load()
            if api_key:
                data.setdefault("keys", {})[provider.key_slot] = {"key": api_key,
                                                                  "saved_at": utc_now()}
            if model:
                data.setdefault("models", {})[provider_id] = model
            self._save(data)
        logger.info("AI provider %s registered (key %s, model %s)", provider_id,
                    "replaced" if api_key else "unchanged", model or "unchanged")

    def clear_key(self, provider_id: str) -> None:
        provider = self.provider(provider_id)
        with self._lock:
            data = self._load()
            (data.get("keys") or {}).pop(provider.key_slot, None)
            self._save(data)
        logger.info("AI key for %s cleared", provider.key_slot)

    def activate(self, provider_id: str) -> None:
        self.provider(provider_id)
        if self.key_for(provider_id)[0] is None:
            raise ProviderError(f"Register an {self.provider(provider_id).key_label} first.")
        with self._lock:
            data = self._load()
            data["active"] = provider_id
            self._save(data)
        logger.info("AI provider switched to %s", provider_id)

    def describe(self) -> dict:
        """For the console. Says whether a key is there and where from; never the key."""
        with self._lock:
            keys = self._load().get("keys") or {}
        active = self.active_id()
        rows = []
        for provider in PROVIDERS.values():
            _, source = self.key_for(provider.id)
            rows.append({
                "id": provider.id, "label": provider.label, "key_label": provider.key_label,
                "key_slot": provider.key_slot, "key_source": source,
                "key_saved_at": (keys.get(provider.key_slot) or {}).get("saved_at")
                if source == "saved" else None,
                "env_vars": list(provider.env_vars), "key_help": provider.key_help,
                "model": self.model_for(provider.id), "default_model": provider.default_model,
                "sdk_installed": sdk_installed(provider), "sdk_package": provider.sdk_package,
                "shares_key_with": [p.id for p in PROVIDERS.values()
                                    if p.key_slot == provider.key_slot and p.id != provider.id],
                "active": provider.id == active,
            })
        return {"active": active, "providers": rows}

    # Building models
    def create(self, provider_id: str | None = None, api_key: str | None = None,
               model: str | None = None) -> ChatModel:
        provider = self.provider(provider_id or self.active_id())
        key = (api_key or "").strip() or self.key_for(provider.id)[0]
        if not key:
            raise ProviderError(f"No {provider.key_label} is registered. Open AI API "
                                f"Configuration and register one, or set "
                                f"{' or '.join(provider.env_vars)} for the station service.")
        return MODEL_CLASSES[provider.id](provider, key, (model or "").strip()
                                          or self.model_for(provider.id))

    def test(self, provider_id: str, api_key: str | None = None,
             model: str | None = None) -> dict:
        chat = self.create(provider_id, api_key, model)
        chat.check()
        return {"ok": True, "provider": chat.provider.id, "model": chat.model,
                "message": f"Connected to {chat.provider.label}; model {chat.model} is available."}


def sdk_installed(provider: Provider) -> bool:
    import importlib.util

    try:
        return importlib.util.find_spec(provider.sdk) is not None
    except (ImportError, ValueError):
        return False


def _import(provider: Provider) -> Any:
    import importlib

    try:
        return importlib.import_module(provider.sdk)
    except ImportError as exc:
        raise ProviderError(f"The {provider.label} SDK is not installed on this station. Run: "
                            f"pip install {provider.sdk_package}") from exc


# ---------------------------------------------------------------------- one reply, any provider

@dataclass
class Reply:
    content: list[Any]  # Blocks with .type "text" (.text) or "tool_use" (.id, .name, .input).
    stop_reason: str  # end_turn | tool_use | max_tokens | refusal | pause_turn
    tokens: int
    message: dict  # The assistant message to append to the conversation as it is.


def _get(block: Any, name: str, default: Any = None) -> Any:
    return block.get(name, default) if isinstance(block, dict) else getattr(block, name, default)


def _blocks(content: Any) -> list[Any]:
    return [{"type": "text", "text": content}] if isinstance(content, str) else list(content)


def _text_block(text: str) -> SimpleNamespace:
    return SimpleNamespace(type="text", text=text)


def _tool_block(call_id: str, name: str, args: Any) -> SimpleNamespace:
    return SimpleNamespace(type="tool_use", id=call_id, name=name,
                           input=args if isinstance(args, dict) else {})


class ChatModel:
    """One provider and model, with its key. Subclasses use that provider's official SDK."""

    def __init__(self, provider: Provider, api_key: str, model: str,
                 client: Any = None) -> None:
        self.provider = provider
        self.model = model
        self._key = api_key
        self._client = client

    def __repr__(self) -> str:  # Never the key.
        return f"{type(self).__name__}({self.provider.id}, {self.model})"

    @property
    def client(self) -> Any:
        if self._client is None:
            try:
                self._client = self._make_client(_import(self.provider))
            except ProviderError:
                raise
            except Exception as exc:  # noqa: BLE001 - shown in plain words
                raise ProviderError(self.describe_error(exc)) from exc
        return self._client

    def _make_client(self, sdk: Any) -> Any:
        raise NotImplementedError

    def respond(self, system: str, tools: list[dict], messages: list[dict],
                max_tokens: int, effort: str) -> Reply:
        raise NotImplementedError

    def check(self) -> None:
        """Key valid and model available, without spending tokens. Raises ProviderError."""
        try:
            self._check()
        except ProviderError:
            raise
        except Exception as exc:  # noqa: BLE001
            raise ProviderError(self.describe_error(exc)) from exc

    def _check(self) -> None:
        raise NotImplementedError

    def describe_error(self, exc: Exception) -> str:
        """Plain words for the operator. Never contains the key."""
        return scrub(_generic_error(self.provider, exc), self._key)


def _generic_error(provider: Provider, exc: Exception) -> str:
    status = getattr(exc, "status_code", None) or getattr(exc, "code", None)
    name = type(exc).__name__
    text = str(exc)
    if isinstance(exc, TypeError) and "authentication method" in text:
        status = 401
    if status in (401,) or "Authentication" in name or "API key not valid" in text \
            or "API_KEY_INVALID" in text:
        return (f"The {provider.key_label} is missing or not valid. Register a new one in AI "
                f"API Configuration (or set {provider.env_vars[0]} for the station service), "
                "then try again.")
    if status == 403 or "PermissionDenied" in name:
        return f"This {provider.key_label} is not allowed to use that model or service."
    if status == 404 or "NotFound" in name:
        return ("That model is not available with this key. Choose another model in AI API "
                "Configuration (Test Connection checks it).")
    if status == 429 or "RateLimit" in name or "RESOURCE_EXHAUSTED" in text:
        return (f"{provider.label} is busy or this key's quota is used up (rate limit). Try "
                "again in a minute, or check the account's billing.")
    if "Connection" in name or "Timeout" in name or "ConnectError" in name:
        return f"Cannot reach {provider.label}. Check the internet connection."
    if isinstance(status, int) and status >= 500:
        return f"{provider.label} had an error ({status}). Try again later."
    if isinstance(status, int):
        return f"{provider.label} refused the request ({status}): {text[:300]}"
    return f"The AI service failed ({provider.label}): {name}: {text[:300]}"


# ---------------------------------------------------------------------- Anthropic (Claude)

class AnthropicModel(ChatModel):
    """The station's original integration, unchanged: Messages API with tools and effort."""

    def _make_client(self, sdk: Any) -> Any:
        return sdk.Anthropic(api_key=self._key)

    def respond(self, system, tools, messages, max_tokens, effort) -> Reply:
        response = self.client.beta.messages.create(
            model=self.model,
            max_tokens=max_tokens,
            system=[{"type": "text", "text": system, "cache_control": {"type": "ephemeral"}}],
            tools=tools,
            messages=messages,
            output_config={"effort": effort},
            betas=[FALLBACK_BETA],
            fallbacks="default",
        )
        usage = getattr(response, "usage", None)
        tokens = sum(getattr(usage, name, 0) or 0 for name in (
            "input_tokens", "output_tokens", "cache_read_input_tokens",
            "cache_creation_input_tokens")) if usage is not None else 0
        # The full content goes back unchanged, thinking blocks included.
        return Reply(list(response.content), response.stop_reason or "end_turn", tokens,
                     {"role": "assistant", "content": response.content})

    def _check(self) -> None:
        self.client.models.retrieve(self.model)


# ---------------------------------------------------------------------- OpenAI (Codex / GPT)

_OPENAI_EFFORT = {"low": "low", "medium": "medium", "high": "high", "xhigh": "high",
                  "max": "high"}


class OpenAIModel(ChatModel):
    """OpenAI's Responses API (the one Codex models need), with function tools."""

    def _make_client(self, sdk: Any) -> Any:
        return sdk.OpenAI(api_key=self._key)

    @staticmethod
    def to_input(messages: list[dict]) -> list[dict]:
        """Rebuilt from plain text and calls each time (stateless; works for every model)."""
        items: list[dict] = []
        for message in messages:
            role, texts = message["role"], []
            for block in _blocks(message["content"]):
                kind = _get(block, "type")
                if kind == "text" and _get(block, "text"):
                    texts.append(_get(block, "text"))
                    continue
                if kind not in ("tool_use", "tool_result"):
                    continue
                _flush_text(items, role, texts)
                if kind == "tool_use":
                    items.append({"type": "function_call", "call_id": _get(block, "id"),
                                  "name": _get(block, "name"),
                                  "arguments": json.dumps(_get(block, "input") or {})})
                else:
                    output = str(_get(block, "content"))
                    if _get(block, "is_error"):
                        output = f"ERROR: {output}"
                    items.append({"type": "function_call_output",
                                  "call_id": _get(block, "tool_use_id"), "output": output})
            _flush_text(items, role, texts)
        return items

    @staticmethod
    def to_tools(tools: list[dict]) -> list[dict]:
        return [{"type": "function", "name": tool["name"], "description": tool["description"],
                 "parameters": tool["input_schema"], "strict": False} for tool in tools]

    def respond(self, system, tools, messages, max_tokens, effort) -> Reply:
        request: dict[str, Any] = {
            "model": self.model, "instructions": system, "input": self.to_input(messages),
            "tools": self.to_tools(tools), "max_output_tokens": max_tokens,
        }
        if effort in _OPENAI_EFFORT and _reasoning_model(self.model):
            request["reasoning"] = {"effort": _OPENAI_EFFORT[effort]}
        response = self.client.responses.create(**request)
        content: list[Any] = []
        refused = False
        for item in response.output or []:
            kind = _get(item, "type")
            if kind == "function_call":
                try:
                    args = json.loads(_get(item, "arguments") or "{}")
                except ValueError:
                    args = {}
                content.append(_tool_block(_get(item, "call_id"), _get(item, "name"), args))
            elif kind == "message":
                for part in _get(item, "content") or []:
                    if _get(part, "type") == "output_text" and _get(part, "text"):
                        content.append(_text_block(_get(part, "text")))
                    elif _get(part, "type") == "refusal":
                        refused = True
        if any(block.type == "tool_use" for block in content):
            stop = "tool_use"
        elif refused:
            stop = "refusal"
        elif _get(response, "status") == "incomplete" and _get(
                _get(response, "incomplete_details"), "reason") == "max_output_tokens":
            stop = "max_tokens"
        else:
            stop = "end_turn"
        usage = _get(response, "usage")
        tokens = (_get(usage, "input_tokens", 0) or 0) + (_get(usage, "output_tokens", 0) or 0)
        return Reply(content, stop, tokens, {"role": "assistant", "content": content})

    def _check(self) -> None:
        self.client.models.retrieve(self.model)


def _flush_text(items: list[dict], role: str, texts: list[str]) -> None:
    if texts:
        items.append({"role": role, "content": "\n\n".join(texts)})
        texts.clear()


def _reasoning_model(model: str) -> bool:
    return bool(re.match(r"^(o\d|gpt-5|codex)", model))


# ---------------------------------------------------------------------- Google (Gemini)

class GeminiModel(ChatModel):
    """Google's Gen AI SDK (google-genai) with function declarations; no automatic calling."""

    def _make_client(self, sdk: Any) -> Any:
        return sdk.Client(api_key=self._key)

    @staticmethod
    def call_id(name: str, native_id: str | None, index: int) -> str:
        return f"{name}|{native_id or ''}|{index}"

    @staticmethod
    def parse_id(call_id: str) -> tuple[str, str | None]:
        name, _, rest = (call_id or "").partition("|")
        native = rest.partition("|")[0]
        return name, native or None

    def to_contents(self, messages: list[dict], types: Any) -> list[Any]:
        contents = []
        for message in messages:
            if message["role"] == "assistant" and "_gemini" in message:
                contents.append(message["_gemini"])  # Keeps Gemini's thought signatures.
                continue
            parts = []
            for block in _blocks(message["content"]):
                kind = _get(block, "type")
                if kind == "text" and _get(block, "text"):
                    parts.append(types.Part(text=_get(block, "text")))
                elif kind == "tool_result":
                    name, native = self.parse_id(_get(block, "tool_use_id"))
                    key = "error" if _get(block, "is_error") else "result"
                    parts.append(types.Part(function_response=types.FunctionResponse(
                        id=native, name=name, response={key: str(_get(block, "content"))})))
                elif kind == "tool_use":
                    parts.append(types.Part(function_call=types.FunctionCall(
                        name=_get(block, "name"), args=_get(block, "input") or {})))
            if parts:
                role = "model" if message["role"] == "assistant" else "user"
                contents.append(types.Content(role=role, parts=parts))
        return contents

    def respond(self, system, tools, messages, max_tokens, effort) -> Reply:
        from google.genai import types

        config = types.GenerateContentConfig(
            system_instruction=system,
            max_output_tokens=max_tokens,
            tools=[types.Tool(function_declarations=[
                types.FunctionDeclaration(name=tool["name"], description=tool["description"],
                                          parameters_json_schema=tool["input_schema"])
                for tool in tools])],
            automatic_function_calling=types.AutomaticFunctionCallingConfig(disable=True),
        )
        response = self.client.models.generate_content(
            model=self.model, contents=self.to_contents(messages, types), config=config)
        candidate = (response.candidates or [None])[0]
        native = getattr(candidate, "content", None) or types.Content(role="model", parts=[])
        content: list[Any] = []
        for index, part in enumerate(native.parts or []):
            if getattr(part, "thought", False):
                continue
            call = getattr(part, "function_call", None)
            if call is not None:
                content.append(_tool_block(self.call_id(call.name, getattr(call, "id", None),
                                                        index), call.name, dict(call.args or {})))
            elif getattr(part, "text", None):
                content.append(_text_block(part.text))
        finish = str(getattr(getattr(candidate, "finish_reason", None), "name", "") or
                     getattr(candidate, "finish_reason", "") or "")
        if any(block.type == "tool_use" for block in content):
            stop = "tool_use"
        elif "MAX_TOKENS" in finish:
            stop = "max_tokens"
        elif candidate is None or any(word in finish for word in (
                "SAFETY", "PROHIBITED", "BLOCKLIST", "RECITATION", "SPII")):
            stop = "refusal"
        else:
            stop = "end_turn"
        usage = getattr(response, "usage_metadata", None)
        tokens = sum(getattr(usage, name, 0) or 0 for name in (
            "prompt_token_count", "candidates_token_count", "thoughts_token_count"))
        return Reply(content, stop, tokens,
                     {"role": "assistant", "content": content, "_gemini": native})

    def _check(self) -> None:
        self.client.models.get(model=self.model)


MODEL_CLASSES: dict[str, Callable[..., ChatModel]] = {
    "anthropic": AnthropicModel, "openai_codex": OpenAIModel, "chatgpt": OpenAIModel,
    "gemini": GeminiModel,
}
