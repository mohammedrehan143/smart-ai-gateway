"""Regression tests for independent Execution Mode (/mode) and Model Intelligence (/intelligence) selectors."""

from __future__ import annotations

from io import StringIO
from rich.console import Console
from typer.testing import CliRunner

from app.orchestration.agents import RouterBridge
from app.orchestration.models import AgentDefinition, AgentRole, WorkflowTask
from smart_ai_cli.client import GatewayClient
from smart_ai_cli.config import ConfigManager
from smart_ai_cli.main import app
from smart_ai_cli.mode_selector import (
    EXECUTION_MODE_OPTIONS,
    INTELLIGENCE_MODE_OPTIONS,
    build_selector_panel,
    select_execution_mode_interactive,
    select_intelligence_mode_interactive,
)

runner = CliRunner(env={"COLUMNS": "200"})


def _render_panel_text(panel) -> str:
    buf = StringIO()
    temp_console = Console(file=buf, width=120, force_terminal=False)
    temp_console.print(panel)
    return buf.getvalue()


def test_selector_panel_renders_options_and_active_badge():
    exec_text = _render_panel_text(
        build_selector_panel("Execution Mode (/mode)", EXECUTION_MODE_OPTIONS, 1, "normal", interactive=True)
    )
    assert "Execution Mode (/mode)" in exec_text
    assert "Normal" in exec_text
    assert "Auto" in exec_text
    assert "Orchestrate" in exec_text
    assert "● ACTIVE" in exec_text

    intel_text = _render_panel_text(
        build_selector_panel(
            "Model Intelligence Mode (/intelligence)",
            INTELLIGENCE_MODE_OPTIONS,
            3,
            "strong",
            interactive=True,
        )
    )
    for label in ("Auto", "Fast", "Balanced", "Strong", "Expert"):
        assert label in intel_text
    assert "● ACTIVE" in intel_text


def test_interactive_selector_arrow_navigation_enter_and_esc():
    # Start on 'normal' (index 0); DOWN -> 'auto' (1), DOWN -> 'orchestrate' (2), ENTER
    keys_down = iter(["DOWN", "DOWN", "ENTER"])
    assert select_execution_mode_interactive("normal", key_reader=lambda: next(keys_down)) == "orchestrate"

    # Start on 'normal' (index 0); UP wraps to 'orchestrate' (2), ENTER
    keys_wrap = iter(["UP", "ENTER"])
    assert select_execution_mode_interactive("normal", key_reader=lambda: next(keys_wrap)) == "orchestrate"

    # ESC cancels and returns None
    keys_esc = iter(["DOWN", "ESC"])
    assert select_execution_mode_interactive("normal", key_reader=lambda: next(keys_esc)) is None

    # Intelligence selector: start on 'auto' (0); DOWN x3 -> 'strong' (3), ENTER
    intel_keys = iter(["DOWN", "DOWN", "DOWN", "ENTER"])
    assert select_intelligence_mode_interactive("auto", key_reader=lambda: next(intel_keys)) == "strong"

    # Intelligence selector ESC cancels
    intel_esc = iter(["UP", "ESC"])
    assert select_intelligence_mode_interactive("auto", key_reader=lambda: next(intel_esc)) is None


def test_non_interactive_terminal_fallback_numbered_selection(monkeypatch):
    monkeypatch.setattr("smart_ai_cli.mode_selector.ChatPrompt.ask", lambda *a, **kw: "3")
    assert select_execution_mode_interactive("normal", force_interactive=False) == "orchestrate"

    monkeypatch.setattr("smart_ai_cli.mode_selector.ChatPrompt.ask", lambda *a, **kw: "5")
    assert select_intelligence_mode_interactive("auto", force_interactive=False) == "expert"

    # Empty or '0' cancels
    monkeypatch.setattr("smart_ai_cli.mode_selector.ChatPrompt.ask", lambda *a, **kw: "")
    assert select_execution_mode_interactive("normal", force_interactive=False) is None

    monkeypatch.setattr("smart_ai_cli.mode_selector.ChatPrompt.ask", lambda *a, **kw: "0")
    assert select_intelligence_mode_interactive("auto", force_interactive=False) is None


def test_chat_independent_mode_and_intelligence_switching_and_status(monkeypatch, tmp_path):
    cfg_mgr = ConfigManager(config_path=tmp_path / "config.json")
    monkeypatch.setattr("smart_ai_cli.commands.chat.default_config_manager", cfg_mgr)
    monkeypatch.setattr("smart_ai_cli.native_runner.default_config_manager", cfg_mgr)
    monkeypatch.setattr(GatewayClient, "verify_auth", lambda self: True)
    session_mode_calls = []
    monkeypatch.setattr(GatewayClient, "set_session_mode", lambda self, mode, user_id=None: session_mode_calls.append(mode) or mode)

    # Interactive selectors invoked when /mode or /intelligence has no arguments
    monkeypatch.setattr("smart_ai_cli.commands.chat.select_execution_mode_interactive", lambda active: "auto")
    monkeypatch.setattr("smart_ai_cli.commands.chat.select_intelligence_mode_interactive", lambda active: "strong")

    prompts = iter([
        "/mode",          # selects 'auto' execution mode
        "/intelligence",  # selects 'strong' intelligence mode
        "/status",        # should display AUTO execution + STRONG intelligence
        "/mode orchestrate",
        "/intelligence expert",
        "/status",        # should display ORCHESTRATE execution + EXPERT intelligence
        "/mode fast",     # legacy direct model intelligence command preserved
        "/status",        # execution mode must STILL be ORCHESTRATE!
        "/exit",
    ])
    monkeypatch.setattr("smart_ai_cli.commands.chat.ChatPrompt.ask", lambda *a, **kw: next(prompts))

    res = runner.invoke(app, ["chat", "--no-stream"])
    assert res.exit_code == 0
    assert "Execution Mode:     AUTO" in res.stdout
    assert "Model Intelligence: STRONG" in res.stdout
    assert "Execution Mode:     ORCHESTRATE" in res.stdout
    assert "Model Intelligence: EXPERT" in res.stdout
    assert "Model Intelligence: FAST" in res.stdout
    assert session_mode_calls == ["strong", "expert", "fast"]
    # Global config must remain untouched
    assert cfg_mgr.load_config().execution_mode == "normal"
    assert cfg_mgr.load_config().default_mode == "auto"


def test_chat_combined_auto_execution_with_strong_intelligence(monkeypatch, tmp_path):
    cfg_mgr = ConfigManager(config_path=tmp_path / "config.json")
    monkeypatch.setattr("smart_ai_cli.commands.chat.default_config_manager", cfg_mgr)
    monkeypatch.setattr("smart_ai_cli.native_runner.default_config_manager", cfg_mgr)
    monkeypatch.setattr(GatewayClient, "verify_auth", lambda self: True)
    monkeypatch.setattr(GatewayClient, "set_session_mode", lambda self, mode, user_id=None: mode)

    chat_calls = []
    orch_calls = []

    def mock_chat(self, messages, **kwargs):
        chat_calls.append(kwargs)
        return {
            "model": "mock-strong",
            "provider": "mock",
            "choices": [{"message": {"content": "HTTP 200 OK"}}],
            "usage": {"total_tokens": 12, "cost_estimate": 0.0002},
            "routing": {"reason": "Strong mode", "tier": "strong", "policy": kwargs.get("policy", "always_strong")},
            "latency_ms": 10,
            "cached": False,
        }

    monkeypatch.setattr(GatewayClient, "chat", mock_chat)
    monkeypatch.setattr(
        GatewayClient,
        "orchestrate_plan",
        lambda self, obj, **kwargs: {"workflow_id": "wf_comb", "tasks": [{"task_id": "t1", "name": "Plan", "agent_role": "planner"}]},
    )
    monkeypatch.setattr(
        GatewayClient,
        "orchestrate_execute",
        lambda self, obj, **kwargs: (
            orch_calls.append(kwargs)
            or {
                "workflow_id": "wf_comb",
                "status": "COMPLETED",
                "total_tokens": 50,
                "total_cost_usd": 0.001,
                "final_output": "Orchestrated output",
            }
        ),
    )
    monkeypatch.setattr(GatewayClient, "orchestrate_trace", lambda self, wf_id: {"tasks": [], "timeline": []})

    prompts = iter([
        "/mode auto",
        "/intelligence strong",
        "What is HTTP 200?",
        "Build a full-stack application with authentication, database and frontend",
        "/exit",
    ])
    monkeypatch.setattr("smart_ai_cli.commands.chat.ChatPrompt.ask", lambda *a, **kw: next(prompts))

    res = runner.invoke(app, ["chat", "--no-stream"])
    assert res.exit_code == 0
    assert "Auto-mode selected: NORMAL" in res.stdout
    assert "Auto-mode selected: ORCHESTRATION" in res.stdout
    assert len(chat_calls) == 1
    assert chat_calls[0]["mode"] == "strong"
    assert chat_calls[0]["policy"] == "always_strong"
    assert len(orch_calls) == 1
    assert orch_calls[0]["user_preference"] == "strong"


def test_router_bridge_propagates_intelligence_and_respects_budget_and_tools():
    bridge = RouterBridge()
    coding_agent = AgentDefinition(
        agent_id="agent_coding",
        name="Coding Agent",
        role=AgentRole.CODING,
        description="Writes production code",
        system_instructions="Write clean code.",
    )
    task_with_tools = WorkflowTask(
        task_id="t_code",
        name="Implement module",
        description="Implement feature module",
        agent_role=AgentRole.CODING,
        tools=["write_file"],
    )

    sel_strong = bridge.select_model_for_task(
        task=task_with_tools,
        agent=coding_agent,
        user_id="test_user",
        user_preference="strong",
    )
    assert sel_strong.tier == "strong"
    assert sel_strong.routing_decision.selected_mode == "strong"

    sel_expert = bridge.select_model_for_task(
        task=task_with_tools,
        agent=coding_agent,
        user_id="test_user",
        user_preference="expert",
    )
    assert sel_expert.tier == "strong"
    assert sel_expert.routing_decision.selected_mode == "expert"

    # Low budget safeguard (< $0.05) must still override to cost_optimized
    sel_low_budget = bridge.select_model_for_task(
        task=task_with_tools,
        agent=coding_agent,
        user_id="test_user",
        user_preference="strong",
        budget_remaining_usd=0.01,
    )
    assert sel_low_budget.routing_decision.strategy == "cost_optimized"
