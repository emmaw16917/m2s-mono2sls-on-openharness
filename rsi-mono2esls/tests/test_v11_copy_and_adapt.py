"""Unit tests for V11 Copy-and-Adapt priority and C1 mutation-loop discipline."""
from __future__ import annotations

from pathlib import Path

from rsi_mono2esls.coord.prompts import STAGE_SUMMARIES


def test_rsi_developer_prompt_enforces_copy_and_adapt_and_forbids_mutation_loops() -> None:
    agent_md = Path(__file__).resolve().parents[1] / "agents" / "rsi-developer.md"
    text = agent_md.read_text(encoding="utf-8")
    assert "Copy-and-Adapt" in text
    assert "framework-free" in text
    assert "变异测试" in text
    assert "max_turns" in text


def test_stage_summaries_c1_and_c1_unit_enforce_copy_and_adapt_and_forbid_mutation_loops() -> None:
    for stage in ("C1_UNIT", "C1"):
        goal = STAGE_SUMMARIES[stage]
        assert "Copy-and-Adapt" in goal
        assert "framework-free" in goal
        assert "变异测试" in goal
        assert "submit_task" in goal
