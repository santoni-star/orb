"""Stage 2: Subagent plugin (`ctx.run_subagent`) with minimal context, 5k token cap, and concurrency=2."""

from __future__ import annotations

import json
import threading
from typing import Any, Callable

from errors import SubagentFormatError

SUBAGENT_TOKEN_LIMIT = 5000
SUBAGENT_MAX_CONCURRENT = 2
SUBAGENT_STEP_THRESHOLD = 5
REQUIRED_SUBAGENT_FIELDS = ("status", "result", "files_touched")


def validate_subagent_result(payload: Any) -> dict[str, Any]:
    """Enforce that every subagent output contains status, result, and files_touched."""
    if not isinstance(payload, dict):
        raise SubagentFormatError("Subagent result must be a dict.")
    missing = [k for k in REQUIRED_SUBAGENT_FIELDS if k not in payload]
    if missing:
        raise SubagentFormatError(f"Subagent result missing required fields: {', '.join(missing)}")
    if not isinstance(payload["files_touched"], list):
        raise SubagentFormatError("Subagent field 'files_touched' must be a list.")
    result = dict(payload)
    result.setdefault("next_steps", [])
    return result


class SubagentPlugin:
    name = "subagent"
    provides = ["subagent"]
    requires = ["read", "write"]

    def setup(self, ctx: Any) -> None:
        self._semaphore = threading.Semaphore(SUBAGENT_MAX_CONCURRENT)
        self._lock = threading.Lock()
        self._counter = 0

        def build_subagent_context(
            node: dict[str, Any],
            sibling_summaries: list[str],
            tool_descriptions: dict[str, str],
        ) -> dict[str, Any]:
            # Isolated minimal context: NEVER includes parent's history or backup paths.
            trimmed_siblings = [str(s)[:160] for s in sibling_summaries[:5]]
            compact_tools = {k: str(v)[:100] for k, v in tool_descriptions.items()}
            return {
                "system": "Subagent: execute only the assigned node concisely.",
                "node": {
                    "id": node.get("id", ""),
                    "title": node.get("title", ""),
                    "description": node.get("description", ""),
                },
                "parent_context": trimmed_siblings,
                "tools": compact_tools,
            }

        def run_subagent(
            node: dict[str, Any],
            runner: Callable[[dict[str, Any]], dict[str, Any]],
            sibling_summaries: list[str] | None = None,
            tool_descriptions: dict[str, str] | None = None,
            token_limit: int = SUBAGENT_TOKEN_LIMIT,
            threshold_source: str | None = None,
        ) -> dict[str, Any]:
            with self._semaphore:
                with self._lock:
                    self._counter += 1
                    sub_id = f"sub_{self._counter}"

                ctx.metrics.inc("subagent_calls")
                if threshold_source == "file":
                    ctx.metrics.inc("subagent_calls_file")
                    ctx.last_threshold_source = "file"
                elif threshold_source == "step":
                    ctx.metrics.inc("subagent_calls_step")
                    ctx.last_threshold_source = "step"
                merged_siblings = list(sibling_summaries or [])
                for analysis in getattr(ctx, "node_analyses", []) or []:
                    if analysis not in merged_siblings:
                        merged_siblings.append(analysis)
                sub_ctx = build_subagent_context(
                    node=node,
                    sibling_summaries=merged_siblings,
                    tool_descriptions=tool_descriptions or {},
                )
                est_tokens = max(1, len(json.dumps(sub_ctx, ensure_ascii=False)) // 4)
                if est_tokens > token_limit:
                    ctx.metrics.inc("subagent_tokens", token_limit)
                    ctx.logger.log(
                        "task",
                        "partial",
                        f"subagent {sub_id} partial",
                        f"Перевищено ліміт токенів ({est_tokens} > {token_limit}).",
                    )
                    return validate_subagent_result({
                        "status": "partial",
                        "result": f"Часткове виконання: перевищено ліміт {token_limit} токенів.",
                        "files_touched": [],
                        "next_steps": ["Розбити вузол на менші підзадачі"],
                    })

                raw = runner(sub_ctx)
                validated = validate_subagent_result(raw)

                used_tokens = int(validated.pop("tokens_used", est_tokens) or est_tokens)
                steps_used = int(validated.pop("steps_used", 1) or 1)
                ctx.metrics.inc("subagent_tokens", used_tokens)

                if used_tokens > token_limit:
                    validated["status"] = "partial"
                    ctx.logger.log(
                        "task",
                        "partial",
                        f"subagent {sub_id} partial",
                        f"Використано {used_tokens} токенів (ліміт {token_limit}).",
                    )
                else:
                    ctx.metrics.inc("subagent_within_limit")

                cal_data: dict[str, Any] = {"sub_id": sub_id, "steps": steps_used, "tokens": used_tokens}
                if threshold_source is not None:
                    cal_data["threshold_source"] = threshold_source
                ctx.logger.log(
                    "task",
                    "subagent_calibration",
                    f"subagent {sub_id} ({validated['status']})",
                    f"steps={steps_used}, tokens={used_tokens}/{token_limit}",
                    data=cal_data,
                )
                return validated

        ctx.run_subagent = run_subagent
        ctx.services["subagent"] = run_subagent
        ctx.services["run_subagent"] = run_subagent

    def teardown(self, ctx: Any) -> None:
        ctx.services.pop("run_subagent", None)
        ctx.services.pop("subagent", None)
        ctx.run_subagent = None
