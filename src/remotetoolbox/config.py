"""Configuration loading: ``config.yaml`` + ``.env`` -> typed settings.

Secrets come from the environment (``.env``); everything else from
``config.yaml``. ``${VAR}`` references inside the YAML are expanded from the
environment so tokens never have to be written into the config file.
"""

from __future__ import annotations

import os
import re
from pathlib import Path
from typing import Any

import yaml
from pydantic import BaseModel, ConfigDict, Field, field_validator

try:
    from dotenv import load_dotenv
except ImportError:  # python-dotenv is a core dep, but degrade gracefully
    def load_dotenv(*_a: Any, **_k: Any) -> bool:  # type: ignore
        return False


_ENV_PATTERN = re.compile(r"\$\{([A-Z0-9_]+)\}")


# --- Typed config models -----------------------------------------------------


class _Strict(BaseModel):
    """Base for all config models. Rejects unknown keys so a typo'd or misplaced
    block (e.g. an `openai:` block put in the wrong place) errors loudly instead
    of being silently ignored."""

    model_config = ConfigDict(extra="forbid")


class TelegramConfig(_Strict):
    token: str = ""
    allowed_users: str = ""  # comma-separated user IDs
    # Directory for per-chat JSONL transcripts (one file per chat). Gitignored by
    # default; set "" to disable chat-history logging entirely.
    history_dir: str = "logs/telegram"

    @property
    def allowed_user_ids_ordered(self) -> list[int]:
        """Allowed user IDs in the order listed in ``allowed_users`` (deduped).

        Order matters: the first id is the default recipient for proactive
        messages, so this must follow the config, not set-iteration order.
        """
        seen: dict[int, None] = {}
        for x in self.allowed_users.split(","):
            if x.strip().isdigit():
                seen.setdefault(int(x), None)
        return list(seen)

    @property
    def allowed_user_ids(self) -> set[int]:
        return set(self.allowed_user_ids_ordered)


class ChatConfig(_Strict):
    adapter: str = "console"
    telegram: TelegramConfig = Field(default_factory=TelegramConfig)


class OllamaConfig(_Strict):
    host: str = "http://localhost:11434"
    model: str = "llama3.1"
    options: dict[str, Any] = Field(default_factory=dict)
    # Per-request timeout (seconds). Generation can be slow on modest hardware.
    request_timeout: float = 120.0
    # Model to use when the conversation holds a picture ("" = always use `model`).
    vision_model: str = ""


class OpenAIConfig(_Strict):
    """Any server with an OpenAI-style ``/v1/chat/completions`` (llama.cpp's
    llama-server, vLLM, LM Studio, ...)."""

    host: str = "http://localhost:8080"
    model: str = ""
    # Extra request fields sent as-is (e.g. temperature, max_tokens, chat_template_kwargs).
    options: dict[str, Any] = Field(default_factory=dict)
    request_timeout: float = 120.0
    # How long to keep retrying while the server is unreachable or still loading (503).
    wait_for_server: float = 60.0
    # Model to use when the conversation holds a picture ("" = always use `model`). Lets a
    # text-only model serve normal chat while a vision model loads only for pictures.
    vision_model: str = ""


class LLMConfig(_Strict):
    backend: str = "ollama"
    ollama: OllamaConfig = Field(default_factory=OllamaConfig)
    openai: OpenAIConfig = Field(default_factory=OpenAIConfig)


class AgentConfig(_Strict):
    system_prompt: str = "You are RemoteToolbox, a helpful self-hosted assistant."
    history_limit: int = 20
    # Max tool-call -> result -> model rounds per user message before a forced
    # final answer. Backend-neutral (lives here, not on a specific LLM config).
    max_tool_rounds: int = 6
    # How many user turns a picture stays attached (its own turn included), so follow-up
    # questions can still see it. After that it is swapped for a short text note.
    image_keep_turns: int = Field(default=3, ge=1)


class MCPServerConfig(_Strict):
    name: str
    command: str
    args: list[str] = Field(default_factory=list)
    env: dict[str, str] = Field(default_factory=dict)


class ToolTypeConfig(_Strict):
    """Settings for one user-defined tool type."""

    # Told to the model above the list of this type's tools ("" = just list them).
    guidance: str = ""
    # Ask the user before running this type's tools (a tool can override with
    # @tool(confirm=...)). Enforced by the orchestrator, not left to the model.
    confirm: bool = False


class ToolsConfig(_Strict):
    paths: list[str] = Field(default_factory=lambda: ["./tools"])
    mcp_servers: list[MCPServerConfig] = Field(default_factory=list)
    # Seconds before a single tool call is abandoned (0 = no limit). Stops one
    # hung tool from wedging a chat (and, since updates are sequential, all chats).
    call_timeout: float = 60.0
    # User-defined tool types, by name. None are built in and the names carry no
    # meaning to the framework; a tool joins one with @tool(type="<name>").
    types: dict[str, ToolTypeConfig] = Field(default_factory=dict)

    @field_validator("types", mode="before")
    @classmethod
    def _allow_bare_type_names(cls, value: Any) -> Any:
        """Let ``types: {notes: }`` (a name with nothing under it) mean "no settings"."""
        if isinstance(value, dict):
            return {name: {} if cfg is None else cfg for name, cfg in value.items()}
        return value


class LoggingConfig(_Strict):
    level: str = "INFO"


class Config(_Strict):
    chat: ChatConfig = Field(default_factory=ChatConfig)
    llm: LLMConfig = Field(default_factory=LLMConfig)
    agent: AgentConfig = Field(default_factory=AgentConfig)
    tools: ToolsConfig = Field(default_factory=ToolsConfig)
    logging: LoggingConfig = Field(default_factory=LoggingConfig)


# --- Loading -----------------------------------------------------------------


def _expand_env(value: Any) -> Any:
    """Recursively expand ``${VAR}`` references using os.environ."""
    if isinstance(value, str):
        return _ENV_PATTERN.sub(lambda m: os.environ.get(m.group(1), ""), value)
    if isinstance(value, list):
        return [_expand_env(v) for v in value]
    if isinstance(value, dict):
        return {k: _expand_env(v) for k, v in value.items()}
    return value


def load_config(
    config_path: str | os.PathLike[str] | None = None,
    env_path: str | os.PathLike[str] | None = None,
) -> Config:
    """Load .env into the environment, then parse config.yaml into a Config.

    Resolution order for the config file:
      1. ``config_path`` argument
      2. ``$RTB_CONFIG`` environment variable
      3. ``./config.yaml``
      4. built-in defaults (if no file exists at all)
    """
    load_dotenv(env_path or ".env")

    path = Path(config_path or os.environ.get("RTB_CONFIG", "config.yaml"))
    if path.exists():
        raw = yaml.safe_load(path.read_text()) or {}
    else:
        raw = {}

    return Config.model_validate(_expand_env(raw))
