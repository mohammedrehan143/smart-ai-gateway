"""Native unified prompt runner for Smart AI CLI (normal, auto, and orchestrate modes)."""

from __future__ import annotations

import sys
from typing import Any, Dict, Optional
import typer
from rich.table import Table

from smart_ai_cli.classifier import classify_task_complexity
from smart_ai_cli.client import (
    AuthenticationError,
    GatewayClient,
    GatewayClientError,
    GatewayConnectionError,
)
from smart_ai_cli.config import default_config_manager
from smart_ai_cli.ui import console, print_chat_metadata, print_error, print_success


def _render_task_table(wf: Dict[str, Any], trace: Optional[Dict[str, Any]] = None) -> None:
    tasks = (trace or {}).get("tasks") or wf.get("tasks") or []
    if not tasks:
        return
    table = Table(title=f"Workflow {wf.get('workflow_id')} Tasks")
    table.add_column("Task", style="cyan")
    table.add_column("Agent", style="green")
    table.add_column("Model", style="magenta")
    table.add_column("Status", style="bold")
    table.add_column("Tokens")
    table.add_column("Cost")
    for t in tasks:
        table.add_row(
            f"{t.get('task_id')}: {t.get('name')}",
            str(t.get("agent_role", "-")),
            str(t.get("selected_model") or "-"),
            str(t.get("status", "-")),
            str(t.get("tokens_used", 0)),
            f"${float(t.get('estimated_cost', 0.0)):.6f}",
        )
    console.print(table)


def execute_native_prompt(
    prompt: str,
    mode: Optional[str] = None,
    client: Optional[GatewayClient] = None,
    intelligence_mode: Optional[str] = None,
    skip_analysis_banner: bool = False,
) -> Optional[str]:
    """Executes a user prompt in normal, auto, or orchestrate mode using the existing gateway backend."""
    cfg = default_config_manager.load_config()
    raw_mode = mode if mode is not None else (getattr(cfg, "execution_mode", "normal") or "normal")
    selected_mode = raw_mode.strip().lower()
    if selected_mode not in ("normal", "auto", "orchestrate"):
        print_error(f"Invalid mode '{selected_mode}'. Must be one of: normal, auto, orchestrate.")
        raise typer.Exit(code=1)

    saved_intelligence = (intelligence_mode or getattr(cfg, "default_mode", "auto") or "auto").strip().lower()

    gw = client or GatewayClient()

    effective_mode = selected_mode
    if selected_mode == "auto":
        console.print("[bold cyan][SMART AI][/] Analyzing task...")
        classification = classify_task_complexity(prompt)
        effective_mode = classification.execution_mode
        mode_label = "ORCHESTRATION" if effective_mode == "orchestrate" else "NORMAL"
        console.print(f"[bold cyan][SMART AI][/] Auto-mode selected: [bold]{mode_label}[/] ({classification.reason})")

    effective_intelligence = "strong" if effective_mode == "orchestrate" else saved_intelligence

    try:
        if effective_mode == "normal":
            resp = gw.chat(
                messages=[{"role": "user", "content": prompt}],
                policy=cfg.default_policy,
                mode=effective_intelligence,
                temperature=cfg.default_temperature,
            )
            choices = resp.get("choices", [])
            content = choices[0].get("message", {}).get("content", "") if choices else ""
            console.print(content)
            usage = resp.get("usage", {})
            routing = resp.get("routing", {})
            print_chat_metadata(
                model=resp.get("model", "unknown"),
                tier=routing.get("tier", "unknown"),
                policy=routing.get("policy", cfg.default_policy),
                latency_ms=resp.get("latency_ms", 0),
                tokens=usage.get("total_tokens", 0),
                cost=usage.get("cost_estimate") or usage.get("estimated_cost") or 0.0,
                cached=resp.get("cached", False),
                reason=routing.get("reason", ""),
                provider=resp.get("provider", "unknown"),
            )
            return content

        # ORCHESTRATE MODE
        if selected_mode != "auto" and not skip_analysis_banner:
            console.print("[bold cyan][SMART AI][/] Analyzing task...")
        console.print("[bold cyan][SMART AI][/] Execution mode: [bold green]ORCHESTRATION[/]")
        console.print("[bold cyan][SMART AI][/] Activating [bold magenta]STRONG[/] intelligence...")
        console.print(
            f"[bold cyan][SMART AI][/] Effective intelligence: [bold magenta]{effective_intelligence.upper()}[/]"
        )
        console.print("[bold cyan][SMART AI][/] Generating workflow...")
        plan = gw.orchestrate_plan(prompt)

        console.print("[bold cyan][SMART AI][/] Assigning agents...")
        for t in plan.get("tasks", []):
            console.print(f"  • [cyan]{t['task_id']}[/] ({t['name']}) -> [green]{t['agent_role']}[/]")

        console.print("[bold cyan][SMART AI][/] Executing workflow...")
        wf = gw.orchestrate_execute(prompt, user_preference=effective_intelligence)
        wf_id = wf.get("workflow_id", "")

        # Interactive approval loop if paused at a human-in-the-loop checkpoint
        while wf.get("status") == "AWAITING_APPROVAL":
            pending = wf.get("pending_approvals", [])
            reason = pending[0].get("reason") if pending else "Human approval required."
            console.print(f"\n[bold yellow][SMART AI] Workflow {wf_id} paused for approval:[/] {reason}")
            if not sys.stdin.isatty():
                console.print(
                    f"[dim]Run `smartai orchestrate approve {wf_id}` or `smartai orchestrate reject {wf_id}`[/]"
                )
                break
            action = typer.prompt("Action ([a]pprove / [r]eject / [l]ogs / [c]ancel)", default="a").strip().lower()
            if action in ("a", "approve"):
                wf = gw.orchestrate_approve(wf_id)
            elif action in ("r", "reject"):
                wf = gw.orchestrate_reject(wf_id)
            elif action in ("c", "cancel"):
                wf = gw.orchestrate_cancel(wf_id)
            elif action in ("l", "logs"):
                trace_info = gw.orchestrate_trace(wf_id)
                for entry in trace_info.get("timeline", []):
                    console.print(f"  [dim]{entry.get('event_type')}[/] {entry.get('message')}")

        trace: Optional[Dict[str, Any]] = None
        if wf_id:
            try:
                trace = gw.orchestrate_trace(wf_id)
            except Exception:
                trace = None

        _render_task_table(wf, trace)
        console.print(
            f"\n[bold green]Workflow ID:[/] {wf_id} | "
            f"[bold]Status:[/] {wf.get('status')} | "
            f"[bold]Tokens:[/] {wf.get('total_tokens', 0)} | "
            f"[bold]Cost:[/] ${float(wf.get('total_cost_usd', 0.0)):.6f}"
        )
        if wf.get("final_output"):
            console.print("\n" + str(wf["final_output"]))
        elif wf.get("error"):
            print_error(str(wf["error"]))
            raise typer.Exit(code=1)
        else:
            print_success(f"Workflow {wf_id} status: {wf.get('status')}")

        console.print("\n[bold cyan][SMART AI][/] Workflow completed.")
        console.print(
            f"[bold cyan][SMART AI][/] Effective intelligence: [bold magenta]{effective_intelligence.upper()}[/]"
        )
        console.print(
            f"[bold cyan][SMART AI][/] Your saved intelligence preference remains: [bold green]{saved_intelligence.upper()}[/]"
        )
        return str(wf.get("final_output") or "")

    except AuthenticationError as exc:
        print_error(str(exc), hint="Run 'smartai login' to configure your gateway API key.")
        raise typer.Exit(code=1)
    except GatewayConnectionError as exc:
        print_error(str(exc), hint=f"Ensure Smart AI Gateway is running at {cfg.gateway_url}.")
        raise typer.Exit(code=1)
    except GatewayClientError as exc:
        print_error(str(exc))
        raise typer.Exit(code=1)
