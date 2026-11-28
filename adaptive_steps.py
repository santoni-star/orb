"""Adaptive step budget controller: extends max_steps by +6 (up to 48) when progress signals are active."""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any

from plan_tree import PlanNode


STEP_LIMIT_INCREMENT = 6
MAX_ADAPTIVE_STEP_LIMIT = 48


def has_unclosed_nodes(plan_root: PlanNode | None) -> bool:
    """Return True if a non-empty plan tree still has pending or in-progress child nodes."""
    if plan_root is None or not plan_root.children:
        return False
    stack = list(plan_root.children)
    while stack:
        node = stack.pop()
        if not node.children:
            if node.status in ("pending", "in_progress"):
                return True
        else:
            stack.extend(node.children)
    return False


@dataclass
class AdaptiveStepBudget:
    """Tracks the current step budget and extends it by +6 (cap 48) when active signals justify continuation."""

    initial_limit: int
    step_increment: int = STEP_LIMIT_INCREMENT
    max_limit: int = MAX_ADAPTIVE_STEP_LIMIT
    current_limit: int = field(init=False)
    raised_count: int = 0
    last_delta: int = 0
    history: list[dict[str, Any]] = field(default_factory=list)

    def __post_init__(self) -> None:
        self.current_limit = int(self.initial_limit)

    @property
    def unlimited(self) -> bool:
        """Return True when step limit is disabled (initial_limit <= 0)."""
        return self.initial_limit <= 0

    def detect_signals(
        self,
        plan_root: PlanNode | None,
        grew_via_add_children: bool,
        admitted_count: int,
        resolved_by_edit: int,
    ) -> list[str]:
        signals: list[str] = []
        if has_unclosed_nodes(plan_root):
            signals.append("незакриті вузли в дереві")
        if grew_via_add_children:
            signals.append("дерево росте через add_children")
        if admitted_count > 0 and resolved_by_edit == 0:
            signals.append("є admitted_rules без resolved_by_edit")
        return signals

    def maybe_raise(
        self,
        plan_root: PlanNode | None,
        grew_via_add_children: bool,
        admitted_count: int,
        resolved_by_edit: int,
    ) -> dict[str, Any] | None:
        if self.unlimited:
            return None
        signals = self.detect_signals(
            plan_root=plan_root,
            grew_via_add_children=grew_via_add_children,
            admitted_count=admitted_count,
            resolved_by_edit=resolved_by_edit,
        )
        if not signals or self.current_limit >= self.max_limit:
            return None

        old_limit = self.current_limit
        new_limit = min(self.max_limit, old_limit + self.step_increment)
        if new_limit <= old_limit:
            return None

        delta = new_limit - old_limit
        self.current_limit = new_limit
        self.raised_count += 1
        self.last_delta = delta
        event = {
            "from": old_limit,
            "to": new_limit,
            "delta": delta,
            "signals": signals,
            "reason": "; ".join(signals),
        }
        self.history.append(event)
        return event
