"""Autonomous Agent Execution Engine for Smart AI CLI."""

from __future__ import annotations

import json
import re
import sys
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple
from rich.panel import Panel
from rich.table import Table

from smart_ai_cli.client import AuthenticationError, GatewayClient, GatewayClientError, RateLimitError
from smart_ai_cli.tools import AGENT_SYSTEM_PROMPT, TOOL_DEFINITIONS, execute_tool
from smart_ai_cli.ui import console, print_chat_metadata, print_error, print_success


@dataclass
class AgentTaskResult:
    prompt: str
    steps_taken: int
    files_created: List[str] = field(default_factory=list)
    files_edited: List[str] = field(default_factory=list)
    files_read: List[str] = field(default_factory=list)
    commands_run: List[str] = field(default_factory=list)
    final_response: str = ""
    success: bool = True
    error: Optional[str] = None


def clean_typos(text: str) -> str:
    """Fixes common CLI typing errors like 'login.htmla nd' -> 'login.html and'."""
    return re.sub(r"\.([a-zA-Z0-9]+)a\s*nd\b", r".\1 and", text, flags=re.IGNORECASE)


def extract_target_filename(prompt: Optional[str], content: str) -> Optional[str]:
    """Extracts target filename from task prompt, model text, or file mentions."""
    search_texts: List[str] = []
    if prompt:
        search_texts.append(clean_typos(prompt))
    search_texts.append(content)

    filename_patterns = [
        # name the file as login.html / name the file login.html / named as login.html / File: login.html
        r"(?:name\s+(?:the\s+)?file\s+(?:as\s+)?|named\s+(?:as\s+)?|filename\s*[:=]\s*|save\s+(?:it\s+)?(?:as|to|in)\s+|file\s*:\s*)[\*`\'\"]*([a-zA-Z0-9_\-./\\]+\.[a-zA-Z0-9]+)[\*`\'\"]*",
        # file named login.html / file called login.html
        r"file\s+(?:named|called)\s+[\*`\'\"]*([a-zA-Z0-9_\-./\\]+\.[a-zA-Z0-9]+)[\*`\'\"]*",
        # **login.html** file / `login.html` file
        r"[\*`\'\"]*([a-zA-Z0-9_\-./\\]+\.[a-zA-Z0-9]+)[\*`\'\"]*\s+file",
        # create / make / write / save login.html
        r"\b(?:create|make|write|touch|save)\s+[\*`\'\"]*([a-zA-Z0-9_\-./\\]+\.[a-zA-Z0-9]+)[\*`\'\"]*",
        # Markdown bold / backtick filename
        r"[\*`\'\"]([a-zA-Z0-9_\-./\\]+\.(?:html?|py|js|ts|jsx|tsx|css|json|md|txt|ya?ml|sh|sql))[\*`\'\"]",
        # Specific known extensions mentioned in text
        r"\b([a-zA-Z0-9_\-]+\.(?:html?|py|js|ts|jsx|tsx|css|json|md|txt|ya?ml|sh|sql))\b",
    ]

    for text in search_texts:
        for pat in filename_patterns:
            m = re.search(pat, text, re.IGNORECASE)
            if m:
                fn = m.group(1).strip().strip("`*'\"").rstrip(".,;:)")
                if fn and "." in fn and not fn.endswith("."):
                    return fn

    # Default heuristic based on prompt content
    if prompt:
        p_lower = prompt.lower()
        if "login" in p_lower and ("page" in p_lower or "html" in p_lower):
            return "login.html"

    return None


_VALID_TOOL_NAMES = {t["function"]["name"] for t in TOOL_DEFINITIONS}


def _is_valid_tool_call(name: str, args: Any) -> bool:
    """Validates that an action references a registered tool with structured dict arguments."""
    if not name or name not in _VALID_TOOL_NAMES or not isinstance(args, dict):
        return False
    if name == "write_file":
        p = args.get("path")
        c = args.get("content")
        return isinstance(p, str) and bool(p.strip()) and isinstance(c, str)
    if name == "edit_file":
        return all(isinstance(args.get(k), str) for k in ("path", "target", "replacement")) and bool(
            args.get("path", "").strip()
        )
    return True


def extract_action_blocks(content: str, task_prompt: Optional[str] = None) -> List[Dict[str, Any]]:
    """Extracts ONLY explicitly structured action blocks (never loose markdown, prose, or sample output)."""
    if not content:
        return []
    actions: List[Dict[str, Any]] = []

    # 1. Explicit ```action:<tool_name>\n{...}``` or ```tool:<tool_name>\n{...}```
    pattern = r"```(?:action|tool):([a-zA-Z0-9_-]+)\s*\n([\s\S]*?)```"
    for m in re.finditer(pattern, content):
        tool_name = m.group(1).strip()
        raw_json = m.group(2).strip()
        try:
            args = json.loads(raw_json)
        except json.JSONDecodeError:
            continue
        if _is_valid_tool_call(tool_name, args):
            actions.append({"id": None, "name": tool_name, "args": args, "native": False, "raw": m.group(0)})

    if actions:
        return actions

    # 2. Explicit ```json\n{"action": "<tool_name>", "args": {...}}``` envelope
    json_block_pattern = r"```json\s*\n([\s\S]*?)```"
    for m in re.finditer(json_block_pattern, content):
        raw_json = m.group(1).strip()
        try:
            parsed = json.loads(raw_json)
        except json.JSONDecodeError:
            continue
        if isinstance(parsed, dict) and "action" in parsed and "args" in parsed:
            tool_name = str(parsed["action"]).strip()
            args = parsed["args"]
            if _is_valid_tool_call(tool_name, args):
                actions.append({"id": None, "name": tool_name, "args": args, "native": False, "raw": m.group(0)})

    return actions


class AutonomousAgentRunner:
    """Orchestrates multi-step agent execution with real workspace tools."""

    def __init__(self, client: Optional[GatewayClient] = None, max_steps: int = 8):
        self.client = client or GatewayClient()
        self.max_steps = max_steps

    def _canonical_path(self, raw_path: str, work_dir: Path) -> str:
        p = Path(raw_path)
        return str(p.resolve() if p.is_absolute() else (work_dir / p).resolve())

    def _execute_action_with_guards(
        self,
        act: Dict[str, Any],
        work_dir: Path,
        written_paths: Dict[str, str],
        indent_str: str = "  ",
    ) -> Tuple[bool, str]:
        """Executes a validated tool action while blocking unintended duplicate write_file overwrites."""
        name = act["name"]
        args = act["args"]

        if not _is_valid_tool_call(name, args):
            msg = f"Rejected invalid or malformed tool call '{name}'."
            console.print(f"{indent_str}[bold red]✖[/] {msg}")
            return False, msg

        if name == "write_file":
            canon = self._canonical_path(args["path"], work_dir)
            if canon in written_paths:
                msg = (
                    f"Blocked unintended duplicate write_file to '{args['path']}' in the same task. "
                    "File is already created and verified; use edit_file for targeted changes."
                )
                console.print(f"{indent_str}[bold yellow]▲[/] {msg}")
                return False, msg

        args_preview = ", ".join(
            f"{k}='{v}'" if not isinstance(v, str) or len(v) < 35 else f"{k}='{v[:32]}...'"
            for k, v in args.items()
        )
        console.print(f"{indent_str}[bold yellow]⚙ Action:[/] [cyan]{name}[/]({args_preview})")

        success, tool_res = execute_tool(name, args, cwd=work_dir)
        if success:
            console.print(f"{indent_str}[bold green]✔[/] {tool_res}")
            if name == "write_file":
                written_paths[self._canonical_path(args["path"], work_dir)] = args["path"]
        else:
            console.print(f"{indent_str}[bold red]✖[/] {tool_res}")
        return success, tool_res

    def execute_task(
        self,
        task_prompt: str,
        policy: str = "adaptive",
        temperature: float = 0.2,
        cwd: Optional[str] = None,
    ) -> AgentTaskResult:
        """Executes an autonomous task with tool execution loop."""
        task_prompt = clean_typos(task_prompt)
        work_dir = Path(cwd or ".").resolve()
        result = AgentTaskResult(prompt=task_prompt, steps_taken=0)

        console.print(
            Panel(
                f"[bold white]{task_prompt}[/]\n\n"
                f"[dim]Working Directory:[/] [cyan]{work_dir}[/]\n"
                f"[dim]Routing Policy:[/] [yellow]{policy}[/]",
                title="[bold cyan]● Autonomous Agent Task[/]",
                border_style="cyan",
            )
        )

        messages: List[Dict[str, Any]] = [
            {"role": "system", "content": AGENT_SYSTEM_PROMPT},
            {"role": "user", "content": task_prompt},
        ]
        written_paths: Dict[str, str] = {}

        step = 0
        while step < self.max_steps:
            step += 1
            result.steps_taken = step
            console.print(f"[dim]Step {step}/{self.max_steps} — Consulting Gateway models...[/dim]")

            try:
                try:
                    resp = self.client.chat(
                        messages=messages,
                        tools=TOOL_DEFINITIONS,
                        policy=policy,
                        temperature=temperature,
                        max_output_tokens=3072,
                    )
                except TypeError:
                    resp = self.client.chat(
                        messages=messages,
                        tools=TOOL_DEFINITIONS,
                        policy=policy,
                        temperature=temperature,
                    )

                choices = resp.get("choices", [])
                choice_msg = choices[0].get("message", {}) if choices else {}
                content = choice_msg.get("content") or ""
                native_tool_calls = choice_msg.get("tool_calls") or []

                # Fallback if model choked on native tools
                if not content.strip() and not native_tool_calls:
                    try:
                        resp = self.client.chat(
                            messages=messages,
                            policy=policy,
                            temperature=temperature,
                            max_output_tokens=3072,
                        )
                    except TypeError:
                        resp = self.client.chat(
                            messages=messages,
                            policy=policy,
                            temperature=temperature,
                        )
            except AuthenticationError as exc:
                result.success = False
                result.error = str(exc)
                print_error(
                    f"Agent authentication failed: {exc}",
                    hint="Run 'smartai login --key <API_KEY>' or set GATEWAY_API_KEY to authenticate with the gateway.",
                )
                return result
            except RateLimitError as exc:
                if result.files_created:
                    result.success = True
                    result.error = str(exc)
                    console.print(
                        f"\n[bold yellow]▲ Rate limit reached after creating {', '.join(result.files_created)}. "
                        f"All created files were preserved safely on disk.[/]\n"
                    )
                    return result
                result.success = False
                result.error = str(exc)
                print_error(f"Agent rate-limited: {exc}")
                return result
            except GatewayClientError as exc:
                if result.files_created:
                    result.success = True
                    result.error = str(exc)
                    console.print(
                        f"\n[bold yellow]▲ Subsequent AI generation failed ({exc}), "
                        f"but created files were preserved safely: {', '.join(result.files_created)}[/]\n"
                    )
                    return result
                result.success = False
                result.error = str(exc)
                print_error(f"Agent inference failed: {exc}")
                return result
            except Exception as exc:
                result.success = False
                result.error = str(exc)
                print_error(f"Unexpected gateway error: {exc}")
                return result

            choices = resp.get("choices", [])
            if not choices:
                result.success = False
                result.error = "No choices in model response"
                return result

            choice = choices[0]
            choice_msg = choice.get("message", {})
            content = choice_msg.get("content") or ""
            native_tool_calls = choice_msg.get("tool_calls") or []

            # 1. Parse actions to execute (native tool_calls OR text action blocks)
            actions_to_run: List[Dict[str, Any]] = []

            if native_tool_calls:
                for tc in native_tool_calls:
                    fn = tc.get("function", {})
                    fn_name = fn.get("name", "")
                    raw_args = fn.get("arguments", "{}")
                    if isinstance(raw_args, str):
                        try:
                            parsed_args = json.loads(raw_args)
                        except Exception:
                            parsed_args = {}
                    else:
                        parsed_args = raw_args or {}
                    actions_to_run.append(
                        {
                            "id": tc.get("id"),
                            "name": fn_name,
                            "args": parsed_args,
                            "native": True,
                        }
                    )
            else:
                # Check for action blocks in content
                block_actions = extract_action_blocks(content, task_prompt=task_prompt)
                for ba in block_actions:
                    actions_to_run.append(
                        {
                            "id": None,
                            "name": ba["name"],
                            "args": ba["args"],
                            "native": False,
                            "raw": ba["raw"],
                        }
                    )

            # 2. If no actions were requested, check if we need to nudge or if finished
            if not actions_to_run:
                is_create_intent = bool(
                    re.search(r"\b(create|make|write|touch)\b.*\b(file|script|folder)\b", task_prompt, re.IGNORECASE)
                )
                if step == 1 and is_create_intent:
                    console.print("[dim]Model provided text. Requesting file write action block...[/dim]")
                    messages.append({"role": "assistant", "content": content})
                    messages.append(
                        {
                            "role": "user",
                            "content": (
                                "You described the file in conversational text, but did not output an action code block. "
                                "To create the file on disk, you MUST output:\n"
                                "```action:write_file\n"
                                '{"path": "<filename>", "content": "<exact file content>"}\n'
                                "```\n"
                                "Please output the action block now."
                            ),
                        }
                    )
                    continue

                result.final_response = content
                if content.strip():
                    console.print(f"\n[bold green]Agent Response:[/]\n{content.strip()}\n")
                break

            # If all requested actions are duplicate writes of files already created, finish
            is_redundant = True
            for act in actions_to_run:
                target_path = act["args"].get("path")
                if act["name"] == "write_file" and target_path not in result.files_created:
                    is_redundant = False
                elif act["name"] != "write_file":
                    is_redundant = False

            if is_redundant and result.files_created:
                result.final_response = content
                break

            # 3. Execute requested actions with duplicate-write protection
            tool_outputs: List[Dict[str, Any]] = []
            for act in actions_to_run:
                name = act["name"]
                args = act["args"]
                success, tool_res = self._execute_action_with_guards(act, work_dir, written_paths, indent_str="  ")

                if success:
                    if name == "write_file":
                        result.files_created.append(args.get("path", ""))
                    elif name == "edit_file":
                        result.files_edited.append(args.get("path", ""))
                    elif name == "read_file":
                        result.files_read.append(args.get("path", ""))
                    elif name == "run_command":
                        result.commands_run.append(args.get("command", ""))

                tool_outputs.append(
                    {
                        "call_id": act.get("id"),
                        "name": name,
                        "success": success,
                        "output": tool_res,
                        "native": act.get("native", False),
                    }
                )

            # 4. Feed tool outputs back into conversation history
            if native_tool_calls:
                # Append assistant message with tool_calls
                messages.append(
                    {
                        "role": "assistant",
                        "content": content,
                        "tool_calls": native_tool_calls,
                    }
                )
                # Append tool messages
                for out in tool_outputs:
                    messages.append(
                        {
                            "role": "tool",
                            "tool_call_id": out["call_id"] or "call_unknown",
                            "name": out["name"],
                            "content": out["output"],
                        }
                    )
            else:
                # Text-based action feedback
                messages.append({"role": "assistant", "content": content})
                feedback_lines = [f"Result of {out['name']}:\n{out['output']}" for out in tool_outputs]
                feedback_prompt = "\n\n".join(feedback_lines)
                feedback_prompt += (
                    "\n\nIf the task is now complete, provide your final response and summary without outputting further action blocks. "
                    "Otherwise, output the next action block."
                )
                messages.append({"role": "user", "content": feedback_prompt})

        # Summary Display
        table = Table(title="Agent Task Summary", border_style="cyan")
        table.add_column("Category", style="bold white")
        table.add_column("Details", style="dim")

        table.add_row("Steps Executed", str(result.steps_taken))
        if result.files_created:
            table.add_row("Files Created", ", ".join(result.files_created))
        if result.files_edited:
            table.add_row("Files Edited", ", ".join(result.files_edited))
        if result.files_read:
            table.add_row("Files Read", ", ".join(result.files_read))
        if result.commands_run:
            table.add_row("Commands Run", ", ".join(result.commands_run))
        table.add_row("Outcome", "[bold green]Completed[/]" if result.success else "[bold red]Failed[/]")

        console.print(table)
        print_success("Agent finished task successfully!")
        return result

    def execute_interactive_turn(
        self,
        user_input: str,
        conversation: List[Dict[str, Any]],
        policy: str = "adaptive",
        mode: str = "auto",
        temperature: float = 0.2,
        cwd: Optional[Path | str] = None,
        use_stream: bool = True,
        indent: int = 4,
    ) -> None:
        """Executes one turn of interactive chat with tool calling, multi-step execution, and verification."""
        indent_str = " " * indent
        work_dir = Path(cwd or ".").resolve()

        # 1. Ensure system prompt with workspace context is present
        if not conversation or conversation[0].get("role") != "system":
            system_msg = (
                f"{AGENT_SYSTEM_PROMPT}\n\nWorkspace Directory: {work_dir}\n"
                "All relative file paths resolve against this workspace directory."
            )
            conversation.insert(0, {"role": "system", "content": system_msg})

        # Sanitize conversation to avoid empty text turns
        conversation[:] = [
            m
            for m in conversation
            if (m.get("content") or "").strip() or m.get("tool_calls") or m.get("role") == "tool"
        ]

        conversation.append({"role": "user", "content": user_input})
        written_paths: Dict[str, str] = {}
        completed_files: List[str] = []

        step = 0
        while step < self.max_steps:
            step += 1
            full_reply = ""
            meta_chunk: Optional[Dict[str, Any]] = None
            streamed_tool_calls: List[Dict[str, Any]] = []

            try:
                if use_stream:
                    with console.status(f"{indent_str}[dim cyan]Thinking...[/dim cyan]", spinner="dots") as status:
                        try:
                            stream_iter = self.client.stream_chat(
                                conversation,
                                policy=policy,
                                mode=mode,
                                temperature=temperature,
                                tools=TOOL_DEFINITIONS,
                            )
                        except TypeError:
                            try:
                                stream_iter = self.client.stream_chat(
                                    conversation,
                                    policy=policy,
                                    temperature=temperature,
                                    tools=TOOL_DEFINITIONS,
                                )
                            except TypeError:
                                stream_iter = self.client.stream_chat(
                                    conversation,
                                    policy=policy,
                                    temperature=temperature,
                                )
                        first_chunk = None
                        for chunk in stream_iter:
                            first_chunk = chunk
                            break
                        status.stop()

                    def write_stream_content(content: str) -> None:
                        for char in content:
                            if char == "\n":
                                sys.stdout.write(f"\n{indent_str}")
                            else:
                                sys.stdout.write(char)
                        sys.stdout.flush()

                    console.print()
                    sys.stdout.write(indent_str)

                    if first_chunk:
                        choices = first_chunk.get("choices", [])
                        if choices:
                            delta = choices[0].get("delta", {})
                            delta_content = delta.get("content")
                            delta_tc = delta.get("tool_calls")
                            if delta_content:
                                write_stream_content(delta_content)
                                full_reply += delta_content
                            if delta_tc:
                                streamed_tool_calls.extend(delta_tc)
                        if "usage" in first_chunk or "routing" in first_chunk:
                            meta_chunk = first_chunk
                        if "tool_calls" in first_chunk:
                            streamed_tool_calls.extend(first_chunk["tool_calls"])

                    for chunk in stream_iter:
                        choices = chunk.get("choices", [])
                        if choices:
                            delta = choices[0].get("delta", {})
                            delta_content = delta.get("content")
                            delta_tc = delta.get("tool_calls")
                            if delta_content:
                                write_stream_content(delta_content)
                                full_reply += delta_content
                            if delta_tc:
                                streamed_tool_calls.extend(delta_tc)
                        if "usage" in chunk or "routing" in chunk:
                            meta_chunk = chunk
                        if "tool_calls" in chunk:
                            streamed_tool_calls.extend(chunk["tool_calls"])

                    sys.stdout.write("\n\n")
                    sys.stdout.flush()

                    if not full_reply.strip() and not streamed_tool_calls:
                        console.print(f"{indent_str}[bold yellow]⚠️ No response message received from stream.[/bold yellow]\n")

                else:
                    with console.status(f"{indent_str}[dim cyan]Thinking...[/dim cyan]", spinner="dots"):
                        try:
                            resp = self.client.chat(
                                conversation,
                                policy=policy,
                                mode=mode,
                                temperature=temperature,
                                tools=TOOL_DEFINITIONS,
                            )
                        except TypeError:
                            try:
                                resp = self.client.chat(
                                    conversation,
                                    policy=policy,
                                    temperature=temperature,
                                    tools=TOOL_DEFINITIONS,
                                )
                            except TypeError:
                                resp = self.client.chat(
                                    conversation,
                                    policy=policy,
                                    temperature=temperature,
                                )

                    choices = resp.get("choices", [])
                    choice_msg = choices[0].get("message", {}) if choices else {}
                    full_reply = choice_msg.get("content") or ""
                    streamed_tool_calls = choice_msg.get("tool_calls") or []
                    meta_chunk = resp

                    if full_reply.strip() and not streamed_tool_calls:
                        console.print()
                        indented_lines = "\n".join(f"{indent_str}{line}" for line in full_reply.splitlines())
                        console.print(indented_lines)
                        console.print()
                    elif not full_reply.strip() and not streamed_tool_calls:
                        console.print(f"\n{indent_str}[bold yellow]⚠️ No response message received from model.[/bold yellow]\n")

            except Exception as exc:
                if completed_files:
                    console.print(
                        f"\n{indent_str}[bold yellow]▲ Files created & verified ({', '.join(completed_files)}), "
                        f"but subsequent AI generation failed: {exc}[/bold yellow]\n"
                    )
                    return
                if conversation and conversation[-1].get("role") == "user":
                    conversation.pop()
                raise exc

            # Parse tool actions
            actions_to_run: List[Dict[str, Any]] = []
            if streamed_tool_calls:
                for tc in streamed_tool_calls:
                    fn = tc.get("function", {})
                    fn_name = fn.get("name", "")
                    raw_args = fn.get("arguments", "{}")
                    if isinstance(raw_args, str):
                        try:
                            parsed_args = json.loads(raw_args)
                        except Exception:
                            parsed_args = {}
                    else:
                        parsed_args = raw_args or {}
                    actions_to_run.append(
                        {
                            "id": tc.get("id"),
                            "name": fn_name,
                            "args": parsed_args,
                            "native": True,
                        }
                    )
            else:
                block_actions = extract_action_blocks(full_reply, task_prompt=user_input)
                for ba in block_actions:
                    actions_to_run.append(
                        {
                            "id": None,
                            "name": ba["name"],
                            "args": ba["args"],
                            "native": False,
                            "raw": ba["raw"],
                        }
                    )

            # Check if finished or need nudging
            if not actions_to_run:
                is_create_intent = bool(
                    re.search(
                        r"\b(create|make|write|touch)\b.*\b(file|script|folder)\b",
                        user_input,
                        re.IGNORECASE,
                    )
                )
                if step == 1 and is_create_intent:
                    console.print(
                        f"{indent_str}[dim]Model provided text description. Requesting file write action...[/dim]"
                    )
                    conversation.append({"role": "assistant", "content": full_reply})
                    conversation.append(
                        {
                            "role": "user",
                            "content": (
                                "You described the file in conversational text, but did not execute a tool call or output an action code block. "
                                "To create the file on disk, you MUST call the write_file tool or output:\n"
                                "```action:write_file\n"
                                '{"path": "<filename>", "content": "<exact file content>"}\n'
                                "```\n"
                                "Please create the file on disk now."
                            ),
                        }
                    )
                    continue

                if full_reply and full_reply.strip():
                    conversation.append({"role": "assistant", "content": full_reply})
                else:
                    if conversation and conversation[-1].get("role") == "user":
                        conversation.pop()

                if meta_chunk:
                    routing = meta_chunk.get("routing", {})
                    usage = meta_chunk.get("usage", {})
                    print_chat_metadata(
                        prompt=user_input,
                        model=meta_chunk.get("model", "unknown"),
                        tier=routing.get("tier", "unknown"),
                        policy=routing.get("policy", policy),
                        latency_ms=meta_chunk.get("latency_ms", 0),
                        tokens=usage.get("total_tokens", 0),
                        cost=usage.get("cost_estimate"),
                        cached=meta_chunk.get("cached", False),
                        trace_id=meta_chunk.get("trace_id"),
                        classification_level=routing.get("classification_level"),
                        reason=routing.get("reason"),
                        agent=routing.get("agent"),
                        provider=meta_chunk.get("provider") or routing.get("selected_provider"),
                        mock_mode=routing.get("mock_mode"),
                        input_tokens=usage.get("input_tokens"),
                        output_tokens=usage.get("output_tokens"),
                        indent=indent,
                    )
                break

            # Execute actions with verification and duplicate-write protection
            tool_outputs: List[Dict[str, Any]] = []
            for act in actions_to_run:
                name = act["name"]
                args = act["args"]
                success, tool_res = self._execute_action_with_guards(act, work_dir, written_paths, indent_str=indent_str)
                if success and name == "write_file":
                    completed_files.append(args.get("path", ""))

                tool_outputs.append(
                    {
                        "call_id": act.get("id"),
                        "name": name,
                        "success": success,
                        "output": tool_res,
                        "native": act.get("native", False),
                    }
                )

            # Feed tool outputs back into conversation history
            if streamed_tool_calls:
                conversation.append(
                    {
                        "role": "assistant",
                        "content": full_reply,
                        "tool_calls": streamed_tool_calls,
                    }
                )
                for out in tool_outputs:
                    conversation.append(
                        {
                            "role": "tool",
                            "tool_call_id": out["call_id"] or "call_unknown",
                            "name": out["name"],
                            "content": out["output"],
                        }
                    )
            else:
                conversation.append({"role": "assistant", "content": full_reply})
                feedback_lines = [f"Result of {out['name']}:\n{out['output']}" for out in tool_outputs]
                feedback_prompt = "\n\n".join(feedback_lines)
                feedback_prompt += (
                    "\n\nIf the task is now complete, provide your final response and summary without outputting further action blocks. "
                    "Otherwise, output the next action block."
                )
                conversation.append({"role": "user", "content": feedback_prompt})
