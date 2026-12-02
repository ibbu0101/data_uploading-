"""AI API Configuration: provider keys, switching provider, and each provider's translation."""

from __future__ import annotations

import json
import os
import sys
import threading
import time
from types import SimpleNamespace

import pytest
from fastapi.testclient import TestClient

from src.ai.agent import AiTroubleshooter
from src.ai.providers import (
    PROVIDERS,
    GeminiModel,
    OpenAIModel,
    ProviderError,
    ProviderRegistry,
    scrub,
)
from src.ai.tools import TOOL_DEFINITIONS, Toolbox
from src.api.app import ApiServices, create_app
from src.database.ai_repository import AiAuditRepository
from tests.unit.test_ai import FakeRunner
from tests.unit.test_station import METADATA, StationHarness

OPENAI_KEY = "sk-proj-TESTKEY1234567890abcdef"
GEMINI_KEY = "AIzaTESTKEY1234567890abcdefgh"


def registry(tmp_path, environ=None) -> ProviderRegistry:
    return ProviderRegistry(tmp_path / "secrets" / "ai_providers.json", "anthropic",
                            {"anthropic": "claude-opus-5-5"}, environ or {})


# ------------------------------------------------------------------ keys and the registry

def test_keys_are_saved_privately_and_never_described(tmp_path):
    reg = registry(tmp_path)
    reg.register("gemini", GEMINI_KEY, "gemini-2.5-flash")
    described = json.dumps(reg.describe())
    assert GEMINI_KEY not in described
    row = next(r for r in reg.describe()["providers"] if r["id"] == "gemini")
    assert row["key_source"] == "saved" and row["model"] == "gemini-2.5-flash"
    assert reg.key_for("gemini") == (GEMINI_KEY, "saved")
    if sys.platform != "win32":
        assert oct(os.stat(reg.path).st_mode & 0o777) == "0o600"


def test_both_openai_entries_share_one_key_and_environment_is_a_fallback(tmp_path):
    reg = registry(tmp_path, {"OPENAI_API_KEY": "sk-from-environment-123"})
    assert reg.key_for("chatgpt") == ("sk-from-environment-123", "environment")
    reg.register("openai_codex", OPENAI_KEY)
    assert reg.key_for("chatgpt") == (OPENAI_KEY, "saved")
    assert reg.key_for("anthropic") == (None, "none")
    reg.clear_key("chatgpt")
    assert reg.key_for("openai_codex") == ("sk-from-environment-123", "environment")


def test_activate_needs_a_key_and_empty_key_keeps_the_saved_one(tmp_path):
    reg = registry(tmp_path)
    with pytest.raises(ProviderError, match="Register"):
        reg.activate("gemini")
    reg.register("gemini", GEMINI_KEY)
    reg.register("gemini", "", "gemini-2.5-pro")  # Model only: the key stays.
    assert reg.key_for("gemini")[0] == GEMINI_KEY
    reg.activate("gemini")
    assert reg.active_id() == "gemini"
    model = reg.create()
    assert isinstance(model, GeminiModel) and model.model == "gemini-2.5-pro"
    assert GEMINI_KEY not in repr(model)
    with pytest.raises(ProviderError, match="Unknown AI provider"):
        reg.activate("mistral")
    with pytest.raises(ProviderError, match="does not look like"):
        reg.register("gemini", "short")


def test_create_without_a_key_explains_what_to_do(tmp_path):
    with pytest.raises(ProviderError, match="OPENAI_API_KEY"):
        registry(tmp_path).create("chatgpt")


def test_errors_never_show_the_key():
    leaked = Exception(f"Incorrect API key provided: {OPENAI_KEY}. url?key={GEMINI_KEY}")
    model = OpenAIModel(PROVIDERS["chatgpt"], OPENAI_KEY, "gpt-5")
    message = model.describe_error(leaked)
    assert OPENAI_KEY not in message and GEMINI_KEY not in message
    assert "sk-proj" not in scrub("token sk-proj-abcdefgh123 here")

    class AuthenticationError(Exception):
        status_code = 401

    assert "OPENAI_API_KEY" in model.describe_error(AuthenticationError("bad"))

    class RateLimitError(Exception):
        status_code = 429

    assert "rate limit" in model.describe_error(RateLimitError("slow down"))

    class NotFoundError(Exception):
        status_code = 404

    assert "model is not available" in model.describe_error(NotFoundError("no such model"))


# ------------------------------------------------------------------ OpenAI translation

class FakeOpenAI:
    def __init__(self, *outputs):
        self.outputs = list(outputs)
        self.requests = []
        self.responses = SimpleNamespace(create=self.create)
        self.models = SimpleNamespace(retrieve=lambda model: SimpleNamespace(id=model))

    def create(self, **kwargs):
        self.requests.append(kwargs)
        return self.outputs.pop(0)


def openai_reply(*items, status="completed"):
    return SimpleNamespace(output=list(items), status=status, incomplete_details=None,
                           usage=SimpleNamespace(input_tokens=50, output_tokens=5))


def test_openai_tool_call_round_trip():
    call = SimpleNamespace(type="function_call", call_id="call_1", name="get_station_state",
                           arguments="{}")
    fake = FakeOpenAI(openai_reply(call))
    model = OpenAIModel(PROVIDERS["openai_codex"], OPENAI_KEY, "gpt-5-codex", client=fake)
    reply = model.respond("system", TOOL_DEFINITIONS, [{"role": "user", "content": "hi"}],
                          1000, "max")
    assert reply.stop_reason == "tool_use" and reply.tokens == 55
    assert reply.content[0].name == "get_station_state" and reply.content[0].id == "call_1"
    request = fake.requests[0]
    assert request["model"] == "gpt-5-codex" and request["instructions"] == "system"
    assert request["reasoning"] == {"effort": "high"}
    assert request["tools"][0]["type"] == "function"
    assert request["tools"][0]["parameters"] == TOOL_DEFINITIONS[0]["input_schema"]

    history = [{"role": "user", "content": "hi"}, reply.message,
               {"role": "user", "content": [{"type": "tool_result", "tool_use_id": "call_1",
                                             "content": "all good", "is_error": False}]}]
    assert OpenAIModel.to_input(history) == [
        {"role": "user", "content": "hi"},
        {"type": "function_call", "call_id": "call_1", "name": "get_station_state",
         "arguments": "{}"},
        {"type": "function_call_output", "call_id": "call_1", "output": "all good"},
    ]


def test_openai_text_refusal_and_length():
    text = SimpleNamespace(type="message", content=[SimpleNamespace(type="output_text",
                                                                    text="Done.")])
    refusal = SimpleNamespace(type="message", content=[SimpleNamespace(type="refusal",
                                                                       refusal="no")])
    cut = openai_reply(text, status="incomplete")
    cut.incomplete_details = SimpleNamespace(reason="max_output_tokens")
    fake = FakeOpenAI(openai_reply(text), openai_reply(refusal), cut)
    model = OpenAIModel(PROVIDERS["chatgpt"], OPENAI_KEY, "gpt-4.1", client=fake)
    first = model.respond("s", [], [{"role": "user", "content": "q"}], 100, "high")
    assert first.stop_reason == "end_turn" and first.content[0].text == "Done."
    assert "reasoning" not in fake.requests[0]  # Not a reasoning model.
    assert model.respond("s", [], [], 100, "high").stop_reason == "refusal"
    assert model.respond("s", [], [], 100, "high").stop_reason == "max_tokens"


# ------------------------------------------------------------------ Gemini translation

class FakeGemini:
    def __init__(self, *responses):
        self.responses = list(responses)
        self.requests = []
        self.models = SimpleNamespace(generate_content=self.generate,
                                      get=lambda model: SimpleNamespace(name=model))

    def generate(self, **kwargs):
        self.requests.append(kwargs)
        return self.responses.pop(0)


def gemini_reply(*parts, finish="STOP"):
    from google.genai import types

    content = types.Content(role="model", parts=list(parts))
    return SimpleNamespace(
        candidates=[SimpleNamespace(content=content, finish_reason=SimpleNamespace(name=finish))],
        usage_metadata=SimpleNamespace(prompt_token_count=40, candidates_token_count=6,
                                       thoughts_token_count=4))


def test_gemini_tool_call_round_trip():
    from google.genai import types

    call = types.Part(function_call=types.FunctionCall(name="get_card", args={"card_id": "A"}))
    fake = FakeGemini(gemini_reply(call))
    model = GeminiModel(PROVIDERS["gemini"], GEMINI_KEY, "gemini-2.5-pro", client=fake)
    reply = model.respond("system", TOOL_DEFINITIONS, [{"role": "user", "content": "hi"}],
                          1000, "high")
    assert reply.stop_reason == "tool_use" and reply.tokens == 50
    block = reply.content[0]
    assert block.name == "get_card" and block.input == {"card_id": "A"}
    config = fake.requests[0]["config"]
    assert config.system_instruction == "system"
    names = [d.name for d in config.tools[0].function_declarations]
    assert names == [tool["name"] for tool in TOOL_DEFINITIONS]

    history = [{"role": "user", "content": "hi"}, reply.message,
               {"role": "user", "content": [{"type": "tool_result", "tool_use_id": block.id,
                                             "content": "card A ok", "is_error": False}]}]
    contents = model.to_contents(history, types)
    assert contents[1] is reply.message["_gemini"]  # Thought signatures kept as sent.
    answer = contents[2].parts[0].function_response
    assert answer.name == "get_card" and answer.response == {"result": "card A ok"}


def test_gemini_blocked_answer_is_a_refusal():
    fake = FakeGemini(gemini_reply(finish="SAFETY"))
    model = GeminiModel(PROVIDERS["gemini"], GEMINI_KEY, "gemini-2.5-pro", client=fake)
    assert model.respond("s", [], [{"role": "user", "content": "q"}], 10, "high").stop_reason \
        == "refusal"


# ------------------------------------------------------------------ the troubleshooter switches

@pytest.fixture
def harness(tmp_path):
    h = StationHarness(tmp_path)
    h.station.open_session({**METADATA, "operator_name": "Asha Rao"})
    yield h
    h.close()


def wait_status(ai, session_id, *statuses, timeout=30):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        view = ai.get(session_id)
        if view["status"] in statuses:
            return view
        time.sleep(0.02)
    raise AssertionError(f"status stayed {ai.get(session_id)['status']}")


def test_troubleshooter_talks_to_the_selected_provider(harness, monkeypatch):
    from google.genai import types

    reg = ProviderRegistry(harness.settings.resolve(harness.settings.ai.providers_file),
                           "anthropic", {"anthropic": "claude-opus-5-5"}, {})
    reg.register("gemini", GEMINI_KEY, "gemini-2.5-pro")
    reg.activate("gemini")
    fake = FakeGemini(
        gemini_reply(types.Part(function_call=types.FunctionCall(name="get_station_state",
                                                                 args={}))),
        gemini_reply(types.Part(text="Everything is uploading.")))
    made = []

    def make_client(self, sdk):
        made.append((self.provider.id, self._key))
        return fake

    monkeypatch.setattr(GeminiModel, "_make_client", make_client)
    ai = AiTroubleshooter(harness.settings, harness.station, AiAuditRepository(harness.db),
                          toolbox=Toolbox(harness.station, harness.settings, FakeRunner()),
                          providers=reg)
    assert ai.info()["provider"] == "gemini" and ai.info()["model"] == "gemini-2.5-pro"
    session_id = ai.start(question="Is it uploading?")
    view = wait_status(ai, session_id, "idle", "failed")
    assert view["error"] is None, view["error"]
    assert view["provider"] == "gemini" and view["model"] == "gemini-2.5-pro"
    assert made == [("gemini", GEMINI_KEY)] and len(fake.requests) == 2
    kinds = [entry["kind"] for entry in view["transcript"]]
    assert "tool_call" in kinds and view["transcript"][-1]["text"] == "Everything is uploading."
    assert GEMINI_KEY not in json.dumps(view)


def test_missing_key_fails_the_session_plainly(harness):
    reg = ProviderRegistry(harness.settings.resolve("data/k.json"), "chatgpt", {}, {})
    ai = AiTroubleshooter(harness.settings, harness.station, AiAuditRepository(harness.db),
                          providers=reg)
    view = wait_status(ai, ai.start(question="q"), "failed")
    assert "OpenAI API key" in view["error"] and "OPENAI_API_KEY" in view["error"]


# ------------------------------------------------------------------ the API

def test_api_registers_tests_activates_and_clears_without_returning_keys(harness, monkeypatch):
    reg = ProviderRegistry(harness.settings.resolve(harness.settings.ai.providers_file),
                           "anthropic", {"anthropic": "claude-opus-5-5"}, {})
    ai = AiTroubleshooter(harness.settings, harness.station, AiAuditRepository(harness.db),
                          providers=reg)
    checked = []
    lock = threading.Lock()

    def check(self):
        with lock:
            checked.append((self.provider.id, self._key, self.model))
        if self._key == "sk-wrong-key-000":
            raise ProviderError("The OpenAI API key is missing or not valid.")

    monkeypatch.setattr(OpenAIModel, "check", check)
    headers = {"Authorization": "Bearer t"}
    with TestClient(create_app(ApiServices(harness.station, "t", ai=ai)),
                    base_url="http://127.0.0.1") as client:
        listed = client.get("/api/v1/ai/providers", headers=headers).json()
        assert listed["active"] == "anthropic" and len(listed["providers"]) == 4

        bad = client.post("/api/v1/ai/providers/chatgpt/test", headers=headers,
                          json={"api_key": "sk-wrong-key-000"}).json()
        assert bad["ok"] is False and "not valid" in bad["message"]
        good = client.post("/api/v1/ai/providers/chatgpt/test", headers=headers,
                           json={"api_key": OPENAI_KEY, "model": "gpt-5"}).json()
        assert good["ok"] is True and checked[-1] == ("chatgpt", OPENAI_KEY, "gpt-5")

        assert client.post("/api/v1/ai/providers/active", headers=headers,
                           json={"provider": "chatgpt"}).status_code == 400
        saved = client.put("/api/v1/ai/providers/chatgpt", headers=headers,
                           json={"api_key": OPENAI_KEY, "model": "gpt-5"})
        assert saved.status_code == 200 and OPENAI_KEY not in saved.text
        active = client.post("/api/v1/ai/providers/active", headers=headers,
                             json={"provider": "chatgpt"}).json()
        assert active["active"] == "chatgpt"
        assert client.get("/api/v1/ai", headers=headers).json()["provider"] == "chatgpt"
        assert client.get("/api/v1/settings", headers=headers).status_code in (200, 503)

        cleared = client.delete("/api/v1/ai/providers/chatgpt/key", headers=headers).json()
        assert next(r for r in cleared["providers"] if r["id"] == "chatgpt")["key_source"] \
            == "none"
        assert client.put("/api/v1/ai/providers/nope", headers=headers,
                          json={"api_key": OPENAI_KEY}).status_code == 400
