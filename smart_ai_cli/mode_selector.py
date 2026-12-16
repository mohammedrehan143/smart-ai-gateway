"""Interactive terminal selectors for Execution Mode (/mode) and Model Intelligence (/intelligence)."""

from __future__ import annotations

from dataclasses import dataclass
import sys
from typing import Callable, Optional, Tuple

from rich.box import ROUNDED
from rich.live import Live
from rich.panel import Panel
from rich.table import Table
from rich.text import Text

from smart_ai_cli.ui import ChatPrompt, console


@dataclass(frozen=True)
class SelectorOption:
    """Selectable option entry in an interactive CLI selector."""

    value: str
    label: str
    description: str


EXECUTION_MODE_OPTIONS: Tuple[SelectorOption, ...] = (
    SelectorOption("normal", "Normal", "Direct chat pipeline with current model intelligence"),
    SelectorOption("auto", "Auto", "Classify prompt complexity (Normal vs Orchestrate)"),
    SelectorOption("orchestrate", "Orchestrate", "Multi-agent workflow planning & execution"),
)

INTELLIGENCE_MODE_OPTIONS: Tuple[SelectorOption, ...] = (
    SelectorOption("auto", "Auto", "Dynamic intelligent model routing (adaptive)"),
    SelectorOption("fast", "Fast", "Cost & speed optimized (always_cheap)"),
    SelectorOption("balanced", "Balanced", "Balanced cost and quality (adaptive)"),
    SelectorOption("strong", "Strong", "High reasoning effort (always_strong)"),
    SelectorOption("expert", "Expert", "Maximum reasoning & verification (always_strong)"),
)


def read_navigation_key() -> str:
    """Reads a single navigation key ('UP', 'DOWN', 'ENTER', 'ESC', or character) from stdin."""
    if sys.platform == "win32":
        import msvcrt

        ch = msvcrt.getwch()
        if ch in ("\x00", "\xe0"):
            ext = msvcrt.getwch()
            if ext == "H":
                return "UP"
            if ext == "P":
                return "DOWN"
            return ""
        if ch in ("\r", "\n"):
            return "ENTER"
        if ch == "\x1b":
            return "ESC"
        if ch == "\x03":
            raise KeyboardInterrupt
        return ch

    import select
    import termios
    import tty

    fd = sys.stdin.fileno()
    old_settings = termios.tcgetattr(fd)
    try:
        tty.setraw(fd)
        ch = sys.stdin.read(1)
        if ch == "\x1b":
            ready, _, _ = select.select([sys.stdin], [], [], 0.05)
            if ready:
                seq1 = sys.stdin.read(1)
                if seq1 == "[":
                    ready2, _, _ = select.select([sys.stdin], [], [], 0.05)
                    if ready2:
                        seq2 = sys.stdin.read(1)
                        if seq2 == "A":
                            return "UP"
                        if seq2 == "B":
                            return "DOWN"
            return "ESC"
        if ch in ("\r", "\n"):
            return "ENTER"
        if ch == "\x03":
            raise KeyboardInterrupt
        return ch
    finally:
        termios.tcsetattr(fd, termios.TCSADRAIN, old_settings)


def build_selector_panel(
    title: str,
    options: Tuple[SelectorOption, ...],
    selected_index: int,
    active_value: str,
    interactive: bool = True,
) -> Panel:
    """Builds a Rich Panel rendering selectable options with active & cursor indicators."""
    table = Table.grid(padding=(0, 1))
    table.add_column(width=3)
    table.add_column(width=4)
    table.add_column(style="bold", width=13)
    table.add_column(width=52)
    table.add_column(width=10)

    table.add_row(
        "",
        "",
        Text("Active:", style="dim cyan"),
        Text(active_value.upper(), style="bold green"),
        "",
    )
    table.add_row("", "", "", "", "")

    for idx, opt in enumerate(options):
        is_selected = interactive and idx == selected_index
        is_active = opt.value == active_value.lower()

        cursor = Text("❯", style="bold magenta") if is_selected else Text(" ")
        num = Text(f"{idx + 1}.", style="bold white" if is_selected else "dim")
        label_style = "bold magenta reverse" if is_selected else ("bold green" if is_active else "white")
        label = Text(f" {opt.label} " if is_selected else opt.label, style=label_style)
        desc = Text(opt.description, style="white" if is_selected else "dim")
        badge = Text("● ACTIVE", style="bold green") if is_active else Text("")
        table.add_row(cursor, num, label, desc, badge)

    total = len(options)
    subtitle = (
        "[dim]↑/↓ Navigate • Enter Select • Esc Cancel[/dim]"
        if interactive
        else f"[dim]Enter 1-{total} to select • 0 or Enter to cancel[/dim]"
    )
    return Panel(
        table,
        title=f"[bold cyan]{title}[/bold cyan]",
        subtitle=subtitle,
        border_style="cyan",
        box=ROUNDED,
        padding=(1, 1),
        expand=False,
    )


def _run_interactive_selector(
    title: str,
    options: Tuple[SelectorOption, ...],
    active_value: str,
    key_reader: Optional[Callable[[], str]] = None,
    force_interactive: Optional[bool] = None,
) -> Optional[str]:
    """Runs an arrow-key interactive selector with non-TTY numbered fallback. Returns chosen value or None."""
    total = len(options)
    selected_index = next(
        (i for i, opt in enumerate(options) if opt.value == active_value.lower()),
        0,
    )
    is_tty = (
        force_interactive
        if force_interactive is not None
        else (hasattr(sys.stdin, "isatty") and sys.stdin.isatty() and console.is_terminal)
    )

    if is_tty or key_reader is not None:
        reader = key_reader or read_navigation_key
        try:
            with Live(
                build_selector_panel(title, options, selected_index, active_value, interactive=True),
                console=console,
                refresh_per_second=15,
                transient=True,
            ) as live:
                while True:
                    key = reader()
                    if key == "UP":
                        selected_index = (selected_index - 1) % total
                    elif key == "DOWN":
                        selected_index = (selected_index + 1) % total
                    elif key == "ENTER":
                        return options[selected_index].value
                    elif key == "ESC":
                        return None
                    elif key.isdigit() and 1 <= int(key) <= total:
                        return options[int(key) - 1].value
                    live.update(
                        build_selector_panel(title, options, selected_index, active_value, interactive=True)
                    )
        except (KeyboardInterrupt, EOFError):
            return None
        except Exception:
            # Fall through to numbered prompt if raw terminal mode is unsupported
            pass

    console.print(build_selector_panel(title, options, selected_index, active_value, interactive=False))
    try:
        choice = ChatPrompt.ask(
            f"    [bold cyan]Select option (1-{total}) or press Enter to cancel[/bold cyan]",
            default="",
        ).strip()
    except (KeyboardInterrupt, EOFError):
        return None

    if not choice or choice in ("0", "q", "Q", "cancel", "esc"):
        return None
    if choice.isdigit():
        idx = int(choice) - 1
        if 0 <= idx < total:
            return options[idx].value
    return None


def select_execution_mode_interactive(
    active_execution_mode: str,
    key_reader: Optional[Callable[[], str]] = None,
    force_interactive: Optional[bool] = None,
) -> Optional[str]:
    """Opens the interactive Execution Mode selector (/mode)."""
    return _run_interactive_selector(
        title="Execution Mode (/mode)",
        options=EXECUTION_MODE_OPTIONS,
        active_value=active_execution_mode,
        key_reader=key_reader,
        force_interactive=force_interactive,
    )


def select_intelligence_mode_interactive(
    active_intelligence_mode: str,
    key_reader: Optional[Callable[[], str]] = None,
    force_interactive: Optional[bool] = None,
) -> Optional[str]:
    """Opens the interactive Model Intelligence Mode selector (/intelligence)."""
    return _run_interactive_selector(
        title="Model Intelligence Mode (/intelligence)",
        options=INTELLIGENCE_MODE_OPTIONS,
        active_value=active_intelligence_mode,
        key_reader=key_reader,
        force_interactive=force_interactive,
    )
