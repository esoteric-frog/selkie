# Contributing

1. Open an issue first for large changes.
2. `python -m venv .venv && .venv/bin/pip install -e ".[dev]" && .venv/bin/python -m playwright install chromium`
3. Add a test for your change, then run `.venv/bin/python -m pytest -q`.
4. Never put real personal data in code, tests or screenshots.
