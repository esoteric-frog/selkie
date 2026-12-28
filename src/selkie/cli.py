"""`selkie` command: start the local app and open it in the browser."""

from __future__ import annotations

import argparse
import threading
import webbrowser

import uvicorn


def main() -> None:
    """Run Selkie on this computer only."""
    parser = argparse.ArgumentParser(prog="selkie", description="Local job search app.")
    parser.add_argument("--port", type=int, default=8931)
    parser.add_argument("--no-browser", action="store_true")
    args = parser.parse_args()

    url = f"http://127.0.0.1:{args.port}"
    if not args.no_browser:
        threading.Timer(1.5, webbrowser.open, [url]).start()
    print(f"Selkie is running at {url} (press Ctrl+C to stop)")
    uvicorn.run("selkie.main:app", host="127.0.0.1", port=args.port)


if __name__ == "__main__":
    main()
