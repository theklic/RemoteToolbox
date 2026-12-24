"""User-defined tool types: config, the @tool(type=...) label, and the generated
system-prompt section. The framework ships no types, so names here are arbitrary.
"""

from __future__ import annotations

import asyncio
import logging
from pathlib import Path
from textwrap import dedent

import pytest
from pydantic import ValidationError

from remotetoolbox.config import AgentConfig, Config, ToolsConfig, load_config
from remotetoolbox.llm.base import LLMBackend, LLMMessage
from remotetoolbox.orchestrator import Orchestrator
from remotetoolbox.tooling import Toolset, load_tools

TOOLS = dedent(
    """
    from remotetoolbox import tool

    @tool(type="garden", description="Water a zone.")
    def water() -> str:
        return "watered"

    @tool(type="recipes", description="Find a recipe.")
    def find_recipe() -> str:
        return "soup"

    @tool(type="garden", description="Read the soil sensor.")
    def soil() -> str:
        return "dry"

    @tool(description="No type.")
    def plain() -> str:
        return "plain"
    """
)


def _load(tmp_path: Path, types: dict) -> Toolset:
    (tmp_path / "t.py").write_text(TOOLS)
    return asyncio.run(load_tools(ToolsConfig(paths=[str(tmp_path)], types=types)))


class _Recorder(LLMBackend):
    def __init__(self) -> None:
        self.system = ""
        self.tools: list[dict] = []

    async def chat(self, messages, tools=None):
        self.system = messages[0].content
        self.tools = tools or []
        return LLMMessage(role="assistant", content="ok")


def _ask(toolset: Toolset, prompt: str = "You are a bot.") -> _Recorder:
    rec = _Recorder()
    asyncio.run(Orchestrator(rec, toolset, AgentConfig(system_prompt=prompt)).handle("c", "hi"))
    return rec


def test_no_types_are_built_in() -> None:
    assert Config().tools.types == {}


def test_prompt_groups_tools_by_type_in_config_order(tmp_path: Path) -> None:
    ts = _load(tmp_path, {"recipes": {"guidance": "Search first.\n"}, "garden": {}})
    rec = _ask(ts)
    assert rec.system.startswith("You are a bot.\n\n")
    assert rec.system.endswith(
        "Type: recipes\nGuidance: Search first.\nTools: find_recipe\n\n"
        "Type: garden\nTools: water, soil"
    )
    assert "plain" not in rec.system
    # Every tool stays callable, typed or not.
    assert {t["function"]["name"] for t in rec.tools} == {"water", "find_recipe", "soil", "plain"}


def test_prompt_is_unchanged_without_types(tmp_path: Path) -> None:
    prompt = "You are a bot.\n"
    assert _ask(_load(tmp_path, {}), prompt).system == prompt


def test_type_without_loaded_tools_is_left_out(tmp_path: Path) -> None:
    ts = _load(tmp_path, {"unused": {"guidance": "Never shown."}})
    assert ts.type_instructions() == ""


def test_undefined_type_warns_once_and_tools_still_work(tmp_path: Path, caplog) -> None:
    with caplog.at_level(logging.WARNING):
        ts = _load(tmp_path, {"recipes": {}})
    warnings = [r.getMessage() for r in caplog.records if "not defined in tools.types" in r.getMessage()]
    assert len(warnings) == 1
    assert all(word in warnings[0] for word in ("garden", "water", "soil"))
    assert "garden" not in ts.type_instructions()
    assert asyncio.run(ts.call("water", {})) == "watered"


def test_types_load_from_yaml_including_a_bare_name(tmp_path: Path) -> None:
    path = tmp_path / "config.yaml"
    path.write_text("tools:\n  types:\n    garden:\n    recipes:\n      guidance: Search first.\n")
    types = load_config(path, tmp_path / "none.env").tools.types
    assert types["garden"].guidance == ""
    assert types["recipes"].guidance == "Search first."


def test_unknown_type_setting_is_rejected() -> None:
    with pytest.raises(ValidationError):
        ToolsConfig.model_validate({"types": {"garden": {"guidence": "typo"}}})
