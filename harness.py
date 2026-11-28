"""Obert Harness — pure Python agent harness (stdlib only).

Implements:
- Stage 1: Harness, plugin discovery (load_plugins), Kahn's topological sort (top_sort) with cycle detection.
- Stage 2: Plugin lifecycle (setup / teardown in reverse order with rollback support).
- Stage 3: Safety — safe_execute decorator (JSONL logging with system/task tags), StallDetector, TokenCounter + compaction.
- Stage 5: Orchestrator loop (context assembly, model_adapter, tool_call, validators, JSONL logging).
"""

from __future__ import annotations

from collections import Counter, deque
from dataclasses import dataclass, field
from datetime import datetime, timezone
import functools
import hashlib
import importlib.util
import inspect
import json
import math
from pathlib import Path
import re
import time
from typing import Any, Callable, Protocol, runtime_checkable

from errors import (
    AdmittingError,
    BackupMissingError,
    EditWithoutReadError,
    FileLockError,
    SubagentFormatError,
    TeardownIncompleteError,
)
from locks import FileLockManager
from plan_tree import PlanMigrator, PlanNode, VALID_STATUSES
from task_spec import ArtifactType, TaskSpec, parse_task_spec
from env_probe import format_env_block, run_env_probe
from adaptive_steps import AdaptiveStepBudget


LOG_VERSION = 1


class CycleError(ValueError):
    """Raised when plugin dependencies contain a cycle."""


class MissingDependencyError(ValueError):
    """Raised when a plugin requires a service that no plugin provides."""


@runtime_checkable
class Plugin(Protocol):
    name: str
    provides: list[str]
    requires: list[str]

    def setup(self, ctx: "Context") -> None: ...
    def teardown(self, ctx: "Context") -> None: ...


def migrate_log_entry(entry: dict[str, Any]) -> dict[str, Any]:
    """Migrate a JSONL log entry from v0 (unversioned) to LOG_VERSION (1)."""
    migrated = dict(entry)
    version = migrated.get("version", 0)
    if version < 1:
        migrated["version"] = 1
        if migrated.get("tag") not in ("system", "task"):
            migrated["tag"] = "system"
        migrated.setdefault("detail", "")
    return migrated


class JsonlLogger:
    """Append-only JSONL event logger with schema version, migrator, and system/task tags."""

    def __init__(
        self,
        log_path: str | Path | None = None,
        on_event: Callable[[dict[str, Any]], None] | None = None,
    ) -> None:
        self.log_path = Path(log_path) if log_path is not None else None
        self.events: list[dict[str, Any]] = []
        self.on_event = on_event
        if self.log_path is not None:
            self.log_path.parent.mkdir(parents=True, exist_ok=True)

    def log(
        self,
        tag: str,
        kind: str,
        title: str,
        detail: str = "",
        data: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        if tag not in ("system", "task"):
            raise ValueError(f"Invalid log tag: {tag!r}. Expected 'system' or 'task'.")
        entry: dict[str, Any] = {
            "version": LOG_VERSION,
            "id": len(self.events) + 1,
            "ts": datetime.now(timezone.utc).isoformat(),
            "tag": tag,
            "kind": kind,
            "title": title,
            "detail": detail,
        }
        if data is not None:
            entry["data"] = data
        self.events.append(entry)
        if self.log_path is not None:
            with self.log_path.open("a", encoding="utf-8") as fh:
                fh.write(json.dumps(entry, ensure_ascii=False) + "\n")
        if self.on_event is not None:
            self.on_event(entry)
        return entry

    @staticmethod
    def read_migrated(log_path: str | Path) -> list[dict[str, Any]]:
        path = Path(log_path)
        if not path.exists():
            return []
        entries = []
        for line in path.read_text(encoding="utf-8").splitlines():
            if line.strip():
                entries.append(migrate_log_entry(json.loads(line)))
        return entries


@dataclass
class Metrics:
    """Lightweight metrics service attached to ctx.metrics."""

    counters: dict[str, int] = field(default_factory=dict)

    def inc(self, name: str, value: int = 1) -> int:
        self.counters[name] = self.counters.get(name, 0) + value
        return self.counters[name]

    def get(self, name: str, default: int = 0) -> int:
        return self.counters.get(name, default)

    def snapshot(self) -> dict[str, int]:
        return dict(self.counters)


@dataclass
class Context:
    """Shared execution context passed to plugins, safety guards, and the orchestrator."""

    workdir: Path
    allowlist: list[str] = field(default_factory=list)
    services: dict[str, Any] = field(default_factory=dict)
    tool_schemas: dict[str, dict[str, Any]] = field(default_factory=dict)
    mcp_servers: dict[str, dict[str, Any]] | None = None
    backups: dict[str, str] = field(default_factory=dict)
    backups_bytes: dict[str, bytes] = field(default_factory=dict)
    read_files: set[str] = field(default_factory=set)
    created_files: set[str] = field(default_factory=set)
    locks: FileLockManager = field(default_factory=FileLockManager)
    run_subagent: Callable[..., dict[str, Any]] | None = None
    node_analyses: list[str] = field(default_factory=list)
    hints: list[str] = field(default_factory=list)
    history: list[dict[str, Any]] = field(default_factory=list)
    logger: JsonlLogger = field(default_factory=JsonlLogger)
    metrics: Metrics = field(default_factory=Metrics)
    rollback_on_teardown: bool = False
    command_runner: Callable[[str], str] | None = None
    last_threshold_source: str = ""
    environment: dict[str, Any] = field(default_factory=dict)
    env_block: str = ""
    self_update: dict[str, Any] | None = None
    cancelled: Any | None = None

    def resolve_path(self, rel_or_abs: str) -> Path:
        p = Path(rel_or_abs)
        if p.is_absolute():
            return p
        return (self.workdir / p).resolve()


def safe_execute(
    tag: str = "task",
    logger_getter: Callable[..., JsonlLogger | None] | None = None,
) -> Callable[[Callable[..., Any]], Callable[..., dict[str, Any]]]:
    """Decorator around plugin/tool calls.

    Catches any Exception, writes a JSONL record with tag 'system' or 'task',
    and returns an error payload to the model instead of crashing.
    """

    def decorator(fn: Callable[..., Any]) -> Callable[..., dict[str, Any]]:
        @functools.wraps(fn)
        def wrapper(*args: Any, **kwargs: Any) -> dict[str, Any]:
            logger = logger_getter(*args, **kwargs) if logger_getter else None
            try:
                result = fn(*args, **kwargs)
                if logger is not None:
                    logger.log(tag, "tool_result", fn.__name__, str(result)[:300])
                return {"ok": True, "result": result}
            except Exception as exc:
                err_msg = f"{type(exc).__name__}: {exc}"
                if logger is not None:
                    logger.log("system" if tag == "system" else tag, "tool_error", fn.__name__, err_msg)
                return {"ok": False, "error": err_msg}

        return wrapper

    return decorator


class StallDetector:
    """Two-stage detector for repeated identical tool calls.

    Stage 1 ('warn'): on the 2nd/3rd consecutive identical call, blocks execution,
    injects a concrete hint (including missing validation targets) into `ctx.hints`,
    and resets streak to give the model one chance to pivot (e.g. to `edit`).
    Stage 2 ('stall'): if the model still repeats the warned call, signals hard stall.
    """

    def __init__(self, threshold: int = 3) -> None:
        if threshold < 2:
            raise ValueError("threshold must be >= 2")
        self.threshold = threshold
        self._last_key: str | None = None
        self._streak: int = 0
        self._warned_key: str | None = None

    def reset(self) -> None:
        self._last_key = None
        self._streak = 0
        self._warned_key = None

    @staticmethod
    def make_key(tool_name: str, args: dict[str, Any]) -> str:
        return f"{tool_name}:{json.dumps(args, sort_keys=True, ensure_ascii=False)}"

    def record(
        self,
        tool_name: str,
        args: dict[str, Any],
        ctx: Context,
        missing_targets: list[str] | None = None,
    ) -> str:
        """Record a call. Returns 'ok', 'warn', or 'stall'."""
        key = self.make_key(tool_name, args)
        if self._warned_key == key:
            return "stall"

        if key == self._last_key:
            self._streak += 1
        else:
            self._last_key = key
            self._streak = 1

        if self._streak >= self.threshold:
            targets_note = (
                f" Очікувані/відсутні селектори: {', '.join(missing_targets)}."
                if missing_targets
                else ""
            )
            hint = (
                f"Підказка (stall detector): виклик `{tool_name}` повторено {self._streak} рази поспіль. "
                f"Використай `edit` або зміни аргументи.{targets_note}"
            )
            if hint not in ctx.hints:
                ctx.hints.append(hint)
            self._warned_key = key
            self._streak = 0
            return "warn"
        return "ok"


class DuplicateDetector:
    """Detects non-consecutive duplicate tool calls across the session (anti-session-poisoning)."""

    def __init__(self, max_occurrences: int = 3) -> None:
        self.max_occurrences = max_occurrences
        self._counts: dict[str, int] = {}

    def record(self, tool_name: str, args: dict[str, Any], ctx: Context) -> bool:
        key = StallDetector.make_key(tool_name, args)
        self._counts[key] = self._counts.get(key, 0) + 1
        if self._counts[key] >= self.max_occurrences:
            hint = (
                f"Підказка (duplicate detector): виклик `{tool_name}` вже повторювався "
                f"{self._counts[key]} разів у цій сесії."
            )
            if hint not in ctx.hints:
                ctx.hints.append(hint)
            return True
        return False


class CircuitBreaker:
    """Opens the circuit for a tool after consecutive failures to prevent cascading errors."""

    def __init__(self, failure_threshold: int = 3) -> None:
        self.failure_threshold = failure_threshold
        self._failures: dict[str, int] = {}
        self.open_circuits: set[str] = set()

    def is_open(self, tool_name: str) -> bool:
        return tool_name in self.open_circuits

    def record_success(self, tool_name: str) -> None:
        self._failures[tool_name] = 0
        self.open_circuits.discard(tool_name)

    def record_failure(self, tool_name: str) -> bool:
        count = self._failures.get(tool_name, 0) + 1
        self._failures[tool_name] = count
        if count >= self.failure_threshold:
            self.open_circuits.add(tool_name)
            return True
        return False


class ToolIndex:
    """Needle-style persistent tool/script registry returning top-N matching tools."""

    def __init__(self) -> None:
        self._entries: dict[str, str] = {}

    def register(self, name: str, description: str) -> None:
        self._entries[name] = description

    def search(self, query: str, top_k: int = 5) -> list[tuple[str, str]]:
        terms = [t.lower() for t in query.split() if t.strip()]
        if not terms:
            return list(self._entries.items())[:top_k]
        scored: list[tuple[int, str, str]] = []
        for name, desc in self._entries.items():
            haystack = f"{name} {desc}".lower()
            score = sum(1 for t in terms if t in haystack)
            if score > 0:
                scored.append((score, name, desc))
        scored.sort(key=lambda item: (-item[0], item[1]))
        return [(name, desc) for _, name, desc in scored[:top_k]]


class TokenCounter:
    """Counts characters after each step and triggers context compaction near the limit."""

    def __init__(self, max_chars: int = 8000, compact_ratio: float = 0.8) -> None:
        self.max_chars = max_chars
        self.compact_ratio = compact_ratio
        self.compactions: int = 0
        self.last_chars: int = 0
        self.last_tokens: int = 0

    def count(self, context_payload: dict[str, Any]) -> int:
        serialized = json.dumps(context_payload, ensure_ascii=False)
        self.last_chars = len(serialized)
        self.last_tokens = max(1, round(self.last_chars / 4))
        return self.last_chars

    def needs_compaction(self) -> bool:
        return self.last_chars >= int(self.max_chars * self.compact_ratio)

    def compact(self, ctx: Context, keep_last: int = 2) -> str:
        """Compact older history entries into a single concise summary."""
        if len(ctx.history) <= keep_last:
            return "компактація не потрібна"
        dropped = ctx.history[:-keep_last]
        kept = ctx.history[-keep_last:]
        summary_items = [
            f"{item.get('step', '?')}:{item.get('tool', 'step')}({'ok' if item.get('ok', True) else 'err'})"
            for item in dropped
        ]
        summary_entry = {
            "step": "compacted",
            "tool": "summary",
            "ok": True,
            "summary": f"Згорнуто кроків ({len(dropped)}): " + ", ".join(summary_items),
        }
        ctx.history = [summary_entry, *kept]
        self.compactions += 1
        return summary_entry["summary"]

    def compact_plan(self, plan_root: PlanNode) -> list[str]:
        """Collapse completed branches (all children done) into single summary lines."""
        collapsed = plan_root.compact_completed_branches()
        if collapsed:
            self.compactions += 1
        return collapsed


def top_sort(plugins: list[Plugin]) -> list[Plugin]:
    """Order plugins using Kahn's algorithm based on `requires` -> `provides`.

    Raises CycleError if a dependency cycle is detected, or MissingDependencyError
    if a required service is not provided by any plugin.
    """
    provider_of: dict[str, str] = {}
    by_name: dict[str, Plugin] = {}

    for plugin in plugins:
        if plugin.name in by_name:
            raise ValueError(f"Duplicate plugin name: {plugin.name}")
        by_name[plugin.name] = plugin
        for svc in getattr(plugin, "provides", [plugin.name]):
            provider_of[svc] = plugin.name

    in_degree: dict[str, int] = {name: 0 for name in by_name}
    dependents: dict[str, list[str]] = {name: [] for name in by_name}

    for name, plugin in by_name.items():
        seen_deps: set[str] = set()
        for req in getattr(plugin, "requires", []):
            if req not in provider_of:
                raise MissingDependencyError(
                    f"Плагін '{name}' потребує сервіс '{req}', який ніхто не надає."
                )
            dep_plugin = provider_of[req]
            if dep_plugin == name:
                raise CycleError(f"Плагін '{name}' залежить сам від себе.")
            if dep_plugin not in seen_deps:
                seen_deps.add(dep_plugin)
                dependents[dep_plugin].append(name)
                in_degree[name] += 1

    queue: deque[str] = deque(sorted(name for name, deg in in_degree.items() if deg == 0))
    ordered: list[Plugin] = []

    while queue:
        current = queue.popleft()
        ordered.append(by_name[current])
        for nxt in sorted(dependents[current]):
            in_degree[nxt] -= 1
            if in_degree[nxt] == 0:
                queue.append(nxt)

    if len(ordered) != len(by_name):
        unresolved = sorted(name for name, deg in in_degree.items() if deg > 0)
        raise CycleError(f"Виявлено цикл залежностей плагінів: {', '.join(unresolved)}")

    return ordered


class Harness:
    """Core plugin loader, dependency resolver, and lifecycle manager."""

    def __init__(self, ctx: Context | None = None, workdir: str | Path = ".") -> None:
        self.ctx = ctx if ctx is not None else Context(workdir=Path(workdir).resolve())
        self.loaded_plugins: list[Plugin] = []

    @property
    def services(self) -> dict[str, Any]:
        return self.ctx.services

    def _discover_plugins(self, plugins_dir: str | Path) -> list[Plugin]:
        directory = Path(plugins_dir)
        if not directory.exists():
            raise FileNotFoundError(f"Папку плагінів не знайдено: {directory}")

        discovered: list[Plugin] = []
        for py_file in sorted(directory.glob("*.py")):
            if py_file.name.startswith("_"):
                continue
            module_name = f"obert_plugin_{py_file.stem}"
            spec = importlib.util.spec_from_file_location(module_name, py_file)
            if spec is None or spec.loader is None:
                continue
            module = importlib.util.module_from_spec(spec)
            spec.loader.exec_module(module)

            for _, obj in inspect.getmembers(module, inspect.isclass):
                if obj.__module__ != module_name:
                    continue
                if callable(getattr(obj, "setup", None)) and callable(getattr(obj, "teardown", None)):
                    discovered.append(obj())
        return discovered

    def load_plugins(self, plugins_dir: str | Path = "plugins", plugins: list[Plugin] | None = None) -> list[str]:
        """Discover (or accept) plugins, topologically sort them, and call setup()."""
        candidates = plugins if plugins is not None else self._discover_plugins(plugins_dir)
        ordered = top_sort(candidates)
        self.loaded_plugins = []
        for plugin in ordered:
            plugin.setup(self.ctx)
            self.loaded_plugins.append(plugin)
            self.ctx.logger.log(
                "system",
                "plugin_load",
                f"setup {plugin.name}",
                f"Потребує: {', '.join(plugin.requires) or '—'}",
            )
        return [p.name for p in self.loaded_plugins]

    def teardown(self) -> list[str]:
        """Call teardown() on all loaded plugins in reverse initialization order and release locks."""
        torn_down: list[str] = []
        incomplete_errors: list[str] = []
        try:
            for plugin in reversed(self.loaded_plugins):
                try:
                    plugin.teardown(self.ctx)
                    self.ctx.logger.log("system", "teardown", f"teardown {plugin.name}", "Сервіс знято.")
                except TeardownIncompleteError as exc:
                    self.ctx.logger.log("system", "teardown_error", f"teardown {plugin.name}", str(exc))
                    incomplete_errors.append(str(exc))
                except Exception as exc:
                    self.ctx.logger.log("system", "teardown_error", f"teardown {plugin.name}", str(exc))
                torn_down.append(plugin.name)
        finally:
            self.ctx.locks.release_all()
            self.loaded_plugins.clear()
        if incomplete_errors:
            raise TeardownIncompleteError("; ".join(incomplete_errors))
        return torn_down


def count_blind_writes(events: list[dict[str, Any]]) -> int:
    """Blind writes = AdmittingError events raised for a `write` call (derived from the log, no separate counter)."""
    total = 0
    for ev in events:
        if ev.get("kind") != "tool_error":
            continue
        data = ev.get("data") or {}
        if data.get("error_type") == "AdmittingError" and data.get("tool") == "write":
            total += 1
    return total


class AdmittedToolCall:
    """Gates tool calls when failed validation rules are active/admitted."""

    def __init__(self) -> None:
        self.active_rules: list[dict[str, Any]] = []
        self.resolution_steps: list[int] = []

    def admit(self, failed_rules: list[dict[str, Any]], step: int) -> None:
        self.active_rules = []
        for idx, r in enumerate(failed_rules):
            rule_spec = r.get("rule") or {}
            target = str(rule_spec.get("target", ""))
            rule_id = f"{rule_spec.get('type', 'rule')}:{target or idx}"
            entry = dict(r)
            entry["admitted"] = True
            entry["rule_id"] = rule_id
            entry["failed_step"] = step
            self.active_rules.append(entry)

    @staticmethod
    def _tokens_for_rule(entry: dict[str, Any]) -> list[str]:
        rule_spec = entry.get("rule") or {}
        target = str(rule_spec.get("target", "")).strip()
        tokens: list[str] = []
        if target:
            tokens.append(target)
            stripped = target.lstrip("#.")
            if stripped and stripped != target:
                tokens.append(stripped)
        exp = str(rule_spec.get("expected", "")).strip()
        if exp and exp != "true":
            tokens.append(exp)
        return tokens

    def check_and_resolve(
        self,
        tool_name: str,
        tool_args: dict[str, Any],
        step: int,
        tool_call_id: str,
    ) -> tuple[list[dict[str, Any]], str | None]:
        """Validate tool_call against admitted rules. Returns (resolved_events, error_msg)."""
        if not self.active_rules:
            return [], None

        if tool_name == "read":
            return [], None  # preparatory step: `edit` requires a prior `read`

        args_blob = json.dumps(tool_args, ensure_ascii=False)
        if tool_name != "edit":
            mentions_any = any(
                tok in args_blob
                for entry in self.active_rules
                for tok in self._tokens_for_rule(entry)
            )
            if not mentions_any:
                ids = ", ".join(str(e.get("rule_id")) for e in self.active_rules)
                return [], f"AdmittingError: активні правила: {ids}, зроби edit з посиланням на id"
            return [], None

        resolved: list[dict[str, Any]] = []
        remaining: list[dict[str, Any]] = []
        for entry in self.active_rules:
            tokens = self._tokens_for_rule(entry)
            if any(tok in args_blob for tok in tokens):
                entry["admitted"] = False
                delta = max(1, step - int(entry.get("failed_step", step)))
                self.resolution_steps.append(delta)
                resolved.append({
                    "rule_id": entry["rule_id"],
                    "tool_call_id": tool_call_id,
                    "resolution_steps": delta,
                })
            else:
                remaining.append(entry)
        self.active_rules = remaining
        return resolved, None

    def clear(self) -> None:
        self.active_rules.clear()

    def average_resolution_steps(self) -> float:
        if not self.resolution_steps:
            return 0.0
        return round(sum(self.resolution_steps) / len(self.resolution_steps), 2)


_NODE_FILE_RE = re.compile(
    r"(?<![A-Za-z0-9_./-])([A-Za-z0-9_./-]*[A-Za-z0-9_-]+\.(?:html?|jsx?|tsx?|s?css|py|json|md|txt|ya?ml|sql|sh))(?![A-Za-z0-9_])"
)
DEFAULT_SUBAGENT_STEP_THRESHOLD = 5
DEFAULT_SUBAGENT_TOKEN_LIMIT = 5000


def extract_node_files(text: str) -> list[str]:
    """Extract unique file references (.html, .js, .css, .py, .json, etc.) from node text."""
    seen: set[str] = set()
    files: list[str] = []
    for match in _NODE_FILE_RE.finditer(text or ""):
        candidate = match.group(1)
        if candidate.startswith("./"):
            candidate = candidate[2:]
        if candidate not in seen:
            seen.add(candidate)
            files.append(candidate)
    return files


def build_plan_from_task_spec(spec: TaskSpec) -> PlanNode:
    """Build a root PlanNode from a structured TaskSpec using ArtifactType and extract_node_files."""
    default_artifact = spec.artifacts[0].target_file if spec.artifacts else ""
    root_rules = [ArtifactType.rule_from_criterion(c, default_artifact) for c in spec.acceptance]

    # Collect target files from spec.artifacts + any mentioned in task description
    ordered_files: list[str] = []
    artifact_by_file: dict[str, str] = {}
    for art in spec.artifacts:
        if art.target_file and art.target_file not in artifact_by_file:
            ordered_files.append(art.target_file)
            artifact_by_file[art.target_file] = art.description
    for fn in extract_node_files(spec.task):
        if fn not in artifact_by_file and spec.artifacts:
            ordered_files.append(fn)
            artifact_by_file[fn] = ""

    children: list[PlanNode] = []
    if ordered_files:
        for idx, target_file in enumerate(ordered_files, 1):
            # Bind acceptance criteria targeting this file (or all criteria when single artifact)
            matched_rules = [
                ArtifactType.rule_from_criterion(c, target_file)
                for c in spec.acceptance
                if (len(ordered_files) == 1)
                or (c.target and target_file in c.target)
                or (not ArtifactType.is_executable(target_file) and (c.target.startswith(("#", ".", "[")) or (not c.target and not c.type.startswith("output_"))))
                or (ArtifactType.is_executable(target_file) and not c.target and c.type.startswith("output_"))
            ]
            desc = artifact_by_file.get(target_file) or f"Створити артефакт {target_file}. {spec.task}"
            children.append(
                PlanNode(
                    id=f"art_{idx}",
                    title=target_file,
                    description=desc,
                    target_file=target_file,
                    validation_rules=matched_rules,
                )
            )

    return PlanNode(
        id="root",
        title=spec.task,
        description=spec.task,
        status="in_progress",
        children=children,
        validation_rules=root_rules,
    )


# --- Persistent scripts index (`scripts.jsonl`) with bag-of-words similarity ---

MAX_PERSISTENT_SCRIPTS = 100
_BOW_TOKEN_RE = re.compile(r"[A-Za-zА-Яа-яІіЇїЄєҐґ0-9_]+")


def _bow_counts(text: str) -> Counter[str]:
    return Counter(_BOW_TOKEN_RE.findall((text or "").lower()))


def bow_similarity(text_a: str, text_b: str) -> float:
    """Cosine similarity over bag-of-words token frequencies."""
    ca = _bow_counts(text_a)
    cb = _bow_counts(text_b)
    if not ca or not cb:
        return 0.0
    common = set(ca) & set(cb)
    dot = sum(ca[t] * cb[t] for t in common)
    norm_a = math.sqrt(sum(v * v for v in ca.values()))
    norm_b = math.sqrt(sum(v * v for v in cb.values()))
    if norm_a == 0 or norm_b == 0:
        return 0.0
    return dot / (norm_a * norm_b)


def load_scripts_index(index_path: str | Path) -> list[dict[str, Any]]:
    path = Path(index_path)
    if not path.exists():
        return []
    entries: list[dict[str, Any]] = []
    for line in path.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if not line:
            continue
        try:
            entries.append(json.loads(line))
        except json.JSONDecodeError:
            continue
    return entries


def find_similar_script(
    task_text: str,
    index_path: str | Path,
    min_similarity: float = 0.60,
) -> tuple[dict[str, Any] | None, float]:
    best_entry: dict[str, Any] | None = None
    best_sim = 0.0
    for entry in load_scripts_index(index_path):
        sim = bow_similarity(task_text, str(entry.get("task", "")))
        if sim > min_similarity and sim > best_sim:
            best_sim = sim
            best_entry = entry
    return best_entry, round(best_sim, 3)


def save_successful_script(
    index_path: str | Path,
    task_text: str,
    files: list[str],
    max_entries: int = MAX_PERSISTENT_SCRIPTS,
) -> dict[str, Any]:
    path = Path(index_path)
    path.parent.mkdir(parents=True, exist_ok=True)
    task_hash = hashlib.sha256(task_text.strip().encode("utf-8")).hexdigest()[:16]
    record = {
        "task_hash": task_hash,
        "task": task_text,
        "files": list(dict.fromkeys(files)),
        "ts": datetime.now(timezone.utc).isoformat(),
    }
    entries = load_scripts_index(path)
    entries.append(record)
    if len(entries) > max_entries:
        entries = entries[-max_entries:]
    path.write_text(
        "".join(json.dumps(e, ensure_ascii=False) + "\n" for e in entries),
        encoding="utf-8",
    )
    return record


class Orchestrator:
    """Stage 5: Runs the model-tool-validator loop until green, stall, circuit-break, or budget exhaustion."""

    def __init__(
        self,
        harness: Harness,
        model_adapter: Callable[[dict[str, Any]], dict[str, Any]],
        max_steps: int = 24,
        stall_threshold: int = 3,
        duplicate_threshold: int = 4,
        circuit_threshold: int = 3,
        max_chars: int = 8000,
        adapter_retries: int = 2,
    ) -> None:
        self.adapter_retries = max(0, adapter_retries)
        self.harness = harness
        self.model_adapter = model_adapter
        self.max_steps = max_steps
        self.stall_detector = StallDetector(threshold=stall_threshold)
        self.duplicate_detector = DuplicateDetector(max_occurrences=duplicate_threshold)
        self.circuit_breaker = CircuitBreaker(failure_threshold=circuit_threshold)
        self.token_counter = TokenCounter(max_chars=max_chars)

    def _build_context(
        self,
        task: str,
        report: str,
        step: int,
        plan_root: PlanNode | None = None,
        active_node: PlanNode | None = None,
        pending_fixes: list[dict[str, Any]] | None = None,
    ) -> dict[str, Any]:
        ctx = self.harness.ctx
        payload: dict[str, Any] = {
            "task": task,
            "step": step,
            "max_steps": ctx.metrics.get("step_limit_final", self.max_steps),
            "tools": sorted(ctx.services.keys()),
            "tool_schemas": dict(ctx.tool_schemas),
            "allow": list(ctx.allowlist),
            "report": report,
            "hints": list(ctx.hints),
            "history": list(ctx.history[-1:]) if plan_root is not None else list(ctx.history),
        }
        if pending_fixes:
            payload["потрібно виправити"] = list(pending_fixes)
        if ctx.environment:
            payload["environment"] = dict(ctx.environment)
        if ctx.env_block:
            payload["env_block"] = ctx.env_block
        if ctx.node_analyses:
            payload["parent_context"] = list(ctx.node_analyses)
        if plan_root is not None:
            plan_view = plan_root.build_context_view(active_node.id if active_node else None)
            if active_node is not None and active_node.validation_rules:
                expected = [str(r.get("target")) for r in active_node.validation_rules if r.get("target")]
                if plan_view.get("current") is not None:
                    plan_view["current"]["expected_selectors"] = expected
                payload["expected_selectors"] = expected
            if ctx.node_analyses:
                plan_view["parent_context"] = list(ctx.node_analyses)
            payload["plan"] = plan_view
        return payload

    @staticmethod
    def _log_plan_event(ctx: Context, plan_event: str, event_title: str, detail: str = "", **extra: Any) -> None:
        data = {"plan_event": plan_event, **extra}
        ctx.logger.log("task", "plan_event", event_title, detail, data=data)

    @staticmethod
    def _promote_done_ancestors(plan_root: PlanNode, node_id: str, ctx: Context) -> None:
        chain = plan_root.path_to(node_id) or []
        for ancestor in reversed(chain[:-1]):
            if ancestor.children and all(c.status in ("done", "skipped") for c in ancestor.children) and ancestor.status != "done":
                old = ancestor.status
                ancestor.set_status("done")
                Orchestrator._log_plan_event(
                    ctx, "status", f"{ancestor.id} -> done", ancestor.title,
                    node_id=ancestor.id, **{"from": old, "to": "done"},
                )

    def run(
        self,
        task: str | Path | TaskSpec,
        plugins_dir: str | Path = "plugins",
        plugins: list[Plugin] | None = None,
        validate_path: str | None = None,
        validate_profile: str = "general",
        plan_root: PlanNode | None = None,
        use_plan: bool = False,
        resume_from: str | Path | None = None,
        review_rules: bool = False,
        max_node_retries: int = 3,
        min_tree_depth: int | None = None,
        confirm_tree_before_write: bool = False,
        scripts_index_path: str | Path | None = None,
    ) -> dict[str, Any]:
        ctx = self.harness.ctx
        budget = AdaptiveStepBudget(initial_limit=self.max_steps)
        grew_via_add_children = False
        parsed_spec: TaskSpec | None = None
        if isinstance(task, (TaskSpec, Path)):
            parsed_spec = parse_task_spec(task)
        elif isinstance(task, str):
            stripped = task.strip()
            if (
                not stripped
                or stripped.endswith((".yaml", ".yml", ".json"))
                or stripped.startswith("{")
                or ("\n" in stripped and re.search(r"(?m)^\s*(?:task|artifacts|acceptance)\s*:", stripped))
            ):
                parsed_spec = parse_task_spec(task)
            else:
                parsed_spec = TaskSpec.from_string(task)
        else:
            parsed_spec = parse_task_spec(task)

        parsed_spec.validate()
        task_text = parsed_spec.task
        spec_used = bool(parsed_spec.spec_used)
        run_verified = False
        scripts_reused = False
        touched_artifacts: list[str] = []

        if spec_used and plan_root is None:
            if parsed_spec.artifacts:
                plan_root = build_plan_from_task_spec(parsed_spec)
            else:
                # Fallback when `artifacts` is empty: same single-root behavior as plain prompt string
                plan_root = PlanNode(
                    id="root",
                    title=task_text,
                    description=task_text,
                    status="in_progress",
                    validation_rules=[ArtifactType.rule_from_criterion(c) for c in parsed_spec.acceptance],
                )
            self._log_plan_event(ctx, "create_root", f"Корінь плану (spec): {task_text}", node=plan_root.to_dict())

        status = "running"
        steps = 0
        report = ""
        provided_plan_root = plan_root is not None
        used_add_children = False
        enforce_deep_tree = min_tree_depth if min_tree_depth is not None else 0
        max_tree_depth = plan_root.tree_depth() if plan_root is not None else 0
        depth_blocker_msg = "дерево недостатньо глибоке, додай функції всередині модулів"
        tree_confirm_required = bool(confirm_tree_before_write or spec_used)
        tree_confirmed = not tree_confirm_required
        tree_confirm_steps = 0
        tree_confirm_msg = "підтверди або зміни дерево через rewrite_node, але файли не чіпай, поки структура не погоджена"
        env_probed = False
        background_started = False
        safe_mode_no_background = False
        pending_bg_pids: dict[str, int] = {}
        reviewed_rule_nodes: set[str] = set()
        weak_rule_rejections: dict[str, int] = {}
        max_weak_rule_rejections = 2
        node_failures: dict[str, int] = {}
        node_steps: dict[str, int] = {}
        auto_subagent_nodes: set[str] = set()
        pending_fixes: list[dict[str, Any]] = []
        admitted = AdmittedToolCall()
        force_rewrite_node: str | None = None

        def _run_subagent_with_loop(
            node_dict: dict[str, Any],
            max_tok: int = DEFAULT_SUBAGENT_TOKEN_LIMIT,
            threshold_source: str | None = None,
            sibling_summaries: list[str] | None = None,
        ) -> dict[str, Any]:
            assert ctx.run_subagent is not None
            req_id = str(node_dict.get("id") or "sub")
            tool_descs = {
                t: desc
                for t, desc in (
                    ("read", "Read file"),
                    ("write", "Write file"),
                    ("edit", "Edit file"),
                    ("check", "Validate HTML"),
                )
                if t in ctx.services
            } or {"read": "Read file", "write": "Write file", "edit": "Edit file"}

            def _sub_runner(sub_ctx: dict[str, Any]) -> dict[str, Any]:
                sub_id = f"sub_{req_id}_{steps}_{ctx.metrics.get('subagent_calls', 0)}"
                files_touched: list[str] = []
                total_tokens = 0
                sub_steps = 0
                sub_report = ""
                last_summary = ""
                sub_tools = [t for t in ("read", "write", "edit", "check") if t in ctx.services]
                target_file = str(node_dict.get("target_file") or "")
                for s_step in range(5):
                    call_ctx = dict(sub_ctx)
                    call_ctx["sub_session_id"] = sub_id
                    call_ctx["step"] = s_step
                    call_ctx["max_steps"] = 5
                    if target_file:
                        call_ctx["target_file"] = target_file
                    if s_step == 0 and isinstance(sub_ctx.get("tools"), dict) and sub_tools:
                        call_ctx["tools"] = {t: sub_ctx["tools"].get(t, t) for t in sub_tools}
                    elif sub_tools:
                        call_ctx["tools"] = sub_tools
                    if s_step > 0:
                        call_ctx["report"] = sub_report
                    sub_res = None
                    last_sub_exc: Exception | None = None
                    for attempt in range(self.adapter_retries + 1):
                        try:
                            sub_res = self.model_adapter(call_ctx)
                            break
                        except Exception as exc:
                            last_sub_exc = exc
                            if attempt < self.adapter_retries:
                                ctx.metrics.inc("adapter_retries")
                                time.sleep(min(2.0, 0.5 * (attempt + 1)))
                    if sub_res is None:
                        return {
                            "status": "partial",
                            "result": f"Timeout/AdapterError для {target_file or req_id}: {last_sub_exc}",
                            "files_touched": files_touched,
                            "next_steps": [f"Створи {target_file or req_id} через write"],
                            "tokens_used": total_tokens or 1,
                            "steps_used": max(1, sub_steps),
                        }
                    if "status" in sub_res and "result" in sub_res and "files_touched" in sub_res:
                        return sub_res
                    sub_steps += 1
                    usage = sub_res.get("usage") or {}
                    tok = int(usage.get("total", 0) or 0) or max(1, len(str(sub_res)) // 4)
                    total_tokens += tok
                    act = sub_res.get("action")
                    if act == "tool_call":
                        t_name = str(sub_res.get("tool") or "")
                        t_args = sub_res.get("args") or {}
                        t_fn = ctx.services.get(t_name) if t_name in sub_tools else None
                        if t_fn is None:
                            sub_report = f"Інструмент '{t_name}' недоступний у subagent."
                        else:
                            wrapped_fn = safe_execute(tag="task", logger_getter=lambda *a, **kw: ctx.logger)(t_fn)
                            out = wrapped_fn(**t_args)
                            if out["ok"]:
                                sub_report = str(out["result"])
                                if t_name in ("write", "edit") and t_args.get("path"):
                                    p_str = str(t_args["path"])
                                    if p_str not in files_touched:
                                        files_touched.append(p_str)
                            else:
                                sub_report = str(out["error"])
                        if total_tokens > max_tok:
                            break
                        continue
                    last_summary = str(sub_res.get("summary") or sub_res.get("result") or sub_report or "Subagent completed")
                    break
                target_missing = bool(target_file and target_file not in files_touched and not ctx.resolve_path(target_file).exists())
                sub_status = "partial" if (total_tokens > max_tok or target_missing) else "done"
                return {
                    "status": sub_status,
                    "result": last_summary or sub_report or "Subagent completed",
                    "files_touched": files_touched,
                    "next_steps": [f"Створи {target_file} через write"] if target_missing else [],
                    "tokens_used": total_tokens,
                    "steps_used": max(1, sub_steps),
                }

            kwargs: dict[str, Any] = {
                "node": node_dict,
                "runner": _sub_runner,
                "sibling_summaries": list(sibling_summaries or []),
                "tool_descriptions": tool_descs,
                "token_limit": max_tok,
            }
            if threshold_source is not None and "threshold_source" in inspect.signature(ctx.run_subagent).parameters:
                kwargs["threshold_source"] = threshold_source
            elif threshold_source is not None:
                if threshold_source == "file":
                    ctx.metrics.inc("subagent_calls_file")
                    ctx.last_threshold_source = "file"
                elif threshold_source == "step":
                    ctx.metrics.inc("subagent_calls_step")
                    ctx.last_threshold_source = "step"

            sub_out = ctx.run_subagent(**kwargs)
            if sub_out.get("status") == "partial":
                ctx.logger.log(
                    "task",
                    "subagent_partial_retry",
                    f"Повтор subagent для {req_id} після partial",
                    str(sub_out.get("result", "")),
                    data={"node_id": req_id, "threshold_source": threshold_source},
                )
                refined_node = dict(node_dict)
                refined_node["description"] = (
                    f"УТОЧНЕНО: заверши стисло (<= {max_tok} токенів). "
                    f"Залишок: {sub_out.get('next_steps') or sub_out.get('result', '')}. "
                    f"Початкове завдання: {node_dict.get('description', '')}"
                )
                kwargs["node"] = refined_node
                sub_out = ctx.run_subagent(**kwargs)
            return sub_out

        def _is_final_remaining_node(node: PlanNode | None) -> bool:
            if plan_root is None or node is None:
                return True
            stack = [plan_root]
            leaves: list[PlanNode] = []
            while stack:
                cur_n = stack.pop()
                if cur_n.children:
                    stack.extend(cur_n.children)
                else:
                    leaves.append(cur_n)
            return all(lf is node or lf.status in ("done", "skipped") for lf in leaves)

        def _needs_deeper_tree() -> bool:
            if plan_root is None or not plan_root.children:
                return False
            req_depth = max(
                enforce_deep_tree,
                2 if (used_add_children or (use_plan and provided_plan_root)) else 1,
            )
            return plan_root.tree_depth() < req_depth

        def analyze_and_skip(node: PlanNode, failure_text: str) -> None:
            """After max_node_retries: ask the model why the node failed, log node_analysis, skip the node."""
            analysis_payload = {
                "action_request": "node_analysis",
                "prompt": "вузол не вдався, ось failed rules і історія спроб, чому?",
                "node": node.to_dict(),
                "failed_rules": list(pending_fixes),
                "history": list(ctx.history[-5:]),
            }
            try:
                a_res = self.model_adapter(analysis_payload)
                analysis_text = str(
                    a_res.get("analysis") or a_res.get("summary") or a_res.get("result") or failure_text
                )
            except Exception:
                analysis_text = failure_text
            ctx.metrics.inc("node_analyses")
            ctx.node_analyses.append(f"[{node.id}] {analysis_text}")
            ctx.logger.log(
                "task",
                "node_analysis",
                f"Аналіз збою {node.id}",
                analysis_text,
                data={"node_id": node.id, "failed_rules": list(pending_fixes)},
            )
            pending_fixes.clear()
            admitted.clear()
            ctx.metrics.counters["admitted_rules"] = 0
            old_status = node.status
            node.set_status("skipped")
            ctx.metrics.inc("nodes_skipped")
            self._log_plan_event(
                ctx, "status", f"{node.id} -> skipped",
                f"Перевищено {max_node_retries} невдалі спроби: {analysis_text}",
                node_id=node.id, **{"from": old_status, "to": "skipped"}, error=failure_text,
            )
            self._promote_done_ancestors(plan_root, node.id, ctx)

        if resume_from is not None:
            restored_root, _, flat_steps = PlanMigrator.from_jsonl(resume_from)
            if restored_root is not None:
                plan_root = restored_root
            elif flat_steps:
                ctx.history.extend(
                    {"step": i + 1, "tool": s.get("title", "step"), "ok": True, "report": s.get("detail", "")}
                    for i, s in enumerate(flat_steps)
                )

        if use_plan and plan_root is None:
            plan_root = PlanNode(id="root", title=task_text, description=task_text, status="in_progress")
            self._log_plan_event(ctx, "create_root", f"Корінь плану: {task_text}", node=plan_root.to_dict())

        run_t0 = time.monotonic()
        self.harness.load_plugins(plugins_dir=plugins_dir, plugins=plugins)
        ctx.logger.log("task", "turn_start", "Хід відкрито", task_text)

        upd_info = dict(ctx.self_update) if ctx.self_update else {}
        if upd_info:
            ctx.logger.log(
                "system",
                "self_update_event",
                str(upd_info.get("status") or "self_update"),
                str(upd_info.get("message") or ""),
                data=upd_info,
            )

        # Stage 1/2/3: Lazy env_probe + `echo hello` fallback validation
        lower_task = task_text.lower()
        needs_server_run = bool(
            re.search(
                r"(?:порт[іу]?|port\s*\d+|\b\d{4,5}\s*порт|підніми|запусти\s+сервер|start\s+server|http\.server|localhost:\d+)",
                lower_task,
            )
        )
        has_exec_artifact = any(ArtifactType.is_executable(a.target_file) for a in parsed_spec.artifacts) if spec_used else False
        needs_env_probe = bool(
            ctx.allowlist
            or has_exec_artifact
            or needs_server_run
            or any(kw in lower_task for kw in ("run_command", "bash", "curl", "nohup", "background", "http://", "https://"))
        )
        if needs_env_probe:
            probe_data: dict[str, Any] = {}
            probe_valid = False
            for p_attempt in range(2):
                probe_data = run_env_probe(ctx.workdir)
                hello_ok = False
                if "run_command" in ctx.services:
                    try:
                        hc = ctx.services["run_command"](cmd="echo hello", timeout=10)
                        hello_ok = "hello" in str(hc.get("stdout", "")).lower()
                    except Exception:
                        hello_ok = False
                if hello_ok:
                    probe_valid = True
                    break
            probe_data["valid"] = probe_valid
            ctx.environment = probe_data
            ctx.env_block = format_env_block(probe_data)
            env_probed = True
            ctx.metrics.inc("env_probed")
            if not probe_valid:
                safe_mode_no_background = True
                if "оточення невизначене" not in ctx.hints:
                    ctx.hints.append("оточення невизначене — працюй у безпечному режимі без фонових команд")
            ctx.logger.log(
                "system",
                "env_probe_event",
                f"env_probe ({'valid' if probe_valid else 'uncertain'})",
                ctx.env_block,
                data={"environment": probe_data, "valid": probe_valid},
            )

        scripts_idx_file = Path(scripts_index_path) if scripts_index_path is not None else (ctx.workdir / "scripts.jsonl")
        reused_entry, reused_sim = find_similar_script(task_text, scripts_idx_file, min_similarity=0.60)
        if reused_entry is not None:
            scripts_reused = True
            reuse_hint = (
                f"у попередньому прогоні спрацювало ось це ({reused_sim:.0%} схожості): "
                + ", ".join(str(f) for f in (reused_entry.get("files") or []))
            )
            if reuse_hint not in ctx.hints:
                ctx.hints.append(reuse_hint)
            self._log_plan_event(
                ctx,
                "scripts_reused",
                "Знайдено схожий успішний сценарій",
                reuse_hint,
                similarity=reused_sim,
                files=list(reused_entry.get("files") or []),
            )

        try:
            while status == "running":
                if ctx.cancelled is not None and (
                    ctx.cancelled.is_set() if hasattr(ctx.cancelled, "is_set") else bool(ctx.cancelled())
                ):
                    status = "cancelled"
                    report = "Зупинено користувачем."
                    ctx.logger.log("system", "cancelled", "Зупинено", report)
                    break
                active_node: PlanNode | None = None
                if plan_root is not None:
                    active_node = plan_root.find_active()
                    if active_node is None:
                        if plan_root.status != "done":
                            old = plan_root.status
                            plan_root.set_status("done")
                            self._log_plan_event(
                                ctx, "status", "root -> done", plan_root.title,
                                node_id="root", **{"from": old, "to": "done"},
                            )
                        status = "done"
                        ctx.logger.log("task", "turn_end", "Хід завершено", "Усі вузли плану виконано.")
                        break
                    if active_node.status == "pending":
                        active_node.set_status("in_progress")
                        self._log_plan_event(
                            ctx, "status", f"{active_node.id} -> in_progress", active_node.title,
                            node_id=active_node.id, **{"from": "pending", "to": "in_progress"},
                        )

                    # Stage 1/3 threshold evaluation:
                    # - 2+ independent files in node text -> file threshold split (1 file per subagent)
                    # - 1 file -> stay in parent (never trigger step threshold fallback)
                    # - 0 files -> fallback to step threshold (5 steps) when node_steps reaches threshold
                    if (
                        ctx.run_subagent is not None
                        and not active_node.children
                        and active_node.id not in auto_subagent_nodes
                        and tree_confirmed
                        and not _needs_deeper_tree()
                    ):
                        node_text = f"{active_node.title}\n{active_node.description}"
                        detected_files = extract_node_files(node_text)
                        if len(detected_files) >= 2:
                            auto_subagent_nodes.add(active_node.id)
                            sub_results: list[dict[str, Any]] = []
                            sibling_notes: list[str] = []
                            self._log_plan_event(
                                ctx, "subagent_file_split",
                                f"Розбиття {active_node.id} на {len(detected_files)} файл-субагентів",
                                ", ".join(detected_files),
                                node_id=active_node.id, files=detected_files, threshold_source="file",
                            )
                            for f_idx, fname in enumerate(detected_files, 1):
                                file_node = {
                                    "id": f"{active_node.id}_f{f_idx}",
                                    "title": f"{fname}",
                                    "description": (
                                        f"Створи ТІЛЬКИ файл `{fname}` одним викликом `write` (без `read` інших файлів, "
                                        f"щоб вкластися в 5000 токенів). Контекст: {active_node.description or active_node.title}"
                                    ),
                                    "target_file": fname,
                                }
                                sub_out = _run_subagent_with_loop(
                                    file_node,
                                    max_tok=DEFAULT_SUBAGENT_TOKEN_LIMIT,
                                    threshold_source="file",
                                    sibling_summaries=sibling_notes,
                                )
                                sub_results.append(sub_out)
                                sibling_notes.append(f"{fname}: {sub_out.get('status')} — {str(sub_out.get('result', ''))[:100]}")
                            report = json.dumps(sub_results, ensure_ascii=False)
                            all_sub_done = all(r.get("status") == "done" for r in sub_results)
                            if all_sub_done:
                                old = active_node.status
                                active_node.set_status("done")
                                self._log_plan_event(
                                    ctx, "status", f"{active_node.id} -> done", active_node.title,
                                    node_id=active_node.id, **{"from": old, "to": "done"}, threshold_source="file",
                                )
                                self._promote_done_ancestors(plan_root, active_node.id, ctx)
                            else:
                                old = active_node.status
                                active_node.set_status("failed")
                                self._log_plan_event(
                                    ctx, "status", f"{active_node.id} -> failed", report,
                                    node_id=active_node.id, **{"from": old, "to": "failed"}, threshold_source="file",
                                )
                            continue

                        if len(detected_files) == 0 and node_steps.get(active_node.id, 0) >= DEFAULT_SUBAGENT_STEP_THRESHOLD:
                            auto_subagent_nodes.add(active_node.id)
                            self._log_plan_event(
                                ctx, "subagent_step_fallback",
                                f"Кроковий fallback (5 кроків) для {active_node.id}",
                                f"steps={node_steps[active_node.id]}",
                                node_id=active_node.id, threshold_source="step",
                            )
                            sub_out = _run_subagent_with_loop(
                                active_node.to_dict(),
                                max_tok=DEFAULT_SUBAGENT_TOKEN_LIMIT,
                                threshold_source="step",
                            )
                            report = json.dumps(sub_out, ensure_ascii=False)
                            if sub_out.get("status") == "done":
                                old = active_node.status
                                active_node.set_status("done")
                                self._log_plan_event(
                                    ctx, "status", f"{active_node.id} -> done", active_node.title,
                                    node_id=active_node.id, **{"from": old, "to": "done"}, threshold_source="step",
                                )
                                self._promote_done_ancestors(plan_root, active_node.id, ctx)
                                continue

                if not budget.unlimited and steps >= budget.current_limit:
                    raised = budget.maybe_raise(
                        plan_root=plan_root,
                        grew_via_add_children=grew_via_add_children,
                        admitted_count=len(admitted.active_rules),
                        resolved_by_edit=int(ctx.metrics.get("resolved_by_edit", 0)),
                    )
                    if raised is not None:
                        grew_via_add_children = False
                        ctx.metrics.counters["step_limit_final"] = budget.current_limit
                        ctx.metrics.counters["step_limit_raised_count"] = budget.raised_count
                        ctx.metrics.counters["last_step_delta"] = raised["delta"]
                        ctx.logger.log(
                            "system",
                            "step_limit_raised",
                            f"Ліміт кроків підвищено ({raised['from']} -> {raised['to']}, ліміт +{raised['delta']})",
                            raised["reason"],
                            data=raised,
                        )
                    else:
                        status = "budget"
                        ctx.metrics.inc("budget_exhausted")
                        ctx.logger.log(
                            "system",
                            "budget",
                            "BUDGET_EXHAUSTED",
                            f"Ліміт кроків моделі: {budget.current_limit}.",
                        )
                        break

                # Blocking second pass for weak/empty validation_rules before running an execution node
                if (
                    review_rules
                    and plan_root is not None
                    and active_node is not None
                    and active_node.id not in reviewed_rule_nodes
                    and force_rewrite_node != active_node.id
                    and not _needs_deeper_tree()
                    and not (use_plan and steps == 0 and active_node.id == "root" and not active_node.children)
                ):
                    rules_to_review = list(active_node.validation_rules)
                    reject_reason = ""
                    review_reason = ""
                    if not rules_to_review:
                        review_reason = "порожній список правил"
                        reject_reason = f"WeakValidationRulesError: викликай rewrite_node для {active_node.id} з оновленими validation_rules"
                    else:
                        review_payload = {
                            "action_request": "review_validation_rules",
                            "question": "Чи цей список правил щось відсікає від невалідного HTML?",
                            "node": {"id": active_node.id, "title": active_node.title},
                            "validation_rules": rules_to_review,
                        }
                        review_res = self.model_adapter(review_payload)
                        if review_res.get("accept", True) is False or review_res.get("reject_weak") is True:
                            review_reason = str(review_res.get("reason") or "правила надто слабкі").strip()
                            reject_reason = f"WeakValidationRulesError ({review_reason}): викликай rewrite_node для {active_node.id} з оновленими validation_rules"

                    if reject_reason:
                        rej_count = weak_rule_rejections.get(active_node.id, 0) + 1
                        weak_rule_rejections[active_node.id] = rej_count
                        if rej_count > max_weak_rule_rejections:
                            reviewed_rule_nodes.add(active_node.id)
                            force_rewrite_node = None
                            active_node.validation_rules = []
                            if active_node.status == "failed":
                                active_node.set_status("in_progress")
                            bypass_msg = (
                                f"Ліміт відхилень правил ({max_weak_rule_rejections}) для {active_node.id} вичерпано — "
                                "переходь до реалізації та перевірки файлу з чистого аркуша."
                            )
                            report = bypass_msg
                            if bypass_msg not in ctx.hints:
                                ctx.hints.append(bypass_msg)
                            self._log_plan_event(
                                ctx, "weak_rules_bypassed", f"{active_node.id} -> clean slate", bypass_msg,
                                node_id=active_node.id, rejections=rej_count,
                            )
                        else:
                            if rej_count == max_weak_rule_rejections:
                                reject_reason = (
                                    f"WeakValidationRulesError ({review_reason}): згенеруй нові validation_rules "
                                    f"з чистого аркуша через rewrite_node для {active_node.id} (конкретні #id або click_equals)"
                                )
                            ctx.metrics.inc("rules_rejected", max(1, len(rules_to_review)))
                            report = reject_reason
                            if reject_reason not in ctx.hints:
                                ctx.hints.append(reject_reason)
                            ctx.logger.log(
                                "system",
                                "validation_rule_event",
                                "WeakValidationRulesError",
                                reject_reason,
                                data={"rule": rules_to_review or None, "passed": False, "detail": reject_reason, "tag": "weak_rules"},
                            )
                            old = active_node.status
                            active_node.set_status("failed")
                            self._log_plan_event(
                                ctx, "status", f"{active_node.id} -> failed (weak_rules)", reject_reason,
                                node_id=active_node.id, **{"from": old, "to": "failed"}, tag="weak_rules", error=reject_reason,
                            )
                            force_rewrite_node = active_node.id
                    else:
                        reviewed_rule_nodes.add(active_node.id)

                if not tree_confirmed:
                    if tree_confirm_steps >= 2:
                        tree_confirmed = True
                        ctx.hints[:] = [h for h in ctx.hints if tree_confirm_msg not in h]
                    else:
                        if tree_confirm_msg not in ctx.hints:
                            ctx.hints.append(tree_confirm_msg)
                        if not report:
                            report = tree_confirm_msg

                if _needs_deeper_tree():
                    if depth_blocker_msg not in ctx.hints:
                        ctx.hints.append(depth_blocker_msg)
                    if depth_blocker_msg not in report:
                        report = f"TreeDepthError: {depth_blocker_msg}"

                payload = self._build_context(
                    task_text, report, steps, plan_root=plan_root, active_node=active_node, pending_fixes=pending_fixes
                )
                chars = self.token_counter.count(payload)
                ctx.logger.log(
                    "system",
                    "token_count",
                    f"Контекст ≈ {self.token_counter.last_tokens} токенів",
                    f"{chars} символів (ліміт {self.token_counter.max_chars}).",
                )
                if self.token_counter.needs_compaction():
                    compacted = self.token_counter.compact(ctx)
                    if plan_root is not None:
                        for bid in self.token_counter.compact_plan(plan_root):
                            self._log_plan_event(ctx, "compact_branch", f"Згорнуто гілку {bid}", node_id=bid)
                    ctx.metrics.inc("compactions")
                    ctx.logger.log("system", "compact", "Компактація контексту", compacted)
                    payload = self._build_context(
                        task, report, steps, plan_root=plan_root, active_node=active_node, pending_fixes=pending_fixes
                    )

                decision: dict[str, Any] | None = None
                adapter_exc: Exception | None = None
                for attempt in range(self.adapter_retries + 1):
                    try:
                        decision = self.model_adapter(payload)
                        break
                    except Exception as exc:
                        adapter_exc = exc
                        if attempt < self.adapter_retries:
                            ctx.metrics.inc("adapter_retries")
                            ctx.logger.log(
                                "system",
                                "adapter_retry",
                                f"Повтор виклику адаптера ({attempt + 1}/{self.adapter_retries})",
                                f"{type(exc).__name__}: {exc}",
                            )
                            time.sleep(min(2.0, 0.5 * (attempt + 1)))
                if decision is None:
                    status = "error"
                    report = f"{type(adapter_exc).__name__}: {adapter_exc}"
                    ctx.metrics.inc("adapter_errors")
                    ctx.logger.log("system", "adapter_error", "Помилка адаптера", report)
                    break
                steps += 1
                ctx.metrics.inc("steps")
                if active_node is not None:
                    node_steps[active_node.id] = node_steps.get(active_node.id, 0) + 1
                usage = decision.get("usage")
                if isinstance(usage, dict):
                    p_tok = int(usage.get("prompt", 0) or 0)
                    c_tok = int(usage.get("completion", 0) or 0)
                    ctx.metrics.inc("prompt_tokens", p_tok)
                    ctx.metrics.inc("completion_tokens", c_tok)
                    ctx.metrics.inc("total_tokens", int(usage.get("total", 0) or 0))
                    if p_tok:
                        ctx.metrics.counters["last_prompt_tokens"] = p_tok
                if decision.get("thinking"):
                    ctx.logger.log("task", "thinking", "Роздуми", str(decision["thinking"]))
                action = decision.get("action")

                if _needs_deeper_tree() and action not in ("add_children", "rewrite"):
                    err_msg = f"TreeDepthError: {depth_blocker_msg}"
                    ctx.metrics.inc("tool_errors")
                    report = err_msg
                    ctx.logger.log(
                        "task",
                        "tool_error",
                        str(decision.get("tool") or action or "step"),
                        err_msg,
                        data={"error_type": "TreeDepthError", "tree_depth": plan_root.tree_depth() if plan_root else 0},
                    )
                    ctx.history.append({"step": steps, "tool": str(action or "step"), "ok": False, "report": err_msg})
                    continue

                if action == "plan" and plan_root is not None:
                    children_dicts = decision.get("children") or []
                    for ch_d in children_dicts:
                        plan_root.add_child(PlanNode.from_dict(ch_d))
                    max_tree_depth = max(max_tree_depth, plan_root.tree_depth())
                    if force_rewrite_node == plan_root.id and children_dicts:
                        force_rewrite_node = None
                    self._log_plan_event(
                        ctx, "add_children", f"Додано підзадач: {len(children_dicts)}",
                        parent_id=plan_root.id, children=children_dicts,
                    )
                    continue

                if action == "add_children" and plan_root is not None and active_node is not None:
                    used_add_children = True
                    grew_via_add_children = True
                    target_parent = (
                        plan_root.find(str(decision["parent_id"]))
                        if decision.get("parent_id")
                        else active_node
                    ) or active_node
                    children_dicts = decision.get("children") or []
                    for ch_d in children_dicts:
                        target_parent.add_child(PlanNode.from_dict(ch_d))
                    max_tree_depth = max(max_tree_depth, plan_root.tree_depth())
                    if not _needs_deeper_tree():
                        ctx.hints[:] = [h for h in ctx.hints if depth_blocker_msg not in h]
                        report = f"Декомпозицію виконано (глибина {plan_root.tree_depth()})."
                    else:
                        if depth_blocker_msg not in ctx.hints:
                            ctx.hints.append(depth_blocker_msg)
                        report = f"TreeDepthError: {depth_blocker_msg}"
                    self._log_plan_event(
                        ctx, "add_children", f"Декомпозиція {target_parent.id}",
                        parent_id=target_parent.id, children=children_dicts, tree_depth=plan_root.tree_depth(),
                    )
                    continue

                if action == "rewrite" and plan_root is not None and active_node is not None:
                    if "title" in decision:
                        active_node.title = str(decision["title"])
                    if "description" in decision:
                        active_node.description = str(decision["description"])
                    if "children" in decision:
                        active_node.children = [PlanNode.from_dict(c) for c in decision["children"]]
                    if "validation_rules" in decision:
                        from plan_tree import ValidationRule
                        active_node.validation_rules = [ValidationRule.from_dict(r).to_dict() for r in decision["validation_rules"]]
                    if force_rewrite_node == active_node.id:
                        force_rewrite_node = None
                    tree_confirmed = True
                    auto_subagent_nodes.discard(active_node.id)
                    node_steps[active_node.id] = 0
                    ctx.hints[:] = [
                        h for h in ctx.hints
                        if "WeakValidationRulesError" not in h
                        and "Ліміт відхилень правил" not in h
                        and tree_confirm_msg not in h
                    ]
                    report = f"Вузол {active_node.id} переписано. Тепер виконуй його інструментами."
                    active_node.set_status("in_progress")
                    self._log_plan_event(
                        ctx, "rewrite", f"Переписано {active_node.id}", active_node.title,
                        node_id=active_node.id, title=active_node.title,
                        description=active_node.description,
                        validation_rules=active_node.validation_rules,
                        children=[c.to_dict() for c in active_node.children],
                        to="in_progress",
                    )
                    continue

                if action == "done":
                    if needs_server_run and not background_started and _is_final_remaining_node(active_node):
                        err_msg = (
                            "ValidationPendingError: задача вимагає підняти сервер/процес у фоні — "
                            "виклич run_command(cmd='...', background=True) перед завершенням."
                        )
                        report = err_msg
                        ctx.logger.log("task", "tool_error", "done", err_msg, data={"error_type": "ValidationPendingError"})
                        ctx.history.append({"step": steps, "tool": "done", "ok": False, "report": err_msg})
                        if plan_root is not None and active_node is not None:
                            node_failures[active_node.id] = node_failures.get(active_node.id, 0) + 1
                            if node_failures[active_node.id] > max_node_retries:
                                analyze_and_skip(active_node, err_msg)
                        continue
                    if plan_root is not None and active_node is not None and active_node.id in pending_bg_pids:
                        bg_pid = pending_bg_pids[active_node.id]
                        done_summary = str(decision.get("summary") or "")
                        explicit_pid = str(bg_pid) in done_summary or str(decision.get("pid") or "") == str(bg_pid)
                        if not explicit_pid:
                            err_msg = (
                                f"ValidationPendingError: фоновий процес pid={bg_pid} запущено — "
                                f"спочатку перевір process_running або оголоси done з явним посиланням на pid={bg_pid}."
                            )
                            report = err_msg
                            ctx.logger.log("task", "tool_error", "done", err_msg, data={"error_type": "ValidationPendingError", "pid": bg_pid})
                            ctx.history.append({"step": steps, "tool": "done", "ok": False, "report": err_msg})
                            continue
                        pending_bg_pids.pop(active_node.id, None)
                    if force_rewrite_node is not None and active_node is not None and active_node.id == force_rewrite_node:
                        err_msg = f"ValidationPendingError: викликай rewrite_node для {force_rewrite_node} з оновленими validation_rules"
                        report = err_msg
                        ctx.logger.log("task", "tool_error", "done", err_msg, data={"error_type": "ValidationPendingError"})
                        ctx.history.append({"step": steps, "tool": "done", "ok": False, "report": err_msg})
                        continue
                    if admitted.active_rules:
                        active_ids = ", ".join(str(r.get("rule_id", "")) for r in admitted.active_rules)
                        prefix = f"{report} | " if report else ""
                        err_msg = (
                            f"{prefix}ValidationPendingError: активні правила ({active_ids}), "
                            "спочатку виправ файл через edit з посиланням на id"
                        )
                        report = err_msg
                        ctx.logger.log("task", "tool_error", "done", err_msg, data={"error_type": "ValidationPendingError"})
                        ctx.history.append({"step": steps, "tool": "done", "ok": False, "report": err_msg})
                        if plan_root is not None and active_node is not None:
                            node_failures[active_node.id] = node_failures.get(active_node.id, 0) + 1
                            if node_failures[active_node.id] > max_node_retries:
                                analyze_and_skip(active_node, err_msg)
                        continue
                    if validate_path and not ctx.resolve_path(validate_path).exists() and _is_final_remaining_node(active_node):
                        err_msg = f"ArtifactMissingError: файл '{validate_path}' ще не створено. Спочатку створи його через write."
                        ctx.metrics.inc("tool_errors")
                        report = err_msg
                        ctx.logger.log("task", "tool_error", "done", err_msg, data={"error_type": "ArtifactMissingError"})
                        ctx.history.append({"step": steps, "tool": "done", "ok": False, "report": err_msg})
                        if plan_root is not None and active_node is not None:
                            node_failures[active_node.id] = node_failures.get(active_node.id, 0) + 1
                            if node_failures[active_node.id] > max_node_retries:
                                analyze_and_skip(active_node, err_msg)
                        continue
                    if validate_path and "check" in ctx.services and ctx.resolve_path(validate_path).exists():
                        node_rules_done = active_node.validation_rules if (active_node is not None and active_node.validation_rules) else None
                        if node_rules_done is not None:
                            check_wrapped = safe_execute(tag="task", logger_getter=lambda *a, **kw: ctx.logger)(
                                ctx.services["check"]
                            )
                            check_res = check_wrapped(path=validate_path, rules=node_rules_done, profile=validate_profile)
                            if check_res["ok"] and not check_res["result"]["ok"]:
                                details = check_res["result"]
                                report = details["summary"]
                                ctx.metrics.inc("checks_failed")
                                pending_fixes = list(details.get("failed_rules") or [])
                                admitted.admit(pending_fixes, step=steps)
                                ctx.metrics.counters["admitted_rules"] = len(admitted.active_rules)
                                ctx.history.append({"step": steps, "tool": "done", "ok": False, "report": report})
                                if plan_root is not None and active_node is not None:
                                    node_failures[active_node.id] = node_failures.get(active_node.id, 0) + 1
                                    if node_failures[active_node.id] > max_node_retries:
                                        analyze_and_skip(active_node, report)
                                    else:
                                        active_node.set_status("failed")
                                continue
                    if plan_root is not None and active_node is not None:
                        old = active_node.status
                        active_node.set_status("done")
                        self._log_plan_event(
                            ctx, "status", f"{active_node.id} -> done", active_node.title,
                            node_id=active_node.id, **{"from": old, "to": "done"},
                        )
                        self._promote_done_ancestors(plan_root, active_node.id, ctx)
                        if plan_root.find_active() is not None:
                            continue
                    status = "done"
                    ctx.logger.log(
                        "task",
                        "turn_end",
                        "Хід завершено",
                        decision.get("summary", "Задачу виконано."),
                    )
                    break

                if action != "tool_call":
                    status = "error"
                    ctx.metrics.inc("adapter_errors")
                    ctx.logger.log("system", "adapter_error", "Невідома дія адаптера", str(decision))
                    break

                tool_name = decision["tool"]
                tool_args = decision.get("args", {})
                ctx.logger.log("task", "tool_call", tool_name, json.dumps(tool_args, ensure_ascii=False))

                # Stage 3 gate: block write/edit until tree confirmed via rewrite_node or 2-step timeout
                if not tree_confirmed and tool_name in ("write", "edit"):
                    tree_confirm_steps += 1
                    if tree_confirm_steps >= 2:
                        tree_confirmed = True
                        ctx.hints[:] = [h for h in ctx.hints if tree_confirm_msg not in h]
                    err_msg = f"TreeUnconfirmedError: {tree_confirm_msg}"
                    ctx.metrics.inc("tool_errors")
                    report = err_msg
                    ctx.logger.log(
                        "task",
                        "tool_error",
                        tool_name,
                        err_msg,
                        data={"error_type": "TreeUnconfirmedError", "step": tree_confirm_steps},
                    )
                    ctx.history.append({"step": steps, "tool": tool_name, "ok": False, "report": err_msg})
                    continue

                # Hard gate: while a node is blocked by weak_rules, force rewrite_node before any tool_call
                if force_rewrite_node is not None and active_node is not None and active_node.id == force_rewrite_node:
                    err_msg = f"AdmittingError: викликай rewrite_node для {force_rewrite_node} з оновленими validation_rules"
                    ctx.metrics.inc("admitting_errors")
                    ctx.metrics.inc("tool_errors")
                    report = err_msg
                    ctx.logger.log("task", "tool_error", tool_name, err_msg, data={"error_type": "AdmittingError", "tool": tool_name})
                    ctx.history.append({"step": steps, "tool": tool_name, "ok": False, "report": err_msg})
                    continue

                if self.circuit_breaker.is_open(tool_name):
                    status = "circuit_open"
                    ctx.metrics.inc("circuit_open")
                    ctx.logger.log(
                        "system",
                        "circuit_breaker",
                        "CIRCUIT_OPEN",
                        f"Інструмент '{tool_name}' заблоковано circuit breaker після серії помилок.",
                    )
                    break

                missing_targets = (
                    [str(r.get("target")) for r in active_node.validation_rules if r.get("target")]
                    if (active_node is not None and active_node.validation_rules)
                    else None
                )
                stall_state = self.stall_detector.record(tool_name, tool_args, ctx, missing_targets=missing_targets)
                if stall_state == "warn":
                    hint = ctx.hints[-1] if ctx.hints else "Повторний виклик заблоковано."
                    report = hint
                    ctx.logger.log("system", "stall_warn", "STALL_WARNING", hint)
                    ctx.history.append({"step": steps, "tool": tool_name, "ok": False, "report": hint})
                    continue
                if stall_state == "stall":
                    ctx.metrics.inc("stalls")
                    ctx.logger.log(
                        "system",
                        "stall",
                        "STALL_DETECTED",
                        ctx.hints[-1] if ctx.hints else "Повторний виклик зупинено.",
                    )
                    if plan_root is not None and active_node is not None:
                        old = active_node.status
                        pending_fixes.clear()
                        admitted.clear()
                        ctx.metrics.counters["admitted_rules"] = 0
                        active_node.set_status("skipped")
                        ctx.metrics.inc("nodes_skipped")
                        self._log_plan_event(
                            ctx, "status", f"{active_node.id} -> skipped (stall)",
                            ctx.hints[-1] if ctx.hints else "stall",
                            node_id=active_node.id, **{"from": old, "to": "skipped"},
                        )
                        self._promote_done_ancestors(plan_root, active_node.id, ctx)
                        self.stall_detector.reset()
                        continue
                    status = "stall"
                    break

                if self.duplicate_detector.record(tool_name, tool_args, ctx):
                    status = "duplicate"
                    ctx.metrics.inc("duplicates")
                    ctx.logger.log(
                        "system",
                        "duplicate",
                        "DUPLICATE_DETECTED",
                        ctx.hints[-1] if ctx.hints else "Занадто багато дублікатів у сесії.",
                    )
                    break

                # AdmittedToolCall gate: while failed rules are active only `read` (preparatory) and calls that
                # address a failed rule id are allowed (edit resolves it); anything else is an AdmittingError.
                tool_call_id = f"tc_{steps}"
                resolved_admitted, admit_err = admitted.check_and_resolve(tool_name, tool_args, steps, tool_call_id)
                if admit_err is not None:
                    ctx.metrics.inc("admitting_errors")
                    ctx.metrics.inc("tool_errors")
                    report = admit_err
                    ctx.logger.log(
                        "task",
                        "tool_error",
                        tool_name,
                        admit_err,
                        data={"error_type": "AdmittingError", "tool": tool_name},
                    )
                    ctx.history.append({"step": steps, "tool": tool_name, "ok": False, "report": admit_err})
                    if plan_root is not None and active_node is not None:
                        node_failures[active_node.id] = node_failures.get(active_node.id, 0) + 1
                        if node_failures[active_node.id] > max_node_retries:
                            analyze_and_skip(active_node, admit_err)
                    continue

                # Handle model-emitted `run_subagent(node_id, max_tokens)` tool call
                if tool_name == "run_subagent" and ctx.run_subagent is not None:
                    req_node_id = str(tool_args.get("node_id") or (active_node.id if active_node else "root"))
                    max_tok = int(tool_args.get("max_tokens") or 5000)
                    target_node = plan_root.find(req_node_id) if plan_root is not None else None
                    node_dict = (
                        target_node.to_dict()
                        if target_node is not None
                        else {"id": req_node_id, "title": req_node_id, "description": task}
                    )

                    ctx.metrics.inc("tool_calls")
                    t0 = time.monotonic()
                    sub_out = _run_subagent_with_loop(
                        node_dict,
                        max_tok=max_tok,
                    )
                    elapsed_s = round(time.monotonic() - t0, 2)
                    report = json.dumps(sub_out, ensure_ascii=False)
                    ctx.logger.log("task", "tool_result", "run_subagent", report[:300], data={"elapsed_s": elapsed_s})
                    ctx.history.append({"step": steps, "tool": "run_subagent", "ok": True, "report": report})
                    continue

                tool_fn = ctx.services.get(tool_name)
                if tool_fn is None:
                    report = f"сервіс '{tool_name}' не знайдено"
                    ctx.metrics.inc("tool_errors")
                    self.circuit_breaker.record_failure(tool_name)
                    ctx.logger.log("system", "tool_error", tool_name, report)
                    ctx.history.append({"step": steps, "tool": tool_name, "ok": False, "report": report})
                    if plan_root is not None and active_node is not None:
                        old = active_node.status
                        active_node.set_status("failed")
                        self._log_plan_event(
                            ctx, "status", f"{active_node.id} -> failed", report,
                            node_id=active_node.id, **{"from": old, "to": "failed"}, error=report,
                        )
                    continue

                # Block background commands if env_probe fallback entered safe mode
                if safe_mode_no_background and tool_name == "run_command" and bool(tool_args.get("background")):
                    err_msg = "SecurityError: оточення невизначене — фонові команди (background=true) вимкнено в безпечному режимі."
                    ctx.metrics.inc("tool_errors")
                    report = err_msg
                    ctx.logger.log("system", "tool_error", tool_name, err_msg, data={"error_type": "SafeModeError"})
                    ctx.history.append({"step": steps, "tool": tool_name, "ok": False, "report": err_msg})
                    continue

                ctx.metrics.inc("tool_calls")
                wrapped = safe_execute(tag="task", logger_getter=lambda *a, **kw: ctx.logger)(tool_fn)
                t0 = time.monotonic()
                outcome = wrapped(**tool_args)
                elapsed_s = round(time.monotonic() - t0, 2)
                if ctx.logger.events:
                    ctx.logger.events[-1].setdefault("data", {})["elapsed_s"] = elapsed_s

                step_ok = bool(outcome["ok"])
                if outcome["ok"]:
                    if tool_name == "run_command" and isinstance(outcome["result"], dict):
                        rc_out = outcome["result"]
                        report = json.dumps(rc_out, ensure_ascii=False)
                        if rc_out.get("executed"):
                            run_verified = True
                            ctx.metrics.inc("run_verified")
                        if rc_out.get("background") and rc_out.get("pid"):
                            bg_pid = int(rc_out["pid"])
                            background_started = True
                            ctx.metrics.inc("background_started")
                            if plan_root is not None and active_node is not None:
                                pending_bg_pids[active_node.id] = bg_pid
                            bg_hint = (
                                f"Фоновий процес pid={bg_pid} запущено ({rc_out.get('command', '')}). "
                                f"Перевір process_running(pid={bg_pid}) або заверши з явним посиланням на pid={bg_pid}."
                            )
                            if bg_hint not in ctx.hints:
                                ctx.hints.append(bg_hint)
                    elif tool_name == "check" and isinstance(outcome["result"], dict):
                        chk_out = outcome["result"]
                        report = json.dumps(chk_out, ensure_ascii=False)
                        step_ok = step_ok and bool(chk_out.get("ok", True))
                        if chk_out.get("ok") and plan_root is not None and active_node is not None and active_node.id in pending_bg_pids:
                            if tool_args.get("profile") == "process_running" or str(tool_args.get("pid") or "") == str(pending_bg_pids[active_node.id]):
                                pending_bg_pids.pop(active_node.id, None)
                    else:
                        report = str(outcome["result"])
                    if tool_name in ("write", "edit") and tool_args.get("path"):
                        p_touched = str(tool_args["path"])
                        if p_touched not in touched_artifacts:
                            touched_artifacts.append(p_touched)
                    self.circuit_breaker.record_success(tool_name)
                    for res_ev in resolved_admitted:
                        ctx.metrics.inc("resolved_by_edit")
                        ctx.logger.log(
                            "task",
                            "admitted_rule_event",
                            f"resolved {res_ev['rule_id']}",
                            f"tool_call_id={res_ev['tool_call_id']}, steps={res_ev['resolution_steps']}",
                            data=res_ev,
                        )
                    ctx.metrics.counters["admitted_rules"] = len(admitted.active_rules)
                else:
                    report = outcome["error"]
                    ctx.metrics.inc("tool_errors")
                    self.circuit_breaker.record_failure(tool_name)

                ctx.history.append({
                    "step": steps,
                    "tool": tool_name,
                    "ok": outcome["ok"],
                    "report": report,
                })

                # Run dynamic validation_rules / executable run_command / HTML validator
                node_rules = active_node.validation_rules if (active_node is not None and active_node.validation_rules) else None
                target_to_check = (
                    (tool_args.get("path") if tool_name in ("write", "edit") else None)
                    or validate_path
                    or (active_node.target_file if (active_node is not None and active_node.target_file) else None)
                )
                is_html = bool(target_to_check and str(target_to_check).lower().endswith((".html", ".htm")))
                is_exec = bool(target_to_check and ArtifactType.is_executable(target_to_check))
                exec_rules = [r for r in (node_rules or []) if r.get("type") in ("output_contains", "output_equals")]
                static_rules = [r for r in (node_rules or []) if r.get("type") not in ("output_contains", "output_equals")]
                exec_checked = False

                # Stage 4: execute runnable files (.py, .js, .sh) after write/edit via run_command plugin
                if (
                    target_to_check
                    and tool_name in ("write", "edit")
                    and outcome["ok"]
                    and is_exec
                    and "run_command" in ctx.services
                    and ctx.resolve_path(target_to_check).exists()
                ):
                    rc_wrapped = safe_execute(tag="task", logger_getter=lambda *a, **kw: ctx.logger)(
                        ctx.services["run_command"]
                    )
                    rc_res = rc_wrapped(path=target_to_check, rules=exec_rules, timeout=30)
                    exec_checked = True
                    if rc_res["ok"]:
                        rc_details = rc_res["result"]
                        if rc_details.get("executed"):
                            run_verified = True
                            ctx.metrics.inc("run_verified")
                        report = rc_details["summary"]
                        step_ok = step_ok and bool(rc_details["ok"])
                        if rc_details["ok"]:
                            ctx.metrics.inc("checks_passed")
                            pending_fixes.clear()
                            admitted.clear()
                            ctx.metrics.counters["admitted_rules"] = 0
                        else:
                            ctx.metrics.inc("checks_failed")
                            pending_fixes = list(rc_details.get("failed_rules") or [])
                            admitted.admit(pending_fixes, step=steps)
                            ctx.metrics.counters["admitted_rules"] = len(admitted.active_rules)
                        for idx_r, r_item in enumerate(rc_details.get("details") or []):
                            ctx.metrics.inc("rules_generated")
                            if r_item["ok"]:
                                ctx.metrics.inc("rules_passed")
                            ctx.logger.log(
                                "task",
                                "validation_rule_event",
                                r_item["name"],
                                r_item["detail"],
                                data={"rule": {"type": r_item["name"], "target": target_to_check}, "passed": bool(r_item["ok"]), "detail": r_item["detail"]},
                            )
                        ctx.logger.log(
                            "task",
                            "check",
                            "Перевірка виконання: так" if rc_details["ok"] else "Перевірка виконання: ні",
                            report,
                        )
                    else:
                        report = rc_res["error"]
                        step_ok = False
                        ctx.metrics.inc("checks_failed")

                node_rules = static_rules if (is_exec and node_rules is not None) else node_rules
                if is_exec and not static_rules:
                    node_rules = None
                should_check = bool(
                    target_to_check
                    and tool_name != "read"
                    and "check" in ctx.services
                    and ctx.resolve_path(target_to_check).exists()
                    and (node_rules is not None or (review_rules and not is_exec) or is_html)
                )
                if should_check:
                    # Second pass: verify rules aren't a stub/empty before first validator run
                    if (review_rules or node_rules is not None) and active_node is not None and active_node.id not in reviewed_rule_nodes:
                        rules_to_review = list(active_node.validation_rules)
                        if not rules_to_review:
                            ctx.metrics.inc("rules_rejected")
                            step_ok = False
                            report = "weak_rules: порожній список правил валідації"
                            ctx.logger.log(
                                "system",
                                "validation_rule_event",
                                "weak_rules",
                                report,
                                data={"rule": None, "passed": False, "detail": report, "tag": "weak_rules"},
                            )
                            old = active_node.status
                            active_node.set_status("failed")
                            self._log_plan_event(
                                ctx, "status", f"{active_node.id} -> failed (weak_rules)", report,
                                node_id=active_node.id, **{"from": old, "to": "failed"}, tag="weak_rules", error=report,
                            )
                            continue
                        if review_rules:
                            review_payload = {
                                "action_request": "review_validation_rules",
                                "question": "Чи цей список правил щось відсікає від невалідного HTML?",
                                "node": {"id": active_node.id, "title": active_node.title},
                                "validation_rules": rules_to_review,
                            }
                            review_res = self.model_adapter(review_payload)
                            accepted = review_res.get("accept", True)
                            if accepted is False or review_res.get("reject_weak") is True:
                                ctx.metrics.inc("rules_rejected", len(rules_to_review))
                                step_ok = False
                                report = str(review_res.get("reason") or "weak_rules: правила відхилено на другому проході")
                                ctx.logger.log(
                                    "system",
                                    "validation_rule_event",
                                    "weak_rules",
                                    report,
                                    data={"rule": rules_to_review, "passed": False, "detail": report, "tag": "weak_rules"},
                                )
                                old = active_node.status
                                active_node.set_status("failed")
                                self._log_plan_event(
                                    ctx, "status", f"{active_node.id} -> failed (weak_rules)", report,
                                    node_id=active_node.id, **{"from": old, "to": "failed"}, tag="weak_rules", error=report,
                                )
                                continue
                        reviewed_rule_nodes.add(active_node.id)

                    check_wrapped = safe_execute(tag="task", logger_getter=lambda *a, **kw: ctx.logger)(
                        ctx.services["check"]
                    )
                    check_res = check_wrapped(path=target_to_check, rules=node_rules, profile=validate_profile)
                    if check_res["ok"]:
                        details = check_res["result"]
                        report = details["summary"]
                        step_ok = step_ok and bool(details["ok"])
                        ctx.metrics.inc("checks_passed" if details["ok"] else "checks_failed")
                        if details["ok"]:
                            pending_fixes.clear()
                            admitted.clear()
                            ctx.metrics.counters["admitted_rules"] = 0
                        else:
                            pending_fixes = list(details.get("failed_rules") or [])
                            admitted.admit(pending_fixes, step=steps)
                            ctx.metrics.counters["admitted_rules"] = len(admitted.active_rules)
                        for idx_r, r_item in enumerate(details.get("details") or []):
                            rule_obj = (
                                node_rules[idx_r]
                                if (node_rules and idx_r < len(node_rules))
                                else {"type": r_item["name"], "target": target_to_check}
                            )
                            ctx.metrics.inc("rules_generated")
                            if r_item["ok"]:
                                ctx.metrics.inc("rules_passed")
                            ctx.logger.log(
                                "task",
                                "validation_rule_event",
                                r_item["name"],
                                r_item["detail"],
                                data={"rule": rule_obj, "passed": bool(r_item["ok"]), "detail": r_item["detail"]},
                            )
                        ctx.logger.log(
                            "task",
                            "check",
                            "Перевірка: так" if details["ok"] else "Перевірка: ні",
                            report,
                        )
                    else:
                        report = check_res["error"]
                        step_ok = False
                        ctx.metrics.inc("checks_failed")

                if plan_root is not None and active_node is not None:
                    old = active_node.status
                    if tool_name == "read" and admitted.active_rules:
                        # Reading the failing file is a preparatory step; keep node active until edit + validation.
                        continue
                    if active_node.id in pending_bg_pids:
                        # Background process started: do NOT auto-mark node done until process_running or explicit pid in `done`.
                        continue
                    if (
                        step_ok
                        and validate_path
                        and not ctx.resolve_path(validate_path).exists()
                        and tool_name not in ("write", "edit")
                        and _is_final_remaining_node(active_node)
                    ):
                        # Preparatory step (e.g. bash curl) succeeded, but required final artifact does not exist yet.
                        continue
                    if step_ok and active_node.validation_rules and not should_check and not exec_checked:
                        # Node defines validation_rules that have not been checked against a file yet.
                        continue
                    if step_ok and needs_server_run and not background_started and _is_final_remaining_node(active_node):
                        srv_hint = "Сервер ще не запущено у фоні: виклич run_command(cmd='...', background=True) для запуску на потрібному порті."
                        if srv_hint not in ctx.hints:
                            ctx.hints.append(srv_hint)
                        continue
                    if step_ok:
                        ctx.hints[:] = [h for h in ctx.hints if "WeakValidationRulesError" not in h and "Ліміт відхилень правил" not in h]
                        active_node.set_status("done")
                        self._log_plan_event(
                            ctx, "status", f"{active_node.id} -> done", active_node.title,
                            node_id=active_node.id, **{"from": old, "to": "done"},
                        )
                        self._promote_done_ancestors(plan_root, active_node.id, ctx)
                        collapsed = self.token_counter.compact_plan(plan_root)
                        for bid in collapsed:
                            self._log_plan_event(ctx, "compact_branch", f"Згорнуто гілку {bid}", node_id=bid)
                    else:
                        node_failures[active_node.id] = node_failures.get(active_node.id, 0) + 1
                        if node_failures[active_node.id] > max_node_retries:
                            analyze_and_skip(active_node, report)
                        else:
                            active_node.set_status("failed")
                            self._log_plan_event(
                                ctx, "status", f"{active_node.id} -> failed", report,
                                node_id=active_node.id, **{"from": old, "to": "failed"}, error=report,
                            )
        finally:
            self.harness.teardown()
            elapsed_run = round(time.monotonic() - run_t0, 3)
            final_depth = max(max_tree_depth, plan_root.tree_depth() if plan_root is not None else 0)
            ctx.metrics.counters["tree_depth"] = final_depth
            ctx.metrics.counters["spec_used"] = int(spec_used)
            ctx.metrics.counters["run_verified"] = int(run_verified)
            ctx.metrics.counters["scripts_reused"] = int(scripts_reused)
            ctx.metrics.counters["env_probed"] = int(env_probed)
            ctx.metrics.counters["background_started"] = int(background_started)
            ctx.metrics.counters["step_limit_initial"] = budget.initial_limit
            ctx.metrics.counters["step_limit_final"] = budget.current_limit
            ctx.metrics.counters["step_limit_raised_count"] = budget.raised_count
            upd = ctx.self_update or {}
            su_attempted = bool(upd.get("attempted", False))
            su_success = bool(upd.get("success", False))
            su_skipped = bool(upd.get("skipped", False))
            ver_sha = str(upd.get("version_sha") or "")
            ctx.metrics.counters["self_update_attempted"] = int(su_attempted)
            ctx.metrics.counters["self_update_success"] = int(su_success)
            ctx.metrics.counters["self_update_skipped"] = int(su_skipped)
            snap = ctx.metrics.snapshot()
            has_failed_rules = (
                int(snap.get("checks_failed", 0)) > 0
                or any(
                    e.get("kind") == "validation_rule_event" and (e.get("data") or {}).get("passed") is False
                    for e in ctx.logger.events
                )
            )
            if status == "done" and not has_failed_rules and touched_artifacts:
                save_successful_script(scripts_idx_file, task_text, touched_artifacts, max_entries=MAX_PERSISTENT_SCRIPTS)

            parent_toks = int(snap.get("prompt_tokens", 0)) + int(snap.get("completion_tokens", 0))
            sub_toks = int(snap.get("subagent_tokens", 0))
            summary_data = {
                "version": LOG_VERSION,
                "plan_event": "session_summary",
                "status": status,
                "steps": steps,
                "parent_tokens": parent_toks,
                "prompt_tokens": int(snap.get("prompt_tokens", 0)),
                "completion_tokens": int(snap.get("completion_tokens", 0)),
                "subagent_tokens": sub_toks,
                "subagent_calls": int(snap.get("subagent_calls", 0)),
                "subagent_calls_file": int(snap.get("subagent_calls_file", 0)),
                "subagent_calls_step": int(snap.get("subagent_calls_step", 0)),
                "threshold_source": ctx.last_threshold_source or (
                    "file" if snap.get("subagent_calls_file", 0) else ("step" if snap.get("subagent_calls_step", 0) else "none")
                ),
                "tree_depth": final_depth,
                "spec_used": spec_used,
                "run_verified": run_verified,
                "scripts_reused": scripts_reused,
                "env_probed": env_probed,
                "background_started": background_started,
                "step_limit_initial": budget.initial_limit,
                "step_limit_final": budget.current_limit,
                "step_limit_raised_count": budget.raised_count,
                "self_update_attempted": su_attempted,
                "self_update_success": su_success,
                "self_update_skipped": su_skipped,
                "version_sha": ver_sha,
                "nodes_skipped": int(snap.get("nodes_skipped", 0)),
                "stalls": int(snap.get("stalls", 0)),
                "breaker": int(snap.get("circuit_open", 0)),
                "rules_generated": int(snap.get("rules_generated", 0)),
                "rules_passed": int(snap.get("rules_passed", 0)),
                "rules_rejected": int(snap.get("rules_rejected", 0)),
                "blind_writes": count_blind_writes(ctx.logger.events),
                "node_analyses": int(snap.get("node_analyses", 0)),
                "admitted_rules": len(admitted.active_rules),
                "resolved_by_edit": int(snap.get("resolved_by_edit", 0)),
                "average_resolution_steps": admitted.average_resolution_steps(),
                "elapsed_s": elapsed_run,
            }
            ctx.logger.log(
                "system",
                "session_summary",
                f"Підсумок сесії ({status})",
                f"steps={steps}, parent_tokens={parent_toks}, subagent_tokens={sub_toks}, elapsed={elapsed_run}s",
                data=summary_data,
            )

        return {
            "status": status,
            "steps": steps,
            "max_steps": budget.current_limit,
            "report": report,
            "error": report if status == "error" else "",
            "hints": list(ctx.hints),
            "compactions": self.token_counter.compactions,
            "metrics": {
            **ctx.metrics.snapshot(),
            "blind_writes": count_blind_writes(ctx.logger.events),
            **({"version_sha": ver_sha} if ver_sha else {}),
        },
            "plan": plan_root.to_dict() if plan_root else None,
            "events": list(ctx.logger.events),
        }


def aggregate_session_summaries(log_path_or_events: str | Path | list[dict[str, Any]]) -> dict[str, Any]:
    """Aggregate multiple `session_summary` records from a JSONL log or event list."""
    if isinstance(log_path_or_events, list):
        events = log_path_or_events
    else:
        events = JsonlLogger.read_migrated(log_path_or_events)

    agg = {
        "sessions": 0,
        "steps": 0,
        "parent_tokens": 0,
        "subagent_tokens": 0,
        "subagent_calls": 0,
        "subagent_calls_file": 0,
        "subagent_calls_step": 0,
        "threshold_source": "none",
        "tree_depth": 0,
        "spec_used": False,
        "run_verified": False,
        "scripts_reused": False,
        "env_probed": False,
        "background_started": False,
        "step_limit_initial": 0,
        "step_limit_final": 0,
        "step_limit_raised_count": 0,
        "self_update_attempted": False,
        "self_update_success": False,
        "self_update_skipped": False,
        "version_sha": "",
        "nodes_skipped": 0,
        "stalls": 0,
        "breaker": 0,
        "rules_generated": 0,
        "rules_passed": 0,
        "rules_rejected": 0,
        "blind_writes": 0,
        "node_analyses": 0,
        "admitted_rules": 0,
        "resolved_by_edit": 0,
        "average_resolution_steps": 0.0,
        "elapsed_s": 0.0,
    }
    avg_steps_list: list[float] = []
    tree_depths: list[float] = []
    for ev in events:
        if ev.get("kind") != "session_summary":
            continue
        data = ev.get("data") or {}
        if data.get("plan_event") != "session_summary":
            continue
        agg["sessions"] += 1
        agg["steps"] += int(data.get("steps", 0) or 0)
        agg["parent_tokens"] += int(data.get("parent_tokens", 0) or 0)
        agg["subagent_tokens"] += int(data.get("subagent_tokens", 0) or 0)
        agg["subagent_calls"] += int(data.get("subagent_calls", 0) or 0)
        agg["subagent_calls_file"] += int(data.get("subagent_calls_file", 0) or 0)
        agg["subagent_calls_step"] += int(data.get("subagent_calls_step", 0) or 0)
        tsrc = str(data.get("threshold_source") or "")
        if tsrc in ("file", "step"):
            agg["threshold_source"] = tsrc
        if "tree_depth" in data:
            tree_depths.append(float(data.get("tree_depth", 0) or 0))
        agg["spec_used"] = agg["spec_used"] or bool(data.get("spec_used", False))
        agg["run_verified"] = agg["run_verified"] or bool(data.get("run_verified", False))
        agg["scripts_reused"] = agg["scripts_reused"] or bool(data.get("scripts_reused", False))
        agg["env_probed"] = agg["env_probed"] or bool(data.get("env_probed", False))
        agg["background_started"] = agg["background_started"] or bool(data.get("background_started", False))
        if "step_limit_initial" in data and not agg["step_limit_initial"]:
            agg["step_limit_initial"] = int(data.get("step_limit_initial", 0) or 0)
        if "step_limit_final" in data:
            agg["step_limit_final"] = int(data.get("step_limit_final", 0) or 0)
        agg["step_limit_raised_count"] += int(data.get("step_limit_raised_count", 0) or 0)
        agg["self_update_attempted"] = agg["self_update_attempted"] or bool(data.get("self_update_attempted", False))
        agg["self_update_success"] = agg["self_update_success"] or bool(data.get("self_update_success", False))
        agg["self_update_skipped"] = agg["self_update_skipped"] or bool(data.get("self_update_skipped", False))
        if data.get("version_sha"):
            agg["version_sha"] = str(data["version_sha"])
        agg["nodes_skipped"] += int(data.get("nodes_skipped", 0) or 0)
        agg["stalls"] += int(data.get("stalls", 0) or 0)
        agg["breaker"] += int(data.get("breaker", 0) or 0)
        agg["rules_generated"] += int(data.get("rules_generated", 0) or 0)
        agg["rules_passed"] += int(data.get("rules_passed", 0) or 0)
        agg["rules_rejected"] += int(data.get("rules_rejected", 0) or 0)
        agg["blind_writes"] += int(data.get("blind_writes", 0) or 0)
        agg["node_analyses"] += int(data.get("node_analyses", 0) or 0)
        agg["admitted_rules"] = int(data.get("admitted_rules", 0) or 0)
        agg["resolved_by_edit"] += int(data.get("resolved_by_edit", 0) or 0)
        val_avg = float(data.get("average_resolution_steps", 0.0) or 0.0)
        if val_avg > 0:
            avg_steps_list.append(val_avg)
        agg["elapsed_s"] = round(agg["elapsed_s"] + float(data.get("elapsed_s", 0.0) or 0.0), 3)
    if avg_steps_list:
        agg["average_resolution_steps"] = round(sum(avg_steps_list) / len(avg_steps_list), 2)
    if tree_depths:
        avg_d = round(sum(tree_depths) / len(tree_depths), 2)
        agg["tree_depth"] = int(avg_d) if avg_d.is_integer() else avg_d
    return agg
