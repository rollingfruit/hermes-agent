import json
from pathlib import Path


def test_bot_workspace_binding_sets_terminal_and_file_tool_cwd(monkeypatch, tmp_path):
    monkeypatch.setenv("HERMES_HOME", str(tmp_path / "hermes-home"))
    monkeypatch.setenv("TERMINAL_ENV", "local")

    from gateway.bot_workspace import bind_bot_workspace_for_turn, clear_bot_workspace_turn_binding
    from tools.code_execution_tool import execute_code
    from tools.file_tools import read_file_tool, write_file_tool
    from tools.terminal_tool import terminal_tool

    task_id = "workspace-binding-test"
    paths = bind_bot_workspace_for_turn("bot-1", task_id)
    root = Path(paths["root"])

    try:
        pwd = json.loads(terminal_tool("pwd", task_id=task_id))
        assert pwd["output"].strip() == str(root)

        write = json.loads(write_file_tool("exports/report.md", "# Report", task_id=task_id))
        assert write["bytes_written"] == len("# Report")
        assert (root / "exports" / "report.md").read_text(encoding="utf-8") == "# Report"

        read = json.loads(read_file_tool("exports/report.md", task_id=task_id))
        assert "# Report" in read["content"]

        code_result = json.loads(
            execute_code(
                "from pathlib import Path\n"
                "Path('exports/code.md').write_text('# From code', encoding='utf-8')\n"
                "print(Path.cwd())\n",
                task_id=task_id,
                enabled_tools=[],
            )
        )
        assert code_result["status"] == "success"
        assert str(root) in code_result["output"]
        assert (root / "exports" / "code.md").read_text(encoding="utf-8") == "# From code"
    finally:
        clear_bot_workspace_turn_binding(task_id)
