"""Entry point: python -m krillionhelper [--provider anthropic|openai] [--recalibrate] [--port N] [--config PATH]"""

import argparse
import os
import sys
import webbrowser
from pathlib import Path

from .config import DEFAULT_CONFIG_PATH, PROJECT_DIR, loadConfig, modelsFor, pickProvider, saveConfig

ENV_KEYS = ("ANTHROPIC_API_KEY", "OPENAI_API_KEY", "TYPESAFE_API_KEY")


def loadDotEnv():
    """Fill the API keys from ./.env when they aren't set in the shell."""
    path = PROJECT_DIR / ".env"
    if not path.exists():
        return
    for line in path.read_text().splitlines():
        name, sep, value = line.strip().removeprefix("export ").partition("=")
        name = name.strip()
        if sep and name in ENV_KEYS and not os.environ.get(name):
            os.environ[name] = value.strip().strip("'\"")


def main():
    parser = argparse.ArgumentParser(prog="krillionhelper", description=__doc__)
    parser.add_argument("--recalibrate", action="store_true", help="open the page in region-selection mode")
    parser.add_argument("--overlay-calibration", action="store_true", help="pick the region with a full-screen overlay instead of the page")
    parser.add_argument("--port", type=int, help="web page port (default 8765)")
    parser.add_argument("--config", help="path to config.json (default: config.json, or config.daily.json with --daily)")
    parser.add_argument("--no-watch", action="store_true", help="don't watch the screen; manual prompts only")
    parser.add_argument("--no-open", action="store_true", help="don't open the browser")
    parser.add_argument("--daily", action="store_true", help="daily Krillion mode: look up today's published answers")
    parser.add_argument("--provider", choices=["auto", "anthropic", "openai"],
                        help="which API answers (default: config.json \"provider\", or auto: Anthropic if its key is set, else OpenAI)")
    args = parser.parse_args()

    # Daily mode keeps its own screen area and port, so it can run next to Puffer Party mode.
    configPath = Path(args.config or (PROJECT_DIR / "config.daily.json" if args.daily else DEFAULT_CONFIG_PATH))
    cfg = loadConfig(configPath)
    if args.daily:
        cfg["mode"] = "daily"
        cfg.setdefault("port", 8766)
        if cfg["port"] == 8765:
            cfg["port"] = 8766
    if args.port:
        cfg["port"] = args.port
    if args.provider:
        cfg["provider"] = args.provider

    if args.overlay_calibration:
        from .screen.regionPicker import selectRegion

        region = selectRegion()
        if region:
            cfg["region"] = region
            saveConfig(cfg, configPath)
            print(f"Saved region {region} to {configPath}", flush=True)

    loadDotEnv()
    from .answers.providers import KEY_NAMES, hasKey, providerFor

    provider = pickProvider(cfg, hasKey)
    models = modelsFor(cfg, provider)
    missing = sorted({KEY_NAMES[providerFor(models[k])] for k in ("model", "learnModel") if not hasKey(providerFor(models[k]))})
    if missing:
        sys.exit(
            f"{' and '.join(missing)} not set. Put ANTHROPIC_API_KEY=... and/or OPENAI_API_KEY=... in .env next to "
            "config.json (or export them), or pick the other provider with --provider."
        )

    from .app import TriviaApp
    from .web.server import Broadcaster, createServer

    broadcaster = Broadcaster()
    app = TriviaApp(cfg, broadcaster.publish, configPath)
    server = createServer(app, broadcaster, cfg["port"])
    url = f"http://localhost:{cfg['port']}"
    # No region yet, or asked to redo it: open the page straight into region selection.
    openUrl = url + "/#select" if (args.recalibrate or not cfg.get("region")) and not args.no_watch else url
    app.start(watch=not args.no_watch)
    print(f"Answers page: {url}  (Ctrl+C to quit)", flush=True)
    if not cfg.get("region") and not args.no_watch:
        print("No screen region yet: click Areas on the page and pick the prompt area.", flush=True)
    if not args.no_open:
        webbrowser.open(openUrl)
    try:
        server.serve_forever(poll_interval=0.25)
    except KeyboardInterrupt:
        pass
    finally:
        app.stop()
        server.server_close()


if __name__ == "__main__":
    main()
