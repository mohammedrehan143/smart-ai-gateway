"""Main CLI Entrypoint for Smart AI CLI."""

from __future__ import annotations

from typing import List, Optional
import click
import typer
from typer.core import TyperGroup

try:
    from dotenv import load_dotenv

    load_dotenv()
except Exception:
    pass

from smart_ai_cli import __app_name__, __version__
from smart_ai_cli.commands.benchmark import benchmark_cmd
from smart_ai_cli.commands.chat import ask_cmd, chat_cmd
from smart_ai_cli.commands.config import app as config_app
from smart_ai_cli.commands.cost import cost_cmd
from smart_ai_cli.commands.login import login_cmd, logout_cmd
from smart_ai_cli.commands.models import models_cmd
from smart_ai_cli.commands.orchestrate import agents_cmd as orch_agents_cmd
from smart_ai_cli.commands.orchestrate import app as orchestrate_app
from smart_ai_cli.commands.route import route_cmd
from smart_ai_cli.commands.status import status_cmd
from smart_ai_cli.commands.task import do_cmd, task_cmd
from smart_ai_cli.commands.usage import usage_cmd
from smart_ai_cli.native_runner import execute_native_prompt
from smart_ai_cli.ui import console


class SmartAIGroup(TyperGroup):
    """Custom TyperGroup allowing `smartai "your prompt"` alongside all subcommands."""

    def resolve_command(self, ctx: click.Context, args: List[str]):
        if args and not args[0].startswith("-") and args[0] not in self.commands:
            return "_native_prompt", self.commands["_native_prompt"], args
        return super().resolve_command(ctx, args)


app = typer.Typer(
    name=__app_name__,
    cls=SmartAIGroup,
    help="Smart AI CLI - Production Developer Command-Line Interface for Smart AI Gateway.",
    no_args_is_help=False,
    add_completion=False,
)


def version_callback(value: bool) -> None:
    if value:
        console.print(f"[bold cyan]{__app_name__}[/] version [bold green]{__version__}[/]")
        raise typer.Exit()


@app.callback(invoke_without_command=True)
def main(
    ctx: typer.Context,
    version: Optional[bool] = typer.Option(
        None,
        "--version",
        "-v",
        help="Show Smart AI CLI version and exit.",
        callback=version_callback,
        is_eager=True,
    ),
    mode: Optional[str] = typer.Option(
        None,
        "--mode",
        "-m",
        help="Execution mode for native prompts: normal, auto, or orchestrate.",
    ),
    agents: bool = typer.Option(
        False,
        "--agents",
        help="List registered orchestration agents and exit.",
    ),
    status: bool = typer.Option(
        False,
        "--status",
        help="Check gateway status and exit.",
    ),
) -> None:
    """Smart AI CLI: Developer Command-Line Interface for Smart AI Gateway."""
    ctx.ensure_object(dict)
    ctx.obj["mode"] = mode

    if ctx.invoked_subcommand is not None:
        return

    if agents:
        orch_agents_cmd()
        raise typer.Exit()

    if status:
        status_cmd()
        raise typer.Exit()

    console.print(ctx.get_help())


@app.command("_native_prompt", hidden=True)
def _native_prompt_cmd(
    ctx: typer.Context,
    prompt_parts: List[str] = typer.Argument(..., help="Prompt text to execute."),
    mode: Optional[str] = typer.Option(
        None,
        "--mode",
        "-m",
        help="Execution mode for native prompts: normal, auto, or orchestrate.",
    ),
) -> None:
    prompt_text = " ".join(prompt_parts).strip()
    if not prompt_text:
        console.print(ctx.find_root().get_help())
        raise typer.Exit()
    effective_mode = mode if mode is not None else (ctx.obj or {}).get("mode")
    execute_native_prompt(prompt_text, mode=effective_mode)


# Register individual top-level commands
app.command(name="login")(login_cmd)
app.command(name="logout")(logout_cmd)
app.command(name="status")(status_cmd)
app.command(name="chat")(chat_cmd)
app.command(name="ask")(ask_cmd)
app.command(name="models")(models_cmd)
app.command(name="usage")(usage_cmd)
app.command(name="cost")(cost_cmd)
app.command(name="route")(route_cmd)
app.command(name="benchmark")(benchmark_cmd)
app.command(name="do")(do_cmd)
app.command(name="task")(task_cmd)
app.add_typer(config_app, name="config")
app.add_typer(orchestrate_app, name="orchestrate")


@app.command(name="voice")
def voice_cmd(
    args: Optional[List[str]] = typer.Argument(None, help="Optional voice subcommand: stop, status, language <english|hindi|hinglish|auto>, push, continuous, help"),
) -> None:
    """Start or control the native CLI voice agent (Shruti / Cactus Whistle)."""
    from smart_ai_cli.agent_runner import AutonomousAgentRunner
    from smart_ai_cli.client import GatewayClient
    from smart_ai_cli.config import default_config_manager
    from smart_ai_cli.voice.session import VoiceState, handle_voice_command

    cfg = default_config_manager.load_config()
    state = VoiceState(
        language=getattr(cfg, "voice_language", "auto"),
        execution_mode=cfg.execution_mode,
        intelligence_mode=cfg.default_mode,
        policy=cfg.default_policy,
        temperature=cfg.default_temperature,
        use_stream=cfg.stream_output,
    )
    cmd = "/voice" + (" " + " ".join(args) if args else "")
    client = GatewayClient()
    agent_runner = AutonomousAgentRunner(client=client)
    conversation: List[dict] = []
    handle_voice_command(cmd, state=state, client=client, agent_runner=agent_runner, conversation=conversation)


if __name__ == "__main__":
    app()
