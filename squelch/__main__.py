"""
squelch: start the local server and open the page in your browser.

    squelch                         normal use
    squelch --no-browser            print the URL instead of opening it
    squelch --source-file X.mp4     dev/test: play a file as the "system" stream
    squelch --devices               list capture devices and exit
"""

from __future__ import annotations

import argparse
import logging
import secrets
import sys
import threading
import webbrowser
from pathlib import Path


def main(argv: list[str] | None = None) -> None:
    p = argparse.ArgumentParser(prog="squelch", description="Local meeting transcription")
    p.add_argument("--port", type=int, help="port (default from config, 8765)")
    p.add_argument("--no-browser", action="store_true", help="don't open the browser")
    p.add_argument("--data-dir", type=Path, help="override the data directory")
    p.add_argument("--devices", action="store_true", help="list capture devices and exit")
    p.add_argument("--source-file", type=Path, help="dev: use this audio/video file instead of live capture")
    p.add_argument("--mic-file", type=Path, help="dev: with --source-file, also play this file as the mic")
    p.add_argument("--speed", type=float, default=1.0, help="dev: playback speed for --source-file (0 = max)")
    p.add_argument("--start", type=float, default=0.0, help="dev: start offset in seconds for --source-file")
    p.add_argument("--duration", type=float, help="dev: seconds of --source-file to play")
    p.add_argument("--token", help=argparse.SUPPRESS)  # fixed token, for automated tests only
    p.add_argument("-v", "--verbose", action="store_true")
    args = p.parse_args(argv)

    logging.basicConfig(level=logging.DEBUG if args.verbose else logging.INFO,
                        format="%(asctime)s %(levelname)s %(name)s: %(message)s", datefmt="%H:%M:%S")

    from .capture import list_devices
    from .config import Config, config_path

    if args.devices:
        for d in list_devices():
            print(f"{'*' if d['default'] else ' '} {d['kind']:6}  {d['name']}")
        return

    cfg = Config.load()
    if not config_path().exists():
        cfg.save()
    if args.data_dir:
        cfg.paths.data_dir = str(args.data_dir)
    port = args.port or cfg.server.port
    if args.source_file and not args.source_file.exists():
        sys.exit(f"Not found: {args.source_file}")

    import uvicorn

    from .events import EventBus
    from .server import create_app
    from .session import MeetingManager
    from .store import Store

    store = Store(cfg.db_path)
    bus = EventBus()
    dev_file = None
    if args.source_file:
        dev_file = {"path": str(args.source_file), "speed": args.speed, "start": args.start,
                    "duration": args.duration, "mic_path": str(args.mic_file) if args.mic_file else None}
    manager = MeetingManager(cfg, store, bus, dev_file)
    token = args.token or secrets.token_urlsafe(24)
    app = create_app(manager, bus, token, port)

    url = f"http://127.0.0.1:{port}/?token={token}"
    print(f"\n  Squelch is running at {url}\n  Data: {cfg.data_dir}\n  Press Ctrl+C to quit.\n", flush=True)
    if cfg.server.open_browser and not args.no_browser:
        threading.Timer(1.0, webbrowser.open, args=(url,)).start()

    uvicorn.run(app, host="127.0.0.1", port=port, log_level="warning", ws_ping_interval=20)
    store.close()


if __name__ == "__main__":
    main()
