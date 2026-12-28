<p align="center"><img src="assets/readme/icon.svg" width="96" alt="Selkie icon"></p>

# Selkie

A job search helper that runs on your own computer. It scans job boards, rejects the jobs you do not want, ranks the rest and helps you fill in applications. It never submits an application for you.

![CI](https://github.com/esoteric-frog/selkie/actions/workflows/ci.yml/badge.svg) ![Python 3.11+](https://img.shields.io/badge/python-3.11%2B-blue) ![Platform](https://img.shields.io/badge/platform-macOS-lightgrey) ![License: MIT](https://img.shields.io/badge/license-MIT-green)

**[Download the latest version](https://github.com/esoteric-frog/selkie/archive/refs/heads/main.zip)**

![The Selkie job queue with pay, drive time and a map](assets/readme/hero.png)

## Start it

1. Install [Python 3.11 or newer](https://python.org).
2. Download this folder.
3. Mac: double-click `start.command`. Windows: double-click `start.bat` (not tested on Windows yet).

The first start takes a few minutes. A setup walkthrough opens in your browser.

## What it does

### A setup walkthrough

Four short steps: where you live, what you want, job titles you never want, your resume.

![The setup walkthrough](assets/readme/welcome.png)

A guide page then explains each screen, and you can try it with five sample jobs.

![The guide page](assets/readme/guide.png)

### Automatic no

Add title words such as `senior` or `sales`. A job with that word in its title is rejected. `sales` does not block `Salesforce`.

![Settings with AI choice and blocked title words](assets/readme/settings.png)

### Review and rank

Rate how much you would enjoy each job. Selkie plots pay and commute against enjoyment.

![Reviewing sample jobs](assets/readme/review.png)

![Ranked jobs on a chart](assets/readme/rank.png)

## AI is optional

| Without AI | AI adds |
|---|---|
| Scanning, filters, blocked title words, ranking, resume PDF, Assisted Fill | Better summaries, requirement lists, people score, tailored resume, draft answers |

Turn it on in **Settings**:

- **ChatGPT account:** install the [Codex CLI](https://developers.openai.com/codex/cli), then press Sign in.
- **Claude account:** install [Claude Code](https://claude.com/claude-code), then press Sign in.
- **API key:** OpenAI, Anthropic, Gemini, or any OpenAI-compatible service (OpenRouter, Groq, Mistral, Ollama).

With AI on, job posting text and your profile are sent to the AI service you pick.

## Your data

Everything is stored in the `data/` folder. API keys are stored in `.env`. Maps, address lookup and job scans use the internet.

## Limits

Early version. Real job board scans, Gmail, API keys and ChatGPT sign-in are covered by tests with stand-ins, not by live checks.

## License

[MIT](LICENSE)
