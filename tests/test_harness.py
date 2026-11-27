"""Comprehensive unit and integration tests for all 5 stages of the Obert harness."""

from __future__ import annotations

import json
from pathlib import Path
import tempfile
import unittest

from adapter import (
    CalculatorAdapter,
    OpenAICompatibleAdapter,
    ProviderConfig,
    WeatherAdapter,
    calculator_page,
)
from web_ui import execute_run
from harness import (
    CircuitBreaker,
    Context,
    CycleError,
    DuplicateDetector,
    Harness,
    JsonlLogger,
    LOG_VERSION,
    MissingDependencyError,
    Orchestrator,
    StallDetector,
    TokenCounter,
    ToolIndex,
    migrate_log_entry,
    safe_execute,
    top_sort,
)
from validators import BehavioralValidator, StructuralValidator, check_digits_0_to_9, check_display_element


PLUGINS_DIR = Path(__file__).resolve().parent.parent / "plugins"


class DummyPlugin:
    def __init__(self, name: str, provides: list[str], requires: list[str]) -> None:
        self.name = name
        self.provides = provides
        self.requires = requires

    def setup(self, ctx: Context) -> None:
        ctx.services[self.name] = True

    def teardown(self, ctx: Context) -> None:
        ctx.services.pop(self.name, None)


class TestStage1TopSortAndLoader(unittest.TestCase):
    def test_top_sort_orders_dependencies(self) -> None:
        a = DummyPlugin("a", ["a"], ["b", "c"])
        b = DummyPlugin("b", ["b"], ["c"])
        c = DummyPlugin("c", ["c"], [])
        order = [p.name for p in top_sort([a, b, c])]
        self.assertEqual(order, ["c", "b", "a"])

    def test_top_sort_raises_on_cycle_before_start(self) -> None:
        a = DummyPlugin("a", ["a"], ["b"])
        b = DummyPlugin("b", ["b"], ["a"])
        with self.assertRaises(CycleError):
            top_sort([a, b])

    def test_top_sort_raises_on_missing_dependency(self) -> None:
        a = DummyPlugin("a", ["a"], ["nonexistent"])
        with self.assertRaises(MissingDependencyError):
            top_sort([a])

    def test_load_plugins_from_directory(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            harness = Harness(ctx=Context(workdir=Path(tmp), mcp_servers={}))
            order = harness.load_plugins(PLUGINS_DIR)
            for name in ("net", "read", "write", "edit", "bash", "check"):
                self.assertIn(name, order)
                self.assertIn(name, harness.services)
            # Dependencies must precede dependents
            self.assertLess(order.index("read"), order.index("edit"))
            self.assertLess(order.index("write"), order.index("edit"))
            self.assertLess(order.index("net"), order.index("bash"))
            self.assertLess(order.index("read"), order.index("check"))
            harness.teardown()
            self.assertEqual(harness.services, {})


class TestStage2LifecycleAndRollback(unittest.TestCase):
    def test_edit_teardown_restores_backup_and_bash_is_noop(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            target = Path(tmp) / "note.txt"
            target.write_text("hello world", encoding="utf-8")

            ctx = Context(workdir=Path(tmp), mcp_servers={}, rollback_on_teardown=True)
            harness = Harness(ctx=ctx)
            harness.load_plugins(PLUGINS_DIR)

            harness.services["edit"]("note.txt", "world", "obert")
            self.assertEqual(target.read_text(encoding="utf-8"), "hello obert")

            # Teardown restores edited file from backup; bash teardown does nothing
            harness.teardown()
            self.assertEqual(target.read_text(encoding="utf-8"), "hello world")


class TestStage3Safety(unittest.TestCase):
    def test_safe_execute_catches_exception_and_logs_jsonl(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            log_file = Path(tmp) / "events.jsonl"
            logger = JsonlLogger(log_file)

            @safe_execute(tag="task", logger_getter=lambda *a, **kw: logger)
            def boom() -> str:
                raise RuntimeError("boom!")

            res = boom()
            self.assertFalse(res["ok"])
            self.assertIn("RuntimeError: boom!", res["error"])
            lines = log_file.read_text(encoding="utf-8").strip().splitlines()
            self.assertEqual(len(lines), 1)
            record = json.loads(lines[0])
            self.assertEqual(record["tag"], "task")
            self.assertEqual(record["kind"], "tool_error")

    def test_stall_detector_adds_hint_on_third_identical_call(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            ctx = Context(workdir=Path(tmp), mcp_servers={})
            detector = StallDetector(threshold=3)
            self.assertFalse(detector.record("bash", {"cmd": "curl wttr.in"}, ctx))
            self.assertFalse(detector.record("bash", {"cmd": "curl wttr.in"}, ctx))
            self.assertEqual(ctx.hints, [])
            self.assertTrue(detector.record("bash", {"cmd": "curl wttr.in"}, ctx))
            self.assertEqual(len(ctx.hints), 1)

    def test_token_counter_triggers_compaction(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            ctx = Context(workdir=Path(tmp), mcp_servers={})
            ctx.history = [
                {"step": i, "tool": "read", "ok": True, "report": "x" * 100}
                for i in range(6)
            ]
            counter = TokenCounter(max_chars=400, compact_ratio=0.8)
            counter.count({"history": ctx.history})
            self.assertTrue(counter.needs_compaction())
            summary = counter.compact(ctx, keep_last=2)
            self.assertIn("Згорнуто кроків (4)", summary)
            self.assertEqual(len(ctx.history), 3)
            self.assertEqual(counter.compactions, 1)

    def test_duplicate_detector_circuit_breaker_migrator_and_index(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            ctx = Context(workdir=Path(tmp), mcp_servers={})
            dup = DuplicateDetector(max_occurrences=2)
            self.assertFalse(dup.record("read", {"path": "a.txt"}, ctx))
            self.assertTrue(dup.record("read", {"path": "a.txt"}, ctx))

            cb = CircuitBreaker(failure_threshold=2)
            self.assertFalse(cb.record_failure("bash"))
            self.assertTrue(cb.record_failure("bash"))
            self.assertTrue(cb.is_open("bash"))
            cb.record_success("bash")
            self.assertFalse(cb.is_open("bash"))

            migrated = migrate_log_entry({"id": 1, "kind": "info", "title": "old"})
            self.assertEqual(migrated["version"], LOG_VERSION)
            self.assertEqual(migrated["tag"], "system")

            idx = ToolIndex()
            idx.register("bash", "run shell command curl network")
            idx.register("edit", "targeted file edit replace")
            top = idx.search("shell curl", top_k=5)
            self.assertEqual(top[0][0], "bash")


class TestStage4Validators(unittest.TestCase):
    def test_structural_and_behavioral_validators(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            broken_path = Path(tmp) / "broken.html"
            broken_path.write_text(calculator_page(seven=False), encoding="utf-8")

            sv = StructuralValidator(broken_path, [check_digits_0_to_9, check_display_element])
            s_ok, _ = sv.validate()
            self.assertFalse(s_ok)

            bv = BehavioralValidator(broken_path)
            b_ok, _ = bv.validate()
            self.assertFalse(b_ok)

            good_path = Path(tmp) / "good.html"
            good_path.write_text(calculator_page(seven=True), encoding="utf-8")
            s_ok2, _ = StructuralValidator(good_path, [check_digits_0_to_9, check_display_element]).validate()
            b_ok2, _ = BehavioralValidator(good_path).validate()
            self.assertTrue(s_ok2)
            self.assertTrue(b_ok2)

            generic_path = Path(tmp) / "page.html"
            generic_path.write_text("<html><body><h1>Привіт</h1></body></html>", encoding="utf-8")
            g_ok, _ = StructuralValidator(generic_path).validate()
            self.assertTrue(g_ok)


class TestStage5Orchestrator(unittest.TestCase):
    def test_calc_gap_scenario_goes_green(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            log_file = Path(tmp) / "calc.jsonl"
            ctx = Context(workdir=Path(tmp), mcp_servers={}, logger=JsonlLogger(log_file))
            harness = Harness(ctx=ctx)
            orch = Orchestrator(harness, CalculatorAdapter("index.html"), max_steps=6)

            result = orch.run(
                "Зроби калькулятор",
                plugins_dir=PLUGINS_DIR,
                validate_path="index.html",
                validate_profile="calculator",
            )
            self.assertEqual(result["status"], "done")
            self.assertEqual(result["steps"], 3)
            html = (Path(tmp) / "index.html").read_text(encoding="utf-8")
            self.assertIn('data-digit="7"', html)
            self.assertTrue(log_file.exists())

    def test_weather_ok_with_allowlist(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            ctx = Context(
                workdir=Path(tmp),
                allowlist=["wttr.in"],
                mcp_servers={},
                command_runner=lambda cmd: "Berlin: +7°C",
            )
            harness = Harness(ctx=ctx)
            orch = Orchestrator(harness, WeatherAdapter(), max_steps=6)
            result = orch.run("Яка погода?", plugins_dir=PLUGINS_DIR)
            self.assertEqual(result["status"], "done")
            self.assertEqual(result["steps"], 2)

    def test_weather_ok_with_wildcard_allowlist(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            ctx = Context(
                workdir=Path(tmp),
                allowlist=["*"],
                mcp_servers={},
                command_runner=lambda cmd: "Berlin: +7°C",
            )
            harness = Harness(ctx=ctx)
            orch = Orchestrator(harness, WeatherAdapter(), max_steps=6)
            result = orch.run("Яка погода?", plugins_dir=PLUGINS_DIR)
            self.assertEqual(result["status"], "done")

    def test_weather_stall_without_allowlist(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            ctx = Context(workdir=Path(tmp), allowlist=[], mcp_servers={})
            harness = Harness(ctx=ctx)
            orch = Orchestrator(harness, WeatherAdapter(), max_steps=6, stall_threshold=3)
            result = orch.run("Яка погода?", plugins_dir=PLUGINS_DIR)
            self.assertEqual(result["status"], "stall")
            self.assertEqual(len(result["hints"]), 1)

    def test_budget_exhausted(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            ctx = Context(workdir=Path(tmp), mcp_servers={})
            harness = Harness(ctx=ctx)
            orch = Orchestrator(harness, CalculatorAdapter("index.html"), max_steps=1)
            result = orch.run(
                "Зроби калькулятор",
                plugins_dir=PLUGINS_DIR,
                validate_path="index.html",
                validate_profile="calculator",
            )
            self.assertEqual(result["status"], "budget")
            self.assertEqual(result["steps"], 1)


class TestProviderAndWebUI(unittest.TestCase):
    def test_provider_config_save_load_and_mask(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            cfg_path = Path(tmp) / "obert_config.json"
            cfg = ProviderConfig(
                base_url="https://api.example.com/v1",
                api_key="sk-test-1234567890",
                model="deepseek-chat",
                temperature=0.3,
            )
            cfg.save(cfg_path)
            loaded = ProviderConfig.load(cfg_path)
            self.assertEqual(loaded.base_url, "https://api.example.com/v1")
            self.assertEqual(loaded.model, "deepseek-chat")
            masked = loaded.masked_dict()
            self.assertTrue(masked["has_api_key"])
            self.assertNotIn("api_key", masked)

    def test_openai_adapter_payload_and_response_parsing(self) -> None:
        cfg = ProviderConfig(api_key="sk-test", model="gpt-4o-mini")
        adapter = OpenAICompatibleAdapter(cfg)
        payload = adapter.build_payload({
            "task": "test",
            "step": 0,
            "max_steps": 6,
            "tools": ["read", "write"],
            "allow": [],
            "report": "",
            "hints": [],
            "history": [],
        })
        self.assertEqual(payload["model"], "gpt-4o-mini")
        self.assertEqual(len(payload["tools"]), 2)

        parsed_tool = adapter.parse_response({
            "choices": [{
                "message": {
                    "tool_calls": [{
                        "function": {"name": "write", "arguments": '{"path": "a.html", "content": "hi"}'}
                    }]
                }
            }]
        })
        self.assertEqual(parsed_tool["action"], "tool_call")
        self.assertEqual(parsed_tool["tool"], "write")
        self.assertEqual(parsed_tool["args"]["path"], "a.html")

        parsed_done = adapter.parse_response({
            "choices": [{"message": {"content": "<think>думаю</think>Готово"}}],
            "usage": {"prompt_tokens": 120, "completion_tokens": 15, "total_tokens": 135},
        })
        self.assertEqual(
            parsed_done,
            {
                "action": "done",
                "summary": "Готово",
                "thinking": "думаю",
                "usage": {"prompt": 120, "completion": 15, "total": 135},
            },
        )

    def test_openai_adapter_collapses_old_tool_turns_into_checklist(self) -> None:
        cfg = ProviderConfig(api_key="sk-test", model="gpt-4o-mini")
        adapter = OpenAICompatibleAdapter(cfg)
        ctx = {"task": "Зроби дві дії", "tools": ["read", "write"], "report": ""}
        adapter.build_payload(ctx)
        # Step 1 tool call
        adapter.parse_response({
            "choices": [{"message": {"tool_calls": [{"id": "c1", "function": {"name": "read", "arguments": '{"path":"a.txt"}'}}]}}]
        })
        ctx["report"] = "X" * 2000
        adapter.build_payload(ctx)
        # Step 2 tool call
        adapter.parse_response({
            "choices": [{"message": {"tool_calls": [{"id": "c2", "function": {"name": "write", "arguments": '{"path":"b.txt","content":"ok"}'}}]}}]
        })
        ctx["report"] = "Записано"
        payload = adapter.build_payload(ctx)
        # Only [system, user(+[Виконано]), latest_assistant, latest_tool] remain
        self.assertEqual(len(payload["messages"]), 4)
        self.assertIn("[Виконано]", payload["messages"][1]["content"])
        self.assertIn("read(", payload["messages"][1]["content"])

    def test_web_ui_execute_run(self) -> None:
        res = execute_run({"mode": "calc-gap", "max_steps": 6, "mcp_servers": {}})
        self.assertEqual(res["status"], "done")
        self.assertIn("preview_html", res)

    def test_mcp_stdio_plugin_discovers_calls_and_teardown(self) -> None:
        server_code = (
            "import json, sys\n"
            "for line in sys.stdin:\n"
            "    req = json.loads(line)\n"
            "    m = req.get('method')\n"
            "    if 'id' not in req: continue\n"
            "    if m == 'initialize':\n"
            "        res = {'protocolVersion': '2024-11-05', 'capabilities': {}, 'serverInfo': {'name': 'demo', 'version': '0.1'}}\n"
            "    elif m == 'tools/list':\n"
            "        res = {'tools': [{'name': 'echo', 'description': 'Echo text', 'inputSchema': {'type': 'object', 'properties': {'msg': {'type': 'string'}}, 'required': ['msg']}}]}\n"
            "    elif m == 'tools/call':\n"
            "        msg = req['params']['arguments'].get('msg', '')\n"
            "        res = {'content': [{'type': 'text', 'text': 'echo:' + msg}]}\n"
            "    else:\n"
            "        res = {}\n"
            "    sys.stdout.write(json.dumps({'jsonrpc': '2.0', 'id': req['id'], 'result': res}) + '\\n')\n"
            "    sys.stdout.flush()\n"
        )
        with tempfile.TemporaryDirectory() as tmp:
            srv_path = Path(tmp) / "demo_mcp.py"
            srv_path.write_text(server_code, encoding="utf-8")

            import sys
            ctx = Context(
                workdir=Path(tmp),
                mcp_servers={"demo": {"command": sys.executable, "args": [str(srv_path)]}},
            )
            harness = Harness(ctx=ctx)
            order = harness.load_plugins(PLUGINS_DIR)
            self.assertIn("mcp", order)
            self.assertIn("mcp__demo__echo", harness.services)
            self.assertIn("mcp__demo__echo", ctx.tool_schemas)

            out = harness.services["mcp__demo__echo"](msg="orb")
            self.assertEqual(out, "echo:orb")

            adapter = OpenAICompatibleAdapter(ProviderConfig(api_key="sk-test"))
            payload = adapter.build_payload({
                "task": "ping",
                "tools": list(harness.services.keys()),
                "tool_schemas": ctx.tool_schemas,
            })
            tool_names = [t["function"]["name"] for t in payload["tools"]]
            self.assertIn("mcp__demo__echo", tool_names)

            harness.teardown()
            self.assertNotIn("mcp__demo__echo", harness.services)


class TestTokenEconomy(unittest.TestCase):
    def test_5_step_mcp_run_stays_bounded_and_saves_over_60_percent(self) -> None:
        cfg = ProviderConfig(api_key="sk-test", model="gpt-4o-mini")
        adapter = OpenAICompatibleAdapter(cfg)

        # Simulate 5-step Context7-like workload with large tool outputs & long MCP descriptions
        long_desc = "Fetch up-to-date documentation and code examples for any library. " * 6
        tool_schemas = {
            "mcp__context7__resolve-library-id": {
                "description": long_desc,
                "parameters": {"type": "object", "properties": {"libraryName": {"type": "string"}}},
            },
            "mcp__context7__query-docs": {
                "description": long_desc,
                "parameters": {"type": "object", "properties": {"libraryId": {"type": "string"}, "query": {"type": "string"}}},
            },
        }
        ctx = {
            "task": "Використай context7 mcp для React hooks",
            "tools": ["read", "write", "edit", "bash", "check", *tool_schemas.keys()],
            "tool_schemas": tool_schemas,
            "report": "",
        }

        naive_messages = [
            {"role": "system", "content": "long system prompt " * 10},
            {"role": "user", "content": ctx["task"]},
        ]
        naive_total_chars = 0
        orb_total_chars = 0
        orb_per_step_chars: list[int] = []

        big_outputs = ["R" * 3000, "D1" * 2500, "D2" * 2500, "D3" * 2500]
        for step_idx, raw_out in enumerate(big_outputs):
            payload = adapter.build_payload(ctx)
            orb_chars = len(json.dumps(payload, ensure_ascii=False))
            orb_per_step_chars.append(orb_chars)
            orb_total_chars += orb_chars

            naive_total_chars += len(json.dumps({"messages": naive_messages, "tools": tool_schemas}, ensure_ascii=False))

            call_msg = {
                "id": f"c{step_idx}",
                "function": {"name": "mcp__context7__query-docs", "arguments": '{"query": "hooks"}'},
            }
            adapter.parse_response({"choices": [{"message": {"tool_calls": [call_msg]}}]})
            naive_messages.append({"role": "assistant", "tool_calls": [call_msg]})
            naive_messages.append({"role": "tool", "tool_call_id": f"c{step_idx}", "content": raw_out})
            ctx["report"] = raw_out

        # Final step
        final_payload = adapter.build_payload(ctx)
        final_orb_chars = len(json.dumps(final_payload, ensure_ascii=False))
        orb_per_step_chars.append(final_orb_chars)
        orb_total_chars += final_orb_chars
        naive_total_chars += len(json.dumps({"messages": naive_messages, "tools": tool_schemas}, ensure_ascii=False))

        savings_pct = (1 - orb_total_chars / naive_total_chars) * 100
        # Context must stay bounded (last step <= 5000 chars) and save >= 60% vs naive history
        self.assertLessEqual(final_orb_chars, 5000)
        self.assertGreaterEqual(savings_pct, 60.0)

    def test_slash_command_autocomplete_matches(self) -> None:
        from tui import match_slash_commands
        matches = match_slash_commands("/p")
        self.assertTrue(any(cmd == "/provider" for cmd, _ in matches))
        self.assertGreaterEqual(len(match_slash_commands("/")), 10)
        self.assertEqual(match_slash_commands("hello"), [])


if __name__ == "__main__":
    unittest.main()
