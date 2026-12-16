"""Regression tests (Tests A-H) preventing AI agents from overwriting files with explanations or errors."""

from __future__ import annotations

import json
from unittest.mock import MagicMock

from smart_ai_cli.agent_runner import AutonomousAgentRunner, extract_action_blocks
from smart_ai_cli.client import RateLimitError
from smart_ai_cli.filesystem import WorkspaceFilesystem


VALID_MERGE_SORT = (
    "def merge_sort(arr):\n"
    "    if len(arr) <= 1:\n"
    "        return list(arr)\n"
    "    mid = len(arr) // 2\n"
    "    left = merge_sort(arr[:mid])\n"
    "    right = merge_sort(arr[mid:])\n"
    "    res = []\n"
    "    i = j = 0\n"
    "    while i < len(left) and j < len(right):\n"
    "        if left[i] <= right[j]:\n"
    "            res.append(left[i]); i += 1\n"
    "        else:\n"
    "            res.append(right[j]); j += 1\n"
    "    return res + left[i:] + right[j:]\n"
)


def _tool_resp(name: str, args: dict, call_id: str = "call_1", content: str = ""):
    return {
        "choices": [
            {
                "message": {
                    "content": content,
                    "tool_calls": [
                        {
                            "id": call_id,
                            "function": {"name": name, "arguments": json.dumps(args)},
                        }
                    ],
                }
            }
        ],
        "routing": {"tier": "strong", "policy": "always_strong"},
        "usage": {"total_tokens": 40},
    }


def _text_resp(text: str):
    return {
        "choices": [{"message": {"content": text, "tool_calls": None}}],
        "routing": {"tier": "strong", "policy": "always_strong"},
        "usage": {"total_tokens": 25},
    }


def test_a_generate_python_file_and_verify_contents(tmp_path):
    fs = WorkspaceFilesystem(tmp_path)
    ok, msg = fs.write_file("merge_sort.py", VALID_MERGE_SORT)
    assert ok is True
    assert "verified" in msg
    assert "py_compile ok" in msg
    assert (tmp_path / "merge_sort.py").read_text(encoding="utf-8") == VALID_MERGE_SORT


def test_b_explanation_with_markdown_and_sample_output_never_overwrites_file(tmp_path):
    mock_client = MagicMock()
    mock_client.chat.side_effect = [
        _tool_resp("write_file", {"path": "merge_sort.py", "content": VALID_MERGE_SORT}),
        _text_resp(
            "I have created `merge_sort.py` for you.\n\n"
            "Sample output:\n```text\nOriginal: [38, 27, 43]\nSorted: [27, 38, 43]\n```\n"
            "Run it with `python merge_sort.py`."
        ),
    ]

    agent = AutonomousAgentRunner(client=mock_client, max_steps=5)
    res = agent.execute_task("Write a merge sort program for me in this folder", cwd=str(tmp_path))

    assert res.success is True
    assert (tmp_path / "merge_sort.py").read_text(encoding="utf-8") == VALID_MERGE_SORT
    assert extract_action_blocks("```python\nprint('sample')\n```") == []


def test_c_rate_limit_429_after_write_preserves_file(tmp_path):
    mock_client = MagicMock()
    mock_client.chat.side_effect = [
        _tool_resp("write_file", {"path": "merge_sort.py", "content": VALID_MERGE_SORT}),
        RateLimitError("Google 429 quota exceeded"),
    ]

    agent = AutonomousAgentRunner(client=mock_client, max_steps=5)
    res = agent.execute_task("Write a merge sort program", cwd=str(tmp_path))

    assert res.success is True
    assert "merge_sort.py" in res.files_created
    assert (tmp_path / "merge_sort.py").read_text(encoding="utf-8") == VALID_MERGE_SORT


def test_d_duplicate_write_file_in_same_task_is_rejected(tmp_path):
    mock_client = MagicMock()
    mock_client.chat.side_effect = [
        _tool_resp("write_file", {"path": "merge_sort.py", "content": VALID_MERGE_SORT}, call_id="c1"),
        _tool_resp("write_file", {"path": "merge_sort.py", "content": "Sample output: 1, 2, 3"}, call_id="c2"),
        _text_resp("Done."),
    ]

    agent = AutonomousAgentRunner(client=mock_client, max_steps=5)
    res = agent.execute_task("Write merge_sort.py", cwd=str(tmp_path))

    assert res.success is True
    assert (tmp_path / "merge_sort.py").read_text(encoding="utf-8") == VALID_MERGE_SORT
    assert res.files_created == ["merge_sort.py"]


def test_e_explicit_edit_file_after_write_still_works(tmp_path):
    mock_client = MagicMock()
    mock_client.chat.side_effect = [
        _tool_resp("write_file", {"path": "merge_sort.py", "content": VALID_MERGE_SORT}, call_id="c1"),
        _tool_resp(
            "edit_file",
            {
                "path": "merge_sort.py",
                "target": "def merge_sort(arr):",
                "replacement": "def merge_sort(arr: list) -> list:",
            },
            call_id="c2",
        ),
        _text_resp("Updated signature."),
    ]

    agent = AutonomousAgentRunner(client=mock_client, max_steps=5)
    res = agent.execute_task("Write merge_sort.py and add type hints", cwd=str(tmp_path))

    assert res.success is True
    content = (tmp_path / "merge_sort.py").read_text(encoding="utf-8")
    assert "def merge_sort(arr: list) -> list:" in content
    assert "merge_sort.py" in res.files_edited


def test_f_generate_multiple_files_in_one_task(tmp_path):
    mock_client = MagicMock()
    mock_client.chat.side_effect = [
        {
            "choices": [
                {
                    "message": {
                        "content": "",
                        "tool_calls": [
                            {
                                "id": "c1",
                                "function": {"name": "write_file", "arguments": json.dumps({"path": "a.py", "content": "x = 1\n"})},
                            },
                            {
                                "id": "c2",
                                "function": {"name": "write_file", "arguments": json.dumps({"path": "b.py", "content": "y = 2\n"})},
                            },
                        ],
                    }
                }
            ]
        },
        _text_resp("Created a.py and b.py."),
    ]

    agent = AutonomousAgentRunner(client=mock_client, max_steps=5)
    res = agent.execute_task("Create a.py and b.py", cwd=str(tmp_path))

    assert res.success is True
    assert (tmp_path / "a.py").read_text(encoding="utf-8") == "x = 1\n"
    assert (tmp_path / "b.py").read_text(encoding="utf-8") == "y = 2\n"


def test_g_interactive_turn_explanation_and_final_response_no_extra_write(tmp_path):
    mock_client = MagicMock()
    mock_client.chat.side_effect = [
        _tool_resp("write_file", {"path": "merge_sort.py", "content": VALID_MERGE_SORT}, call_id="c1"),
        _text_resp("Here is how merge sort works:\n```text\nSorted: [1, 2, 3]\n```"),
    ]

    agent = AutonomousAgentRunner(client=mock_client, max_steps=5)
    conversation = []
    agent.execute_interactive_turn(
        user_input="Write a merge sort program for me in this folder.",
        conversation=conversation,
        cwd=str(tmp_path),
        use_stream=False,
    )
    assert (tmp_path / "merge_sort.py").read_text(encoding="utf-8") == VALID_MERGE_SORT


def test_h_syntax_error_or_interrupted_write_restores_backup(tmp_path):
    fs = WorkspaceFilesystem(tmp_path)
    ok, _ = fs.write_file("merge_sort.py", VALID_MERGE_SORT)
    assert ok is True

    # Attempt to overwrite with invalid Python syntax -> py_compile fails and backup is restored
    ok2, msg2 = fs.write_file("merge_sort.py", "def broken(:\n    pass")
    assert ok2 is False
    assert "Python syntax validation failed" in msg2
    assert (tmp_path / "merge_sort.py").read_text(encoding="utf-8") == VALID_MERGE_SORT

    # Empty overwrite of non-empty file is also rejected
    ok3, msg3 = fs.write_file("merge_sort.py", "   \n")
    assert ok3 is False
    assert "Refusing to overwrite" in msg3
    assert (tmp_path / "merge_sort.py").read_text(encoding="utf-8") == VALID_MERGE_SORT
