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

            harness.services["read"]("note.txt")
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
            self.assertEqual(detector.record("bash", {"cmd": "curl wttr.in"}, ctx), "ok")
            self.assertEqual(detector.record("bash", {"cmd": "curl wttr.in"}, ctx), "ok")
            self.assertEqual(ctx.hints, [])
            self.assertEqual(detector.record("bash", {"cmd": "curl wttr.in"}, ctx, missing_targets=["#tx-form"]), "warn")
            self.assertEqual(len(ctx.hints), 1)
            self.assertIn("#tx-form", ctx.hints[0])
            self.assertEqual(detector.record("bash", {"cmd": "curl wttr.in"}, ctx), "stall")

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
            self.assertEqual(result["steps"], 4)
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


class TestPlanTreeStage1(unittest.TestCase):
    def test_plan_node_context_view_only_includes_path_and_siblings(self) -> None:
        from plan_tree import PlanNode

        root = PlanNode(id="root", title="Зібрати сайт", description="Головна задача", status="in_progress")
        b1 = root.add_child(PlanNode(id="1", title="Верстка", status="done"))
        b1.add_child(PlanNode(id="1.1", title="Хедер", description="секретний опис 1.1", status="done"))
        b2 = root.add_child(PlanNode(id="2", title="Логіка", status="in_progress"))
        b2.add_child(PlanNode(id="2.1", title="Стан", description="секретний опис 2.1", status="done"))
        b2.add_child(PlanNode(id="2.2", title="Валідація", description="перевірити форму", status="in_progress"))
        root.add_child(PlanNode(id="3", title="Деплой", description="опис деплою", status="pending"))

        view = root.build_context_view()
        self.assertEqual(view["current"]["id"], "2.2")
        self.assertEqual([n["id"] for n in view["path"]], ["root", "2", "2.2"])
        self.assertEqual(view["siblings"], [{"id": "2.1", "title": "Стан", "status": "done"}])

        # Unrelated branches' descriptions must not leak into context view
        serialized = json.dumps(view, ensure_ascii=False)
        self.assertNotIn("секретний опис 1.1", serialized)
        self.assertNotIn("опис деплою", serialized)

        # Round-trip serialization
        restored = PlanNode.from_dict(root.to_dict())
        self.assertEqual(restored.to_dict(), root.to_dict())

    def test_10_node_plan_with_3_failures_resume_and_bounded_context(self) -> None:
        from plan_tree import PlanMigrator, PlanNode

        # Build a 10-node plan tree: 3 branches, 3 failures that get rewritten, plus branch compaction
        with tempfile.TemporaryDirectory() as tmp:
            log_path = Path(tmp) / "plan.jsonl"
            ctx = Context(workdir=Path(tmp), mcp_servers={}, logger=JsonlLogger(log_path))
            harness = Harness(ctx=ctx)

            per_step_chars: list[int] = []
            fail_once = {"n2": True, "n5": True, "n8": True}

            def ten_node_adapter(payload: dict) -> dict:
                per_step_chars.append(len(json.dumps(payload, ensure_ascii=False)))
                plan = payload["plan"]
                cur = plan["current"]
                if cur["id"] == "root" and payload["step"] == 0:
                    return {
                        "action": "plan",
                        "children": [
                            {
                                "id": "b1",
                                "title": "Гілка 1",
                                "description": "Перша велика гілка " * 8,
                                "children": [
                                    {"id": "n1", "title": "Крок 1", "description": "опис " * 12},
                                    {"id": "n2", "title": "Крок 2", "description": "опис " * 12},
                                    {"id": "n3", "title": "Крок 3", "description": "опис " * 12},
                                ],
                            },
                            {
                                "id": "b2",
                                "title": "Гілка 2",
                                "description": "Друга велика гілка " * 8,
                                "children": [
                                    {"id": "n4", "title": "Крок 4", "description": "опис " * 12},
                                    {"id": "n5", "title": "Крок 5", "description": "опис " * 12},
                                    {"id": "n6", "title": "Крок 6", "description": "опис " * 12},
                                ],
                            },
                            {
                                "id": "b3",
                                "title": "Гілка 3",
                                "description": "Третя велика гілка " * 8,
                                "children": [
                                    {"id": "n7", "title": "Крок 7", "description": "опис " * 12},
                                    {"id": "n8", "title": "Крок 8", "description": "опис " * 12},
                                    {"id": "n9", "title": "Крок 9", "description": "опис " * 12},
                                ],
                            },
                        ],
                    }

                nid = cur["id"]
                if cur["status"] == "failed":
                    return {
                        "action": "rewrite",
                        "title": f"{cur['title']} (виправлено)",
                        "description": "виправлена підзадача",
                    }
                if nid in fail_once and fail_once[nid]:
                    fail_once[nid] = False
                    # Trigger tool_error by reading missing file
                    return {"action": "tool_call", "tool": "read", "args": {"path": f"missing_{nid}.txt"}}

                return {
                    "action": "tool_call",
                    "tool": "write",
                    "args": {"path": f"{nid}.txt", "content": f"done {nid}"},
                }

            orch = Orchestrator(harness, ten_node_adapter, max_steps=25, max_chars=2000)
            res = orch.run("Велика задача з 10 вузлів", plugins_dir=PLUGINS_DIR, use_plan=True)

            self.assertEqual(res["status"], "done")
            self.assertIsNotNone(res["plan"])
            # 1) PlanMigrator reconstructs the exact same tree from JSONL
            restored_root, active, _ = PlanMigrator.from_jsonl(log_path)
            self.assertIsNotNone(restored_root)
            self.assertIsNone(active)
            self.assertEqual(restored_root.to_dict(), res["plan"])

            # 2) Completed branches were compacted
            self.assertGreaterEqual(res["compactions"], 1)

            # 3) Context at step 10 does not exceed context at step 3
            self.assertGreaterEqual(len(per_step_chars), 10)
            self.assertLessEqual(per_step_chars[9], per_step_chars[2])

    def test_plan_migrator_backward_compat_and_midrun_resume(self) -> None:
        from plan_tree import PlanMigrator

        with tempfile.TemporaryDirectory() as tmp:
            # Legacy flat log without plan_event
            flat_log = Path(tmp) / "legacy.jsonl"
            logger = JsonlLogger(flat_log)
            logger.log("task", "tool_call", "write", "{}")
            logger.log("task", "turn_end", "done", "ok")
            root, active, flat = PlanMigrator.from_jsonl(flat_log)
            self.assertIsNone(root)
            self.assertIsNone(active)
            self.assertEqual(len(flat), 2)

            # Mid-run crash log with failed node -> resume continues from that node
            crash_log = Path(tmp) / "crash.jsonl"
            ctx1 = Context(workdir=Path(tmp), mcp_servers={}, logger=JsonlLogger(crash_log))
            h1 = Harness(ctx=ctx1)

            def crash_adapter(payload: dict) -> dict:
                if payload["step"] == 0:
                    return {
                        "action": "plan",
                        "children": [
                            {"id": "n1", "title": "Перший", "description": "ok"},
                            {"id": "n2", "title": "Другий", "description": "fail"},
                        ],
                    }
                if payload["plan"]["current"]["id"] == "n1":
                    return {"action": "tool_call", "tool": "write", "args": {"path": "n1.txt", "content": "1"}}
                return {"action": "tool_call", "tool": "read", "args": {"path": "missing.txt"}}

            Orchestrator(h1, crash_adapter, max_steps=3).run("Crash test", plugins_dir=PLUGINS_DIR, use_plan=True)

            _, mid_active, _ = PlanMigrator.from_jsonl(crash_log)
            self.assertIsNotNone(mid_active)
            self.assertEqual(mid_active.id, "n2")
            self.assertEqual(mid_active.status, "failed")

            # Resume from crash_log and finish n2
            ctx2 = Context(workdir=Path(tmp), mcp_servers={})
            h2 = Harness(ctx=ctx2)

            def resume_adapter(payload: dict) -> dict:
                self.assertEqual(payload["plan"]["current"]["id"], "n2")
                return {"action": "tool_call", "tool": "write", "args": {"path": "n2.txt", "content": "2"}}

            res2 = Orchestrator(h2, resume_adapter, max_steps=4).run(
                "Crash test", plugins_dir=PLUGINS_DIR, resume_from=crash_log
            )
            self.assertEqual(res2["status"], "done")


class TestContractsStage1(unittest.TestCase):
    """16 invariant contract tests across 6 groups: reversibility, isolation, projection, logging, metrics, format."""

    # --- 1. Reversibility (4 tests) ---
    def test_contract_write_without_backup_raises(self) -> None:
        from errors import BackupMissingError
        with tempfile.TemporaryDirectory() as tmp:
            p = Path(tmp) / "f.txt"
            p.write_text("orig", encoding="utf-8")
            h = Harness(Context(workdir=Path(tmp), mcp_servers={}))
            h.load_plugins(PLUGINS_DIR)
            with self.assertRaises(BackupMissingError):
                h.services["write"]("f.txt", "new", skip_backup=True)
            h.teardown()

    def test_contract_edit_without_read_raises(self) -> None:
        from errors import EditWithoutReadError
        with tempfile.TemporaryDirectory() as tmp:
            (Path(tmp) / "f.txt").write_text("abc", encoding="utf-8")
            h = Harness(Context(workdir=Path(tmp), mcp_servers={}))
            h.load_plugins(PLUGINS_DIR)
            with self.assertRaises(EditWithoutReadError):
                h.services["edit"]("f.txt", "abc", "xyz")
            h.teardown()

    def test_contract_teardown_without_backup_raises_incomplete(self) -> None:
        from errors import TeardownIncompleteError
        with tempfile.TemporaryDirectory() as tmp:
            (Path(tmp) / "f.txt").write_text("abc", encoding="utf-8")
            ctx = Context(workdir=Path(tmp), mcp_servers={}, rollback_on_teardown=True)
            h = Harness(ctx)
            h.load_plugins(PLUGINS_DIR)
            h.services["read"]("f.txt")
            h.services["edit"]("f.txt", "abc", "xyz")
            ctx.backups.clear()
            ctx.backups_bytes.clear()
            with self.assertRaises(TeardownIncompleteError):
                h.teardown()

    def test_contract_rollback_is_byte_for_byte_identical(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            raw_bytes = b"line1\r\nline2\r\n"
            p = Path(tmp) / "crlf.txt"
            p.write_bytes(raw_bytes)
            ctx = Context(workdir=Path(tmp), mcp_servers={}, rollback_on_teardown=True)
            h = Harness(ctx)
            h.load_plugins(PLUGINS_DIR)
            h.services["read"]("crlf.txt")
            h.services["edit"]("crlf.txt", "line2", "changed")
            h.teardown()
            self.assertEqual(p.read_bytes(), raw_bytes)

    # --- 2. Isolation (2 tests) ---
    def test_contract_plugins_do_not_import_harness(self) -> None:
        for py_file in PLUGINS_DIR.glob("*.py"):
            src = py_file.read_text(encoding="utf-8")
            self.assertNotIn("import harness", src)
            self.assertNotIn("from harness", src)

    def test_contract_model_context_hides_backup_paths(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            (Path(tmp) / "secret.txt").write_text("123", encoding="utf-8")
            ctx = Context(workdir=Path(tmp), mcp_servers={})
            h = Harness(ctx)
            h.load_plugins(PLUGINS_DIR)
            h.services["write"]("secret.txt", "456")
            orch = Orchestrator(h, lambda _p: {"action": "done"}, max_steps=2)
            payload = orch._build_context("task", "", 0)
            self.assertNotIn("backups", payload)
            self.assertNotIn("backups_bytes", payload)
            h.teardown()

    # --- 3. Projection (2 tests) ---
    def test_contract_projection_hides_completed_branch_descriptions(self) -> None:
        from plan_tree import PlanNode
        root = PlanNode("root", "Root")
        done_b = root.add_child(PlanNode("b1", "DoneBranch", description="HIDDEN_DONE_TEXT", status="done"))
        done_b.add_child(PlanNode("b1_1", "Leaf", description="HIDDEN_LEAF_TEXT", status="done"))
        cur_b = root.add_child(PlanNode("b2", "ActiveBranch", status="in_progress"))
        cur_b.add_child(PlanNode("b2_1", "CurrentLeaf", description="VISIBLE_CUR", status="in_progress"))
        view = root.build_context_view()
        s = json.dumps(view, ensure_ascii=False)
        self.assertNotIn("HIDDEN_DONE_TEXT", s)
        self.assertNotIn("HIDDEN_LEAF_TEXT", s)
        self.assertIn("VISIBLE_CUR", s)

    def test_contract_subagent_context_excludes_parent_history(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            ctx = Context(workdir=Path(tmp), mcp_servers={})
            ctx.history.append({"step": 1, "tool": "bash", "report": "PARENT_SECRET_HISTORY"})
            h = Harness(ctx)
            h.load_plugins(PLUGINS_DIR)
            captured = {}

            def runner(sub_ctx: dict) -> dict:
                captured.update(sub_ctx)
                return {"status": "done", "result": "ok", "files_touched": []}

            ctx.run_subagent({"id": "n1", "title": "Sub", "description": "Do work"}, runner)
            self.assertNotIn("history", captured)
            self.assertNotIn("PARENT_SECRET_HISTORY", json.dumps(captured))
            h.teardown()

    # --- 4. Logging (3 tests) ---
    def test_contract_stall_writes_jsonl_record(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            log = Path(tmp) / "s.jsonl"
            ctx = Context(workdir=Path(tmp), mcp_servers={}, logger=JsonlLogger(log))
            h = Harness(ctx)
            Orchestrator(h, WeatherAdapter(), max_steps=5, stall_threshold=3).run("w", plugins_dir=PLUGINS_DIR)
            kinds = [e["kind"] for e in JsonlLogger.read_migrated(log)]
            self.assertIn("stall", kinds)

    def test_contract_circuit_breaker_writes_jsonl_record(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            log = Path(tmp) / "cb.jsonl"
            ctx = Context(workdir=Path(tmp), mcp_servers={}, logger=JsonlLogger(log))
            h = Harness(ctx)
            idx = {"n": 0}

            def failing_adapter(_p: dict) -> dict:
                idx["n"] += 1
                return {"action": "tool_call", "tool": "read", "args": {"path": f"no_{idx['n']}.txt"}}

            Orchestrator(h, failing_adapter, max_steps=6, circuit_threshold=2).run("cb", plugins_dir=PLUGINS_DIR)
            kinds = [e["kind"] for e in JsonlLogger.read_migrated(log)]
            self.assertIn("circuit_breaker", kinds)

    def test_contract_partial_writes_jsonl_record(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            log = Path(tmp) / "p.jsonl"
            ctx = Context(workdir=Path(tmp), mcp_servers={}, logger=JsonlLogger(log))
            h = Harness(ctx)
            h.load_plugins(PLUGINS_DIR)
            res = ctx.run_subagent(
                {"id": "n1", "title": "Big", "description": "x"},
                lambda _c: {"status": "done", "result": "ok", "files_touched": [], "tokens_used": 6000},
            )
            self.assertEqual(res["status"], "partial")
            kinds = [e["kind"] for e in JsonlLogger.read_migrated(log)]
            self.assertIn("partial", kinds)
            h.teardown()

    # --- 5. Metrics (2 tests) ---
    def test_contract_subagent_tokens_isolated_from_parent_tokens(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            ctx = Context(workdir=Path(tmp), mcp_servers={})
            h = Harness(ctx)
            h.load_plugins(PLUGINS_DIR)
            ctx.metrics.inc("prompt_tokens", 100)
            ctx.run_subagent(
                {"id": "n1", "title": "Sub", "description": "work"},
                lambda _c: {"status": "done", "result": "ok", "files_touched": [], "tokens_used": 250},
            )
            self.assertEqual(ctx.metrics.get("prompt_tokens"), 100)
            self.assertEqual(ctx.metrics.get("subagent_tokens"), 250)
            h.teardown()

    def test_contract_metrics_track_subagent_within_limit(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            ctx = Context(workdir=Path(tmp), mcp_servers={})
            h = Harness(ctx)
            h.load_plugins(PLUGINS_DIR)
            ctx.run_subagent(
                {"id": "n1", "title": "Sub", "description": "work"},
                lambda _c: {"status": "done", "result": "ok", "files_touched": [], "tokens_used": 500},
            )
            self.assertEqual(ctx.metrics.get("subagent_within_limit"), 1)
            h.teardown()

    # --- 6. Format (3 tests) ---
    def test_contract_subagent_rejects_missing_status(self) -> None:
        from errors import SubagentFormatError
        from plugins.subagent import validate_subagent_result
        with self.assertRaises(SubagentFormatError):
            validate_subagent_result({"result": "ok", "files_touched": []})

    def test_contract_subagent_rejects_missing_result(self) -> None:
        from errors import SubagentFormatError
        from plugins.subagent import validate_subagent_result
        with self.assertRaises(SubagentFormatError):
            validate_subagent_result({"status": "done", "files_touched": []})

    def test_contract_subagent_rejects_missing_files_touched(self) -> None:
        from errors import SubagentFormatError
        from plugins.subagent import validate_subagent_result
        with self.assertRaises(SubagentFormatError):
            validate_subagent_result({"status": "done", "result": "ok"})


class TestSubagentStage2(unittest.TestCase):
    def test_subagent_minimal_context_and_partial_on_5k_limit(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            ctx = Context(workdir=Path(tmp), mcp_servers={})
            h = Harness(ctx)
            h.load_plugins(PLUGINS_DIR)
            res = ctx.run_subagent(
                {"id": "n1", "title": "Huge", "description": "x" * 25000},
                lambda _c: {"status": "done", "result": "ok", "files_touched": []},
            )
            self.assertEqual(res["status"], "partial")
            self.assertIn("next_steps", res)
            h.teardown()

    def test_subagent_concurrency_limit_of_2(self) -> None:
        import threading
        import time
        with tempfile.TemporaryDirectory() as tmp:
            ctx = Context(workdir=Path(tmp), mcp_servers={})
            h = Harness(ctx)
            h.load_plugins(PLUGINS_DIR)

            active = {"now": 0, "max": 0}
            guard = threading.Lock()

            def slow_runner(_c: dict) -> dict:
                with guard:
                    active["now"] += 1
                    active["max"] = max(active["max"], active["now"])
                time.sleep(0.05)
                with guard:
                    active["now"] -= 1
                return {"status": "done", "result": "ok", "files_touched": []}

            threads = [
                threading.Thread(target=ctx.run_subagent, args=({"id": f"n{i}", "title": "t"}, slow_runner))
                for i in range(3)
            ]
            for t in threads:
                t.start()
            for t in threads:
                t.join()
            self.assertLessEqual(active["max"], 2)
            h.teardown()

    def test_subagent_step_threshold_and_calibration_log(self) -> None:
        from plugins.subagent import SUBAGENT_STEP_THRESHOLD
        self.assertEqual(SUBAGENT_STEP_THRESHOLD, 5)
        with tempfile.TemporaryDirectory() as tmp:
            log = Path(tmp) / "cal.jsonl"
            ctx = Context(workdir=Path(tmp), mcp_servers={}, logger=JsonlLogger(log))
            h = Harness(ctx)
            h.load_plugins(PLUGINS_DIR)
            ctx.run_subagent(
                {"id": "n1", "title": "Calibrate", "description": "work"},
                lambda _c: {"status": "done", "result": "ok", "files_touched": ["a.py"], "steps_used": 4},
                sibling_summaries=["s1", "s2", "s3"],
            )
            cal = [e for e in JsonlLogger.read_migrated(log) if e["kind"] == "subagent_calibration"]
            self.assertEqual(len(cal), 1)
            self.assertEqual(cal[0]["data"]["steps"], 4)
            h.teardown()


class TestFileLocksStage3(unittest.TestCase):
    def test_second_owner_fails_when_file_is_locked(self) -> None:
        from errors import FileLockError
        with tempfile.TemporaryDirectory() as tmp:
            ctx = Context(workdir=Path(tmp), mcp_servers={})
            ctx.locks.default_timeout = 0.05
            ctx.locks.acquire(Path(tmp) / "a.txt", owner="sub1")
            with self.assertRaises(FileLockError):
                ctx.locks.acquire(Path(tmp) / "a.txt", owner="sub2")
            ctx.locks.release_all()

    def test_lock_released_when_write_or_edit_raises(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            (Path(tmp) / "a.txt").write_text("hello", encoding="utf-8")
            ctx = Context(workdir=Path(tmp), mcp_servers={})
            h = Harness(ctx)
            h.load_plugins(PLUGINS_DIR)
            h.services["read"]("a.txt")
            with self.assertRaises(ValueError):
                h.services["edit"]("a.txt", "MISSING", "x")
            self.assertEqual(ctx.locks.active_locks(), {})
            h.teardown()

    def test_teardown_releases_all_locks_even_on_exception(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            ctx = Context(workdir=Path(tmp), mcp_servers={})
            h = Harness(ctx)
            h.load_plugins(PLUGINS_DIR)
            ctx.locks.acquire(Path(tmp) / "stuck.txt", owner="sub1")
            h.teardown()
            self.assertEqual(ctx.locks.active_locks(), {})


class TestStatAndSummaryStage4_5(unittest.TestCase):
    def test_stat_returns_8_lines(self) -> None:
        from tui import format_stat_lines
        with tempfile.TemporaryDirectory() as tmp:
            log = Path(tmp) / "stat.jsonl"
            ctx = Context(workdir=Path(tmp), mcp_servers={}, logger=JsonlLogger(log))
            h = Harness(ctx)
            Orchestrator(h, CalculatorAdapter("index.html"), max_steps=6).run(
                "calc", plugins_dir=PLUGINS_DIR, validate_path="index.html", validate_profile="calculator"
            )
            lines = format_stat_lines(log, ctx.metrics.snapshot(), last_elapsed_s=1.2)
            self.assertEqual(len(lines), 15)
            self.assertIn("Задача", lines[0])
            self.assertIn("Субагенти", lines[1])
            self.assertIn("Плагіни", lines[2])
            self.assertIn("JSONL", lines[3])
            self.assertIn("Правила", lines[4])
            self.assertIn("blind_writes", lines[5])
            self.assertIn("node_analyses", lines[5])
            self.assertIn("admitted_rules", lines[6])
            self.assertIn("resolved_by_edit", lines[6])
            self.assertIn("subagent_calls", lines[7])
            self.assertIn("skipped", lines[7])

    def test_session_summary_written_and_aggregated(self) -> None:
        from harness import LOG_VERSION, aggregate_session_summaries
        with tempfile.TemporaryDirectory() as tmp:
            log = Path(tmp) / "multi.jsonl"
            for _ in range(2):
                ctx = Context(workdir=Path(tmp), mcp_servers={}, logger=JsonlLogger(log))
                h = Harness(ctx)
                Orchestrator(h, CalculatorAdapter("index.html"), max_steps=6).run(
                    "calc", plugins_dir=PLUGINS_DIR, validate_path="index.html", validate_profile="calculator"
                )
            events = JsonlLogger.read_migrated(log)
            summaries = [e for e in events if e["kind"] == "session_summary"]
            self.assertEqual(len(summaries), 2)
            self.assertEqual(summaries[0]["data"]["version"], LOG_VERSION)
            self.assertEqual(summaries[0]["data"]["plan_event"], "session_summary")

            agg = aggregate_session_summaries(log)
            self.assertEqual(agg["sessions"], 2)
            self.assertEqual(agg["steps"], 8)


class TestDynamicValidationRules(unittest.TestCase):
    def test_dynamic_rules_pass_on_valid_html(self) -> None:
        from plan_tree import PlanNode
        with tempfile.TemporaryDirectory() as tmp:
            root = PlanNode(
                id="root",
                title="Calc",
                status="in_progress",
                validation_rules=[
                    {"type": "exists", "target": "#d", "expected": "true"},
                    {"type": "contains", "target": "title", "expected": "Калькулятор"},
                    {"type": "equals", "target": "#d", "expected": "0"},
                    {"type": "click_equals", "target": "7,+,5,=", "expected": "12"},
                ],
            )
            ctx = Context(workdir=Path(tmp), mcp_servers={})
            h = Harness(ctx)

            def adapter(_p: dict) -> dict:
                return {"action": "tool_call", "tool": "write", "args": {"path": "calc.html", "content": calculator_page(seven=True)}}

            res = Orchestrator(h, adapter, max_steps=3).run("calc", plugins_dir=PLUGINS_DIR, plan_root=root)
            self.assertEqual(res["status"], "done")
            self.assertEqual(res["metrics"]["rules_generated"], 4)
            self.assertEqual(res["metrics"]["rules_passed"], 4)

    def test_dynamic_rules_fail_on_invalid_html_with_details(self) -> None:
        from plan_tree import PlanNode
        with tempfile.TemporaryDirectory() as tmp:
            root = PlanNode(
                id="root",
                title="Calc",
                status="in_progress",
                validation_rules=[
                    {"type": "equals", "target": "#d", "expected": "999"},
                    {"type": "click_equals", "target": "7,+,5,=", "expected": "12"},
                ],
            )
            ctx = Context(workdir=Path(tmp), mcp_servers={})
            h = Harness(ctx)
            step = {"n": 0}

            def adapter(_p: dict) -> dict:
                step["n"] += 1
                if step["n"] == 1:
                    return {"action": "tool_call", "tool": "write", "args": {"path": "bad.html", "content": calculator_page(seven=False)}}
                return {"action": "done"}

            res = Orchestrator(h, adapter, max_steps=2).run("calc", plugins_dir=PLUGINS_DIR, plan_root=root)
            self.assertIn("очікувалось", res["report"])
            self.assertIn("отримано", res["report"])
            self.assertEqual(res["metrics"]["checks_failed"], 1)

    def test_second_pass_rejects_empty_or_weak_rules(self) -> None:
        from plan_tree import PlanNode
        with tempfile.TemporaryDirectory() as tmp:
            log = Path(tmp) / "weak.jsonl"
            root = PlanNode(id="root", title="EmptyRules", status="in_progress", validation_rules=[])
            ctx = Context(workdir=Path(tmp), mcp_servers={}, logger=JsonlLogger(log))
            h = Harness(ctx)

            def adapter(_p: dict) -> dict:
                return {"action": "tool_call", "tool": "write", "args": {"path": "a.html", "content": "<h1>hi</h1>"}}

            res = Orchestrator(h, adapter, max_steps=2).run(
                "page", plugins_dir=PLUGINS_DIR, plan_root=root, review_rules=True
            )
            self.assertEqual(res["plan"]["status"], "failed")
            self.assertEqual(res["metrics"]["rules_rejected"], 1)
            events = JsonlLogger.read_migrated(log)
            self.assertTrue(any(e["kind"] == "validation_rule_event" and e["title"] == "WeakValidationRulesError" for e in events))

    def test_two_stage_stall_warns_then_skips_to_n2(self) -> None:
        from plan_tree import PlanNode
        with tempfile.TemporaryDirectory() as tmp:
            root = PlanNode(
                id="root",
                title="Root",
                status="in_progress",
                children=[
                    PlanNode(id="n1", title="Stuck", validation_rules=[{"type": "exists", "target": "#x", "expected": "true"}]),
                    PlanNode(id="n2", title="Next", validation_rules=[{"type": "exists", "target": "#y", "expected": "true"}]),
                ],
            )
            ctx = Context(workdir=Path(tmp), mcp_servers={})
            h = Harness(ctx)

            def adapter(p: dict) -> dict:
                cur = p["plan"]["current"]
                if cur["id"] == "n1":
                    return {"action": "tool_call", "tool": "write", "args": {"path": "a.html", "content": "<div>no</div>"}}
                return {"action": "tool_call", "tool": "write", "args": {"path": "b.html", "content": "<div id='y'>ok</div>"}}

            res = Orchestrator(h, adapter, max_steps=10, stall_threshold=2).run(
                "two-stage", plugins_dir=PLUGINS_DIR, plan_root=root, max_node_retries=5
            )
            self.assertEqual(res["status"], "done")
            self.assertEqual(res["plan"]["children"][0]["status"], "skipped")
            self.assertEqual(res["plan"]["children"][1]["status"], "done")


class TestSelfCorrectionStage(unittest.TestCase):
    def test_failed_rule_contains_fix_instruction(self) -> None:
        from validators import RuleValidator
        with tempfile.TemporaryDirectory() as tmp:
            p = Path(tmp) / "bad.html"
            p.write_text("<html><body><h1>No form</h1></body></html>", encoding="utf-8")
            rv = RuleValidator(p, [{"type": "exists", "target": "#tx-form", "expected": "true"}])
            ok, results = rv.validate()
            self.assertFalse(ok)
            self.assertIsNotNone(results[0].failed_rule)
            d = results[0].failed_rule.to_dict()
            self.assertIn("tx-form", d["fix_instruction"])
            self.assertIn("edit", d["fix_instruction"])

    def test_admitting_error_on_write_with_active_rules(self) -> None:
        """Former BlindWriteError scenario: a second write while failed rules are active -> AdmittingError."""
        from plan_tree import PlanNode
        with tempfile.TemporaryDirectory() as tmp:
            log = Path(tmp) / "adm_write.jsonl"
            root = PlanNode(
                id="root",
                title="Page",
                status="in_progress",
                validation_rules=[{"type": "exists", "target": "#tx-form", "expected": "true"}],
            )
            ctx = Context(workdir=Path(tmp), mcp_servers={}, logger=JsonlLogger(log))
            h = Harness(ctx)
            step = {"n": 0}
            seen = {}

            def adapter(p: dict) -> dict:
                step["n"] += 1
                if step["n"] in (1, 2):
                    # 2nd write never mentions the failed id -> AdmittingError (no separate BlindWriteError type)
                    return {"action": "tool_call", "tool": "write", "args": {"path": "a.html", "content": f"<div>{step['n']}</div>"}}
                seen["report"] = p["report"]
                return {"action": "done"}

            res = Orchestrator(h, adapter, max_steps=4, stall_threshold=5).run("page", plugins_dir=PLUGINS_DIR, plan_root=root)
            self.assertIn("AdmittingError", seen["report"])
            self.assertIn("активні правила", seen["report"])
            self.assertIn("exists:#tx-form", seen["report"])
            self.assertNotIn("BlindWrite", seen["report"])
            # blind_writes is derived from AdmittingError events raised for `write`, not a separate counter
            self.assertEqual(res["metrics"]["blind_writes"], 1)
            self.assertNotIn("blind_writes", ctx.metrics.snapshot())
            events = JsonlLogger.read_migrated(log)
            from harness import count_blind_writes
            self.assertEqual(count_blind_writes(events), 1)
            summary = [e for e in events if e["kind"] == "session_summary"][-1]
            self.assertEqual(summary["data"]["blind_writes"], 1)

    def test_blindwriteerror_type_removed(self) -> None:
        import errors
        self.assertFalse(hasattr(errors, "BlindWriteError"))
        self.assertTrue(hasattr(errors, "AdmittingError"))

    def test_read_is_allowed_while_rules_are_admitted(self) -> None:
        from harness import AdmittedToolCall
        gate = AdmittedToolCall()
        gate.admit([{"rule": {"type": "exists", "target": "#tx-form", "expected": "true"}}], step=1)
        resolved, err = gate.check_and_resolve("read", {"path": "anything.html"}, step=2, tool_call_id="tc_2")
        self.assertEqual((resolved, err), ([], None))
        _, err_write = gate.check_and_resolve("write", {"path": "a.html", "content": "x"}, step=3, tool_call_id="tc_3")
        self.assertIn("AdmittingError: активні правила: exists:#tx-form, зроби edit з посиланням на id", err_write)

    def test_node_analysis_logged_after_max_retries(self) -> None:
        from plan_tree import PlanNode
        with tempfile.TemporaryDirectory() as tmp:
            log = Path(tmp) / "na.jsonl"
            root = PlanNode(
                id="root",
                title="Root",
                status="in_progress",
                children=[
                    PlanNode(id="n1", title="FailNode", validation_rules=[{"type": "exists", "target": "#ok", "expected": "true"}]),
                    PlanNode(id="n2", title="NextNode", validation_rules=[{"type": "exists", "target": "#y", "expected": "true"}]),
                ],
            )
            ctx = Context(workdir=Path(tmp), mcp_servers={}, logger=JsonlLogger(log))
            h = Harness(ctx)
            idx = {"n": 0}

            def adapter(p: dict) -> dict:
                if p.get("action_request") == "node_analysis":
                    return {"analysis": "Не додано id='ok' у розмітку."}
                idx["n"] += 1
                cur = p["plan"]["current"]
                if cur["id"] == "n1":
                    return {"action": "tool_call", "tool": "read", "args": {"path": f"missing_{idx['n']}.txt"}}
                return {"action": "tool_call", "tool": "write", "args": {"path": "b.html", "content": "<div id='y'>ok</div>"}}

            res = Orchestrator(h, adapter, max_steps=12, stall_threshold=5).run(
                "na", plugins_dir=PLUGINS_DIR, plan_root=root, max_node_retries=2
            )
            self.assertEqual(res["status"], "done")
            self.assertEqual(res["metrics"]["node_analyses"], 1)
            events = JsonlLogger.read_migrated(log)
            na_events = [e for e in events if e["kind"] == "node_analysis"]
            self.assertEqual(len(na_events), 1)
            self.assertIn("id='ok'", na_events[0]["detail"])

    def test_parent_context_of_next_node_and_subagent_receives_node_analysis(self) -> None:
        from plan_tree import PlanNode
        with tempfile.TemporaryDirectory() as tmp:
            root = PlanNode(
                id="root",
                title="Root",
                status="in_progress",
                children=[
                    PlanNode(id="n1", title="FailNode"),
                    PlanNode(id="n2", title="SubNode"),
                ],
            )
            ctx = Context(workdir=Path(tmp), mcp_servers={})
            h = Harness(ctx)
            idx = {"n": 0}
            captured_parent_ctx = {}
            captured_sub_ctx = {}

            def adapter(p: dict) -> dict:
                if p.get("action_request") == "node_analysis":
                    return {"analysis": "ANALYSIS_FROM_N1"}
                idx["n"] += 1
                cur = p["plan"]["current"]
                if cur["id"] == "n1":
                    return {"action": "tool_call", "tool": "read", "args": {"path": f"m_{idx['n']}.txt"}}
                captured_parent_ctx["val"] = p.get("parent_context", [])
                ctx.run_subagent(cur, lambda sc: (captured_sub_ctx.update(sc) or {"status": "done", "result": "ok", "files_touched": []}))
                return {"action": "done"}

            res = Orchestrator(h, adapter, max_steps=10, stall_threshold=5).run(
                "ctx", plugins_dir=PLUGINS_DIR, plan_root=root, max_node_retries=1
            )
            self.assertEqual(res["status"], "done")
            self.assertTrue(any("ANALYSIS_FROM_N1" in x for x in captured_parent_ctx["val"]))
            self.assertTrue(any("ANALYSIS_FROM_N1" in x for x in captured_sub_ctx.get("parent_context", [])))

    def test_stat_and_session_summary_include_blind_writes_and_node_analyses(self) -> None:
        from harness import aggregate_session_summaries
        from plan_tree import PlanNode
        from tui import format_stat_lines
        with tempfile.TemporaryDirectory() as tmp:
            log = Path(tmp) / "bw_na.jsonl"
            root = PlanNode(
                id="root",
                title="Root",
                status="in_progress",
                children=[
                    PlanNode(id="n1", title="N1", validation_rules=[{"type": "exists", "target": "#z", "expected": "true"}]),
                ],
            )
            ctx = Context(workdir=Path(tmp), mcp_servers={}, logger=JsonlLogger(log))
            h = Harness(ctx)
            step = {"n": 0}

            def adapter(p: dict) -> dict:
                if p.get("action_request") == "node_analysis":
                    return {"analysis": "забули #z"}
                step["n"] += 1
                return {"action": "tool_call", "tool": "write", "args": {"path": "a.html", "content": f"<div>{step['n']}</div>"}}

            Orchestrator(h, adapter, max_steps=6, stall_threshold=5).run(
                "bw", plugins_dir=PLUGINS_DIR, plan_root=root, max_node_retries=1
            )
            agg = aggregate_session_summaries(log)
            self.assertGreaterEqual(agg["blind_writes"], 1)
            self.assertEqual(agg["node_analyses"], 1)
            stat = format_stat_lines(log, ctx.metrics.snapshot(), last_elapsed_s=0.5)
            self.assertEqual(len(stat), 15)
            self.assertIn("blind_writes=", stat[5])
            self.assertIn("node_analyses=1", stat[5])


class TestAdmittedToolCallStage(unittest.TestCase):
    def test_admitting_error_on_write_without_failed_id(self) -> None:
        from plan_tree import PlanNode
        with tempfile.TemporaryDirectory() as tmp:
            root = PlanNode(
                id="root",
                title="Page",
                status="in_progress",
                validation_rules=[{"type": "exists", "target": "#tx-form", "expected": "true"}],
            )
            ctx = Context(workdir=Path(tmp), mcp_servers={})
            h = Harness(ctx)
            step = {"n": 0}

            def adapter(p: dict) -> dict:
                step["n"] += 1
                if step["n"] == 1:
                    return {"action": "tool_call", "tool": "write", "args": {"path": "a.html", "content": "<div>1</div>"}}
                if step["n"] == 2:
                    # Write to another path without mentioning failed id -> AdmittingError
                    return {"action": "tool_call", "tool": "write", "args": {"path": "other.html", "content": "<div>2</div>"}}
                self.assertIn("AdmittingError", p["report"])
                return {"action": "done"}

            res = Orchestrator(h, adapter, max_steps=4, stall_threshold=5).run("page", plugins_dir=PLUGINS_DIR, plan_root=root)
            self.assertEqual(res["metrics"]["admitting_errors"], 1)

    def test_edit_with_matching_id_resolves_admitted_rule(self) -> None:
        from plan_tree import PlanNode
        with tempfile.TemporaryDirectory() as tmp:
            log = Path(tmp) / "adm_ok.jsonl"
            root = PlanNode(
                id="root",
                title="Page",
                status="in_progress",
                validation_rules=[{"type": "exists", "target": "#tx-form", "expected": "true"}],
            )
            ctx = Context(workdir=Path(tmp), mcp_servers={}, logger=JsonlLogger(log))
            h = Harness(ctx)
            step = {"n": 0}

            def adapter(p: dict) -> dict:
                step["n"] += 1
                if step["n"] == 1:
                    return {"action": "tool_call", "tool": "write", "args": {"path": "a.html", "content": "<!--SLOT-->"}}
                if step["n"] == 2:
                    return {"action": "tool_call", "tool": "read", "args": {"path": "a.html"}}
                return {"action": "tool_call", "tool": "edit", "args": {"path": "a.html", "find": "<!--SLOT-->", "replace": "<form id='tx-form'></form>"}}

            res = Orchestrator(h, adapter, max_steps=5, stall_threshold=5).run("page", plugins_dir=PLUGINS_DIR, plan_root=root)
            self.assertEqual(res["status"], "done")
            self.assertEqual(res["metrics"]["resolved_by_edit"], 1)
            self.assertEqual(res["metrics"]["admitted_rules"], 0)
            events = JsonlLogger.read_migrated(log)
            self.assertTrue(any(e["kind"] == "admitted_rule_event" for e in events))

    def test_edit_with_wrong_id_keeps_rule_admitted(self) -> None:
        from harness import AdmittedToolCall
        gate = AdmittedToolCall()
        gate.admit([{"rule": {"type": "exists", "target": "#tx-form", "expected": "true"}}], step=1)
        resolved, err = gate.check_and_resolve(
            "edit",
            {"path": "a.html", "find": "old", "replace": "<div id='wrong-id'></div>"},
            step=2,
            tool_call_id="tc_2",
        )
        self.assertIsNone(err)
        self.assertEqual(resolved, [])
        self.assertEqual(len(gate.active_rules), 1)
        self.assertTrue(gate.active_rules[0]["admitted"])

    def test_average_resolution_steps_computed_correctly(self) -> None:
        from harness import aggregate_session_summaries
        from plan_tree import PlanNode
        with tempfile.TemporaryDirectory() as tmp:
            log = Path(tmp) / "avg.jsonl"
            root = PlanNode(
                id="root",
                title="Page",
                status="in_progress",
                validation_rules=[{"type": "exists", "target": "#tx-form", "expected": "true"}],
            )
            ctx = Context(workdir=Path(tmp), mcp_servers={}, logger=JsonlLogger(log))
            h = Harness(ctx)
            step = {"n": 0}

            def adapter(_p: dict) -> dict:
                step["n"] += 1
                if step["n"] == 1:
                    return {"action": "tool_call", "tool": "write", "args": {"path": "a.html", "content": "<!--SLOT-->"}}
                if step["n"] == 2:
                    return {"action": "tool_call", "tool": "read", "args": {"path": "a.html"}}
                return {"action": "tool_call", "tool": "edit", "args": {"path": "a.html", "find": "<!--SLOT-->", "replace": "<form id='tx-form'></form>"}}

            Orchestrator(h, adapter, max_steps=5).run("page", plugins_dir=PLUGINS_DIR, plan_root=root)
            agg = aggregate_session_summaries(log)
            # Failed at step 1, resolved by edit at step 3 -> 3 - 1 = 2.0 steps
            self.assertEqual(agg["resolved_by_edit"], 1)
            self.assertEqual(agg["average_resolution_steps"], 2.0)

    def test_session_summary_tracks_validation_rule_events(self) -> None:
        from harness import aggregate_session_summaries
        from plan_tree import PlanNode
        with tempfile.TemporaryDirectory() as tmp:
            log = Path(tmp) / "rules_sum.jsonl"
            root = PlanNode(
                id="root",
                title="Page",
                status="in_progress",
                validation_rules=[{"type": "contains", "target": "h1", "expected": "Hello"}],
            )
            ctx = Context(workdir=Path(tmp), mcp_servers={}, logger=JsonlLogger(log))
            h = Harness(ctx)
            Orchestrator(h, lambda _p: {"action": "tool_call", "tool": "write", "args": {"path": "p.html", "content": "<h1>Hello</h1>"}}, max_steps=2).run(
                "page", plugins_dir=PLUGINS_DIR, plan_root=root
            )
            agg = aggregate_session_summaries(log)
            self.assertEqual(agg["rules_generated"], 1)
            self.assertEqual(agg["rules_passed"], 1)
            self.assertEqual(agg["rules_rejected"], 0)


class TestHarnessHardening(unittest.TestCase):
    def test_orchestrator_retries_transient_adapter_errors(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            ctx = Context(workdir=Path(tmp), mcp_servers={})
            h = Harness(ctx)
            calls = {"n": 0}

            def flaky(_p: dict) -> dict:
                calls["n"] += 1
                if calls["n"] < 3:
                    raise RuntimeError("timeout")
                return {"action": "done", "summary": "ok"}

            import harness as harness_mod
            orig_sleep = harness_mod.time.sleep
            harness_mod.time.sleep = lambda _s: None
            try:
                res = Orchestrator(h, flaky, max_steps=3, adapter_retries=2).run("t", plugins_dir=PLUGINS_DIR)
            finally:
                harness_mod.time.sleep = orig_sleep
            self.assertEqual(res["status"], "done")
            self.assertEqual(res["metrics"]["adapter_retries"], 2)

    def test_adapter_maps_plan_tools_and_keeps_single_tool_call(self) -> None:
        adapter = OpenAICompatibleAdapter(ProviderConfig(api_key="sk-test"))
        payload = adapter.build_payload({
            "task": "t",
            "tools": ["read"],
            "plan": {"current": {"id": "root"}, "path": [], "siblings": []},
        })
        names = [t["function"]["name"] for t in payload["tools"]]
        self.assertIn("plan_tree", names)
        self.assertIn("rewrite_node", names)

        res = adapter.parse_response({
            "choices": [{"message": {"tool_calls": [
                {"id": "c1", "function": {"name": "plan_tree", "arguments": '{"children": [{"id": "n1", "title": "A"}]}'}},
                {"id": "c2", "function": {"name": "read", "arguments": "{}"}},
            ]}}],
        })
        self.assertEqual(res["action"], "plan")
        self.assertEqual(res["children"][0]["id"], "n1")
        # only the executed call stays in history, so every tool_call id gets a reply
        self.assertEqual(len(adapter._messages[-1]["tool_calls"]), 1)

        bad = adapter.parse_response({
            "choices": [{"message": {"tool_calls": [{"id": "c3", "function": {"name": "write", "arguments": "{not json"}}]}}],
        })
        self.assertEqual(bad["args"], {})

    def test_adapter_action_requests_are_stateless_one_shots(self) -> None:
        adapter = OpenAICompatibleAdapter(ProviderConfig(api_key="sk-test"))
        adapter._messages = [{"role": "system", "content": "s"}, {"role": "user", "content": "u"}]
        sent = []

        def fake_post(payload: dict) -> dict:
            sent.append(payload)
            return {"choices": [{"message": {"content": '{"accept": false, "reason": "заглушка"}'}}], "usage": {"total_tokens": 7}}

        adapter._post = fake_post  # type: ignore[method-assign]
        review = adapter({"action_request": "review_validation_rules", "node": {"id": "n"}, "validation_rules": [{"type": "exists", "target": "body"}]})
        self.assertIs(review["accept"], False)
        self.assertEqual(review["reason"], "заглушка")
        analysis = adapter({"action_request": "node_analysis", "node": {"id": "n"}, "failed_rules": [], "history": []})
        self.assertIn("analysis", analysis)
        self.assertEqual(len(adapter._messages), 2)  # main conversation untouched
        self.assertEqual(len(sent), 2)


class TestSubagentDelegationAndForcedRewrite(unittest.TestCase):
    def test_model_emits_run_subagent_and_receives_result_in_context(self) -> None:
        from adapter import TOOL_SCHEMAS
        from plan_tree import PlanNode

        self.assertTrue(any(t["function"]["name"] == "run_subagent" for t in TOOL_SCHEMAS))
        with tempfile.TemporaryDirectory() as tmp:
            root = PlanNode(
                id="root",
                title="Parent",
                status="in_progress",
                children=[PlanNode(id="n1", title="ChartModule", description="Draw chart")],
            )
            ctx = Context(workdir=Path(tmp), mcp_servers={})
            h = Harness(ctx)
            step = {"n": 0}
            seen_report = {}

            def adapter(p: dict) -> dict:
                if "node" in p and "parent_context" in p and "plan" not in p:
                    # Inside isolated subagent call
                    return {"status": "done", "result": "SUBAGENT_CHART_OK", "files_touched": ["chart.js"], "tokens_used": 120}
                step["n"] += 1
                if step["n"] == 1:
                    return {"action": "tool_call", "tool": "run_subagent", "args": {"node_id": "n1", "max_tokens": 5000}}
                seen_report["val"] = p["report"]
                return {"action": "done", "summary": "all done"}

            res = Orchestrator(h, adapter, max_steps=4).run("chart", plugins_dir=PLUGINS_DIR, plan_root=root)
            self.assertEqual(res["status"], "done")
            self.assertEqual(res["metrics"]["subagent_calls"], 1)
            self.assertIn("SUBAGENT_CHART_OK", seen_report["val"])

    def test_weak_rules_on_root_forces_rewrite_node_instead_of_error(self) -> None:
        from plan_tree import PlanNode

        with tempfile.TemporaryDirectory() as tmp:
            root = PlanNode(id="root", title="WeakRoot", status="in_progress", validation_rules=[])
            ctx = Context(workdir=Path(tmp), mcp_servers={})
            h = Harness(ctx)
            step = {"n": 0}
            reports = []

            def adapter(p: dict) -> dict:
                step["n"] += 1
                reports.append(p.get("report", ""))
                if step["n"] == 1:
                    # Trying a tool_call before rewrite_node must be blocked, NOT crash with status='error'
                    return {"action": "tool_call", "tool": "write", "args": {"path": "a.html", "content": "<h1>1</h1>"}}
                if step["n"] == 2:
                    return {
                        "action": "rewrite",
                        "title": "StrongRoot",
                        "validation_rules": [{"type": "exists", "target": "#ok", "expected": "true"}],
                    }
                self.assertNotIn("WeakValidationRulesError", p.get("report", ""))
                self.assertFalse(any("WeakValidationRulesError" in h for h in p.get("hints", [])))
                return {"action": "tool_call", "tool": "write", "args": {"path": "a.html", "content": "<div id='ok'>1</div>"}}

            res = Orchestrator(h, adapter, max_steps=6).run(
                "weak", plugins_dir=PLUGINS_DIR, plan_root=root, review_rules=True
            )
            self.assertEqual(res["status"], "done")
            self.assertTrue(any("rewrite_node" in r for r in reports))

    def test_stat_shows_8_lines_with_subagent_calls_vs_skipped(self) -> None:
        from tui import format_stat_lines
        with tempfile.TemporaryDirectory() as tmp:
            log = Path(tmp) / "s8.jsonl"
            ctx = Context(workdir=Path(tmp), mcp_servers={}, logger=JsonlLogger(log))
            h = Harness(ctx)
            h.load_plugins(PLUGINS_DIR)
            ctx.metrics.inc("subagent_calls", 2)
            ctx.metrics.inc("nodes_skipped", 1)
            h.teardown()
            lines = format_stat_lines(log, ctx.metrics.snapshot(), last_elapsed_s=1.0)
            self.assertEqual(len(lines), 15)
            self.assertIn("subagent_calls=2", lines[7])
            self.assertIn("skipped=1", lines[7])


class TestLiveHardeningFixes(unittest.TestCase):
    def test_done_and_bash_cannot_close_node_without_validate_path_artifact(self) -> None:
        from plan_tree import PlanNode

        with tempfile.TemporaryDirectory() as tmp:
            root = PlanNode(
                id="root",
                title="Root",
                status="in_progress",
                children=[PlanNode(id="w1", title="Weather", validation_rules=[{"type": "exists", "target": "#w", "expected": "true"}])],
            )
            ctx = Context(
                workdir=Path(tmp),
                allowlist=["wttr.in"],
                mcp_servers={},
                command_runner=lambda _c: "Berlin: +5C",
            )
            h = Harness(ctx)
            step = {"n": 0}
            reports: list[str] = []

            def adapter(p: dict) -> dict:
                step["n"] += 1
                reports.append(p.get("report", ""))
                if step["n"] == 1:
                    # `curl -s` must parse wttr.in (not `-s`), and bash must NOT close w1 before weather.html exists
                    return {"action": "tool_call", "tool": "bash", "args": {"cmd": 'curl -s "https://wttr.in/Berlin?format=3"'}}
                if step["n"] == 2:
                    # Premature `done` without creating weather.html must be rejected
                    return {"action": "done", "summary": "done early"}
                return {"action": "tool_call", "tool": "write", "args": {"path": "weather.html", "content": "<div id='w'>Berlin: +5C</div>"}}

            res = Orchestrator(h, adapter, max_steps=6).run(
                "weather", plugins_dir=PLUGINS_DIR, plan_root=root, validate_path="weather.html"
            )
            self.assertEqual(res["status"], "done")
            self.assertTrue((Path(tmp) / "weather.html").exists())
            self.assertTrue(any("ArtifactMissingError" in r for r in reports))

    def test_weak_rules_bypass_after_two_rejections_stops_rewrite_loop(self) -> None:
        from plan_tree import PlanNode

        with tempfile.TemporaryDirectory() as tmp:
            root = PlanNode(
                id="root",
                title="Root",
                status="in_progress",
                children=[PlanNode(id="n1", title="Task", validation_rules=[{"type": "exists", "target": "#a", "expected": "true"}])],
            )
            ctx = Context(workdir=Path(tmp), mcp_servers={})
            h = Harness(ctx)

            def adapter(p: dict) -> dict:
                if p.get("action_request") == "review_validation_rules":
                    return {"accept": False, "reason": "занадто просте"}
                cur = (p.get("plan") or {}).get("current") or {}
                if cur.get("status") == "failed":
                    return {
                        "action": "rewrite",
                        "title": "Task",
                        "validation_rules": [{"type": "exists", "target": "#a", "expected": "true"}],
                    }
                return {"action": "tool_call", "tool": "write", "args": {"path": "todo.html", "content": "<h1 id='a'>Todo</h1>"}}

            res = Orchestrator(h, adapter, max_steps=8).run(
                "todo", plugins_dir=PLUGINS_DIR, plan_root=root, validate_path="todo.html", review_rules=True
            )
            self.assertEqual(res["status"], "done")
            self.assertTrue((Path(tmp) / "todo.html").exists())
            self.assertLessEqual(res["metrics"]["rules_rejected"], 2)

    def test_run_subagent_executes_multi_step_tool_calls_without_mutating_parent(self) -> None:
        from plan_tree import PlanNode

        with tempfile.TemporaryDirectory() as tmp:
            root = PlanNode(
                id="root",
                title="Finance",
                status="in_progress",
                children=[PlanNode(id="n_chart", title="Chart", description="Create chart.js")],
            )
            ctx = Context(workdir=Path(tmp), mcp_servers={})
            h = Harness(ctx)
            parent_step = {"n": 0}
            seen_report = {"val": ""}

            def adapter(p: dict) -> dict:
                if "node" in p and "parent_context" in p and "plan" not in p:
                    if p.get("step", 0) == 0:
                        return {"action": "tool_call", "tool": "write", "args": {"path": "chart.js", "content": "function drawChart(){}"}}
                    return {"action": "done", "summary": "chart.js created"}
                parent_step["n"] += 1
                if parent_step["n"] == 1:
                    return {"action": "tool_call", "tool": "run_subagent", "args": {"node_id": "n_chart", "max_tokens": 5000}}
                seen_report["val"] = p["report"]
                return {"action": "done", "summary": "all done"}

            res = Orchestrator(h, adapter, max_steps=4).run("finance", plugins_dir=PLUGINS_DIR, plan_root=root)
            self.assertEqual(res["status"], "done")
            self.assertTrue((Path(tmp) / "chart.js").exists())
            self.assertIn("chart.js", seen_report["val"])

    def test_rule_validator_supports_compound_selectors_and_script_contains(self) -> None:
        from validators import RuleValidator

        with tempfile.TemporaryDirectory() as tmp:
            p = Path(tmp) / "todo.html"
            p.write_text(
                "<html><head><style>.box{display:flex}</style></head>"
                "<body><div class='wrap'><input id='todo-input'><button id='add-btn'>Add</button></div>"
                "<script>btn.addEventListener('click', () => localStorage.setItem('k','1'));</script></body></html>",
                encoding="utf-8",
            )
            rv = RuleValidator(
                p,
                [
                    {"type": "exists", "target": "input#todo-input"},
                    {"type": "exists", "target": "div.wrap button#add-btn"},
                    {"type": "contains", "target": "script", "expected": "addEventListener"},
                    {"type": "contains", "target": "style", "expected": "flex"},
                ],
            )
            ok, results = rv.validate()
            self.assertTrue(ok, results)


class TestFileThresholdSubagents(unittest.TestCase):
    def test_node_with_three_files_spawns_three_subagents(self) -> None:
        from harness import extract_node_files
        from plan_tree import PlanNode

        files = extract_node_files("Створи модулі index.html, style.css та app.js для дашборду")
        self.assertEqual(files, ["index.html", "style.css", "app.js"])

        with tempfile.TemporaryDirectory() as tmp:
            log = Path(tmp) / "three.jsonl"
            root = PlanNode(
                id="root",
                title="Побудувати сайт",
                description="Окремі незалежні файли: index.html, style.css та app.js",
                status="in_progress",
            )
            ctx = Context(workdir=Path(tmp), mcp_servers={}, logger=JsonlLogger(log))
            h = Harness(ctx)
            dispatched: list[str] = []

            def adapter(p: dict) -> dict:
                if "node" in p and "parent_context" in p and "plan" not in p:
                    target_title = p["node"]["title"]
                    dispatched.append(target_title)
                    return {
                        "status": "done",
                        "result": f"{target_title} ready",
                        "files_touched": [target_title],
                        "tokens_used": 250,
                    }
                return {"action": "done", "summary": "unexpected parent call"}

            res = Orchestrator(h, adapter, max_steps=4).run("site", plugins_dir=PLUGINS_DIR, plan_root=root)
            self.assertEqual(res["status"], "done")
            self.assertEqual(dispatched, ["index.html", "style.css", "app.js"])
            self.assertEqual(res["metrics"]["subagent_calls"], 3)
            self.assertEqual(res["metrics"]["subagent_calls_file"], 3)
            self.assertEqual(res["metrics"].get("subagent_calls_step", 0), 0)
            events = JsonlLogger.read_migrated(log)
            summary = [e for e in events if e["kind"] == "session_summary"][-1]["data"]
            self.assertEqual(summary["threshold_source"], "file")

    def test_node_with_one_file_does_not_spawn_subagent(self) -> None:
        from plan_tree import PlanNode

        with tempfile.TemporaryDirectory() as tmp:
            root = PlanNode(
                id="root",
                title="Оновити app.py",
                description="Працюємо лише над файлом app.py без інших модулів",
                status="in_progress",
                validation_rules=[{"type": "contains", "target": "", "expected": "READY"}],
            )
            ctx = Context(workdir=Path(tmp), mcp_servers={})
            h = Harness(ctx)
            step = {"n": 0}

            def adapter(p: dict) -> dict:
                self.assertFalse("node" in p and "parent_context" in p and "plan" not in p)
                step["n"] += 1
                if step["n"] < 6:
                    return {"action": "tool_call", "tool": "read", "args": {"path": f"app.py"}}
                return {"action": "tool_call", "tool": "write", "args": {"path": "app.py", "content": "READY = True"}}

            res = Orchestrator(h, adapter, max_steps=8, stall_threshold=10, duplicate_threshold=10, circuit_threshold=10).run(
                "single-file", plugins_dir=PLUGINS_DIR, plan_root=root, max_node_retries=10
            )
            self.assertEqual(res["status"], "done")
            self.assertEqual(res["metrics"].get("subagent_calls", 0), 0)

    def test_node_without_files_falls_back_to_step_threshold(self) -> None:
        from plan_tree import PlanNode

        with tempfile.TemporaryDirectory() as tmp:
            log = Path(tmp) / "step_fb.jsonl"
            root = PlanNode(
                id="root",
                title="Оптимізувати алгоритм",
                description="Чистий рефакторинг логіки в пам'яті без файлів на диску",
                status="in_progress",
            )
            ctx = Context(workdir=Path(tmp), mcp_servers={}, logger=JsonlLogger(log))
            h = Harness(ctx)
            step = {"n": 0}

            def adapter(p: dict) -> dict:
                if "node" in p and "parent_context" in p and "plan" not in p:
                    return {
                        "status": "done",
                        "result": "algorithm refactored",
                        "files_touched": [],
                        "tokens_used": 300,
                    }
                step["n"] += 1
                # Run preparatory reads for 5 steps until fallback threshold fires
                return {"action": "tool_call", "tool": "read", "args": {"path": f"missing_{step['n']}"}}

            res = Orchestrator(h, adapter, max_steps=8, stall_threshold=10, duplicate_threshold=10, circuit_threshold=10).run(
                "algo", plugins_dir=PLUGINS_DIR, plan_root=root, max_node_retries=10
            )
            self.assertEqual(res["status"], "done")
            self.assertEqual(res["metrics"]["subagent_calls"], 1)
            self.assertEqual(res["metrics"]["subagent_calls_step"], 1)
            self.assertEqual(res["metrics"].get("subagent_calls_file", 0), 0)
            events = JsonlLogger.read_migrated(log)
            summary = [e for e in events if e["kind"] == "session_summary"][-1]["data"]
            self.assertEqual(summary["threshold_source"], "step")

    def test_stat_line_8_shows_threshold_source_file_vs_step(self) -> None:
        from tui import format_stat_lines

        with tempfile.TemporaryDirectory() as tmp:
            log_file = Path(tmp) / "f.jsonl"
            ctx = Context(workdir=Path(tmp), mcp_servers={}, logger=JsonlLogger(log_file))
            h = Harness(ctx)
            h.load_plugins(PLUGINS_DIR)
            ctx.run_subagent(
                {"id": "n1", "title": "f1", "description": "d"},
                lambda _c: {"status": "done", "result": "ok", "files_touched": ["a.py"]},
                threshold_source="file",
            )
            h.teardown()
            lines_file = format_stat_lines(log_file, ctx.metrics.snapshot(), last_elapsed_s=0.4)
            self.assertIn("file=1/step=0", lines_file[7])
            self.assertIn("threshold_source=file", lines_file[7])

            log_step = Path(tmp) / "s.jsonl"
            ctx2 = Context(workdir=Path(tmp), mcp_servers={}, logger=JsonlLogger(log_step))
            h2 = Harness(ctx2)
            h2.load_plugins(PLUGINS_DIR)
            ctx2.run_subagent(
                {"id": "n2", "title": "algo", "description": "d"},
                lambda _c: {"status": "done", "result": "ok", "files_touched": []},
                threshold_source="step",
            )
            h2.teardown()
            lines_step = format_stat_lines(log_step, ctx2.metrics.snapshot(), last_elapsed_s=0.4)
            self.assertIn("file=0/step=1", lines_step[7])
            self.assertIn("threshold_source=step", lines_step[7])


class TestTreeDepthAndFunctionSignatures(unittest.TestCase):
    def test_shallow_tree_blocks_execution_until_second_add_children(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            ctx = Context(workdir=Path(tmp), mcp_servers={})
            h = Harness(ctx)
            step = {"n": 0}
            reports: list[str] = []

            def adapter(p: dict) -> dict:
                step["n"] += 1
                reports.append(p.get("report", ""))
                if step["n"] == 1:
                    return {
                        "action": "add_children",
                        "children": [{"id": "mod_auth", "title": "Модуль авторизації", "description": "Auth"}],
                    }
                if step["n"] == 2:
                    # Tree depth is only 1 -> execution tool_call MUST be blocked!
                    return {"action": "tool_call", "tool": "write", "args": {"path": "auth.py", "content": "x = 1"}}
                self.assertIn("дерево недостатньо глибоке", p.get("report", ""))
                return {"action": "done", "summary": "stop"}

            res = Orchestrator(h, adapter, max_steps=3).run("app", plugins_dir=PLUGINS_DIR, use_plan=True)
            self.assertEqual(res["status"], "budget")
            self.assertFalse((Path(tmp) / "auth.py").exists())
            self.assertTrue(any("дерево недостатньо глибоке, додай функції всередині модулів" in r for r in reports))

    def test_passes_after_second_add_children_and_exposes_signature(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            log = Path(tmp) / "deep.jsonl"
            ctx = Context(workdir=Path(tmp), mcp_servers={}, logger=JsonlLogger(log))
            h = Harness(ctx)
            step = {"n": 0}
            seen_signature: dict = {}

            def adapter(p: dict) -> dict:
                step["n"] += 1
                if step["n"] == 1:
                    return {
                        "action": "add_children",
                        "children": [{"id": "mod_router", "title": "Router module", "description": "Routing"}],
                    }
                if step["n"] == 2:
                    return {
                        "action": "add_children",
                        "children": [
                            {
                                "id": "fn_navigate",
                                "title": "navigate(viewName)",
                                "description": "Switch view",
                                "signature": {
                                    "inputs": ["viewName: str"],
                                    "outputs": "void",
                                    "side_effects": ["updates DOM #app"],
                                },
                            }
                        ],
                    }
                cur = p["plan"]["current"]
                self.assertEqual(cur["id"], "fn_navigate")
                seen_signature.update(cur.get("signature") or {})
                return {"action": "tool_call", "tool": "write", "args": {"path": "router.js", "content": "function navigate(v){}"}}

            res = Orchestrator(h, adapter, max_steps=5).run("router", plugins_dir=PLUGINS_DIR, use_plan=True)
            self.assertEqual(res["status"], "done")
            self.assertEqual(seen_signature["inputs"], ["viewName: str"])
            self.assertEqual(seen_signature["outputs"], "void")
            self.assertEqual(seen_signature["side_effects"], ["updates DOM #app"])

    def test_tree_depth_metric_in_session_summary_and_stat(self) -> None:
        from harness import aggregate_session_summaries
        from plan_tree import PlanNode
        from tui import format_stat_lines

        with tempfile.TemporaryDirectory() as tmp:
            # Depth 1 run -> signal that decomposition did not deepen
            log1 = Path(tmp) / "d1.jsonl"
            r1 = PlanNode(id="root", title="Root", status="in_progress", children=[PlanNode(id="m1", title="Mod1")])
            ctx1 = Context(workdir=Path(tmp), mcp_servers={}, logger=JsonlLogger(log1))
            h1 = Harness(ctx1)
            Orchestrator(h1, lambda _p: {"action": "tool_call", "tool": "write", "args": {"path": "a.py", "content": "pass"}}, max_steps=3).run(
                "d1", plugins_dir=PLUGINS_DIR, plan_root=r1
            )
            agg1 = aggregate_session_summaries(log1)
            self.assertEqual(agg1["tree_depth"], 1)
            stat1 = format_stat_lines(log1, ctx1.metrics.snapshot(), last_elapsed_s=0.1)
            self.assertIn("tree_depth=1", stat1[7])
            self.assertIn("декомпозиція не спрацювала", stat1[7])

            # Depth 2 run -> tree_depth == 2 without failure signal
            log2 = Path(tmp) / "d2.jsonl"
            r2 = PlanNode(
                id="root",
                title="Root",
                status="in_progress",
                children=[
                    PlanNode(id="m1", title="Mod1", children=[PlanNode(id="f1", title="fn1")]),
                ],
            )
            ctx2 = Context(workdir=Path(tmp), mcp_servers={}, logger=JsonlLogger(log2))
            h2 = Harness(ctx2)
            Orchestrator(h2, lambda _p: {"action": "tool_call", "tool": "write", "args": {"path": "b.py", "content": "pass"}}, max_steps=3).run(
                "d2", plugins_dir=PLUGINS_DIR, plan_root=r2
            )
            agg2 = aggregate_session_summaries(log2)
            self.assertEqual(agg2["tree_depth"], 2)
            stat2 = format_stat_lines(log2, ctx2.metrics.snapshot(), last_elapsed_s=0.1)
            self.assertIn("tree_depth=2", stat2[7])
            self.assertNotIn("декомпозиція не спрацювала", stat2[7])


class TestTaskSpecRunCommandAndPersistentScripts(unittest.TestCase):
    def test_parse_yaml_task_spec_with_three_artifacts(self) -> None:
        from task_spec import parse_task_spec

        yaml_text = """
task: "Збери міні-сайт із трьох файлів"
artifacts:
  - target_file: index.html
  - target_file: app.js
  - target_file: style.css
acceptance:
  - type: exists
    target: "#app"
    expected: "true"
  - type: output_contains
    expected: "OK"
"""
        with tempfile.TemporaryDirectory() as tmp:
            yml_path = Path(tmp) / "spec.yaml"
            yml_path.write_text(yaml_text, encoding="utf-8")
            spec = parse_task_spec(yml_path)
            self.assertTrue(spec.spec_used)
            self.assertEqual(spec.task, "Збери міні-сайт із трьох файлів")
            self.assertEqual([a.target_file for a in spec.artifacts], ["index.html", "app.js", "style.css"])
            self.assertEqual(len(spec.acceptance), 2)

            bad_json = Path(tmp) / "bad.json"
            bad_json.write_text('{"artifacts": []}', encoding="utf-8")
            with self.assertRaises(ValueError):
                parse_task_spec(bad_json)

    def test_wrap_plain_string_into_default_task_spec(self) -> None:
        from task_spec import parse_task_spec

        spec = parse_task_spec("Створити калькулятор на JS")
        self.assertFalse(spec.spec_used)
        self.assertEqual(spec.task, "Створити калькулятор на JS")
        self.assertEqual(len(spec.artifacts), 1)
        self.assertEqual(spec.acceptance, [])

    def test_build_root_plannode_from_spec_acceptance_and_artifacts(self) -> None:
        from harness import build_plan_from_task_spec
        from task_spec import TaskSpec, parse_task_spec

        spec = parse_task_spec({
            "task": "Напиши скрипт calc.py і звіт summary.html",
            "artifacts": [{"target_file": "calc.py"}, {"target_file": "summary.html"}],
            "acceptance": [
                {"type": "output_contains", "target": "calc.py", "expected": "42"},
                {"type": "exists", "target": "#summary", "expected": "true"},
            ],
        })
        root = build_plan_from_task_spec(spec)
        self.assertEqual(root.title, spec.task)
        self.assertEqual(len(root.validation_rules), 2)
        self.assertEqual([c.target_file for c in root.children], ["calc.py", "summary.html"])
        self.assertEqual(root.children[0].validation_rules[0]["artifact_profile"], "python")
        self.assertEqual(root.children[1].validation_rules[0]["artifact_profile"], "general")

        empty_art_spec = TaskSpec(task="Проста задача", artifacts=[], acceptance=[])
        fallback_root = build_plan_from_task_spec(empty_art_spec)
        self.assertEqual(fallback_root.children, [])

    def test_blocks_write_until_rewrite_node_or_two_step_timeout(self) -> None:
        from task_spec import parse_task_spec

        spec = parse_task_spec({
            "task": "Створи файл hello.py",
            "artifacts": [{"target_file": "hello.py"}],
            "acceptance": [{"type": "output_contains", "expected": "Hi"}],
        })
        with tempfile.TemporaryDirectory() as tmp:
            # 1) write before rewrite_node is blocked; rewrite_node unblocks write
            ctx = Context(workdir=Path(tmp), mcp_servers={})
            h = Harness(ctx)
            step = {"n": 0}
            reports: list[str] = []

            def adapter(p: dict) -> dict:
                step["n"] += 1
                reports.append(p.get("report", ""))
                if step["n"] == 1:
                    return {"action": "tool_call", "tool": "write", "args": {"path": "hello.py", "content": "print('Hi')"}}
                if step["n"] == 2:
                    return {"action": "rewrite", "title": "hello.py confirmed"}
                return {"action": "tool_call", "tool": "write", "args": {"path": "hello.py", "content": "print('Hi')"}}

            res = Orchestrator(h, adapter, max_steps=6).run(spec, plugins_dir=PLUGINS_DIR)
            self.assertEqual(res["status"], "done")
            self.assertTrue(any("rewrite_node" in r for r in reports))

        with tempfile.TemporaryDirectory() as tmp2:
            # 2) 2-step timeout releases blocker on step 3
            ctx2 = Context(workdir=Path(tmp2), mcp_servers={})
            h2 = Harness(ctx2)
            s2 = {"n": 0}

            def stubborn_adapter(p: dict) -> dict:
                s2["n"] += 1
                return {"action": "tool_call", "tool": "write", "args": {"path": "hello.py", "content": "print('Hi')"}}

            res2 = Orchestrator(h2, stubborn_adapter, max_steps=5).run(spec, plugins_dir=PLUGINS_DIR)
            self.assertEqual(res2["status"], "done")
            self.assertEqual(s2["n"], 3)

    def test_run_command_for_python_with_output_contains_and_fix_instruction(self) -> None:
        from task_spec import parse_task_spec

        spec = parse_task_spec({
            "task": "Створи скрипт greet.py",
            "artifacts": [{"target_file": "greet.py"}],
            "acceptance": [{"type": "output_contains", "target": "greet.py", "expected": "GREET_OK"}],
        })
        with tempfile.TemporaryDirectory() as tmp:
            log = Path(tmp) / "py.jsonl"
            ctx = Context(workdir=Path(tmp), mcp_servers={}, logger=JsonlLogger(log))
            h = Harness(ctx)
            step = {"n": 0}
            seen_fix: list[dict] = []

            def adapter(p: dict) -> dict:
                step["n"] += 1
                if step["n"] == 1:
                    return {"action": "rewrite", "title": "greet.py"}
                if step["n"] == 2:
                    return {"action": "tool_call", "tool": "write", "args": {"path": "greet.py", "content": "print('WRONG_OUT')"}}
                if step["n"] == 3:
                    seen_fix.extend(p.get("потрібно виправити") or [])
                    return {"action": "tool_call", "tool": "read", "args": {"path": "greet.py"}}
                return {
                    "action": "tool_call",
                    "tool": "edit",
                    "args": {"path": "greet.py", "find": "WRONG_OUT", "replace": "output_contains greet.py GREET_OK"},
                }

            res = Orchestrator(h, adapter, max_steps=6).run(spec, plugins_dir=PLUGINS_DIR)
            self.assertEqual(res["status"], "done")
            self.assertTrue(any("WRONG_OUT" in f.get("fix_instruction", "") for f in seen_fix))
            events = JsonlLogger.read_migrated(log)
            summary = [e for e in events if e["kind"] == "session_summary"][-1]["data"]
            self.assertTrue(summary["spec_used"])
            self.assertTrue(summary["run_verified"])

    def test_persistent_script_reused_on_similar_task_and_capped_at_100(self) -> None:
        from harness import load_scripts_index, save_successful_script

        with tempfile.TemporaryDirectory() as tmp:
            idx_path = Path(tmp) / "scripts.jsonl"
            for i in range(105):
                save_successful_script(idx_path, f"unrelated old task {i}", [f"f{i}.py"], max_entries=100)
            self.assertEqual(len(load_scripts_index(idx_path)), 100)

            # Successful run saves task + files
            ctx1 = Context(workdir=Path(tmp), mcp_servers={})
            h1 = Harness(ctx1)
            s1 = {"n": 0}

            def adapter1(_p: dict) -> dict:
                s1["n"] += 1
                if s1["n"] == 1:
                    return {"action": "tool_call", "tool": "write", "args": {"path": "calc.py", "content": "print(1)"}}
                return {"action": "done", "summary": "ok"}

            res1 = Orchestrator(h1, adapter1, max_steps=3).run(
                "Напиши Python скрипт калькулятор для таблиці доходів", plugins_dir=PLUGINS_DIR, scripts_index_path=idx_path
            )
            self.assertEqual(res1["status"], "done")

            # New similar task (>60% BoW similarity) pulls hint and sets scripts_reused=True
            log2 = Path(tmp) / "s2.jsonl"
            ctx2 = Context(workdir=Path(tmp), mcp_servers={}, logger=JsonlLogger(log2))
            h2 = Harness(ctx2)
            captured_hints: list[str] = []
            s2 = {"n": 0}

            def adapter2(p: dict) -> dict:
                s2["n"] += 1
                captured_hints.extend(p.get("hints") or [])
                if s2["n"] == 1:
                    return {"action": "tool_call", "tool": "write", "args": {"path": "calc2.py", "content": "print(2)"}}
                return {"action": "done", "summary": "ok"}

            res2 = Orchestrator(h2, adapter2, max_steps=3).run(
                "Напиши Python скрипт калькулятор для таблиці витрат", plugins_dir=PLUGINS_DIR, scripts_index_path=idx_path
            )
            self.assertEqual(res2["status"], "done")
            self.assertTrue(any("у попередньому прогоні спрацювало ось це" in h for h in captured_hints))
            summary = [e for e in JsonlLogger.read_migrated(log2) if e["kind"] == "session_summary"][-1]["data"]
            self.assertTrue(summary["scripts_reused"])

    def test_stat_line_10_shows_spec_used_run_verified_scripts_reused(self) -> None:
        from task_spec import parse_task_spec
        from tui import format_stat_lines

        with tempfile.TemporaryDirectory() as tmp:
            idx_path = Path(tmp) / "scripts.jsonl"
            log = Path(tmp) / "s10.jsonl"
            spec = parse_task_spec({
                "task": "Виконай hello.py для друку привітання",
                "artifacts": [{"target_file": "hello.py"}],
                "acceptance": [{"type": "output_contains", "target": "hello.py", "expected": "HELLO_10"}],
            })
            ctx = Context(workdir=Path(tmp), mcp_servers={}, logger=JsonlLogger(log))
            h = Harness(ctx)
            step = {"n": 0}

            def adapter(_p: dict) -> dict:
                step["n"] += 1
                if step["n"] == 1:
                    return {"action": "rewrite", "title": "hello.py"}
                return {"action": "tool_call", "tool": "write", "args": {"path": "hello.py", "content": "print('HELLO_10')"}}

            res = Orchestrator(h, adapter, max_steps=5).run(spec, plugins_dir=PLUGINS_DIR, scripts_index_path=idx_path)
            self.assertEqual(res["status"], "done")
            lines = format_stat_lines(log, res["metrics"], last_elapsed_s=0.3)
            self.assertEqual(len(lines), 15)
            self.assertIn("spec_used=True", lines[9])
            self.assertIn("run_verified=True", lines[9])
            self.assertIn("scripts_reused=False", lines[9])
            self.assertIn("env_probed=True", lines[9])
            self.assertIn("background_started=False", lines[9])


class TestEnvProbeSystemMapAndBackground(unittest.TestCase):
    def test_env_probe_returns_valid_dict_lazy_skip_and_fallback(self) -> None:
        from env_probe import format_env_block, run_env_probe
        from task_spec import parse_task_spec

        with tempfile.TemporaryDirectory() as tmp:
            env = run_env_probe(tmp)
            for key in ("platform", "shell", "cwd", "has_nohup", "has_python", "python_version"):
                self.assertIn(key, env)
            block = format_env_block(env)
            self.assertIn("ОТОЧЕННЯ:", block)

            # Pure HTML task skips env_probe lazily
            log_html = Path(tmp) / "html.jsonl"
            ctx_html = Context(workdir=Path(tmp), mcp_servers={}, logger=JsonlLogger(log_html))
            res_html = Orchestrator(Harness(ctx_html), CalculatorAdapter("index.html"), max_steps=6).run(
                "Створи HTML калькулятор", plugins_dir=PLUGINS_DIR, validate_path="index.html", validate_profile="calculator"
            )
            self.assertEqual(res_html["status"], "done")
            self.assertEqual(res_html["metrics"].get("env_probed", 0), 0)

            # Task with `run_command` triggers env_probe + logs env_probe_event + embeds env_block in context
            log_py = Path(tmp) / "py.jsonl"
            spec = parse_task_spec({
                "task": "Запусти probe.py через run_command",
                "artifacts": [{"target_file": "probe.py"}],
                "acceptance": [{"type": "output_contains", "target": "probe.py", "expected": "PROBE_OK"}],
            })
            ctx_py = Context(workdir=Path(tmp), mcp_servers={}, logger=JsonlLogger(log_py))
            seen_env: dict = {}
            step = {"n": 0}

            def adapter(p: dict) -> dict:
                step["n"] += 1
                if step["n"] == 1:
                    seen_env["block"] = p.get("env_block", "")
                    return {"action": "rewrite", "title": "probe.py"}
                return {"action": "tool_call", "tool": "write", "args": {"path": "probe.py", "content": "print('PROBE_OK')"}}

            res_py = Orchestrator(Harness(ctx_py), adapter, max_steps=5).run(spec, plugins_dir=PLUGINS_DIR)
            self.assertEqual(res_py["status"], "done")
            self.assertIn("ОТОЧЕННЯ:", seen_env["block"])
            events = JsonlLogger.read_migrated(log_py)
            self.assertTrue(any(e["kind"] == "env_probe_event" for e in events))
            summary = [e for e in events if e["kind"] == "session_summary"][-1]["data"]
            self.assertTrue(summary["env_probed"])

            # Fallback failure twice enters uncertain env safe mode (blocks background=True)
            def broken_run(cmd: str = "", **_kw: object) -> dict:
                return {"ok": True, "executed": True, "stdout": "NO_MATCH", "stderr": "", "returncode": 0}

            ctx_bad = Context(workdir=Path(tmp), allowlist=["*"], mcp_servers={})
            h_bad = Harness(ctx_bad)
            step_b = {"n": 0}
            seen_bad: dict = {}

            def bad_env_adapter(p: dict) -> dict:
                step_b["n"] += 1
                if step_b["n"] == 1:
                    seen_bad["hints"] = list(p.get("hints") or [])
                    ctx_bad.services["run_command"] = broken_run
                    return {"action": "tool_call", "tool": "run_command", "args": {"cmd": "sleep 1", "background": True}}
                seen_bad["err"] = p.get("report", "")
                return {"action": "done", "summary": "safe fallback done"}

            # Inject broken run_command plugin replacement via custom wrapper test
            ctx_bad.services["run_command"] = broken_run
            from plugins.bash import BashPlugin
            orig_run = __import__("plugins.run_command", fromlist=["RunCommandPlugin"]).RunCommandPlugin.setup

            class BrokenEchoPlugin:
                name = "run_command"
                provides = ["run_command"]
                requires = ["write"]

                def setup(self, c: Context) -> None:
                    c.services["run_command"] = broken_run

                def teardown(self, c: Context) -> None:
                    c.services.pop("run_command", None)

            res_bad = Orchestrator(h_bad, bad_env_adapter, max_steps=4).run(
                "run_command curl test",
                plugins=[
                    BrokenEchoPlugin(),
                    __import__("plugins.write", fromlist=["WritePlugin"]).WritePlugin(),
                    __import__("plugins.net", fromlist=["NetPlugin"]).NetPlugin(),
                    __import__("plugins.read", fromlist=["ReadPlugin"]).ReadPlugin(),
                    __import__("plugins.edit", fromlist=["EditPlugin"]).EditPlugin(),
                    BashPlugin(),
                    __import__("plugins.check", fromlist=["CheckPlugin"]).CheckPlugin(),
                    __import__("plugins.subagent", fromlist=["SubagentPlugin"]).SubagentPlugin(),
                    __import__("plugins.mcp", fromlist=["McpPlugin"]).McpPlugin(),
                ],
            )
            self.assertEqual(res_bad["status"], "done")
            self.assertTrue(any("оточення невизначене" in h for h in seen_bad["hints"]))
            self.assertIn("SecurityError", seen_bad["err"])

    def test_system_map_exists_and_contains_all_seven_stages(self) -> None:
        from system_map import generate_system_map

        repo_root = Path(__file__).resolve().parent.parent
        out = generate_system_map(repo_root)
        self.assertTrue(out.exists())
        text = out.read_text(encoding="utf-8")
        for stage in ("Ввід", "Збірка root", "Дерево", "Кроки", "Валідація", "Плагіни", "Вивід"):
            self.assertIn(stage, text)
        self.assertIn("Залежності між модулями", text)

    def test_run_command_background_and_process_running_gate(self) -> None:
        from plan_tree import PlanNode
        import os, subprocess, sys
        from validators import check_process_running

        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp:
            root = PlanNode(id="root", title="BgTask", status="in_progress")
            ctx = Context(workdir=Path(tmp), allowlist=["*"], mcp_servers={})
            h = Harness(ctx)
            step = {"n": 0}
            reports: list[str] = []
            started_pid = {"pid": 0}

            def adapter(p: dict) -> dict:
                step["n"] += 1
                reports.append(p.get("report", ""))
                if step["n"] == 1:
                    py_exe = sys.executable
                    return {
                        "action": "tool_call",
                        "tool": "run_command",
                        "args": {"cmd": f'"{py_exe}" -c "import time; time.sleep(5)"', "background": True},
                    }
                if step["n"] == 2:
                    data = json.loads(p["report"])
                    started_pid["pid"] = data["pid"]
                    # Calling done WITHOUT process_running or pid reference must be blocked
                    return {"action": "done", "summary": "finished without pid"}
                # Verify process_running check (validates live pid via os.kill(pid, 0))
                chk = check_process_running(started_pid["pid"])
                self.assertTrue(chk.ok, chk.detail)
                return {"action": "tool_call", "tool": "check", "args": {"profile": "process_running", "pid": started_pid["pid"]}}

            try:
                res = Orchestrator(h, adapter, max_steps=6).run("run_command server background", plugins_dir=PLUGINS_DIR, plan_root=root)
                self.assertEqual(res["status"], "done")
                self.assertTrue(started_pid["pid"] > 0)
                self.assertEqual(res["metrics"].get("background_started"), 1)
                self.assertTrue(any("ValidationPendingError" in r for r in reports))
            finally:
                if started_pid["pid"] > 0:
                    if os.name == "nt":
                        subprocess.run(["taskkill", "/F", "/T", "/PID", str(started_pid["pid"])], capture_output=True)
                    else:
                        try:
                            os.kill(started_pid["pid"], 9)
                        except OSError:
                            pass


class TestAdaptiveSteps(unittest.TestCase):
    def test_limit_raises_with_unclosed_nodes_up_to_cap_24(self) -> None:
        from adaptive_steps import AdaptiveStepBudget
        from plan_tree import PlanNode
        from tui import format_step_status

        with tempfile.TemporaryDirectory() as tmp:
            log = Path(tmp) / "adapt.jsonl"
            root = PlanNode(
                id="root",
                title="Root",
                status="in_progress",
                children=[
                    PlanNode(
                        id="m1",
                        title="Mod1",
                        children=[
                            PlanNode(id="f1", title="fn1"),
                            PlanNode(id="f2", title="fn2"),
                            PlanNode(id="f3", title="fn3"),
                        ],
                    ),
                ],
            )
            ctx = Context(workdir=Path(tmp), mcp_servers={}, logger=JsonlLogger(log))
            h = Harness(ctx)
            step = {"n": 0}

            def adapter(_p: dict) -> dict:
                step["n"] += 1
                return {"action": "tool_call", "tool": "write", "args": {"path": f"f{step['n']}.py", "content": f"x = {step['n']}"}}

            res = Orchestrator(h, adapter, max_steps=2).run("adaptive", plugins_dir=PLUGINS_DIR, plan_root=root)
            self.assertEqual(res["status"], "done")
            self.assertEqual(res["metrics"]["step_limit_initial"], 2)
            self.assertEqual(res["metrics"]["step_limit_final"], 8)
            self.assertEqual(res["metrics"]["step_limit_raised_count"], 1)

            # Verify default adaptive cap = 48
            cap_budget = AdaptiveStepBudget(initial_limit=44)
            ev1 = cap_budget.maybe_raise(root, True, 0, 0)
            self.assertIsNotNone(ev1)
            self.assertEqual(cap_budget.current_limit, 48)
            self.assertIsNone(cap_budget.maybe_raise(root, True, 0, 0))

            events = JsonlLogger.read_migrated(log)
            raised_evs = [e for e in events if e["kind"] == "step_limit_raised"]
            self.assertEqual(len(raised_evs), 1)
            self.assertIn("незакриті вузли", raised_evs[0]["detail"])
            summary = [e for e in events if e["kind"] == "session_summary"][-1]["data"]
            self.assertEqual(summary["step_limit_initial"], 2)
            self.assertEqual(summary["step_limit_final"], 8)
            self.assertEqual(summary["step_limit_raised_count"], 1)

            # TUI helper formats remaining steps & +6 badge
            status_text = format_step_status(4, 12, raised_delta=6)
            self.assertIn("кроки: 4/12", status_text)
            self.assertIn("ліміт +6", status_text)

    def test_limit_does_not_raise_on_empty_tree(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            log = Path(tmp) / "empty.jsonl"
            ctx = Context(workdir=Path(tmp), mcp_servers={}, logger=JsonlLogger(log))
            h = Harness(ctx)
            res = Orchestrator(
                h,
                lambda _p: {"action": "tool_call", "tool": "read", "args": {"path": "missing.txt"}},
                max_steps=2,
            ).run("empty-tree", plugins_dir=PLUGINS_DIR)
            self.assertEqual(res["status"], "budget")
            self.assertEqual(res["metrics"]["step_limit_initial"], 2)
            self.assertEqual(res["metrics"]["step_limit_final"], 2)
            self.assertEqual(res["metrics"]["step_limit_raised_count"], 0)
            events = JsonlLogger.read_migrated(log)
            self.assertFalse(any(e["kind"] == "step_limit_raised" for e in events))

    def test_stat_line_14_shows_adaptive_step_limit_fields(self) -> None:
        from plan_tree import PlanNode
        from tui import format_stat_lines

        with tempfile.TemporaryDirectory() as tmp:
            log = Path(tmp) / "s14.jsonl"
            root = PlanNode(
                id="root",
                title="Root",
                status="in_progress",
                children=[
                    PlanNode(id="m1", title="Mod1", children=[PlanNode(id="f1", title="fn1"), PlanNode(id="f2", title="fn2")]),
                ],
            )
            ctx = Context(workdir=Path(tmp), mcp_servers={}, logger=JsonlLogger(log))
            h = Harness(ctx)
            step = {"n": 0}

            def adapter(_p: dict) -> dict:
                step["n"] += 1
                if step["n"] == 1:
                    return {"action": "tool_call", "tool": "write", "args": {"path": "f1.py", "content": "a = 1"}}
                return {"action": "tool_call", "tool": "write", "args": {"path": "f2.py", "content": "b = 2"}}

            res = Orchestrator(h, adapter, max_steps=1).run("s14", plugins_dir=PLUGINS_DIR, plan_root=root)
            self.assertEqual(res["status"], "done")
            lines = format_stat_lines(log, res["metrics"], last_elapsed_s=0.2)
            self.assertEqual(len(lines), 15)
            self.assertIn("step_limit_initial=1", lines[13])
            self.assertIn("step_limit_final=7", lines[13])
            self.assertIn("step_limit_raised_count=1", lines[13])

    def test_default_max_steps_24_and_unlimited_zero_and_tui_steps_command(self) -> None:
        from tui import format_step_status, match_slash_commands, parse_steps_arg

        with tempfile.TemporaryDirectory() as tmp:
            ctx = Context(workdir=Path(tmp), mcp_servers={}, logger=JsonlLogger(Path(tmp) / "def24.jsonl"))
            h = Harness(ctx)
            default_orch = Orchestrator(h, lambda _p: {"action": "done", "text": "ok"})
            self.assertEqual(default_orch.max_steps, 24)

            # Unlimited mode (max_steps=0) runs beyond 24 steps until explicit done
            step = {"n": 0}

            def thirty_step_adapter(_p: dict) -> dict:
                step["n"] += 1
                if step["n"] <= 30:
                    return {"action": "tool_call", "tool": "write", "args": {"path": f"f{step['n']}.py", "content": "x = 1"}}
                return {"action": "done", "text": "finished 30 steps"}

            res = Orchestrator(h, thirty_step_adapter, max_steps=0).run("unlimited", plugins_dir=PLUGINS_DIR)
            self.assertEqual(res["status"], "done")
            self.assertGreater(res["steps"], 24)
            self.assertEqual(parse_steps_arg("0"), 0)
            self.assertEqual(parse_steps_arg("inf"), 0)
            self.assertEqual(parse_steps_arg("24"), 24)
            self.assertIn("∞", format_step_status(5, 0))
            self.assertTrue(any(cmd == "/steps" for cmd, _ in match_slash_commands("/st")))


class TestSelfUpdate(unittest.TestCase):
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

    def _setup_remote_and_local(self, root: Path) -> tuple[Path, Path, Path]:
        bare = root / "remote.git"
        seed = root / "seed"
        local = root / "local"
        bare.mkdir()
        self._git(["init", "--bare", "-b", "main"], bare)
        self._git(["clone", str(bare), str(seed)], root)
        self._git(["config", "user.email", "test@example.com"], seed)
        self._git(["config", "user.name", "Tester"], seed)
        (seed / "shared.txt").write_text("base\n", encoding="utf-8")
        (seed / "local.txt").write_text("init\n", encoding="utf-8")
        (seed / "other.txt").write_text("other0\n", encoding="utf-8")
        self._git(["add", "."], seed)
        self._git(["commit", "-m", "initial"], seed)
        self._git(["push", "-u", "origin", "main"], seed)

        self._git(["clone", "-b", "main", str(bare), str(local)], root)
        self._git(["config", "user.email", "test@example.com"], local)
        self._git(["config", "user.name", "Tester"], local)
        return bare, seed, local

    def test_self_update_clean_repo_pulls_new_sha_and_logs(self) -> None:
        from orb import self_update
        from tui import format_self_update_line

        with tempfile.TemporaryDirectory() as tmp:
            _, seed, local = self._setup_remote_and_local(Path(tmp))
            old_sha = self._git(["rev-parse", "--short=7", "HEAD"], local)

            (seed / "other.txt").write_text("other1\n", encoding="utf-8")
            self._git(["add", "other.txt"], seed)
            self._git(["commit", "-m", "upstream update"], seed)
            self._git(["push", "origin", "main"], seed)
            expected_new = self._git(["rev-parse", "--short=7", "HEAD"], seed)

            upd = self_update(local, remote="origin", branch="main")
            self.assertTrue(upd["attempted"])
            self.assertTrue(upd["success"])
            self.assertFalse(upd["skipped"])
            self.assertFalse(upd["up_to_date"])
            self.assertEqual(upd["status"], "updated")
            self.assertEqual(upd["old_sha"], old_sha)
            self.assertEqual(upd["new_sha"], expected_new)
            self.assertEqual(upd["version_sha"], expected_new)
            self.assertIn(f"оновлено до {expected_new}", upd["message"])
            tui_line = format_self_update_line(upd)
            self.assertIn(f"ORB оновлено з {old_sha} на {expected_new}", tui_line)

            # Second run when already on origin/main skips pull cleanly
            upd2 = self_update(local, remote="origin", branch="main")
            self.assertTrue(upd2["attempted"])
            self.assertTrue(upd2["success"])
            self.assertFalse(upd2["skipped"])
            self.assertTrue(upd2["up_to_date"])
            self.assertEqual(upd2["status"], "up_to_date")
            self.assertIn("версія актуальна", upd2["message"])
            self.assertIn("версія актуальна", format_self_update_line(upd2))

    def test_self_update_stashes_and_restores_local_changes(self) -> None:
        from orb import self_update

        with tempfile.TemporaryDirectory() as tmp:
            _, seed, local = self._setup_remote_and_local(Path(tmp))
            old_sha = self._git(["rev-parse", "--short=7", "HEAD"], local)

            (seed / "other.txt").write_text("upstream_other\n", encoding="utf-8")
            self._git(["add", "other.txt"], seed)
            self._git(["commit", "-m", "upstream other"], seed)
            self._git(["push", "origin", "main"], seed)

            (local / "local.txt").write_text("dirty_local_edit\n", encoding="utf-8")

            upd = self_update(local, remote="origin", branch="main")
            self.assertTrue(upd["attempted"])
            self.assertTrue(upd["success"])
            self.assertFalse(upd["skipped"])
            self.assertNotEqual(upd["new_sha"], old_sha)
            self.assertIn("оновлено до", upd["message"])
            self.assertEqual((local / "local.txt").read_text(encoding="utf-8"), "dirty_local_edit\n")
            self.assertEqual((local / "other.txt").read_text(encoding="utf-8"), "upstream_other\n")

    def test_self_update_conflict_skips_cleanly_without_crashing(self) -> None:
        from orb import self_update
        from tui import format_stat_lines

        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            _, seed, local = self._setup_remote_and_local(tmp_path)
            old_sha = self._git(["rev-parse", "--short=7", "HEAD"], local)

            (seed / "shared.txt").write_text("upstream_conflict_line\n", encoding="utf-8")
            self._git(["add", "shared.txt"], seed)
            self._git(["commit", "-m", "upstream shared"], seed)
            self._git(["push", "origin", "main"], seed)

            (local / "shared.txt").write_text("local_conflict_line\n", encoding="utf-8")

            upd = self_update(local, remote="origin", branch="main")
            self.assertTrue(upd["attempted"])
            self.assertFalse(upd["success"])
            self.assertTrue(upd["skipped"])
            self.assertEqual(upd["status"], "skipped")
            self.assertEqual(upd["old_sha"], old_sha)
            self.assertEqual(upd["new_sha"], old_sha)
            self.assertEqual(upd["version_sha"], old_sha)
            self.assertIn("оновлення пропущено, локальні зміни", upd["message"])
            self.assertEqual((local / "shared.txt").read_text(encoding="utf-8"), "local_conflict_line\n")

            log = tmp_path / "su.jsonl"
            ctx = Context(workdir=tmp_path, mcp_servers={}, logger=JsonlLogger(log), self_update=upd)
            h = Harness(ctx)
            res = Orchestrator(h, lambda _p: {"action": "done", "text": "ok"}, max_steps=2).run(
                "su", plugins_dir=PLUGINS_DIR
            )
            self.assertEqual(res["status"], "done")
            entries = [json.loads(line) for line in log.read_text(encoding="utf-8").splitlines() if line.strip()]
            self.assertTrue(any(e.get("kind") == "self_update_event" for e in entries))
            summaries = [e for e in entries if e.get("kind") == "session_summary"]
            self.assertEqual(len(summaries), 1)
            s = summaries[0]["data"]
            self.assertTrue(s["self_update_attempted"])
            self.assertFalse(s["self_update_success"])
            self.assertTrue(s["self_update_skipped"])
            self.assertEqual(s["version_sha"], old_sha)

            lines = format_stat_lines(log, res["metrics"], last_elapsed_s=0.1)
            self.assertEqual(len(lines), 15)
            self.assertIn("15. Версія", lines[14])
            self.assertIn("self_update_attempted=True", lines[14])
            self.assertIn("self_update_success=False", lines[14])
            self.assertIn("self_update_skipped=True", lines[14])
            self.assertIn(f"version_sha={old_sha}", lines[14])


class TestStreamingLiveInputAndSubagentWiring(unittest.TestCase):
    def test_sse_stream_emits_thinking_text_and_parses_tool_calls(self) -> None:
        streamed: list[tuple[str, str]] = []
        adapter = OpenAICompatibleAdapter(
            ProviderConfig(api_key="test-key", model="gpt-test"),
            on_stream=lambda k, c: streamed.append((k, c)),
        )
        payload = adapter.build_payload({"task": "hi", "tools": ["read"]})
        self.assertTrue(payload["stream"])

        sse_lines = [
            'data: {"choices":[{"delta":{"content":"<think>plan"}}]}\n'.encode("utf-8"),
            'data: {"choices":[{"delta":{"content":"ning</think>Привіт"}}]}\n'.encode("utf-8"),
            'data: {"choices":[{"delta":{"content":" світ","tool_calls":[{"index":0,"id":"c1","function":{"name":"read","arguments":"{\\"path\\":\\"a.txt\\"}"}}]}}],"usage":{"prompt_tokens":10,"completion_tokens":5,"total_tokens":15}}\n'.encode("utf-8"),
            b"data: [DONE]\n",
        ]
        parsed = adapter.parse_response(adapter._parse_sse_stream(sse_lines))
        self.assertEqual(parsed["action"], "tool_call")
        self.assertEqual(parsed["tool"], "read")
        self.assertEqual(parsed["args"], {"path": "a.txt"})
        self.assertEqual(parsed["thinking"], "planning")
        self.assertTrue(any(k == "thinking" and "plan" in c for k, c in streamed))
        self.assertTrue(any(k == "text" and "Привіт" in c for k, c in streamed))

    def test_live_on_event_callback_cancel_and_nonblocking_input_state(self) -> None:
        import threading
        from tui import _LiveInputState, match_slash_commands

        seen_kinds: list[str] = []
        cancel_ev = threading.Event()
        with tempfile.TemporaryDirectory() as tmp:
            ctx = Context(
                workdir=Path(tmp),
                mcp_servers={},
                logger=JsonlLogger(Path(tmp) / "live.jsonl", on_event=lambda ev: seen_kinds.append(ev["kind"])),
                cancelled=cancel_ev,
            )
            h = Harness(ctx)
            step = {"n": 0}

            def adapter(_p: dict) -> dict:
                step["n"] += 1
                if step["n"] == 1:
                    return {"action": "tool_call", "tool": "write", "args": {"path": "a.txt", "content": "hi"}}
                cancel_ev.set()
                return {"action": "tool_call", "tool": "read", "args": {"path": "a.txt"}}

            res = Orchestrator(h, adapter, max_steps=10).run("live", plugins_dir=PLUGINS_DIR)
            self.assertEqual(res["status"], "cancelled")
            self.assertIn("tool_call", seen_kinds)
            self.assertIn("cancelled", seen_kinds)

        inp = _LiveInputState("orb> ", [])
        for ch in "/st":
            self.assertIsNone(inp.handle_key(ch))
        self.assertTrue(any(cmd == "/stop" for cmd, _ in match_slash_commands("/st")))
        inp2 = _LiveInputState("orb> ", [])
        for ch in "/stop":
            inp2.handle_key(ch)
        self.assertEqual(inp2.handle_key("ENTER"), "/stop")

    def test_server_port_task_does_not_auto_close_before_background_start(self) -> None:
        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp:
            ctx = Context(workdir=Path(tmp), mcp_servers={}, logger=JsonlLogger(Path(tmp) / "srv.jsonl"))
            h = Harness(ctx)
            step = {"n": 0}

            def adapter(p: dict) -> dict:
                step["n"] += 1
                if step["n"] == 1:
                    return {"action": "tool_call", "tool": "write", "args": {"path": "calculator.html", "content": "<html><body><h1>Calc</h1></body></html>"}}
                if step["n"] == 2:
                    # Premature done before starting server must be rejected
                    return {"action": "done", "summary": "created"}
                if step["n"] == 3:
                    return {"action": "tool_call", "tool": "run_command", "args": {"cmd": "python -c \"import time; time.sleep(0.05)\"", "background": True}}
                pid = json.loads(p["report"])["pid"]
                return {"action": "done", "summary": f"started pid={pid}", "pid": pid}

            res = Orchestrator(h, adapter, max_steps=8).run(
                "створи калькулятор в html та підніми його на 9009 порті",
                plugins_dir=PLUGINS_DIR,
                use_plan=True,
            )
            self.assertEqual(res["status"], "done")
            self.assertGreaterEqual(step["n"], 4)
            self.assertEqual(res["metrics"].get("background_started"), 1)


if __name__ == "__main__":
    unittest.main()
