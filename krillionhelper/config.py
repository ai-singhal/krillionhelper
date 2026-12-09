"""Load and save config.json (screen region plus tunables)."""

import json
from pathlib import Path

PROJECT_DIR = Path(__file__).resolve().parent.parent
DEFAULT_CONFIG_PATH = PROJECT_DIR / "config.json"

DEFAULTS = {
    # Screen regions in global screen points: {"left", "top", "width", "height"}.
    # region: the prompt card (read every captureIntervalMs). gameRegion: the whole game window,
    # read every 0.5s to record other players' guesses, turns and players left.
    "region": None,
    "gameRegion": None,
    # "party" (Puffer Party) or "daily" (the daily Krillion game: looks up today's published answers).
    "mode": "party",
    # Your in-game name, so it is never mistaken for another player's guess.
    "playerName": None,
    # Ignore the bottom part of the game window when looking for guesses (your own typing box).
    "trackIgnoreBottom": 0.22,
    "port": 8765,
    # Which API answers: "anthropic", "openai", or "auto" (Anthropic if ANTHROPIC_API_KEY is set,
    # otherwise OpenAI). "auto" model settings below take that provider's preset (PROVIDER_PRESETS).
    "provider": "auto",
    # If the provider's account can't be used (no credits, key rejected) and the other provider's
    # key is set, switch to the other provider's preset and keep going.
    "failover": True,
    "model": "auto",
    "effort": "auto",
    "fastMode": True,
    # Backup model, started together with the main one. Its answers are shown when the main model
    # has no answer yet after hedgeAfterMs, and right away on prompts with a spelling rule
    # ("three letters", "starts with B"), where the main model thinks first and takes 2-6s.
    # The main model's answers fill the remaining slots. Set ruleModel to null to turn this off.
    "ruleModel": "auto",
    "hedgeAfterMs": 600,
    # Rerank answers with TypeSafe's Jev decision model (needs TYPESAFE_API_KEY): rarest answers
    # the checker likely accepts go first. Validity AUC 0.90 against judged answers (2026-11-22).
    "rerank": True,
    # Only near-certain junk is dropped (Jev is weak on franchise characters, so a higher cut
    # loses real answers); unsure ones (validity under ~0.55) stay but sink to the bottom.
    "dropBelowValidity": 0.1,
    "jevModel": "jev-latest",
    # Writes the learned checker rules from accumulated verdicts (in the background, not per prompt).
    "learnModel": "auto",
    # Thinking off keeps time-to-first-answer low. Opus 5.5 can't turn it off; low effort keeps it short.
    "thinking": False,
    "answerCount": 30,
    # Extra answers requested so taken or rejected ones can be replaced without asking again.
    "spareAnswers": 10,
    "captureIntervalMs": 300,
    # macOS: true captures full Retina pixels. With the screencapture tool, 2x costs ~60ms more OCR
    # (~0.2s) and reads pixel fonts more reliably (Jinxed's "20" read as "Z0" at 1x).
    "retinaCapture": True,
    # Fraction of sampled pixels that must change before OCR runs again.
    "changeThreshold": 0.002,
    # Text after one of these headers is the prompt (Puffer Party shows "CATEGORY 1").
    "promptHeaders": ["category"],
    # Every Puffer Party prompt starts with "Name", so require it even under the header
    # (stops "Your puffer..." and text from other windows becoming prompts).
    "requireStarter": True,
    # Without a header, a prompt must start with one of these. Keep this list short: looser
    # words ("give", "say") match ordinary chat text if another window covers the region.
    "promptStarters": ["name"],
    # Read the prompt area only while one of these apps' windows is in front there (macOS), so
    # Messages, Slack or a terminal over the game can't become prompts. [] reads whatever is there.
    "gameApps": [
        "Google Chrome", "Safari", "Arc", "Firefox", "Brave Browser", "Microsoft Edge",
        "Opera", "Vivaldi", "Chromium", "Orion", "Comet", "Dia", "Zen",
    ],
    # Lines containing any of these are never a prompt (game instructions, this app's own page).
    "ignoreText": [
        "pass the puffer", "OCR missed it", "Screen text:", "first answer", "Watching the screen",
        "Asking Claude", "Asking gpt", "Asking claude", "Streaming", "Taken:", "learned:", "Monitor event",
        "Apple Vision",
    ],
}

MODEL_KEYS = ("model", "ruleModel", "learnModel")

# What "auto" means for each provider.
PROVIDER_PRESETS = {
    # Benchmarked 2026-11-22 (tools/modelBench.py): Opus 5.5 at low effort in fast mode had the
    # fewest wrong answers (1 of 181) at ~0.7s to the first answer; Haiku 5.5 was 0.4s with 6 of 162 wrong.
    "anthropic": {
        "model": "claude-opus-5-5",
        "effort": "low",
        "ruleModel": "claude-haiku-5-5",
        "learnModel": "claude-opus-5-5",
    },
    # From public benchmarks (Artificial Analysis, 2026-12): GPT-6.2 Sol scores well above Luna and
    # Terra on the Intelligence Index (41 even at low effort, vs 28 for Luna at max) and is faster
    # than Astra, so it gives the rare-but-valid answers. Its lowest effort is "low" ("none" is
    # refused). Luna streams about twice as fast (~120 tok/s), so it is the backup. Checked live
    # 2026-12-08 with priority processing: Sol 0.7s to the first answer, Luna 0.4s.
    "openai": {
        "model": "gpt-6.2-sol",
        "effort": "low",
        "ruleModel": "gpt-6-luna",
        "learnModel": "gpt-6.2-sol",
    },
}


def pickProvider(cfg, hasKey):
    """The provider to start with. `hasKey(provider)` says whether its API key is set."""
    from .answers.providers import providerFor

    choice = cfg.get("provider") or "auto"
    if choice in PROVIDER_PRESETS:
        return choice
    if cfg.get("model") not in (None, "auto"):
        return providerFor(cfg["model"])
    if hasKey("anthropic") or not hasKey("openai"):
        return "anthropic"
    return "openai"


def modelsFor(cfg, provider, dead=()):
    """{"model", "effort", "ruleModel", "learnModel"} for this provider. A model set by hand in
    config.json is kept unless its provider is in `dead` (its account can't be used)."""
    from .answers.providers import providerFor

    preset = PROVIDER_PRESETS[provider]
    out = {}
    for key in MODEL_KEYS:
        value = cfg.get(key, "auto")
        if key == "ruleModel" and not value:
            out[key] = None  # backup turned off
        elif value == "auto" or providerFor(value) in dead:
            out[key] = preset[key]
        else:
            out[key] = value
    if out["ruleModel"] == out["model"]:
        out["ruleModel"] = None
    effort = cfg.get("effort", "auto")
    mainPreset = PROVIDER_PRESETS[providerFor(out["model"])]
    out["effort"] = mainPreset["effort"] if effort in (None, "auto") else effort
    return out


def loadConfig(path=DEFAULT_CONFIG_PATH):
    path = Path(path)
    cfg = dict(DEFAULTS)
    if path.exists():
        with path.open() as f:
            cfg.update(json.load(f))
    return cfg


def saveConfig(cfg, path=DEFAULT_CONFIG_PATH):
    path = Path(path)
    # Only save what differs from the defaults, so improved defaults still apply later.
    changed = {key: value for key, value in cfg.items() if DEFAULTS.get(key) != value}
    with path.open("w") as f:
        json.dump(changed, f, indent=2)
        f.write("\n")
