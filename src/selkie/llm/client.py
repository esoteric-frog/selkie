"""LLM client supporting local CLI accounts and HTTP API providers."""

from __future__ import annotations

import json
import math
import os
from pathlib import Path
import re
import shutil
import subprocess
import tempfile
from typing import Any

import httpx

from selkie.config import Settings

_DEFAULT_MODELS: dict[str, str] = {
    "anthropic": "claude-sonnet-5-6",
    "openai": "gpt-4o-mini",
    "gemini": "gemini-2.5-flash",
}

_CLI_BINARIES: dict[str, str] = {
    "claude_cli": "claude",
    "codex_cli": "codex",
    "agy_cli": "agy",
}

# Job postings are untrusted text, so no CLI may act on them.
_CODEX_NO_TOOLS = ["--ignore-user-config", "--ignore-rules"] + [
    part
    for setting in (
        'web_search="disabled"',
        *(
            f"features.{name}=false"
            for name in (
                "shell_tool", "unified_exec", "apps", "plugins", "hooks", "multi_agent",
                "browser_use", "computer_use", "image_generation",
            )
        ),
    )
    for part in ("-c", setting)
]
_AGY_NO_TOOLS = json.dumps({"permissions": {"deny": [
    f"{action}(*)"
    for action in ("mcp", "command", "read_file", "write_file", "read_url", "execute_url")
]}})

_FENCE_RE = re.compile(r"^```(?:json)?\s*\n?(.*?)\n?```$", re.DOTALL | re.IGNORECASE)
_THINKING_RE = re.compile(r"\A<(think|thinking)>.*?</\1>", re.DOTALL | re.IGNORECASE)


def api_base(url: str | None) -> str:
    """Return the server address, with or without the full chat path typed."""
    return (url or "").strip().rstrip("/").removesuffix("/chat/completions")


def detect_available_cli_providers() -> dict[str, str | None]:
    """Return resolved executable paths (or None) for supported local LLM CLIs."""
    return {provider: shutil.which(binary) for provider, binary in _CLI_BINARIES.items()}


def _strip_markdown_fences(text: str) -> str:
    """Remove leading thinking text and surrounding markdown code fences."""
    cleaned = _THINKING_RE.sub("", text.strip()).strip()
    match = _FENCE_RE.match(cleaned)
    if match:
        return match.group(1).strip()
    return cleaned


def _finite_number(raw: str) -> float:
    """Reject AI numbers that are infinite, not a number, or too big to use."""
    value = float(raw)
    if not math.isfinite(value):
        raise ValueError("The AI sent a number that cannot be used.")
    return value


def _finite_int(raw: str) -> int:
    _finite_number(raw)
    return int(raw)


_STRICT_NUMBERS: dict[str, Any] = {
    "parse_float": _finite_number,
    "parse_int": _finite_int,
    "parse_constant": _finite_number,
}


_MAX_JSON_DEPTH = 50


def _check_depth(value: Any, depth: int = 0) -> None:
    """Refuse nesting that would overflow the code that reads the reply later."""
    if depth > _MAX_JSON_DEPTH:
        raise ValueError("The AI sent a reply that is nested too deeply.")
    if isinstance(value, (dict, list)):
        for item in value.values() if isinstance(value, dict) else value:
            _check_depth(item, depth + 1)


def _parse_json_object(raw_text: str) -> dict[str, Any]:
    """Parse raw LLM output strictly into a JSON object dictionary."""
    cleaned = _strip_markdown_fences(raw_text)
    try:
        parsed = json.loads(cleaned, **_STRICT_NUMBERS)
    except json.JSONDecodeError as exc:
        start = cleaned.find("{")
        end = cleaned.rfind("}")
        if start == -1 or end == -1 or end <= start:
            raise ValueError(f"Could not locate JSON object in LLM output: {exc}") from exc
        parsed = json.loads(cleaned[start : end + 1], **_STRICT_NUMBERS)

    if not isinstance(parsed, dict):
        raise ValueError(f"Expected JSON object from LLM, got {type(parsed).__name__}")
    _check_depth(parsed)
    try:
        json.dumps(parsed, ensure_ascii=False).encode("utf-8")
    except UnicodeEncodeError as exc:
        raise ValueError("The AI sent a character that cannot be saved.") from exc
    return parsed


def plain_text(value: Any) -> str:
    """Return AI text. Lists and objects give their words, never Python code."""
    if isinstance(value, dict):
        value = list(value.values())
    if isinstance(value, list):
        return ", ".join(filter(None, map(plain_text, value)))
    return "" if value is None or isinstance(value, bool) else str(value).strip()


class LLMError(RuntimeError):
    """An AI call failed. The message is plain words and safe to show the user."""


def _explain(exc: Exception, provider: str) -> str:
    address = " and web address" if provider == "openai_compatible" else ""
    if isinstance(exc, httpx.HTTPStatusError):
        status = exc.response.status_code
        if status == 429 or status >= 500:
            return f"The AI service is busy or down ({status}). Try again later."
        # Gemini answers a wrong key with 400, not 401.
        bad_key = status in (401, 403) or (status == 400 and "API_KEY_INVALID" in exc.response.text)
        hint = "Check your API key." if bad_key else "Check the model name and your account."
        return f"The AI service said no ({status}). {hint}"
    if isinstance(exc, (httpx.TimeoutException, subprocess.TimeoutExpired)):
        return "The AI took too long to answer. Try again."
    if isinstance(exc, (httpx.HTTPError, httpx.InvalidURL)):
        check = "web address and your internet" if address else "internet"
        return f"The app could not reach the AI service. Check your {check}."
    if isinstance(exc, UnicodeEncodeError):
        return "The API key has a character that does not work, such as a curly quote. Copy it again."
    if isinstance(exc, RuntimeError) and not isinstance(exc, RecursionError):
        return str(exc)
    if isinstance(exc, OSError):
        return "The AI app on this computer did not start."
    return f"The AI sent a reply Selkie could not read. Check the model name{address}."


class LLMClient:
    """Provider-agnostic JSON completion client using local CLIs or httpx."""

    def __init__(
        self,
        settings: Settings,
        http_client: httpx.Client | None = None,
    ) -> None:
        self.settings = settings
        self._http_client = http_client
        self.last_error: str | None = None

    def _api_key(self) -> str:
        provider = self.settings.llm_provider
        key_map = {
            "anthropic": self.settings.anthropic_api_key,
            "openai": self.settings.openai_api_key,
            "gemini": self.settings.gemini_api_key,
            "openai_compatible": self.settings.custom_api_key,
        }
        return (key_map.get(provider) or "").strip()

    @property
    def is_configured(self) -> bool:
        """Return True when the active LLM provider binary or API key is ready."""
        provider = self.settings.llm_provider
        if provider == "none":
            return False
        if provider == "openai_compatible":
            # Local servers such as Ollama need no key.
            return bool((self.settings.llm_base_url or "").strip() and self.model_name)
        if provider in _CLI_BINARIES:
            return shutil.which(_CLI_BINARIES[provider]) is not None
        return bool(self._api_key())

    @property
    def model_name(self) -> str:
        """Return the configured model name or API default (empty means CLI default)."""
        configured = (self.settings.llm_model or "").strip()
        if self.settings.llm_provider in _CLI_BINARIES:
            return configured
        if configured:
            return configured
        return _DEFAULT_MODELS.get(self.settings.llm_provider, "")

    def complete_json(self, system_prompt: str, user_prompt: str) -> dict[str, Any]:
        """Call the configured provider and return a strictly parsed JSON dictionary."""
        try:
            return self._complete(system_prompt, user_prompt)
        except Exception as exc:
            raise LLMError(_explain(exc, self.settings.llm_provider)) from exc

    def _complete(self, system_prompt: str, user_prompt: str) -> dict[str, Any]:
        provider = self.settings.llm_provider
        if provider in _CLI_BINARIES:
            raw_text = self._dispatch_cli(provider, system_prompt, user_prompt)
            return _parse_json_object(raw_text)

        api_key = self._api_key()
        if not api_key and provider != "openai_compatible":
            raise RuntimeError(
                f"LLM provider '{provider}' is not configured with an API key."
            )

        if self._http_client is not None:
            raw_text = self._dispatch(self._http_client, provider, api_key, system_prompt, user_prompt)
        else:
            with httpx.Client(timeout=60.0) as client:
                raw_text = self._dispatch(client, provider, api_key, system_prompt, user_prompt)

        return _parse_json_object(raw_text)

    def _dispatch_cli(self, provider: str, system_prompt: str, user_prompt: str) -> str:
        if provider == "claude_cli":
            return self._call_claude_cli(system_prompt, user_prompt)
        if provider == "codex_cli":
            return self._call_codex_cli(system_prompt, user_prompt)
        if provider == "agy_cli":
            return self._call_agy_cli(system_prompt, user_prompt)
        raise ValueError(f"Unsupported CLI LLM provider: {provider}")

    def _run_cli(
        self,
        cmd: list[str],
        stdin_text: str | None = None,
    ) -> subprocess.CompletedProcess[str]:
        """Execute a local LLM CLI subprocess and raise RuntimeError with stderr on failure."""
        try:
            proc = subprocess.run(
                cmd,
                input=stdin_text,
                capture_output=True,
                text=True, encoding="utf-8",
                errors="replace",
                timeout=self.settings.cli_timeout_seconds,
            )
        except FileNotFoundError as exc:
            raise RuntimeError(f"CLI binary '{cmd[0]}' was not found on PATH.") from exc

        if proc.returncode != 0:
            output = f"{proc.stdout or ''}\n{proc.stderr or ''}".strip()
            # The reason comes last, after any start banner.
            errors = [line for line in output.splitlines() if line.startswith("ERROR")]
            reason = errors[-1][:400] if errors else output[-150:]
            raise RuntimeError(
                f"CLI provider '{cmd[0]}' failed with exit code {proc.returncode}: {reason}"
            )
        return proc

    def _call_claude_cli(self, system_prompt: str, user_prompt: str) -> str:
        """Invoke the local Claude Code CLI in non-interactive print mode."""
        cmd = ["claude", "-p", "--tools", "", "--strict-mcp-config", "--output-format", "text", "--system-prompt", system_prompt]
        model = self.model_name
        if model:
            cmd.extend(["--model", model])
        proc = self._run_cli(cmd, stdin_text=user_prompt)
        return proc.stdout

    def _call_codex_cli(self, system_prompt: str, user_prompt: str) -> str:
        """Invoke the local Codex CLI and read its final message output file."""
        fd, tmp_name = tempfile.mkstemp(prefix="selkie-codex-", suffix=".txt")
        os.close(fd)
        tmp_path = Path(tmp_name)
        try:
            cmd = [
                "codex",
                "exec",
                "--ephemeral",
                "--sandbox",
                "read-only",
                "--skip-git-repo-check",
                *_CODEX_NO_TOOLS,
                "-o",
                str(tmp_path),
                "-",
            ]
            model = self.model_name
            if model:
                cmd.extend(["-m", model])
            proc = self._run_cli(cmd, stdin_text=f"{system_prompt}\n\n{user_prompt}")
            file_output = tmp_path.read_text(encoding="utf-8").strip() if tmp_path.exists() else ""
            return file_output or proc.stdout
        finally:
            tmp_path.unlink(missing_ok=True)

    def _call_agy_cli(self, system_prompt: str, user_prompt: str) -> str:
        """Invoke the local Antigravity (agy) CLI in non-interactive print mode."""
        cmd = [
            "agy",
            "-p",
            f"{system_prompt}\n\n{user_prompt}",
            "--disable-slash-commands",
            "--settings",
            _AGY_NO_TOOLS,
            "--output-format",
            "text",
            "--effort",
            "low",
        ]
        model = self.model_name
        if model:
            cmd.extend(["--model", model])
        proc = self._run_cli(cmd)
        return proc.stdout

    def _dispatch(
        self,
        client: httpx.Client,
        provider: str,
        api_key: str,
        system_prompt: str,
        user_prompt: str,
    ) -> str:
        if provider == "anthropic":
            return self._call_anthropic(client, api_key, system_prompt, user_prompt)
        if provider == "openai":
            return self._call_openai(client, api_key, system_prompt, user_prompt)
        if provider == "gemini":
            return self._call_gemini(client, api_key, system_prompt, user_prompt)
        if provider == "openai_compatible":
            return self._call_openai_compatible(client, api_key, system_prompt, user_prompt)
        raise ValueError(f"Unsupported LLM provider: {provider}")

    def _call_anthropic(
        self,
        client: httpx.Client,
        api_key: str,
        system_prompt: str,
        user_prompt: str,
    ) -> str:
        resp = client.post(
            "https://api.anthropic.com/v1/messages",
            headers={
                "x-api-key": api_key,
                "anthropic-version": "2023-06-01",
                "content-type": "application/json",
            },
            json={
                "model": self.model_name,
                "max_tokens": 16000,
                "system": system_prompt,
                "messages": [{"role": "user", "content": user_prompt}],
            },
        )
        resp.raise_for_status()
        data = resp.json()
        blocks = data.get("content", [])
        text_parts = [b.get("text", "") for b in blocks if isinstance(b, dict) and b.get("type") == "text"]
        return "\n".join(part for part in text_parts if part)

    def _call_openai(
        self,
        client: httpx.Client,
        api_key: str,
        system_prompt: str,
        user_prompt: str,
    ) -> str:
        resp = client.post(
            "https://api.openai.com/v1/chat/completions",
            headers={
                "Authorization": f"Bearer {api_key}",
                "content-type": "application/json",
            },
            json={
                "model": self.model_name,
                "response_format": {"type": "json_object"},
                "messages": [
                    {"role": "system", "content": system_prompt},
                    {"role": "user", "content": user_prompt},
                ],
            },
        )
        resp.raise_for_status()
        data = resp.json()
        return str(data["choices"][0]["message"]["content"])

    def _call_openai_compatible(
        self,
        client: httpx.Client,
        api_key: str,
        system_prompt: str,
        user_prompt: str,
    ) -> str:
        """Call any server that speaks the OpenAI chat API (OpenRouter, Groq, Ollama...)."""
        base = api_base(self.settings.llm_base_url)
        headers = {"content-type": "application/json"}
        if api_key:
            headers["Authorization"] = f"Bearer {api_key}"
        resp = client.post(
            f"{base}/chat/completions",
            headers=headers,
            json={
                "model": self.model_name,
                "messages": [
                    {"role": "system", "content": system_prompt},
                    {"role": "user", "content": user_prompt},
                ],
            },
        )
        resp.raise_for_status()
        return str(resp.json()["choices"][0]["message"]["content"])

    def _call_gemini(
        self,
        client: httpx.Client,
        api_key: str,
        system_prompt: str,
        user_prompt: str,
    ) -> str:
        url = (
            f"https://generativelanguage.googleapis.com/v1beta/models/"
            f"{self.model_name}:generateContent"
        )
        resp = client.post(
            url,
            headers={"x-goog-api-key": api_key, "content-type": "application/json"},
            json={
                "systemInstruction": {"parts": [{"text": system_prompt}]},
                "contents": [{"role": "user", "parts": [{"text": user_prompt}]}],
                "generationConfig": {"responseMimeType": "application/json"},
            },
        )
        resp.raise_for_status()
        data = resp.json()
        parts = data["candidates"][0]["content"]["parts"]
        return str(parts[0]["text"])


_LOGIN_COMMANDS: dict[str, tuple[list[str], list[str]]] = {
    "claude_cli": (["claude", "auth", "login"], ["claude", "auth", "status"]),
    "codex_cli": (["codex", "login"], ["codex", "login", "status"]),
}


def cli_signed_in(provider: str) -> bool | None:
    """Return the CLI sign-in state, or None when it cannot be checked."""
    commands = _LOGIN_COMMANDS.get(provider)
    if commands is None or shutil.which(commands[1][0]) is None:
        return None
    try:
        return subprocess.run(commands[1], capture_output=True, timeout=15).returncode == 0
    except (OSError, subprocess.TimeoutExpired):
        return None


def start_cli_login(provider: str) -> bool | None:
    """Open the vendor's own browser sign-in. Selkie never sees the password or token.

    Return None when the app is not installed, and False when it stops with an error at once.
    """
    commands = _LOGIN_COMMANDS.get(provider)
    if commands is None or shutil.which(commands[0][0]) is None:
        return None
    proc = subprocess.Popen(
        commands[0],
        stdin=subprocess.DEVNULL,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )
    try:
        return proc.wait(timeout=3) == 0
    except subprocess.TimeoutExpired:
        return True
