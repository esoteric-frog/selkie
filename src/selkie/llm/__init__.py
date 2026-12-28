"""Pluggable LLM client package for Selkie."""

from selkie.llm.client import LLMClient, detect_available_cli_providers

__all__ = ["LLMClient", "detect_available_cli_providers"]
