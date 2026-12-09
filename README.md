# krillionhelper

[![tests](https://github.com/ai-singhal/krillionhelper/actions/workflows/tests.yml/badge.svg)](https://github.com/ai-singhal/krillionhelper/actions/workflows/tests.yml)

krillionhelper watches a word game on your screen, reads each category prompt, and shows the 30 rarest answers the game should still accept on a local page at http://localhost:8765. It works with Puffer Party on [krillion.io](https://krillion.io) and Jinxed on [jinxed.party](https://jinxed.party), and it learns from every game you play. It is display only: it never types or clicks in the game.

Unofficial fan tool, not affiliated with or endorsed by Krillion. MIT licensed.

## How it works

1. **Screen capture.** The prompt card is grabbed every 0.3s. On macOS this uses the system `screencapture` tool (about 0.1s a grab), because mss's capture call stalls for about 30s on every grab on macOS 26. Other systems use mss. OCR runs again only when the pixels change.
2. **OCR.** Apple Vision on macOS. RapidOCR on Windows and Linux, or Tesseract if RapidOCR is missing and pytesseract is installed.
3. **Prompt.** The OCR text is cleaned up and the prompt pulled out: everything after a `CATEGORY N` header, or a line that starts with "Name". A prompt is sent only once two recent reads agree, so OCR jitter doesn't refetch answers mid-round.
4. **Model answers.** The answer model (Claude or an OpenAI model) lists 40 candidates, rarest first, and a faster backup model starts at the same time.
5. **Jev reranking.** TypeSafe's Jev decision model scores each candidate for validity and rarity, and the list is re-sorted.
6. **Page.** The answers page updates live. A second screen area, the whole game window, is watched to remove answers as they get used.

## Setup

```sh
./setup.sh                                  # makes .venv with a native Python (needs uv)
export ANTHROPIC_API_KEY=sk-ant-...         # Claude; or put ANTHROPIC_API_KEY=... in .env here
export OPENAI_API_KEY=sk-...                # OpenAI models; also read from .env (either key is enough)
export TYPESAFE_API_KEY=...                 # Jev reranking (optional; also read from .env)
```

macOS asks for **Screen Recording** permission for your terminal the first time. Grant it, then restart the terminal.

The project also has a `pyproject.toml`. `pip install -e .` gives you a `krillionhelper` command. Keep it an editable install: the app keeps `config.json`, `.env` and its databases in the folder that contains the package.

## Run

```sh
.venv/bin/python -m krillionhelper
```

On the page, click **Areas** and pick both areas (3-second countdown so you can switch to the game):

1. **Prompt card**: a tight box around the prompt (on Puffer Party, the `CATEGORY N` line and the prompt). Read every 0.3s for answers.
2. **Whole game window**: used to follow turns and see what other players type.

Keep the answers page and your terminal outside both boxes. On macOS, both areas are read only while a browser window is in front there (`gameApps` in config.json), so a chat app or terminal over the game is never read as prompts or stored.

Options: `--port N`, `--config PATH`, `--provider auto|anthropic|openai`, `--daily`, `--recalibrate` (open the page in area selection), `--overlay-calibration` (pick the prompt area with a full-screen overlay instead), `--no-watch` (manual prompts only), `--no-open` (don't open the browser).

## Using the page

- Answers run from rarest (1) to most common. ★ = worked for you before on this prompt and no one else has used it.
- Click an answer to copy it. Copied answers get ✓ / ✗ in case the automatic check gets it wrong.
- Answers that are gone disappear by themselves: other players' guesses, your accepted answers, and rejected ones. Spare answers move up to fill the gaps.
- Type a prompt in the box if OCR misses it. ↻ asks again without the cache.

## Models

Either Anthropic or OpenAI can answer. With both keys set, Claude answers, and OpenAI takes over by itself if the Anthropic account runs out of credits (and the other way round). `--provider openai` (or `"provider": "openai"` in config.json) uses OpenAI from the start.

**Claude preset**: Claude Opus 5.5 in fast mode, with Claude Haiku 5.5 as a backup. If Opus has no answer after 0.6s, Haiku's answers show first. Prompts with spelling rules ("three letters", "starts with B") go to Haiku first, with local letter checks. The first answer typically shows 0.6–0.9s after the prompt appears.

**OpenAI preset**: GPT-6.2 Sol at low effort with priority processing (OpenAI's fast mode), and GPT-6 Luna as the backup, chosen from public benchmarks. About 0.7s (Sol) and 0.4s (Luna) to the first answer. OpenAI models differ in which options they accept (reasoning effort values, priority processing); an option a model refuses is adjusted once and remembered for the session.

Timings go to `latency.log`; answers are cached in `answers.sqlite3`.

### Ranking

The answer model lists 40 candidates rarest-first. TypeSafe's Jev decision model then scores each one, about 70ms per batch: how likely the checker accepts it (validity AUC 0.90 against judged answers) and how rare it is (0–4). Rarity also blends in word frequency (`wordfreq`): how often the answer turns up in written text, which is how Krillion's own familiarity database scores many prompts. Answers are sorted rarest-first among those likely valid, and near-spellings of the same answer are merged. Clear junk (validity under 0.1, `dropBelowValidity`) is dropped, unsure answers go to the bottom, and very common ones sink below the visible 30. Answers that other players often say, and rarity bands that keep coming back "already said", get pushed down. Synonyms of a played guess are hidden too, because the game auto-corrects typos and synonyms.

## Daily mode

```sh
.venv/bin/python -m krillionhelper --daily      # http://localhost:8766, its own screen area (config.daily.json)
```

Goal: the single **One in a Krillion** answer. Answer sites publish each day's 7 prompts with answers by rarity tier, so daily mode has the learn model (Claude, or an OpenAI model) find today's sheet with web search once (about 30s, then cached for the day). Every prompt it reads from the screen is matched against that sheet: the Krillion answer is pinned to the top in gold, then Deep Cut (purple), Rare (red), and Schooler (blue). The model's own ranked list follows as the fallback.

## Learning from games

Everything is stored in `game.sqlite3`. The examples below are Puffer Party's own text.

| What | How it's learned | How it's used |
|---|---|---|
| Your answers' verdicts | the game's own line, e.g. `"turnstile": no echo. keep going` / `already said` | exact hiding and labels; joined to each answer's rarity to learn which kinds survive |
| Game results | the results screen: `YOU WIN … RATING 1247 +16` | rating and wins on the page, `tools/analyze.py` |
| Other players' guesses | the last thing a player typed before the turn moved on | removed this round; counted so common answers sink next time |
| Your other plays | the answer you copied or typed when your turn ends (hidden only, never used as a verdict) | removed this round; your ✓/✗ adds a verdict by hand; accepted rare answers become ★ |
| Abandoned attempts | a player types a full word, then replaces it | likely rejections, evidence for the rules |
| Checker rules | after every 5 new labels, the learn model (Claude Opus or GPT-6.2 Sol) rewrites short rules from all the evidence | sent with every prompt; shown under the prompt on the page |
| Raw snapshots | every changed read of the game window (`observations` table) | for improving the parsers later |

## Configuration

Settings live in `config.json` in the project folder (only values that differ from the defaults are saved). The screen areas you pick are saved there too.

| key | default | what it does |
|---|---|---|
| `provider` / `failover` | `auto` / `true` | `anthropic`, `openai`, or `auto` (Anthropic if its key is set); switch provider when an account can't be used |
| `model` / `effort` / `fastMode` | `auto` / `auto` / `true` | main answer model. `auto` = `claude-opus-5-5` / `low`, or `gpt-6.2-sol` / `low` on OpenAI. Any `gpt-*` model works |
| `ruleModel` / `hedgeAfterMs` | `auto` / `600` | backup model (`claude-haiku-5-5` or `gpt-6-luna`) and when its answers show; `null` turns it off |
| `answerCount` / `spareAnswers` | `30` / `10` | answers shown / extra answers requested |
| `learnModel` | `auto` | writes the checker rules and finds the daily sheet (`claude-opus-5-5` or `gpt-6.2-sol`) |
| `playerName` | none | your in-game name, so your turns are recognized |
| `captureIntervalMs` | `300` | prompt card read interval |

Every key and its default is documented in [`krillionhelper/config.py`](krillionhelper/config.py).

## Project layout

```
krillionhelper/        entry point (__main__.py), watch loop and display state (app.py), settings (config.py)
  answers/             model providers and failover, answer generation, Jev reranking, rarity, cache, daily sheet
  screen/              screen capture, area picker, prompt text cleanup
    ocr/               OCR engines: Apple Vision, RapidOCR, Tesseract
  game/                game window tracker (turns, guesses, verdicts, results) and tier colors
  web/                 local HTTP server with Server-Sent Events
    static/            the answers page
tests/                 pytest suite (assets/ holds a font for tools/latencyHarness.py)
tools/                 model benchmark, progress report, end-to-end latency harness
.github/workflows/     CI: the tests on macOS
```

## Development

```sh
uv pip install --python .venv/bin/python -r requirements-dev.txt   # pytest, pyflakes, pillow
.venv/bin/python -m pytest -q
.venv/bin/python -m pyflakes krillionhelper tests tools
```

The tests import pyobjc and mss, so CI runs them on macOS.

Tools:

```sh
.venv/bin/python tools/modelBench.py --provider openai   # compare answer models on speed, judged correctness, rarity
.venv/bin/python tools/analyze.py                        # progress: rating, verdicts, which answers survive, learned rules
.venv/bin/python tools/latencyHarness.py                 # screen-to-answer latency; see the file's docstring for setup
```
