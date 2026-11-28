"""Unit and integration tests for ORB v2."""

from __future__ import annotations

import json
from pathlib import Path
import sys
import tempfile
import threading
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from agent import AgentSession, JsonlLogger, detect_server_intent
from config import ProviderConfig
from context import ContextManager
from llm import LLMClient, LLMResponse, ToolCall, parse_json_response, parse_sse_stream
from orb import self_update
from tools import TOOL_SCHEMAS, ToolRuntime
from tui import (
    _LiveInputState,
    format_self_update_line,
    format_stat_lines,
    format_step_status,
    match_slash_commands,
    parse_steps_arg,
)


class FakeClient:
    """Deterministic scripted LLM client for testing AgentSession."""

    def __init__(self, handler) -> None:
        self.handler = handler
        self.calls: list[list[dict]] = []

    def complete(self, messages, tools=TOOL_SCHEMAS):
        snapshot = json.loads(json.dumps(messages, ensure_ascii=False))
        self.calls.append(snapshot)
        return self.handler(len(self.calls), snapshot)


class TestToolsAndWorkingSet(unittest.TestCase):
    def test_four_tools_and_syntax_checks_and_working_set(self) -> None:
        self.assertEqual([t["function"]["name"] for t in TOOL_SCHEMAS], ["read", "write", "edit", "exec"])
        with tempfile.TemporaryDirectory() as tmp:
            rt = ToolRuntime(tmp)
            bad = rt.write("broken.py", "def f(:\n  pass\n")
            self.assertTrue(bad["ok"])
            self.assertIn("syntax_warning", bad)
            self.assertIn("broken.py", rt.syntax_errors)

            fixed = rt.edit("broken.py", "def f(:", "def f():")
            self.assertTrue(fixed["ok"])
            self.assertNotIn("syntax_warning", fixed)
            self.assertNotIn("broken.py", rt.syntax_errors)

            # Ambiguous or missing edit produces helpful errors
            self.assertFalse(rt.edit("broken.py", "missing_text", "x")["ok"])
            rt.write("dup.txt", "line\nline\n")
            self.assertFalse(rt.edit("dup.txt", "line", "other")["ok"])

            # CodeAct batch python via exec
            codeact = rt.exec('python -c "import pathlib; print(len(list(pathlib.Path(\'.\').glob(\'*.py\'))))"')
            self.assertTrue(codeact["ok"])
            self.assertEqual(codeact["output"].strip(), "1")

            # WorkingSet deduplicates same path and caps at 3 files
            rt.write("a.txt", "1")
            rt.write("b.txt", "2")
            rt.write("c.txt", "3")
            rt.write("a.txt", "updated")
            self.assertEqual(rt.working_set.keys(), ["b.txt", "c.txt", "a.txt"])
            self.assertIn("updated", rt.working_set.render())

            # CRLF edit compatibility and binary read rejection
            (Path(tmp) / "win.txt").write_bytes(b"line1\r\nline2\r\nline3\r\n")
            crlf_res = rt.edit("win.txt", "line1\nline2", "line1\nLINE_TWO")
            self.assertTrue(crlf_res["ok"])
            self.assertIn(b"line1\r\nLINE_TWO\r\n", (Path(tmp) / "win.txt").read_bytes())

            (Path(tmp) / "bin.dat").write_bytes(b"\x89PNG\r\n\x1a\n\x00\x00\x00")
            bin_res = rt.read("bin.dat")
            self.assertFalse(bin_res["ok"])
            self.assertIn("Binary", bin_res["error"])

            # Truncated HTML detection + multiline python -c & heredoc exec on Windows
            trunc = rt.write("partial.html", "<!DOCTYPE html><html><style>.a { color: red;")
            self.assertIn("syntax_warning", trunc)
            self.assertIn("truncated", trunc["syntax_warning"])

            multi_c = rt.exec('python -c "\nimport os\nprint(\'MULTI_OK\', os.getpid() > 0)\n"')
            self.assertTrue(multi_c["ok"])
            self.assertIn("MULTI_OK True", multi_c["output"])

            heredoc_res = rt.exec("python - << 'EOF'\nprint('HEREDOC_OK', 2 + 2)\nEOF")
            self.assertTrue(heredoc_res["ok"])
            self.assertIn("HEREDOC_OK 4", heredoc_res["output"])


class TestLLMStreamingAndParsing(unittest.TestCase):
    def test_sse_stream_parses_thinking_text_parallel_tools_and_cached_usage(self) -> None:
        streamed: list[tuple[str, str]] = []
        sse_lines = [
            'data: {"choices":[{"delta":{"reasoning_content":"step1 "}}]}\n'.encode("utf-8"),
            'data: {"choices":[{"delta":{"content":"<think>inner</think>Привіт"}}]}\n'.encode("utf-8"),
            (
                'data: {"choices":[{"delta":{"content":"!",'
                '"tool_calls":['
                '{"index":0,"id":"c1","function":{"name":"read","arguments":"{\\"path\\":\\"a.py\\"}"}},'
                '{"index":1,"id":"c2","function":{"name":"exec","arguments":"{\\"cmd\\":\\"echo ok\\"}"}}'
                ']}}],"usage":{"prompt_tokens":120,"prompt_tokens_details":{"cached_tokens":90},"completion_tokens":20,"total_tokens":140}}\n'
            ).encode("utf-8"),
            b"data: [DONE]\n",
        ]
        raw = parse_sse_stream(sse_lines, on_stream=lambda k, c: streamed.append((k, c)))
        resp = parse_json_response(raw)
        self.assertEqual(resp.text, "Привіт!")
        self.assertIn("step1", resp.thinking)
        self.assertIn("inner", resp.thinking)
        self.assertEqual([tc.name for tc in resp.tool_calls], ["read", "exec"])
        self.assertEqual(resp.usage["cached"], 90)
        self.assertTrue(any(k == "thinking" and "inner" in c for k, c in streamed))
        self.assertTrue(any(k == "text" and "Привіт" in c for k, c in streamed))

    def test_non_sse_json_fallback(self) -> None:
        raw = parse_sse_stream([b'{"choices":[{"message":{"role":"assistant","content":"ok"}}],"usage":{"prompt_tokens":5}}'])
        resp = parse_json_response(raw)
        self.assertEqual(resp.text, "ok")
        self.assertEqual(resp.usage["prompt"], 5)

    def test_sse_split_think_tags_across_chunks(self) -> None:
        streamed: list[tuple[str, str]] = []
        lines = [
            b'data: {"choices":[{"delta":{"content":"Hello <thi"}}]}\n',
            b'data: {"choices":[{"delta":{"content":"nk>secret</th"}}]}\n',
            b'data: {"choices":[{"delta":{"content":"ink> world"}}]}\n',
            b"data: [DONE]\n",
        ]
        raw = parse_sse_stream(lines, on_stream=lambda k, c: streamed.append((k, c)))
        resp = parse_json_response(raw)
        self.assertEqual(resp.thinking, "secret")
        self.assertEqual(resp.text, "Hello  world")
        think_text = "".join(c for k, c in streamed if k == "thinking")
        body_text = "".join(c for k, c in streamed if k == "text")
        self.assertEqual(think_text, "secret")
        self.assertEqual(body_text, "Hello  world")


class TestContextAndAgentSession(unittest.TestCase):
    def test_prefix_compact_and_multi_tool_execution(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            rt = ToolRuntime(tmp)
            ctx = ContextManager("створи a.py і b.py", rt)
            prefix_tokens = len(json.dumps([ctx.system_msg, {"tools": TOOL_SCHEMAS}], ensure_ascii=False)) // 4
            self.assertLessEqual(prefix_tokens, 700)

            def handler(step: int, _msgs: list[dict]) -> LLMResponse:
                if step == 1:
                    return LLMResponse(
                        tool_calls=[
                            ToolCall(id="c1", name="write", arguments={"path": "a.py", "content": "x = 1\n"}),
                            ToolCall(id="c2", name="write", arguments={"path": "b.py", "content": "y = 2\n"}),
                        ],
                        usage={"prompt": 400, "cached": 0, "completion": 30},
                        assistant_message={"role": "assistant", "content": "", "tool_calls": [{"id": "c1", "type": "function", "function": {"name": "write", "arguments": "{}"}}, {"id": "c2", "type": "function", "function": {"name": "write", "arguments": "{}"}}]},
                    )
                return LLMResponse(text="Готово.", usage={"prompt": 450, "cached": 350, "completion": 10})

            res = AgentSession(tmp, client=FakeClient(handler), runtime=rt).run("створи a.py і b.py")
            self.assertEqual(res["status"], "done")
            self.assertEqual(res["metrics"]["tool_calls"], 2)
            self.assertTrue((Path(tmp) / "a.py").exists())
            self.assertTrue((Path(tmp) / "b.py").exists())

    def test_collapse_on_green_and_phase_handoff(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            rt = ToolRuntime(tmp)
            log_path = Path(tmp) / "run.jsonl"
            logger = JsonlLogger(log_path)

            def handler(step: int, msgs: list[dict]) -> LLMResponse:
                if step == 1:
                    # Syntax error triggers error streak
                    return LLMResponse(
                        tool_calls=[ToolCall(id="1", name="write", arguments={"path": "app.py", "content": "def bad(:\n"})],
                        assistant_message={"role": "assistant", "content": "", "tool_calls": [{"id": "1", "type": "function", "function": {"name": "write", "arguments": "{}"}}]},
                    )
                if step == 2:
                    # Fix clears streak -> Collapse-on-Green
                    return LLMResponse(
                        tool_calls=[ToolCall(id="2", name="write", arguments={"path": "app.py", "content": "def ok():\n    return 1\n"})],
                        assistant_message={"role": "assistant", "content": "", "tool_calls": [{"id": "2", "type": "function", "function": {"name": "write", "arguments": "{}"}}]},
                    )
                if step <= 4:
                    return LLMResponse(
                        tool_calls=[ToolCall(id=f"r{step}", name="read", arguments={"path": "app.py", "offset": step})],
                        assistant_message={"role": "assistant", "content": "", "tool_calls": [{"id": f"r{step}", "type": "function", "function": {"name": "read", "arguments": "{}"}}]},
                    )
                return LLMResponse(text=f"done in phase (msgs={len(msgs)})")

            sess = AgentSession(tmp, client=FakeClient(handler), runtime=rt, logger=logger, handoff_steps=3)
            res = sess.run("перевір app.py")
            self.assertEqual(res["status"], "done")
            self.assertGreaterEqual(res["metrics"]["collapses"], 1)
            self.assertGreaterEqual(res["metrics"]["handoffs"], 1)
            self.assertGreaterEqual(res["metrics"]["phases"], 2)

    def test_server_port_fact_check_blocks_premature_exit_until_bg_running(self) -> None:
        self.assertTrue(detect_server_intent("створи калькулятор в html та підніми його на 9009 порті"))
        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp:
            rt = ToolRuntime(tmp)

            def handler(step: int, msgs: list[dict]) -> LLMResponse:
                if step == 1:
                    return LLMResponse(
                        tool_calls=[ToolCall(id="w1", name="write", arguments={"path": "calculator.html", "content": "<html><body><h1>Calc</h1></body></html>"})],
                        assistant_message={"role": "assistant", "content": "", "tool_calls": [{"id": "w1", "type": "function", "function": {"name": "write", "arguments": "{}"}}]},
                    )
                if step == 2:
                    # Premature completion before starting background server -> Exit Fact-Check must nudge
                    return LLMResponse(text="Створив calculator.html.")
                if step == 3:
                    self.assertIn("Fact-Check", msgs[-1]["content"])
                    return LLMResponse(
                        tool_calls=[ToolCall(id="bg1", name="exec", arguments={"cmd": 'python -c "import time; time.sleep(2.0)"', "background": True})],
                        assistant_message={"role": "assistant", "content": "", "tool_calls": [{"id": "bg1", "type": "function", "function": {"name": "exec", "arguments": "{}"}}]},
                    )
                return LLMResponse(text="Калькулятор створено і запущено.")

            res = AgentSession(tmp, client=FakeClient(handler), runtime=rt).run(
                "створи калькулятор в html та підніми його на 9009 порті",
                keep_bg_alive=False,
            )
            self.assertEqual(res["status"], "done")
            self.assertEqual(res["steps"], 4)

    def test_unlimited_steps_zero_cancel_and_spawn_worker(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            cancel_ev = threading.Event()

            def handler(step: int, _msgs: list[dict]) -> LLMResponse:
                if step == 26:
                    return LLMResponse(text="done after 26 steps")
                return LLMResponse(
                    tool_calls=[ToolCall(id=f"c{step}", name="write", arguments={"path": f"f{step}.txt", "content": "ok"})],
                    assistant_message={"role": "assistant", "content": "", "tool_calls": [{"id": f"c{step}", "type": "function", "function": {"name": "write", "arguments": "{}"}}]},
                )

            sess = AgentSession(tmp, client=FakeClient(handler), handoff_steps=50)
            res = sess.run("long task", max_steps=0, cancelled=cancel_ev)
            self.assertEqual(res["status"], "done")
            self.assertGreater(res["steps"], 24)

            cancel_ev.set()
            res_c = sess.run("cancelled", max_steps=10, cancelled=cancel_ev)
            self.assertEqual(res_c["status"], "cancelled")

            worker_out = AgentSession(tmp, client=FakeClient(lambda _s, _m: LLMResponse(text="worker ok"))).spawn_worker("subtask")
            self.assertEqual(worker_out["status"], "done")
            self.assertEqual(worker_out["result"], "worker ok")


class TestTUIComponents(unittest.TestCase):
    def test_input_state_commands_and_stat_lines(self) -> None:
        self.assertEqual(parse_steps_arg("0"), 0)
        self.assertEqual(parse_steps_arg("inf"), 0)
        self.assertEqual(parse_steps_arg("24"), 24)
        self.assertIn("∞", format_step_status(3, 0))
        self.assertTrue(any(c == "/stop" for c, _ in match_slash_commands("/st")))

        inp = _LiveInputState("orb> ", [])
        for ch in "\ufeff/stop":
            self.assertIsNone(inp.handle_key(ch))
        self.assertEqual(inp.handle_key("ENTER"), "/stop")

        with tempfile.TemporaryDirectory() as tmp:
            log = Path(tmp) / "stat.jsonl"
            logger = JsonlLogger(log)
            logger.log(
                "session_summary",
                "done",
                data={
                    "steps": 2,
                    "tool_calls": 1,
                    "handoffs": 0,
                    "collapses": 0,
                    "prompt_tokens": 500,
                    "cached_tokens": 250,
                    "completion_tokens": 50,
                    "env_from_file": True,
                    "env_probed": False,
                    "env_age_days": 1.25,
                },
            )
            lines = format_stat_lines(log, {"phases": 1, "alive_processes": [], "modified_files": ["a.py"]}, 0.5)
            self.assertEqual(len(lines), 6)
            self.assertIn("50.0%", lines[3])
            self.assertIn("env_from_file=True", lines[5])
            self.assertIn("env_probed=False", lines[5])
            self.assertIn("env_age_days=1.25", lines[5])

    def test_live_input_horizontal_scroll_word_edit_and_collapse_roles(self) -> None:
        inp = _LiveInputState("orb> ", [])
        long_text = "word1 word2 " + ("x" * 120) + " tail"
        for ch in long_text:
            inp.handle_key(ch)
        inp.cursor_pos()
        self.assertGreater(inp.view_start, 0)
        inp.handle_key("HOME")
        inp.cursor_pos()
        self.assertEqual(inp.cursor, 0)
        self.assertEqual(inp.view_start, 0)
        inp.handle_key("END")
        inp.cursor_pos()
        self.assertEqual(inp.cursor, len(long_text))
        inp.handle_key("CTRL_BACKSPACE")
        self.assertFalse("".join(inp.buf).endswith("tail"))

        with tempfile.TemporaryDirectory() as tmp:
            rt = ToolRuntime(tmp)
            ctx = ContextManager("fix role order", rt)
            ctx.add_assistant({"role": "assistant", "content": "", "tool_calls": [{"id": "1", "type": "function", "function": {"name": "write", "arguments": "{}"}}]})
            ctx.add_tool_results([("1", "write", {"ok": False, "error": "err"})])
            ctx.add_assistant({"role": "assistant", "content": "", "tool_calls": [{"id": "2", "type": "function", "function": {"name": "write", "arguments": "{}"}}]})
            ctx.add_tool_results([("2", "write", {"ok": True, "path": "a.py"})])
            self.assertEqual([m["role"] for m in ctx.messages], ["system", "user", "assistant", "user"])


class TestSelfUpdateV2(unittest.TestCase):
    @staticmethod
    def _git(args: list[str], cwd: Path) -> str:
        import subprocess

        proc = subprocess.run(
            ["git", *args],
            cwd=str(cwd),
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            check=True,
        )
        return proc.stdout.strip()

    def _setup_repos(self, root: Path) -> tuple[Path, Path]:
        bare = root / "remote.git"
        seed = root / "seed"
        local = root / "local"
        bare.mkdir()
        self._git(["init", "--bare", "-b", "main"], bare)
        self._git(["clone", str(bare), str(seed)], root)
        self._git(["config", "user.email", "t@example.com"], seed)
        self._git(["config", "user.name", "T"], seed)
        (seed / "shared.txt").write_text("base\n", encoding="utf-8")
        (seed / "local.txt").write_text("init\n", encoding="utf-8")
        self._git(["add", "."], seed)
        self._git(["commit", "-m", "init"], seed)
        self._git(["push", "-u", "origin", "main"], seed)

        self._git(["clone", "-b", "main", str(bare), str(local)], root)
        self._git(["config", "user.email", "t@example.com"], local)
        self._git(["config", "user.name", "T"], local)
        return seed, local

    def test_self_update_pull_up_to_date_stash_and_conflict(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            seed, local = self._setup_repos(Path(tmp))
            old_sha = self._git(["rev-parse", "--short=7", "HEAD"], local)
            (seed / "local.txt").write_text("remote1\n", encoding="utf-8")
            self._git(["add", "local.txt"], seed)
            self._git(["commit", "-m", "u1"], seed)
            self._git(["push", "origin", "main"], seed)
            (local / "shared.txt").write_text("dirty\n", encoding="utf-8")

            upd = self_update(local, remote="origin", branch="main")
            self.assertTrue(upd["success"])
            self.assertIn("ORB оновлено з", format_self_update_line(upd))
            self.assertNotEqual(upd["new_sha"], old_sha)
            self.assertEqual((local / "shared.txt").read_text(encoding="utf-8"), "dirty\n")
            self.assertEqual((local / "local.txt").read_text(encoding="utf-8"), "remote1\n")

            upd2 = self_update(local, remote="origin", branch="main")
            self.assertTrue(upd2["up_to_date"])
            self.assertIn("версія актуальна", format_self_update_line(upd2))

            # Conflict skips cleanly without crashing
            (seed / "shared.txt").write_text("upstream_conflict\n", encoding="utf-8")
            self._git(["add", "shared.txt"], seed)
            self._git(["commit", "-m", "conflict"], seed)
            self._git(["push", "origin", "main"], seed)
            upd3 = self_update(local, remote="origin", branch="main")
            self.assertTrue(upd3["skipped"])
            self.assertIn("оновлення пропущено, локальні зміни", upd3["message"])
            self.assertEqual((local / "shared.txt").read_text(encoding="utf-8"), "dirty\n")


class TestEnvironmentStore(unittest.TestCase):
    def test_first_run_creates_environment_json_and_embeds_prompt_and_stat(self) -> None:
        from env_store import REQUIRED_ENV_FIELDS, format_env_block, format_env_update_line, load_or_probe_environment

        with tempfile.TemporaryDirectory() as tmp:
            log = Path(tmp) / ".orb" / "run.jsonl"
            seen_system: list[str] = []

            def handler(_step: int, msgs: list[dict]) -> LLMResponse:
                seen_system.append(msgs[0]["content"])
                return LLMResponse(text="ok")

            res = AgentSession(tmp, client=FakeClient(handler), logger=JsonlLogger(log)).run("привіт")
            self.assertEqual(res["status"], "done")

            env_file = Path(tmp) / ".orb" / "environment.json"
            self.assertTrue(env_file.exists())
            saved = json.loads(env_file.read_text(encoding="utf-8"))
            for field_name in REQUIRED_ENV_FIELDS:
                self.assertIn(field_name, saved)

            self.assertIn("ОТОЧЕННЯ:", seen_system[0])
            self.assertLessEqual(len(format_env_block(saved).splitlines()), 6)
            self.assertFalse(res["metrics"]["env_from_file"])
            self.assertTrue(res["metrics"]["env_probed"])
            self.assertEqual(res["metrics"]["env_age_days"], 0.0)

            summary_evs = [e for e in JsonlLogger.read_events(log) if e.get("kind") == "session_summary"]
            self.assertEqual(len(summary_evs), 1)
            self.assertTrue(summary_evs[0]["data"]["env_probed"])
            self.assertFalse(summary_evs[0]["data"]["env_from_file"])
            lines = format_stat_lines(log, res["metrics"], 0.1)
            self.assertIn("env_probed=True", lines[5])

            # Explicit check of TUI status line formatting
            fresh_res = {
                "changed": True,
                "env": {"platform": "Windows", "python_version": "3.12.10", "has_python": True},
            }
            self.assertEqual(format_env_update_line(fresh_res), "оточення оновлено: Windows, python 3.12")
            self.assertEqual(format_env_update_line({"changed": False}), "")

    def test_second_run_reads_environment_json_without_probe(self) -> None:
        from env_store import format_env_update_line, load_or_probe_environment

        with tempfile.TemporaryDirectory() as tmp:
            probe_calls = {"n": 0}

            def fake_probe(wd: Path) -> dict:
                probe_calls["n"] += 1
                return {
                    "platform": "Windows",
                    "shell": "powershell",
                    "cwd": str(wd),
                    "has_nohup": False,
                    "has_python": True,
                    "python_version": "3.12.10",
                    "python3_works": False,
                }

            first = load_or_probe_environment(tmp, probe_fn=fake_probe)
            self.assertEqual(probe_calls["n"], 1)
            self.assertTrue(first["env_probed"])
            self.assertTrue(first["changed"])

            second = load_or_probe_environment(tmp, probe_fn=fake_probe)
            self.assertEqual(probe_calls["n"], 1)
            self.assertTrue(second["env_from_file"])
            self.assertFalse(second["env_probed"])
            self.assertFalse(second["changed"])
            self.assertEqual(format_env_update_line(second), "")

            # Also verify AgentSession uses cached environment.json without re-probing
            seen_system: list[str] = []
            res = AgentSession(
                tmp,
                client=FakeClient(lambda _s, m: (seen_system.append(m[0]["content"]) or LLMResponse(text="ok"))),
            ).run("hi")
            self.assertIn("ОТОЧЕННЯ:", seen_system[0])
            self.assertTrue(res["metrics"]["env_from_file"])
            self.assertFalse(res["metrics"]["env_probed"])

    def test_stale_environment_json_older_than_7_days_triggers_new_probe(self) -> None:
        from datetime import datetime, timedelta, timezone
        from env_store import load_or_probe_environment

        with tempfile.TemporaryDirectory() as tmp:
            env_path = Path(tmp) / ".orb" / "environment.json"
            env_path.parent.mkdir(parents=True, exist_ok=True)
            stale_ts = (datetime.now(timezone.utc) - timedelta(days=8)).isoformat()
            env_path.write_text(
                json.dumps({
                    "platform": "Linux",
                    "shell": "bash",
                    "cwd": tmp,
                    "has_nohup": True,
                    "has_python": True,
                    "python_version": "3.11.0",
                    "python3_works": True,
                    "detected_at": stale_ts,
                }),
                encoding="utf-8",
            )

            probe_calls = {"n": 0}

            def fresh_probe(wd: Path) -> dict:
                probe_calls["n"] += 1
                return {
                    "platform": "Windows",
                    "shell": "powershell",
                    "cwd": str(wd),
                    "has_nohup": False,
                    "has_python": True,
                    "python_version": "3.12.10",
                    "python3_works": False,
                }

            res = load_or_probe_environment(tmp, probe_fn=fresh_probe)
            self.assertEqual(probe_calls["n"], 1)
            self.assertTrue(res["env_probed"])
            self.assertFalse(res["env_from_file"])
            self.assertTrue(res["changed"])
            updated = json.loads(env_path.read_text(encoding="utf-8"))
            self.assertEqual(updated["platform"], "Windows")
            self.assertNotEqual(updated["detected_at"], stale_ts)

    def test_anti_loop_nudge_on_second_repeat_and_prior_context_memory(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            rt = ToolRuntime(tmp)
            seen_msgs: list[list[dict]] = []

            def handler(step: int, msgs: list[dict]) -> LLMResponse:
                seen_msgs.append(msgs)
                if step in (1, 2):
                    # Repeat same truncated write twice -> should nudge on step 2 instead of aborting at 3
                    return LLMResponse(
                        tool_calls=[ToolCall(id=f"w{step}", name="write", arguments={"path": "w.html", "content": "<html><style>x"})],
                        assistant_message={"role": "assistant", "content": "", "tool_calls": [{"id": f"w{step}", "type": "function", "function": {"name": "write", "arguments": "{}"}}]},
                    )
                if step == 3:
                    # Verify anti_loop_warning was delivered cleanly inside tool message (valid role order)
                    self.assertIn("anti_loop_warning", msgs[-1]["content"])
                    return LLMResponse(
                        tool_calls=[ToolCall(id="w3", name="write", arguments={"path": "w.html", "content": "<html><style>x</style><body>ok</body></html>"})],
                        assistant_message={"role": "assistant", "content": "", "tool_calls": [{"id": "w3", "type": "function", "function": {"name": "write", "arguments": "{}"}}]},
                    )
                return LLMResponse(text="completed cleanly")

            res = AgentSession(tmp, client=FakeClient(handler), runtime=rt).run(
                "create w.html",
                prior_context="Попередній крок: робили віджет погоди.",
            )
            self.assertEqual(res["status"], "done")
            self.assertIn("віджет погоди", seen_msgs[0][1]["content"])


if __name__ == "__main__":
    unittest.main()
