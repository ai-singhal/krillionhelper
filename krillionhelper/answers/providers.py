"""Which API serves a model (Anthropic or OpenAI), one client per API, and errors from either.

The provider comes from the model ID: gpt-*, o1/o3/o4* and chatgpt-* go to OpenAI, everything else
to Anthropic. OpenAI models differ in which request options they take (reasoning effort values,
fast mode, verbosity), so the options a model refuses are learned from its 400 errors and
remembered for the rest of the session (see adaptOpenAiOptions).
"""

import os
import re
import threading

import anthropic

try:
    import openai
except ImportError:  # optional until an OpenAI model is configured
    openai = None

try:
    import httpx2 as httpx  # anthropic/openai >= 1.0 / 3.0
except ImportError:
    import httpx

# Keep HTTPS connections open between prompts (httpx default is 5s), so a new prompt doesn't pay
# for a fresh TLS handshake.
KEEPALIVE_SECONDS = 120
TIMEOUT_SECONDS = 20.0

OPENAI_PREFIXES = ("gpt-", "o1", "o3", "o4", "chatgpt-")
KEY_NAMES = {"anthropic": "ANTHROPIC_API_KEY", "openai": "OPENAI_API_KEY"}
NAMES = {"anthropic": "Anthropic", "openai": "OpenAI"}
PROVIDERS = ("anthropic", "openai")

API_ERRORS = (anthropic.APIError,) + ((openai.APIError,) if openai else ())

# Cheapest Anthropic call that proves the account can spend (a key can be valid with no credits).
ANTHROPIC_PROBE_MODEL = "claude-haiku-5-5"


def providerFor(model):
    return "openai" if model and model.startswith(OPENAI_PREFIXES) else "anthropic"


def otherProvider(provider):
    return "openai" if provider == "anthropic" else "anthropic"


def hasKey(provider):
    return bool(os.environ.get(KEY_NAMES[provider]))


def isApiError(error):
    return isinstance(error, API_ERRORS)


def errorProvider(error):
    return "openai" if openai and isinstance(error, openai.APIError) else "anthropic"


def makeClient(provider="anthropic"):
    # One retry is enough: a stale answer is worse than a fast error here.
    if provider == "openai":
        if openai is None:
            raise RuntimeError("The openai package is missing: run .venv/bin/python -m pip install openai (or ./setup.sh)")
        limits = httpx.Limits(max_connections=20, max_keepalive_connections=5, keepalive_expiry=KEEPALIVE_SECONDS)
        return openai.OpenAI(
            max_retries=1,
            timeout=TIMEOUT_SECONDS,
            http_client=openai.DefaultHttpxClient(limits=limits, timeout=TIMEOUT_SECONDS),
        )
    limits = httpx.Limits(max_connections=20, max_keepalive_connections=5, keepalive_expiry=KEEPALIVE_SECONDS)
    return anthropic.Anthropic(
        max_retries=1,
        timeout=TIMEOUT_SECONDS,
        http_client=anthropic.DefaultHttpxClient(limits=limits, timeout=TIMEOUT_SECONDS),
    )


class Clients:
    """One connection pool per API, made the first time a model from that API is used."""

    def __init__(self):
        self._clients = {}
        self._lock = threading.Lock()

    def get(self, provider):
        with self._lock:
            if provider not in self._clients:
                self._clients[provider] = makeClient(provider)
            return self._clients[provider]

    def forModel(self, model):
        return self.get(providerFor(model))


# ---------- errors ----------

def isAccountError(error):
    """The key can't be used at all (no credits, revoked, no access to the API). Retrying won't
    help; the other provider might."""
    if not isApiError(error):
        return False
    status = getattr(error, "status_code", None)
    if status == 401:
        return True
    code = (getattr(error, "code", None) or "").lower()
    if code in ("insufficient_quota", "billing_hard_limit_reached", "billing_not_active", "account_deactivated"):
        return True
    text = str(getattr(error, "message", "") or error).lower()
    return status in (400, 402, 403, 429) and any(
        phrase in text for phrase in ("credit balance", "billing", "insufficient_quota", "exceeded your current quota", "account is not active")
    )


def describeApiError(error):
    provider = errorProvider(error)
    name, key = NAMES[provider], KEY_NAMES[provider]
    status = getattr(error, "status_code", None)
    if status == 401:
        return f"{key} was rejected (401)"
    if isAccountError(error):
        return f"{name} account has no credits left: add credits, or add the other provider's key to .env"
    if status == 403:
        return f"{name} key has no access to this model (403). Check the model names in config.json"
    if status == 404:
        return f"{name} model not found (404). Check the model names in config.json"
    if status == 429:
        return f"{name} rate limit (429). Try again in a moment"
    if status:
        return f"{name} API error {status}: {getattr(error, 'message', error)}"
    if isinstance(error, (anthropic.APIConnectionError,) + ((openai.APIConnectionError,) if openai else ())):
        return f"Can't reach the {name} API (network)"
    return str(error)


# ---------- OpenAI request options ----------

EFFORTS = ["none", "minimal", "low", "medium", "high", "xhigh", "max"]
_learned = {}  # model -> {"effort", "serviceTier", "verbosity"} after the model refused something
_learnedLock = threading.Lock()


def openAiReasons(model):
    """Whether this OpenAI model takes a reasoning effort (gpt-5 and later, o-series)."""
    if "chat-latest" in model or model.startswith(("gpt-4", "gpt-3", "chatgpt-")):
        return False
    return True


def openAiOptions(model, effort=None, fastMode=False):
    """Request options for this model: what was asked for, minus anything it refused before."""
    options = {
        # Lowest effort that still works is fastest to the first answer; "none" isn't taken by every model.
        "effort": (effort or "none") if openAiReasons(model) else None,
        # OpenAI's fast mode: priority processing, same model, lower latency, higher price.
        "serviceTier": "priority" if fastMode else None,
        "verbosity": "low" if openAiReasons(model) else None,
    }
    with _learnedLock:
        options.update(_learned.get(model, {}))
    return options


def openAiParams(options):
    params = {}
    if options.get("effort"):
        params["reasoning"] = {"effort": options["effort"]}
    if options.get("serviceTier"):
        params["service_tier"] = options["serviceTier"]
    if options.get("verbosity"):
        params["text"] = {"verbosity": options["verbosity"]}
    return params


def adaptOpenAiOptions(model, options, error):
    """After a 400, change the options the model refused and remember that. True if a retry may work."""
    param = (getattr(error, "param", None) or "").lower()
    code = (getattr(error, "code", None) or "").lower()
    text = str(getattr(error, "message", "") or error)
    lower = text.lower()
    change = {}
    if "reasoning" in param or (not param and "reasoning" in lower):
        if options.get("effort") is None:
            return False
        supported = []
        marker = lower.find("supported values")
        if marker >= 0:
            supported = [v for v in re.findall(r"'([a-z]+)'", lower[marker:]) if v in EFFORTS]
        if code == "unsupported_parameter" or "unsupported parameter" in lower or (not supported and "not supported" in lower and "value" not in lower):
            change["effort"] = None  # not a reasoning model
        elif supported:
            wanted = EFFORTS.index(options["effort"]) if options["effort"] in EFFORTS else 0
            # Closest supported effort, preferring the faster (lower) one on a tie.
            change["effort"] = min(supported, key=lambda v: (abs(EFFORTS.index(v) - wanted), EFFORTS.index(v)))
        else:
            current = EFFORTS.index(options["effort"]) if options["effort"] in EFFORTS else -1
            change["effort"] = EFFORTS[current + 1] if 0 <= current < EFFORTS.index("low") else None
        if change["effort"] == options["effort"]:
            return False
    elif "service_tier" in param or (not param and "service_tier" in lower):
        if not options.get("serviceTier"):
            return False
        change["serviceTier"] = None
        print(f"[openai] {model}: fast mode (priority processing) isn't available on this account; using standard speed", flush=True)
    elif "verbosity" in param or param.startswith("text") or (not param and "verbosity" in lower):
        if not options.get("verbosity"):
            return False
        change["verbosity"] = None
    else:
        return False
    options.update(change)
    with _learnedLock:
        _learned.setdefault(model, {}).update(change)
    return True


def createOpenAiResponse(client, model, options, **params):
    """client.responses.create with the model's options, retried with adjusted options when the
    model refuses one of them (each refusal is learned once per session)."""
    for _ in range(4):
        try:
            return client.responses.create(model=model, store=False, **openAiParams(options), **params)
        except openai.BadRequestError as e:
            if not adaptOpenAiOptions(model, options, e):
                raise
    return client.responses.create(model=model, store=False, **openAiParams(options), **params)


# ---------- one-shot text (rules writer, daily sheet) ----------

def completeText(clients, model, system, user, effort="medium", maxTokens=8000, timeout=None, tools=None):
    """The model's text reply (None if it refused or wrote nothing). `tools`: "web" enables web search."""
    if providerFor(model) == "openai":
        client = clients.get("openai")
        if timeout:
            client = client.with_options(timeout=timeout, max_retries=1)
        params = {"instructions": system, "input": user, "max_output_tokens": maxTokens}
        if tools == "web":
            params["tools"] = [{"type": "web_search"}]
        response = createOpenAiResponse(client, model, openAiOptions(model, effort), **params)
        text = (response.output_text or "").strip()
        return text or None

    client = clients.get("anthropic")
    if timeout:
        client = client.with_options(timeout=timeout, max_retries=1)
    messages = [{"role": "user", "content": user}]
    params = {"model": model, "max_tokens": maxTokens, "system": system, "output_config": {"effort": effort}}
    if tools == "web":
        params["tools"] = [
            {"type": "web_search_20260209", "name": "web_search", "max_uses": 4},
            {"type": "web_fetch_20260209", "name": "web_fetch", "max_uses": 4},
        ]
    response = None
    for _ in range(4):  # a long server-tool turn can pause; send it back to continue
        response = client.messages.create(messages=messages, **params)
        if response.stop_reason != "pause_turn":
            break
        messages.append({"role": "assistant", "content": response.content})
    if response is None or response.stop_reason == "refusal":
        return None
    text = "".join(b.text for b in response.content if b.type == "text").strip()
    return text or None


def probeAnthropicAccount(client):
    """A one-token paid request that fails if the Anthropic account can't spend (no credits, bad key)."""
    client.messages.create(
        model=ANTHROPIC_PROBE_MODEL, max_tokens=1, thinking={"type": "disabled"},
        messages=[{"role": "user", "content": "hi"}],
    )
