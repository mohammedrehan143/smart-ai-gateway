"""Tests for Native Intelligent CLI Integration (normal, auto, orchestrate modes & flags)."""

from __future__ import annotations

from typer.testing import CliRunner

from smart_ai_cli.classifier import classify_task_complexity
from smart_ai_cli.client import AuthenticationError, GatewayClient, GatewayConnectionError
from smart_ai_cli.config import ConfigManager
from smart_ai_cli.main import app

runner = CliRunner(env={"COLUMNS": "200"})


def test_classifier_does_not_rely_solely_on_length():
    # Long but single-capability conversational prompt -> normal
    long_simple = "Please explain what Python is. " * 25
    res_simple = classify_task_complexity(long_simple)
    assert res_simple.execution_mode == "normal"

    # Concise multi-capability prompt with dependencies -> orchestrate
    concise_complex = "Build a full-stack application with authentication, database and frontend"
    res_complex = classify_task_complexity(concise_complex)
    assert res_complex.execution_mode == "orchestrate"
    assert res_complex.score >= 3


def test_native_prompt_normal_and_forced_normal(monkeypatch, tmp_path):
    cfg_mgr = ConfigManager(config_path=tmp_path / "config.json")
    monkeypatch.setattr("smart_ai_cli.native_runner.default_config_manager", cfg_mgr)

    chat_calls = []

    def mock_chat(self, messages, **kwargs):
        chat_calls.append(messages[0]["content"])
        return {
            "model": "mock-cheap",
            "provider": "mock",
            "choices": [{"message": {"content": "4"}}],
            "usage": {"total_tokens": 12, "cost_estimate": 0.0001},
            "routing": {"reason": "Simple query", "tier": "cheap"},
            "latency_ms": 15,
            "cached": False,
        }

    monkeypatch.setattr(GatewayClient, "chat", mock_chat)

    # Default execution_mode is normal
    res1 = runner.invoke(app, ["What is 2+2?"])
    assert res1.exit_code == 0
    assert "4" in res1.stdout

    # Forced normal mode even on a complex prompt
    res2 = runner.invoke(app, ["--mode", "normal", "Build a full-stack application with authentication, database and frontend"])
    assert res2.exit_code == 0
    assert len(chat_calls) == 2


def test_native_prompt_auto_mode_routes_simple_and_complex(monkeypatch, tmp_path):
    cfg_mgr = ConfigManager(config_path=tmp_path / "config.json")
    monkeypatch.setattr("smart_ai_cli.native_runner.default_config_manager", cfg_mgr)

    monkeypatch.setattr(
        GatewayClient,
        "chat",
        lambda self, messages, **kwargs: {
            "model": "mock-cheap",
            "provider": "mock",
            "choices": [{"message": {"content": "HTTP 200 OK"}}],
            "usage": {"total_tokens": 10, "cost_estimate": 0.0},
            "routing": {"reason": "Simple", "tier": "cheap"},
            "latency_ms": 5,
            "cached": False,
        },
    )
    monkeypatch.setattr(
        GatewayClient,
        "orchestrate_plan",
        lambda self, obj, **kwargs: {
            "workflow_id": "wf_auto_1",
            "tasks": [
                {"task_id": "task_1", "name": "Architecture Plan", "agent_role": "planner"},
                {"task_id": "task_2", "name": "Implement Solution", "agent_role": "coding"},
            ],
        },
    )
    monkeypatch.setattr(
        GatewayClient,
        "orchestrate_execute",
        lambda self, obj, **kwargs: {
            "workflow_id": "wf_auto_1",
            "status": "COMPLETED",
            "total_tokens": 120,
            "total_cost_usd": 0.002,
            "final_output": "Full-stack app generated.",
        },
    )
    monkeypatch.setattr(
        GatewayClient,
        "orchestrate_trace",
        lambda self, wf_id: {
            "tasks": [
                {"task_id": "task_1", "name": "Architecture Plan", "agent_role": "planner", "selected_model": "mock-strong", "status": "COMPLETED", "tokens_used": 60, "estimated_cost": 0.001},
                {"task_id": "task_2", "name": "Implement Solution", "agent_role": "coding", "selected_model": "mock-strong", "status": "COMPLETED", "tokens_used": 60, "estimated_cost": 0.001},
            ],
            "timeline": [],
        },
    )

    # Simple -> NORMAL
    res_simple = runner.invoke(app, ["--mode", "auto", "What is HTTP 200?"])
    assert res_simple.exit_code == 0
    assert "Auto-mode selected: NORMAL" in res_simple.stdout
    assert "HTTP 200 OK" in res_simple.stdout

    # Complex -> ORCHESTRATION
    res_complex = runner.invoke(
        app,
        ["--mode", "auto", "Build a full-stack application with authentication, database and frontend"],
    )
    assert res_complex.exit_code == 0
    assert "Auto-mode selected: ORCHESTRATION" in res_complex.stdout
    assert "Execution mode: ORCHESTRATION" in res_complex.stdout
    assert "wf_auto_1" in res_complex.stdout
    assert "Full-stack app generated." in res_complex.stdout


def test_forced_orchestrate_mode_and_flags(monkeypatch, tmp_path):
    cfg_mgr = ConfigManager(config_path=tmp_path / "config.json")
    monkeypatch.setattr("smart_ai_cli.native_runner.default_config_manager", cfg_mgr)

    monkeypatch.setattr(
        GatewayClient,
        "orchestrate_plan",
        lambda self, obj, **kwargs: {"workflow_id": "wf_forced", "tasks": [{"task_id": "t1", "name": "Analyze", "agent_role": "analysis"}]},
    )
    monkeypatch.setattr(
        GatewayClient,
        "orchestrate_execute",
        lambda self, obj, **kwargs: {"workflow_id": "wf_forced", "status": "COMPLETED", "total_tokens": 50, "total_cost_usd": 0.001, "final_output": "Done."},
    )
    monkeypatch.setattr(GatewayClient, "orchestrate_trace", lambda self, wf_id: {"tasks": [], "timeline": []})
    monkeypatch.setattr(
        GatewayClient,
        "orchestrate_agents",
        lambda self: {"agents": [{"agent_id": "agent_planner", "name": "Planner Agent", "role": "planner", "available_tools": ["lookup"]}]},
    )
    monkeypatch.setattr(GatewayClient, "health_live", lambda self: {"status": "online"})
    monkeypatch.setattr(GatewayClient, "health_ready", lambda self: {"status": "ready", "database": "connected"})

    res_orch = runner.invoke(app, ["--mode", "orchestrate", "Explain caching"])
    assert res_orch.exit_code == 0
    assert "wf_forced" in res_orch.stdout

    res_agents = runner.invoke(app, ["--agents"])
    assert res_agents.exit_code == 0
    assert "Planner Agent" in res_agents.stdout

    res_status = runner.invoke(app, ["--status"])
    assert res_status.exit_code == 0
    assert "online" in res_status.stdout


def test_config_execution_mode_and_error_handling(monkeypatch, tmp_path):
    cfg_mgr = ConfigManager(config_path=tmp_path / "config.json")
    monkeypatch.setattr("smart_ai_cli.commands.config.default_config_manager", cfg_mgr)
    monkeypatch.setattr("smart_ai_cli.native_runner.default_config_manager", cfg_mgr)

    res_set = runner.invoke(app, ["config", "execution_mode", "auto"])
    assert res_set.exit_code == 0
    assert cfg_mgr.load_config().execution_mode == "auto"

    # Backend unavailable
    monkeypatch.setattr(
        GatewayClient,
        "chat",
        lambda self, *args, **kwargs: (_ for _ in ()).throw(GatewayConnectionError("Connection refused")),
    )
    res_conn = runner.invoke(app, ["--mode", "normal", "hi"])
    assert res_conn.exit_code == 1
    assert "Connection refused" in res_conn.output

    # Auth failure
    monkeypatch.setattr(
        GatewayClient,
        "chat",
        lambda self, *args, **kwargs: (_ for _ in ()).throw(AuthenticationError("Invalid API key")),
    )
    res_auth = runner.invoke(app, ["--mode", "normal", "hi"])
    assert res_auth.exit_code == 1
    assert "Invalid API key" in res_auth.output


def test_orchestrate_approve_reject_cancel_resume_commands(monkeypatch):
    monkeypatch.setattr(GatewayClient, "orchestrate_approve", lambda self, wf_id, note=None: {"workflow_id": wf_id, "status": "COMPLETED"})
    monkeypatch.setattr(GatewayClient, "orchestrate_reject", lambda self, wf_id, note=None: {"workflow_id": wf_id, "status": "CANCELLED"})
    monkeypatch.setattr(GatewayClient, "orchestrate_cancel", lambda self, wf_id: {"workflow_id": wf_id, "status": "CANCELLED"})
    monkeypatch.setattr(GatewayClient, "orchestrate_resume", lambda self, wf_id: {"workflow_id": wf_id, "status": "COMPLETED"})

    assert runner.invoke(app, ["orchestrate", "approve", "wf_1"]).exit_code == 0
    assert runner.invoke(app, ["orchestrate", "reject", "wf_1"]).exit_code == 0
    assert runner.invoke(app, ["orchestrate", "cancel", "wf_1"]).exit_code == 0
    assert runner.invoke(app, ["orchestrate", "resume", "wf_1"]).exit_code == 0


def test_cli_help_displays_all_registered_options():
    res = runner.invoke(app, ["--help"])
    assert res.exit_code == 0
    for opt in ("--version", "--mode", "--agents", "--status", "--help"):
        assert opt in res.output


def test_cli_missing_mode_value_does_not_call_gateway(monkeypatch):
    gateway_called = []

    def fail_if_called(self, *args, **kwargs):
        gateway_called.append(True)
        raise AssertionError("Gateway should not be called when --mode is missing a value")

    monkeypatch.setattr(GatewayClient, "chat", fail_if_called)
    monkeypatch.setattr(GatewayClient, "orchestrate_plan", fail_if_called)
    monkeypatch.setattr(GatewayClient, "orchestrate_execute", fail_if_called)

    for argv in (["--mode"], ["-m"], ["hello", "--mode"]):
        res = runner.invoke(app, argv)
        assert res.exit_code != 0
        assert "requires an argument" in res.output
        assert not gateway_called


def test_cli_positional_prompt_and_trailing_mode_option(monkeypatch, tmp_path):
    cfg_mgr = ConfigManager(config_path=tmp_path / "config.json")
    monkeypatch.setattr("smart_ai_cli.native_runner.default_config_manager", cfg_mgr)

    chat_prompts = []
    orch_prompts = []

    def mock_chat(self, messages, **kwargs):
        chat_prompts.append(messages[0]["content"])
        return {
            "model": "mock-cheap",
            "provider": "mock",
            "choices": [{"message": {"content": "ok"}}],
            "usage": {"total_tokens": 5, "cost_estimate": 0.0},
            "routing": {"reason": "Simple", "tier": "cheap"},
            "latency_ms": 1,
            "cached": False,
        }

    monkeypatch.setattr(GatewayClient, "chat", mock_chat)
    monkeypatch.setattr(
        GatewayClient,
        "orchestrate_plan",
        lambda self, obj, **kwargs: {"workflow_id": "wf_pos", "tasks": []},
    )
    monkeypatch.setattr(
        GatewayClient,
        "orchestrate_execute",
        lambda self, obj, **kwargs: (
            orch_prompts.append(obj)
            or {
                "workflow_id": "wf_pos",
                "status": "COMPLETED",
                "total_tokens": 10,
                "total_cost_usd": 0.0,
                "final_output": "done",
            }
        ),
    )
    monkeypatch.setattr(GatewayClient, "orchestrate_trace", lambda self, wf_id: {"tasks": [], "timeline": []})

    # Unquoted multi-word positional prompt
    res_unquoted = runner.invoke(app, ["what", "is", "2+2"])
    assert res_unquoted.exit_code == 0
    assert chat_prompts[-1] == "what is 2+2"

    # Trailing --mode after positional prompt for all three modes
    res_normal = runner.invoke(app, ["Explain", "HTTP", "--mode", "normal"])
    assert res_normal.exit_code == 0
    assert chat_prompts[-1] == "Explain HTTP"

    res_auto = runner.invoke(app, ["What is DNS?", "-m", "auto"])
    assert res_auto.exit_code == 0
    assert "Auto-mode selected: NORMAL" in res_auto.stdout
    assert chat_prompts[-1] == "What is DNS?"

    res_orch = runner.invoke(app, ["Explain caching", "--mode=orchestrate"])
    assert res_orch.exit_code == 0
    assert orch_prompts[-1] == "Explain caching"

    # Empty prompt should print help and not invoke gateway
    count_before = len(chat_prompts)
    res_empty = runner.invoke(app, [""])
    assert res_empty.exit_code == 0
    assert len(chat_prompts) == count_before
    assert "Usage:" in res_empty.stdout
