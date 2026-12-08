"""Deterministic tests for Stage 4 Paket 2 (Ticket #26): fit(), hooks_runtime, Win32 Job Object."""

from __future__ import annotations

import ast
import ctypes
import hashlib
import json
import os
import subprocess
import sys
import time
from pathlib import Path
from typing import Any

from forge.benchmark.adapters import DirectApiRunnerAdapter
from forge.benchmark.models import EvalTask
from forge.config import ForgeConfig
from forge.graphs import (
    ToolOutputFitPolicy,
    allocate_node_port_block,
    fit_tool_output,
    run_graph_preflight,
    run_managed_process,
)

REPO_ROOT = Path(__file__).resolve().parents[1]
ADAPTER_PATH = REPO_ROOT / "src" / "forge" / "hooks_runtime" / "adapter.py"


def _git(repo: Path, *args: str) -> bytes:
    proc = subprocess.run(
        ["git", "-c", "core.fsmonitor=false", *args],
        cwd=repo,
        stdin=subprocess.DEVNULL,
        capture_output=True,
        timeout=20,
        check=False,
    )
    if proc.returncode != 0:
        raise RuntimeError(f"git {' '.join(args)} failed: {proc.stderr.decode('utf-8', 'replace')}")
    return proc.stdout


def _is_pid_alive(pid: int) -> bool:
    if pid <= 0:
        return False
    if sys.platform == "win32":
        windll = getattr(ctypes, "windll", None)
        if windll is None:
            return False
        synchronize = 0x00100000
        handle = windll.kernel32.OpenProcess(synchronize, False, pid)
        if not handle:
            return False
        wait_res = windll.kernel32.WaitForSingleObject(handle, 0)
        windll.kernel32.CloseHandle(handle)
        return wait_res == 0x00000102  # WAIT_TIMEOUT => still running
    try:
        os.kill(pid, 0)
        return True
    except OSError:
        return False


def _run_adapter(
    stdin_bytes: bytes,
    *,
    harness: str,
    event: str = "",
    env_extra: dict[str, str] | None = None,
    cwd: Path | None = None,
) -> subprocess.CompletedProcess[bytes]:
    env = {
        "SYSTEMROOT": os.environ.get("SYSTEMROOT", r"C:\Windows"),
        "PATH": os.environ.get("PATH", ""),
        "TEMP": os.environ.get("TEMP", str(cwd or REPO_ROOT)),
        "TMP": os.environ.get("TMP", str(cwd or REPO_ROOT)),
        "PYTHONUTF8": "1",
    }
    if env_extra:
        env.update(env_extra)
    cmd = [sys.executable, "-I", "-X", "utf8", str(ADAPTER_PATH), "--harness", harness]
    if event:
        cmd.extend(["--event", event])
    return subprocess.run(
        cmd,
        cwd=cwd or REPO_ROOT,
        input=stdin_bytes,
        capture_output=True,
        env=env,
        timeout=5,
        check=False,
    )


# ---------------------------------------------------------------------------
# 1. Deterministic fit() & Lossless Blob-Spill
# ---------------------------------------------------------------------------


def test_fit_char_limit_first_line_limit_after_and_lossless_spill(tmp_path: Path) -> None:
    repo = tmp_path / "fit_repo"
    repo.mkdir()
    _git(repo, "init", "-b", "main")
    home = tmp_path / "forge_home"

    # 1A. Pathological 2-line 100 KB payload -> caught by char_limit_first BEFORE line counting
    line1 = "A" * 50_000
    line2 = "B" * 50_000
    huge_2_line = f"{line1}\n{line2}"
    res_char = fit_tool_output(
        huge_2_line,
        policy=ToolOutputFitPolicy(char_limit_first=8192, line_limit_after=200),
        repo_root=repo,
        run_id="run-fit-1",
        home_dir=home,
    )
    assert res_char.truncated is True
    assert res_char.omitted_chars == len(huge_2_line) - 8192
    assert res_char.original_lines == 2
    assert res_char.spilled_to_git is True
    assert res_char.blob_uri == f"blob://{res_char.sha256}"
    assert "blob://" in res_char.text

    # Reconstruct raw bytes losslessly from Git blob AND filesystem blob
    git_raw = _git(repo, "cat-file", "-p", res_char.git_blob_oid)
    assert hashlib.sha256(git_raw).hexdigest() == res_char.sha256
    assert git_raw.decode("utf-8") == huge_2_line
    assert Path(res_char.blob_path).read_bytes() == huge_2_line.encode("utf-8")

    # 1B. 500-line log -> caught by line_limit_after via head_tail (40% head, 60% tail)
    log_500 = "\n".join(f"line-{i:04d}" for i in range(500))
    res_lines = fit_tool_output(
        log_500,
        policy=ToolOutputFitPolicy(char_limit_first=100_000, line_limit_after=50),
        repo_root=repo,
        run_id="run-fit-1",
        home_dir=home,
    )
    assert res_lines.truncated is True
    assert res_lines.omitted_chars == 0
    assert res_lines.omitted_lines == 450
    assert "line-0000" in res_lines.text
    assert "line-0499" in res_lines.text
    assert "lines omitted: 450" in res_lines.text
    assert Path(res_lines.blob_path).read_bytes() == log_500.encode("utf-8")


def test_direct_api_adapter_applies_fit_to_large_tool_outputs(tmp_path: Path) -> None:
    wt = tmp_path / "wt"
    wt.mkdir()
    _git(wt, "init", "-b", "main")
    (wt / "big.txt").write_text("X" * 20_000, encoding="utf-8", newline="\n")

    captured_tool_msgs: list[str] = []
    turn = {"n": 0}

    def fake_completion(**kwargs: Any) -> dict[str, Any]:
        turn["n"] += 1
        if turn["n"] == 1:
            return {
                "choices": [
                    {
                        "message": {
                            "role": "assistant",
                            "content": "",
                            "tool_calls": [
                                {
                                    "id": "call_1",
                                    "function": {
                                        "name": "read_file",
                                        "arguments": json.dumps({"path": "big.txt"}),
                                    },
                                }
                            ],
                        }
                    }
                ],
                "usage": {"prompt_tokens": 10, "completion_tokens": 5},
            }
        for msg in kwargs["messages"]:
            if msg.get("role") == "tool":
                captured_tool_msgs.append(str(msg["content"]))
        return {
            "choices": [{"message": {"role": "assistant", "content": "done"}}],
            "usage": {"prompt_tokens": 10, "completion_tokens": 5},
        }

    adapter = DirectApiRunnerAdapter(
        ForgeConfig(root=tmp_path, openai_api_key="dummy-key"),
        completion_fn=fake_completion,
    )
    task = EvalTask(id="t-fit", prompt="Read big.txt", verifier_cmd="pytest -q")
    tel = adapter.run(
        worktree_dir=wt,
        arm="vanilla",
        task=task,
        skill_dir=None,
        trial_index=0,
        model="mock/direct",
    )
    assert tel.passed is True
    assert len(captured_tool_msgs) == 1
    assert "[FORGE_OUTPUT_TRUNCATED" in captured_tool_msgs[0]
    assert len(captured_tool_msgs[0]) < 10_000


# ---------------------------------------------------------------------------
# 2. Cross-Harness Fail-Closed Stdlib Hook-Adapter
# ---------------------------------------------------------------------------


def test_hooks_runtime_adapter_is_stdlib_only_and_handles_bom_and_bad_json(
    tmp_path: Path,
) -> None:
    tree = ast.parse(ADAPTER_PATH.read_text(encoding="utf-8"), filename=str(ADAPTER_PATH))
    allowed = sys.stdlib_module_names | {"__future__"}
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                assert alias.name.split(".")[0] in allowed
        elif isinstance(node, ast.ImportFrom) and node.module:
            assert node.level == 0
            assert node.module.split(".")[0] in allowed

    # UTF-8 with BOM (0xFEFF) and umlauts succeeds cleanly
    bom_payload = b"\xef\xbb\xbf" + json.dumps(
        {
            "conversationId": "c-bom",
            "toolCall": {"name": "write_file", "args": {"Path": "docs/äöüß.md"}},
        },
        ensure_ascii=False,
    ).encode("utf-8")
    ok_proc = _run_adapter(bom_payload, harness="antigravity", event="PreToolUse", cwd=tmp_path)
    assert ok_proc.returncode == 0
    assert json.loads(ok_proc.stdout.decode("utf-8"))["decision"] == "allow"

    # Malformed JSON triggers fail-closed deny across all 3 harnesses
    bad_agy = _run_adapter(b"{not-valid-json", harness="antigravity", cwd=tmp_path)
    assert bad_agy.returncode == 0
    agy_out = json.loads(bad_agy.stdout.decode("utf-8"))
    assert agy_out["decision"] == "deny"

    for cli_harness in ("claude", "codex"):
        bad_cli = _run_adapter(b"{not-valid-json", harness=cli_harness, cwd=tmp_path)
        assert bad_cli.returncode == 2
        assert bad_cli.stderr.decode("utf-8").strip().startswith("BLOCKED by agent-forge:")


def test_hooks_runtime_enforces_tagout_owned_paths_protected_and_irreversible(
    tmp_path: Path,
) -> None:
    repo = tmp_path / "repo"
    repo.mkdir()
    manifest_path = tmp_path / "active_node.json"
    manifest_path.write_text(
        json.dumps(
            {
                "run_id": "run-hook-1",
                "node_id": "node_a",
                "worktree_path": str(repo),
                "owned_paths": ["src/**"],
                "side_effect_class": "COMPENSABLE",
                "tagout": {
                    "allowed_tools": ["read_file", "write_file", "run_command"],
                    "late_bound_redirect": "Use write_file inside src/** only.",
                },
                "tool_output_fit": {"char_limit_first": 500, "line_limit_after": 20},
                "ect_required": True,
                "ect_verified": False,
            }
        ),
        encoding="utf-8",
        newline="\n",
    )
    home = tmp_path / "forge_home"
    env_extra = {
        "FORGE_ACTIVE_NODE_MANIFEST": str(manifest_path),
        "AGENT_FORGE_HOME": str(home),
    }

    # 1. Disallowed tool blocked with late_bound_redirect (across antigravity & claude)
    disallowed = json.dumps(
        {"toolCall": {"name": "send_message", "args": {"Message": "hi"}}}
    ).encode("utf-8")
    p_agy = _run_adapter(disallowed, harness="antigravity", event="PreToolUse", env_extra=env_extra)
    out_agy = json.loads(p_agy.stdout.decode("utf-8"))
    assert out_agy["decision"] == "deny"
    assert "Use write_file inside src/** only." in out_agy["reason"]

    p_claude = _run_adapter(disallowed, harness="claude", event="PreToolUse", env_extra=env_extra)
    assert p_claude.returncode == 2
    assert "Use write_file inside src/** only." in p_claude.stderr.decode("utf-8")

    # 2. Write outside owned_paths blocked; write inside src/** allowed
    out_write = json.dumps(
        {"toolCall": {"name": "write_to_file", "args": {"TargetFile": "tests/test_x.py"}}}
    ).encode("utf-8")
    p_out = _run_adapter(out_write, harness="codex", event="PreToolUse", env_extra=env_extra)
    assert p_out.returncode == 2
    assert "owned_paths" in p_out.stderr.decode("utf-8")

    in_write = json.dumps(
        {"toolCall": {"name": "write_to_file", "args": {"TargetFile": "src/app.py"}}}
    ).encode("utf-8")
    p_in = _run_adapter(in_write, harness="codex", event="PreToolUse", env_extra=env_extra)
    assert p_in.returncode == 0

    # 3. Protected .git/** and ~/.gemini/** always blocked
    for prot in (".git/config", "~/.gemini/settings.json"):
        prot_payload = json.dumps(
            {"toolCall": {"name": "write_file", "args": {"Path": prot}}}
        ).encode("utf-8")
        p_prot = _run_adapter(
            prot_payload, harness="antigravity", event="PreToolUse", env_extra=env_extra
        )
        assert json.loads(p_prot.stdout.decode("utf-8"))["decision"] == "deny"

    # 4. IRREVERSIBLE_GATED shell commands blocked without approval
    for dangerous_cmd in (
        "git push origin main",
        "rm -rf /tmp/foo",
        "terraform destroy -auto-approve",
        "psql -c 'DROP TABLE users;'",
    ):
        cmd_payload = json.dumps(
            {"toolCall": {"name": "Bash", "args": {"command": dangerous_cmd}}}
        ).encode("utf-8")
        p_cmd = _run_adapter(cmd_payload, harness="claude", event="PreToolUse", env_extra=env_extra)
        assert p_cmd.returncode == 2

    # 5. PostToolUse scrubs secrets, truncates large output, and emits overwriteResult + blob://
    big_secret_out = "sk-proj-1234567890abcdef1234\n" + ("log-entry\n" * 100)
    post_payload = json.dumps(
        {"toolCall": {"name": "run_command"}, "toolResult": big_secret_out}
    ).encode("utf-8")
    p_post = _run_adapter(
        post_payload, harness="antigravity", event="PostToolUse", env_extra=env_extra
    )
    assert p_post.returncode == 0
    post_out = json.loads(p_post.stdout.decode("utf-8"))
    assert "overwriteResult" in post_out
    assert "sk-proj-" not in post_out["overwriteResult"]
    assert "blob://" in post_out["overwriteResult"]

    # 6. Stop guard: continuationActive=True or fullyIdle=False -> stop; both ready -> continue
    stop_cont = _run_adapter(
        json.dumps({"fullyIdle": True, "continuationActive": True}).encode("utf-8"),
        harness="antigravity",
        event="Stop",
        env_extra=env_extra,
    )
    assert json.loads(stop_cont.stdout.decode("utf-8"))["decision"] == "stop"

    stop_busy = _run_adapter(
        json.dumps({"fullyIdle": False, "continuationActive": False}).encode("utf-8"),
        harness="antigravity",
        event="Stop",
        env_extra=env_extra,
    )
    assert json.loads(stop_busy.stdout.decode("utf-8"))["decision"] == "stop"

    stop_ready = _run_adapter(
        json.dumps({"fullyIdle": True, "continuationActive": False}).encode("utf-8"),
        harness="antigravity",
        event="Stop",
        env_extra=env_extra,
    )
    assert json.loads(stop_ready.stdout.decode("utf-8"))["decision"] == "continue"


# ---------------------------------------------------------------------------
# 3. Managed Subprocess (Win32 Job Object / Pipe Deadlock), Port Block, VS Code Preflight
# ---------------------------------------------------------------------------


def test_managed_process_kills_grandchild_on_timeout_and_avoids_pipe_deadlock(
    tmp_path: Path,
) -> None:
    pid_file = tmp_path / "grandchild.pid"
    child_script = (
        "import subprocess, sys, time\n"
        f"p = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(60)'])\n"
        f"open({str(pid_file)!r}, 'w').write(str(p.pid))\n"
        "time.sleep(60)\n"
    )
    res = run_managed_process(
        [sys.executable, "-c", child_script],
        cwd=tmp_path,
        timeout=1.0,
    )
    assert res.timed_out is True
    assert res.killed_tree is True

    # Wait briefly for OS handle cleanup, then verify grandchild PID is dead
    assert pid_file.is_file()
    grandchild_pid = int(pid_file.read_text(encoding="utf-8").strip())
    deadline = time.monotonic() + 3.0
    while _is_pid_alive(grandchild_pid) and time.monotonic() < deadline:
        time.sleep(0.1)
    assert not _is_pid_alive(grandchild_pid), f"Orphaned grandchild PID {grandchild_pid} survived!"

    # >100 KB across stdout + stderr does not deadlock
    flood_script = (
        "import sys\n"
        "sys.stdout.write('O' * 70000)\n"
        "sys.stderr.write('E' * 70000)\n"
    )
    flood_res = run_managed_process(
        [sys.executable, "-c", flood_script],
        cwd=tmp_path,
        timeout=10.0,
    )
    assert flood_res.timed_out is False
    assert flood_res.returncode == 0
    assert len(flood_res.stdout) == 70000
    assert len(flood_res.stderr) == 70000


def test_port_block_allocator_and_vscode_watcher_preflight(tmp_path: Path) -> None:
    p0 = allocate_node_port_block(0)
    p1 = allocate_node_port_block(1)
    assert p0 == {"FORGE_PORT_BASE": "14000", "FORGE_PORT_END": "14009"}
    assert p1 == {"FORGE_PORT_BASE": "14010", "FORGE_PORT_END": "14019"}
    assert int(p0["FORGE_PORT_END"]) < int(p1["FORGE_PORT_BASE"])

    repo = tmp_path / "vscode_repo"
    repo.mkdir()
    _git(repo, "init", "-b", "main")
    _git(repo, "config", "--local", "user.name", "forge-test")
    _git(repo, "config", "--local", "user.email", "forge-test@local")
    (repo / ".vscode").mkdir()
    settings_file = repo / ".vscode" / "settings.json"
    settings_file.write_text('{"editor.tabSize": 4}\n', encoding="utf-8", newline="\n")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-m", "init")

    rep_warn = run_graph_preflight(repo, fix=False)
    findings = {f.check_id: f for f in rep_warn.findings}
    assert findings["vscode.watcher_exclude_git"].severity == "warning"

    rep_fix = run_graph_preflight(repo, fix=True)
    fixed_findings = {f.check_id: f for f in rep_fix.findings}
    assert fixed_findings["vscode.watcher_exclude_git"].severity == "ok"
    assert fixed_findings["vscode.watcher_exclude_git"].fixed is True
    updated = json.loads(settings_file.read_text(encoding="utf-8"))
    assert updated["files.watcherExclude"]["**/.git/**"] is True
    assert updated["editor.tabSize"] == 4
