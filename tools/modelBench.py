"""Compare answer models on speed, correctness and rarity.

Speed: time from sending the request to the first usable answer line (what the page shows first),
and to the last line. Add ~0.2s for capture + OCR to get screen-to-answer time.
Correctness: every shown answer is graded by a strong judge model.
Rarity: mean word-frequency rarity (0 common .. 4 rare, see krillionhelper/answers/rarity.py) of the first
10 answers, which are the ones the player actually uses.

Usage:
  .venv/bin/python tools/modelBench.py --provider openai          # OpenAI candidates (needs OPENAI_API_KEY)
  .venv/bin/python tools/modelBench.py --provider anthropic       # Claude candidates (needs ANTHROPIC_API_KEY)
  .venv/bin/python tools/modelBench.py --provider openai --only "Sol" --prompts 5
Results go to tools/bench_results_<provider>.json.
"""

import argparse
import json
import statistics
import sys
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from krillionhelper.__main__ import loadDotEnv  # noqa: E402
from krillionhelper.answers.generator import AnswerGenerator  # noqa: E402
from krillionhelper.answers.providers import Clients, createOpenAiResponse, isApiError, openAiOptions, providerFor  # noqa: E402
from krillionhelper.answers.rarity import frequencyRarity  # noqa: E402

CONFIGS = {
    "anthropic": [
        {"name": "Haiku 5.5, thinking off", "model": "claude-haiku-5-5"},
        {"name": "Sonnet 5.5, thinking off, low effort", "model": "claude-sonnet-5-5", "effort": "low"},
        {"name": "Opus 5.5, low effort, fast mode", "model": "claude-opus-5-5", "effort": "low", "fastMode": True},
    ],
    "openai": [
        {"name": "GPT-6 Luna, effort none", "model": "gpt-6-luna", "effort": "none"},
        {"name": "GPT-6 Luna, effort none, fast", "model": "gpt-6-luna", "effort": "none", "fastMode": True},
        {"name": "GPT-6.1 Terra, effort none, fast", "model": "gpt-6.1-terra", "effort": "none", "fastMode": True},
        {"name": "GPT-6.2 Sol, effort none, fast", "model": "gpt-6.2-sol", "effort": "none", "fastMode": True},
        {"name": "GPT-6.2 Sol, effort low, fast", "model": "gpt-6.2-sol", "effort": "low", "fastMode": True},
        {"name": "GPT-6.2 Astra, effort none, fast", "model": "gpt-6.2-astra", "effort": "none", "fastMode": True},
        {"name": "GPT-5.4 mini, effort none", "model": "gpt-5.4-mini", "effort": "none"},
    ],
}
# Real Puffer Party prompts from earlier games: spelling rules, franchises, narrow and broad categories.
PROMPTS = [
    "Name a body part spelled with three letters",
    "Name a country whose English name contains J, K, or V",
    'Name an English word containing "cycl"',
    'Name a compound word starting with "snow"',
    "Name a character from Rick and Morty",
    "Name a Mario character",
    "Name an Olivia Rodrigo song",
    "Name a mob (creature) in Minecraft",
    "Name a dip",
    "Name a shade of purple",
    "Name a piece of science lab equipment",
    "Name a golf term",
    "Name an animal that can regrow a lost body part",
    "Name a country that borders India by land or sea",
    "Name a religion with more than one million followers",
    "Name a term used in photography",
    "Name a root vegetable",
    'Name a conjunction (like "although")',
    "Name a Pop-Tart flavor, past or present",
    "Name a body part people have exactly two of (like ears)",
]
JUDGES = {"anthropic": "claude-opus-5-5", "openai": "gpt-6.2-astra"}
JUDGE_SYSTEM = """You are a strict referee for a turn-based category word game. Players type answers to a category prompt. An answer is accepted only if it is a real, specific thing (it has a dictionary or Wikipedia entry), it is spelled correctly (missing accents are fine), and it clearly and unambiguously fits the category, including every rule in the prompt such as letter counts or starting letters. Reject answers that are made up, misspelled, too generic to count as a member of the category, arguable, or that break a rule. List every rejected answer with a short reason."""
JUDGE_SCHEMA = {
    "type": "object",
    "properties": {
        "rejected": {
            "type": "array",
            "items": {
                "type": "object",
                "properties": {"answer": {"type": "string"}, "reason": {"type": "string"}},
                "required": ["answer", "reason"],
                "additionalProperties": False,
            },
        }
    },
    "required": ["rejected"],
    "additionalProperties": False,
}


def runOne(gen, prompt):
    marks = {}
    start = time.perf_counter()
    answers = []
    for answer in gen.stream(prompt, lambda: False, onFirstToken=lambda: marks.setdefault("text", time.perf_counter())):
        answers.append(answer)
        marks.setdefault("first", time.perf_counter())
    end = time.perf_counter()
    usage = gen.lastUsage
    rarities = [r for r in (frequencyRarity(a) for a in answers[:10]) if r is not None]
    return {
        "prompt": prompt,
        "answers": answers,
        "firstTextMs": round((marks["text"] - start) * 1000) if "text" in marks else None,
        "firstAnswerMs": round((marks["first"] - start) * 1000) if "first" in marks else None,
        "allMs": round((end - start) * 1000),
        "dropped": gen.droppedCount,
        "rarityTop10": round(statistics.mean(rarities), 2) if rarities else None,
        "usage": {"in": usage.input_tokens, "out": usage.output_tokens} if usage else None,
    }


def judge(clients, model, prompt, answers):
    if not answers:
        return []
    user = f"Category prompt: {prompt}\n\nAnswers:\n" + "\n".join(answers)
    if providerFor(model) == "openai":
        response = createOpenAiResponse(
            clients.get("openai").with_options(timeout=180, max_retries=3), model, openAiOptions(model, "high"),
            instructions=JUDGE_SYSTEM, input=user, max_output_tokens=16000,
            text={"format": {"type": "json_schema", "name": "verdicts", "schema": JUDGE_SCHEMA, "strict": True}},
        )
        text = response.output_text
    else:
        response = clients.get("anthropic").with_options(timeout=180, max_retries=3).messages.create(
            model=model,
            max_tokens=16000,
            output_config={"effort": "high", "format": {"type": "json_schema", "schema": JUDGE_SCHEMA}},
            system=JUDGE_SYSTEM,
            messages=[{"role": "user", "content": user}],
        )
        text = next(b.text for b in response.content if b.type == "text")
    return json.loads(text)["rejected"]


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--provider", choices=sorted(CONFIGS), default="openai")
    parser.add_argument("--only", help="run only configs whose name contains this text")
    parser.add_argument("--prompts", type=int, default=len(PROMPTS), help="how many prompts to use")
    parser.add_argument("--count", type=int, default=40, help="answers asked for (the app asks for 30 + 10 spares)")
    parser.add_argument("--judge", help="judge model (default: the provider's strongest)")
    args = parser.parse_args()
    loadDotEnv()

    clients = Clients()
    configs = [c for c in CONFIGS[args.provider] if not args.only or args.only.lower() in c["name"].lower()]
    prompts = PROMPTS[: args.prompts]
    generators = []
    for cfg in configs:
        gen = AnswerGenerator(cfg["model"], args.count, effort=cfg.get("effort"), fastMode=cfg.get("fastMode", False),
                              quiet=True, client=clients.forModel(cfg["model"]))
        try:
            gen.warmUp()
        except Exception as e:
            print(f"skip {cfg['name']}: {type(e).__name__}: {e}", flush=True)
            continue
        generators.append((cfg, gen))

    results = {cfg["name"]: [] for cfg, _ in generators}
    for i, prompt in enumerate(prompts):
        order = generators[i % len(generators):] + generators[: i % len(generators)]  # rotate to spread network noise
        for cfg, gen in order:
            try:
                r = runOne(gen, prompt)
            except Exception as e:
                if not isApiError(e):
                    raise
                r = {"prompt": prompt, "answers": [], "error": f"{type(e).__name__}: {e}"}
            results[cfg["name"]].append(r)
            print(f"{cfg['name']:36s} {prompt[:40]:40s} first={r.get('firstAnswerMs')}ms all={r.get('allMs')}ms "
                  f"n={len(r['answers'])} rare={r.get('rarityTop10')} {r.get('error', '')}", flush=True)

    judgeModel = args.judge or JUDGES[args.provider]
    jobs = [(name, r) for name, rows in results.items() for r in rows if r["answers"]]
    print(f"\njudging {len(jobs)} answer lists with {judgeModel}...", flush=True)

    def safeJudge(job):
        try:
            return judge(clients, judgeModel, job[1]["prompt"], job[1]["answers"])
        except Exception as e:
            print(f"judge failed on {job[1]['prompt']!r}: {e}", flush=True)
            return None

    with ThreadPoolExecutor(max_workers=8) as pool:
        for (name, r), rejected in zip(jobs, pool.map(safeJudge, jobs)):
            if rejected is None:
                continue
            shown = {a.lower() for a in r["answers"]}
            r["rejected"] = [x for x in rejected if x["answer"].lower() in shown]
            # Wrong answers among the first 10 hurt most: those are the ones the player types.
            top = {a.lower() for a in r["answers"][:10]}
            r["rejectedTop10"] = sum(1 for x in r["rejected"] if x["answer"].lower() in top)

    out = Path(__file__).with_name(f"bench_results_{args.provider}.json")
    out.write_text(json.dumps({"judge": judgeModel, "results": results}, indent=2))
    print(f"\njudge: {judgeModel}; results in {out}")
    print(f"{'config':36s} {'first answer':>18s} {'all':>8s} {'shown':>6s} {'wrong':>10s} {'wrong@10':>9s} {'rarity@10':>9s} {'errors':>6s}")
    for cfg, _ in generators:
        rows = results[cfg["name"]]
        ok = [r for r in rows if r.get("firstAnswerMs")]
        if not ok:
            print(f"{cfg['name']:36s} no answers")
            continue
        firsts = sorted(r["firstAnswerMs"] for r in ok)
        p90 = firsts[min(len(firsts) - 1, int(0.9 * len(firsts)))]
        judged = [r for r in ok if "rejected" in r]
        shown = sum(len(r["answers"]) for r in judged)
        wrong = sum(len(r["rejected"]) for r in judged)
        wrongTop = sum(r["rejectedTop10"] for r in judged)
        topShown = sum(min(10, len(r["answers"])) for r in judged)
        rarity = [r["rarityTop10"] for r in ok if r.get("rarityTop10") is not None]
        print(
            f"{cfg['name']:36s} {statistics.median(firsts):6.0f}ms (p90 {p90:5d}) {statistics.median(r['allMs'] for r in ok):6.0f}ms "
            f"{shown:6d} {wrong:4d} ({100 * wrong / max(shown, 1):2.0f}%) {wrongTop:3d} ({100 * wrongTop / max(topShown, 1):2.0f}%) "
            f"{statistics.mean(rarity) if rarity else float('nan'):9.2f} {len(rows) - len(ok):6d}"
        )


if __name__ == "__main__":
    main()
