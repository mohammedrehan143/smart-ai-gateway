"""Orchestration CLI command group (`smartai orchestrate ...`)."""

from __future__ import annotations

from typing import Optional
import typer
from rich.table import Table

from smart_ai_cli.client import GatewayClient, GatewayClientError
from smart_ai_cli.ui import console, print_error, print_success

app = typer.Typer(help="Intelligent AI Orchestration Engine commands.", no_args_is_help=True)


def _get_client() -> GatewayClient:
    return GatewayClient()


@app.command("plan")
def plan_cmd(
    objective: str = typer.Argument(..., help="High-level objective to decompose into a DAG."),
    budget: float = typer.Option(2.0, "--budget", help="Maximum workflow budget in USD."),
) -> None:
    """Decompose an objective into a validated multi-agent DAG plan without executing."""
    try:
        data = _get_client().orchestrate_plan(objective, max_budget_usd=budget)
        console.print(f"[bold cyan]Workflow Plan:[/] {data.get('workflow_id')} ({data.get('complexity')})")
        console.print(f"[dim]{data.get('rationale', '')}[/]")
        table = Table(title="Planned Tasks")
        table.add_column("Task ID", style="cyan")
        table.add_column("Name")
        table.add_column("Agent Role", style="green")
        table.add_column("Dependencies")
        table.add_column("Approval")
        for t in data.get("tasks", []):
            table.add_row(
                t["task_id"],
                t["name"],
                t["agent_role"],
                ", ".join(t.get("dependencies", [])) or "-",
                "YES" if t.get("requires_approval") else "no",
            )
        console.print(table)
    except GatewayClientError as exc:
        print_error(str(exc))
        raise typer.Exit(1)


@app.command("run")
def run_cmd(
    objective: str = typer.Argument(..., help="Objective to plan and execute across multi-agent DAG."),
    preference: str = typer.Option("balanced", "--preference", "-p", help="Routing preference."),
    budget: float = typer.Option(2.0, "--budget", help="Maximum workflow budget in USD."),
) -> None:
    """Plan and execute a multi-agent orchestration workflow."""
    try:
        data = _get_client().orchestrate_execute(objective, user_preference=preference, max_budget_usd=budget)
        console.print(
            f"[bold green]Workflow:[/] {data.get('workflow_id')} | "
            f"[bold]Status:[/] {data.get('status')} | "
            f"[bold]Cost:[/] ${data.get('total_cost_usd', 0.0):.6f}"
        )
        if data.get("final_output"):
            console.print(data["final_output"])
        elif data.get("status") == "AWAITING_APPROVAL":
            console.print(f"[cyan]Paused for human approval. Run: smartai orchestrate approve {data.get('workflow_id')}[/]")
    except GatewayClientError as exc:
        print_error(str(exc))
        raise typer.Exit(1)


@app.command("workflows")
def workflows_cmd(
    limit: int = typer.Option(20, "--limit", help="Maximum workflows to list."),
) -> None:
    """List orchestration workflows."""
    try:
        data = _get_client().orchestrate_list_workflows(limit=limit)
        table = Table(title="Orchestration Workflows")
        table.add_column("Workflow ID", style="cyan")
        table.add_column("Status", style="bold")
        table.add_column("Cost (USD)")
        table.add_column("Objective")
        for w in data.get("items", []):
            table.add_row(
                w["workflow_id"],
                w["status"],
                f"${w.get('total_cost_usd', 0.0):.6f}",
                (w.get("objective") or "")[:60],
            )
        console.print(table)
    except GatewayClientError as exc:
        print_error(str(exc))
        raise typer.Exit(1)


@app.command("inspect")
def inspect_cmd(workflow_id: str = typer.Argument(..., help="Workflow ID to inspect.")) -> None:
    """Inspect a workflow and its tasks."""
    try:
        data = _get_client().orchestrate_inspect(workflow_id)
        console.print(f"[bold cyan]{data['workflow_id']}[/] — Status: [bold]{data['status']}[/] — Cost: ${data.get('total_cost_usd', 0):.6f}")
        for t in data.get("tasks", []):
            console.print(
                f"  • [cyan]{t['task_id']}[/] ({t['name']}) [{t['status']}] "
                f"agent={t['agent_role']} model={t.get('selected_model') or '-'}"
            )
    except GatewayClientError as exc:
        print_error(str(exc))
        raise typer.Exit(1)


@app.command("logs")
def logs_cmd(workflow_id: str = typer.Argument(..., help="Workflow ID for execution trace logs.")) -> None:
    """Show execution trace logs for a workflow."""
    try:
        data = _get_client().orchestrate_trace(workflow_id)
        for entry in data.get("timeline", []):
            console.print(
                f"[dim]{entry.get('event_type')}[/] "
                f"[cyan]{entry.get('task_id') or '-'}[/] "
                f"{entry.get('message')}"
            )
    except GatewayClientError as exc:
        print_error(str(exc))
        raise typer.Exit(1)


@app.command("cancel")
def cancel_cmd(workflow_id: str = typer.Argument(..., help="Workflow ID to cancel.")) -> None:
    """Cancel a running or pending workflow."""
    try:
        data = _get_client().orchestrate_cancel(workflow_id)
        print_success(f"Workflow {workflow_id} -> {data.get('status')}")
    except GatewayClientError as exc:
        print_error(str(exc))
        raise typer.Exit(1)


@app.command("resume")
def resume_cmd(workflow_id: str = typer.Argument(..., help="Workflow ID to resume.")) -> None:
    """Resume a paused or pending workflow."""
    try:
        data = _get_client().orchestrate_resume(workflow_id)
        print_success(f"Workflow {workflow_id} -> {data.get('status')}")
    except GatewayClientError as exc:
        print_error(str(exc))
        raise typer.Exit(1)


@app.command("approve")
def approve_cmd(
    workflow_id: str = typer.Argument(..., help="Workflow ID awaiting approval."),
    note: Optional[str] = typer.Option(None, "--note", help="Optional approval note."),
) -> None:
    """Approve a pending human-in-the-loop checkpoint and resume execution."""
    try:
        data = _get_client().orchestrate_approve(workflow_id, note=note)
        print_success(f"Approved {workflow_id} -> {data.get('status')}")
    except GatewayClientError as exc:
        print_error(str(exc))
        raise typer.Exit(1)


@app.command("reject")
def reject_cmd(
    workflow_id: str = typer.Argument(..., help="Workflow ID awaiting approval."),
    note: Optional[str] = typer.Option(None, "--note", help="Optional rejection reason."),
) -> None:
    """Reject a pending human-in-the-loop checkpoint."""
    try:
        data = _get_client().orchestrate_reject(workflow_id, note=note)
        console.print(f"[yellow]Rejected {workflow_id} -> {data.get('status')}[/]")
    except GatewayClientError as exc:
        print_error(str(exc))
        raise typer.Exit(1)


@app.command("agents")
def agents_cmd() -> None:
    """List registered orchestration agents."""
    try:
        data = _get_client().orchestrate_agents()
        table = Table(title="Orchestration Agents")
        table.add_column("Agent ID", style="cyan")
        table.add_column("Name")
        table.add_column("Role", style="green")
        table.add_column("Tools")
        for a in data.get("agents", []):
            table.add_row(a["agent_id"], a["name"], a["role"], ", ".join(a.get("available_tools", [])) or "-")
        console.print(table)
    except GatewayClientError as exc:
        print_error(str(exc))
        raise typer.Exit(1)
