"""OpenAI support: provider choice, presets, failover, option learning and stream parsing (no network)."""

import anthropic
import openai
import pytest

try:
    import httpx2 as httpx
except ImportError:
    import httpx

from krillionhelper import app as appModule
from krillionhelper.answers import providers
from krillionhelper.answers.generator import AnswerError, AnswerGenerator
from krillionhelper.config import DEFAULTS, PROVIDER_PRESETS, loadConfig, modelsFor, pickProvider
from krillionhelper.answers.providers import adaptOpenAiOptions, describeApiError, isAccountError, openAiOptions, providerFor


def statusError(cls, status, body):
    request = httpx.Request("POST", "https://api.example.com/v1/x")
    response = httpx.Response(status, request=request, json=body)
    message = (body.get("error") or {}).get("message", "error")
    return cls(message, response=response, body=body.get("error", body) if cls.__module__.startswith("openai") else body)


def anthropicNoCredits():
    return statusError(anthropic.BadRequestError, 400, {"type": "error", "error": {
        "type": "invalid_request_error",
        "message": "Your credit balance is too low to access the Anthropic API. Please go to Plans & Billing to upgrade or purchase credits."}})


def openAiNoQuota():
    return statusError(openai.RateLimitError, 429, {"error": {
        "message": "You exceeded your current quota, please check your plan and billing details.",
        "type": "insufficient_quota", "param": None, "code": "insufficient_quota"}})


def openAiBadParam(param, code, message):
    return statusError(openai.BadRequestError, 400, {"error": {"message": message, "type": "invalid_request_error",
                                                              "param": param, "code": code}})


@pytest.fixture(autouse=True)
def freshLearnedOptions():
    providers._learned.clear()
    yield
    providers._learned.clear()


def keys(*present):
    return lambda provider: provider in present


# ---------- choosing models ----------

def test_provider_from_model_id():
    assert providerFor("gpt-6.2-sol") == "openai"
    assert providerFor("o4-mini") == "openai"
    assert providerFor("claude-opus-5-5") == "anthropic"


def test_auto_prefers_anthropic_and_falls_back_to_openai_when_only_its_key_is_set():
    cfg = dict(DEFAULTS)
    assert pickProvider(cfg, keys("anthropic", "openai")) == "anthropic"
    assert pickProvider(cfg, keys("openai")) == "openai"
    assert pickProvider(dict(cfg, provider="openai"), keys("anthropic", "openai")) == "openai"
    assert pickProvider(dict(cfg, model="gpt-6-luna"), keys("anthropic", "openai")) == "openai"


def test_presets_fill_auto_models_and_dead_providers_lose_hand_set_models():
    cfg = dict(DEFAULTS)
    assert modelsFor(cfg, "openai") == PROVIDER_PRESETS["openai"]
    assert modelsFor(cfg, "anthropic") == PROVIDER_PRESETS["anthropic"]
    mixed = dict(cfg, model="claude-sonnet-5-5", ruleModel="gpt-6-luna")
    assert modelsFor(mixed, "anthropic")["ruleModel"] == "gpt-6-luna"  # cross-provider backup is allowed
    afterFailover = modelsFor(mixed, "openai", dead={"anthropic"})
    assert afterFailover["model"] == PROVIDER_PRESETS["openai"]["model"]
    assert afterFailover["effort"] == PROVIDER_PRESETS["openai"]["effort"]
    assert modelsFor(dict(cfg, ruleModel=None), "openai")["ruleModel"] is None


def test_existing_config_files_still_load(tmp_path):
    path = tmp_path / "config.json"
    path.write_text('{"playerName": "me", "model": "claude-opus-5-5"}')
    cfg = loadConfig(path)
    assert pickProvider(cfg, keys("openai")) == "anthropic"  # a hand-set model decides
    assert modelsFor(cfg, "openai", dead={"anthropic"})["model"] == PROVIDER_PRESETS["openai"]["model"]


# ---------- errors ----------

def test_account_errors_are_recognised_for_both_apis():
    assert isAccountError(anthropicNoCredits())
    assert isAccountError(openAiNoQuota())
    plainRateLimit = statusError(openai.RateLimitError, 429, {"error": {"message": "Rate limit reached for requests",
                                                                        "type": "requests", "param": None, "code": "rate_limit_exceeded"}})
    assert not isAccountError(plainRateLimit)
    assert "no credits" in describeApiError(anthropicNoCredits())
    assert describeApiError(openAiNoQuota()).startswith("OpenAI")


# ---------- learning which options a model takes ----------

def test_unsupported_effort_value_moves_to_the_closest_supported_one():
    options = openAiOptions("gpt-x", effort="none")
    error = openAiBadParam("reasoning.effort", "unsupported_value",
                           "Unsupported value: 'reasoning.effort' does not support 'none' with this model. "
                           "Supported values are: 'low', 'medium', and 'high'.")
    assert adaptOpenAiOptions("gpt-x", options, error)
    assert options["effort"] == "low"
    assert openAiOptions("gpt-x", effort="none")["effort"] == "low"  # remembered for next time


def test_non_reasoning_model_drops_effort_and_missing_fast_mode_drops_priority():
    options = openAiOptions("gpt-y", effort="none", fastMode=True)
    assert adaptOpenAiOptions("gpt-y", options, openAiBadParam(
        "reasoning.effort", "unsupported_parameter", "Unsupported parameter: 'reasoning.effort' is not supported with this model."))
    assert options["effort"] is None
    assert adaptOpenAiOptions("gpt-y", options, openAiBadParam(
        "service_tier", "invalid_value", "Invalid value: 'priority'. This organization does not have access to priority processing."))
    assert options["serviceTier"] is None
    assert not adaptOpenAiOptions("gpt-y", options, openAiBadParam("input", "invalid_value", "something else"))


# ---------- streaming from OpenAI ----------

class Event:
    def __init__(self, type, **fields):
        self.type = type
        self.__dict__.update(fields)


class FakeStream:
    def __init__(self, events):
        self.events = events
        self.closed = False

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        self.closed = True

    def __iter__(self):
        for event in self.events:
            if self.closed:
                return
            yield event


class FakeResponses:
    def __init__(self, streams, failures=()):
        self.streams = list(streams)
        self.failures = list(failures)
        self.calls = []

    def create(self, **params):
        self.calls.append(params)
        if self.failures:
            raise self.failures.pop(0)
        return self.streams.pop(0)


class FakeOpenAi:
    def __init__(self, responses):
        self.responses = responses


def textEvents(text, chunk=3):
    events = [Event("response.created")]
    events += [Event("response.output_text.delta", delta=text[i:i + chunk]) for i in range(0, len(text), chunk)]
    usage = type("U", (), {"input_tokens": 50, "output_tokens": 20})()
    events.append(Event("response.completed", response=type("R", (), {"usage": usage})()))
    return events


def test_openai_stream_yields_clean_answers_and_usage():
    responses = FakeResponses([FakeStream(textEvents("1. Kumquat\nDurian\n- Salak\nKumquat\nRambutan"))])
    gen = AnswerGenerator("gpt-6.2-sol", count=10, effort="none", fastMode=True, quiet=True, client=FakeOpenAi(responses))
    assert list(gen.stream("Name a fruit", lambda: False)) == ["Kumquat", "Durian", "Salak", "Rambutan"]
    assert gen.lastUsage.output_tokens == 20
    params = responses.calls[0]
    assert params["reasoning"] == {"effort": "none"} and params["service_tier"] == "priority"
    assert params["stream"] is True and params["store"] is False


def test_openai_stream_checks_spelling_rules_and_stops_at_count():
    stream = FakeStream(textEvents("Ear\nLeg\nElbow\nArm\nHip\nRib\nToe"))
    gen = AnswerGenerator("gpt-6-luna", count=3, quiet=True, client=FakeOpenAi(FakeResponses([stream])))
    assert list(gen.stream("Name a body part spelled with three letters", lambda: False)) == ["Ear", "Leg", "Arm"]
    assert gen.droppedCount == 1
    assert stream.closed  # stopped early: the HTTP stream is closed


def test_openai_retries_with_a_supported_effort_after_a_400():
    failure = openAiBadParam("reasoning.effort", "unsupported_value",
                             "Unsupported value: 'none'. Supported values are: 'minimal', 'low', 'medium', and 'high'.")
    responses = FakeResponses([FakeStream(textEvents("Salak\n"))], failures=[failure])
    gen = AnswerGenerator("gpt-z", count=5, effort="none", quiet=True, client=FakeOpenAi(responses))
    assert list(gen.stream("Name a fruit", lambda: False)) == ["Salak"]
    assert [c["reasoning"]["effort"] for c in responses.calls] == ["none", "minimal"]


def test_openai_refusal_and_failure_raise():
    refused = FakeStream([Event("response.refusal.delta", delta="I can't help with that.")])
    gen = AnswerGenerator("gpt-6-luna", quiet=True, client=FakeOpenAi(FakeResponses([refused])))
    with pytest.raises(AnswerError):
        list(gen.stream("Name a fruit", lambda: False))
    failed = FakeStream([Event("response.failed", response=type("R", (), {"error": type("E", (), {"message": "boom"})()})())])
    gen = AnswerGenerator("gpt-6-luna", quiet=True, client=FakeOpenAi(FakeResponses([failed])))
    with pytest.raises(AnswerError, match="boom"):
        list(gen.stream("Name a fruit", lambda: False))


# ---------- failover inside the app ----------

class ScriptedGenerator:
    """Stands in for AnswerGenerator: Claude models fail with no credits, OpenAI models answer."""

    def __init__(self, model, count=20, thinking=False, effort=None, fastMode=False, quiet=False, client=None):
        self.model = model
        self.provider = providerFor(model)
        self.droppedCount = 0

    def warmUp(self):
        if self.provider == "anthropic":
            raise anthropicNoCredits()

    def stream(self, prompt, isCancelled, onFirstToken=None, notes=None):
        if self.provider == "anthropic":
            raise anthropicNoCredits()
        if onFirstToken:
            onFirstToken()
        yield from [f"{self.model} answer {i}" for i in range(3)]


def makeApp(tmp_path, monkeypatch, cfgChanges=None):
    monkeypatch.setattr(appModule, "CACHE_PATH", tmp_path / "answers.sqlite3")
    monkeypatch.setattr(appModule, "GAME_DB_PATH", tmp_path / "game.sqlite3")
    monkeypatch.setattr(appModule, "LATENCY_LOG", tmp_path / "latency.log")
    monkeypatch.setattr(appModule, "AnswerGenerator", ScriptedGenerator)
    monkeypatch.setenv("ANTHROPIC_API_KEY", "test")
    monkeypatch.setenv("OPENAI_API_KEY", "test")
    cfg = loadConfig(tmp_path / "missing.json")
    cfg.update(rerank=False, hedgeAfterMs=0)
    cfg.update(cfgChanges or {})
    published = []
    return appModule.TriviaApp(cfg, published.append, tmp_path / "config.json"), published


def test_out_of_credits_switches_provider_and_still_answers_the_prompt(tmp_path, monkeypatch):
    app, _ = makeApp(tmp_path, monkeypatch)
    assert app.provider == "anthropic"
    app.submitPrompt("Name a fruit", "manual")
    for _ in range(100):
        if app.state["status"] in ("done", "error"):
            break
        import time
        time.sleep(0.02)
    assert app.state["status"] == "done", app.state["error"]
    assert app.provider == "openai"
    assert app.state["model"] == PROVIDER_PRESETS["openai"]["model"]
    assert app.state["answers"] and all(a.startswith("gpt-") for a in app.state["answers"])


def test_no_failover_without_the_other_key(tmp_path, monkeypatch):
    app, _ = makeApp(tmp_path, monkeypatch)
    monkeypatch.delenv("OPENAI_API_KEY")
    assert not app._failover(anthropicNoCredits())
    assert app.provider == "anthropic"


def test_failover_can_be_turned_off(tmp_path, monkeypatch):
    app, _ = makeApp(tmp_path, monkeypatch, {"failover": False})
    assert not app._failover(anthropicNoCredits())
