"""Stage 1: PlanNode tree structure and minimal path+siblings context projection."""

from __future__ import annotations

from dataclasses import dataclass, field
import json
from pathlib import Path
from typing import Any

VALID_STATUSES = ("pending", "in_progress", "done", "failed", "skipped")
VALID_RULE_TYPES = ("exists", "contains", "equals", "click_equals", "output_contains", "output_equals", "process_running")


@dataclass
class ValidationRule:
    """Dynamic validation rule attached to a PlanNode."""

    type: str
    target: str
    expected: Any = ""
    profile: str = ""

    def __post_init__(self) -> None:
        if self.type not in VALID_RULE_TYPES:
            raise ValueError(f"Invalid rule type: {self.type!r}. Expected one of {VALID_RULE_TYPES}.")

    def to_dict(self) -> dict[str, Any]:
        d: dict[str, Any] = {"type": self.type, "target": self.target, "expected": self.expected}
        if self.profile:
            d["artifact_profile"] = self.profile
        return d

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> "ValidationRule":
        return cls(
            type=str(data["type"]),
            target=str(data["target"]),
            expected=data.get("expected", ""),
            profile=str(data.get("artifact_profile") or data.get("profile") or ""),
        )


def _normalize_signature(sig: Any) -> dict[str, Any] | None:
    if sig is None:
        return None
    if isinstance(sig, dict):
        return {
            "inputs": sig.get("inputs", []),
            "outputs": sig.get("outputs", ""),
            "side_effects": sig.get("side_effects", []),
        }
    return {"inputs": [], "outputs": str(sig), "side_effects": []}


@dataclass
class PlanNode:
    """Tree node representing a task or subtask in ORB's execution plan."""

    id: str
    title: str
    description: str = ""
    status: str = "pending"
    children: list["PlanNode"] = field(default_factory=list)
    validation_rules: list[dict[str, Any]] = field(default_factory=list)
    signature: dict[str, Any] | None = None
    target_file: str = ""

    def __post_init__(self) -> None:
        if self.status not in VALID_STATUSES:
            raise ValueError(f"Invalid PlanNode status: {self.status!r}. Expected one of {VALID_STATUSES}.")
        self.validation_rules = [ValidationRule.from_dict(r).to_dict() for r in self.validation_rules]
        self.signature = _normalize_signature(self.signature)

    def tree_depth(self) -> int:
        """Return edge depth below this node (0 = leaf, 1 = modules under root, 2 = functions inside modules)."""
        if not self.children:
            return 0
        return 1 + max(c.tree_depth() for c in self.children)

    def set_status(self, new_status: str) -> None:
        if new_status not in VALID_STATUSES:
            raise ValueError(f"Invalid PlanNode status: {new_status!r}. Expected one of {VALID_STATUSES}.")
        self.status = new_status

    def add_child(self, child: "PlanNode") -> "PlanNode":
        self.children.append(child)
        return child

    def find(self, node_id: str) -> "PlanNode | None":
        if self.id == node_id:
            return self
        for child in self.children:
            found = child.find(node_id)
            if found is not None:
                return found
        return None

    def find_active(self) -> "PlanNode | None":
        """Return the current active leaf (or childless node): in_progress -> failed -> pending (DFS)."""
        for target_status in ("in_progress", "failed", "pending"):
            found = self._find_first_leaf_by_status(target_status)
            if found is not None:
                return found
        return None

    def _find_first_leaf_by_status(self, target_status: str) -> "PlanNode | None":
        if not self.children:
            return self if self.status == target_status else None
        for child in self.children:
            found = child._find_first_leaf_by_status(target_status)
            if found is not None:
                return found
        return None

    def path_to(self, node_id: str) -> list["PlanNode"] | None:
        """Return the node chain [root, ..., target] or None if not found."""
        if self.id == node_id:
            return [self]
        for child in self.children:
            sub = child.path_to(node_id)
            if sub is not None:
                return [self, *sub]
        return None

    def all_children_done(self) -> bool:
        return bool(self.children) and all(c.status == "done" for c in self.children)

    def build_context_view(self, current_id: str | None = None) -> dict[str, Any]:
        """Project ONLY the root->current path plus sibling branch statuses (never the full tree)."""
        target = self.find(current_id) if current_id else self.find_active()
        if target is None:
            return {
                "current": None,
                "path": [{"id": self.id, "title": self.title, "description": self.description, "status": self.status}],
                "siblings": [],
            }

        chain = self.path_to(target.id) or [target]
        path_view = []
        for idx, n in enumerate(chain):
            entry_node: dict[str, Any] = {
                "id": n.id,
                "title": n.title,
                "description": n.description,
                "status": n.status,
                **({"target_file": n.target_file} if n.target_file else {}),
                **({"validation_rules": list(n.validation_rules)} if n.validation_rules else {}),
            }
            if n.signature is not None:
                entry_node["signature"] = dict(n.signature)
            elif idx >= 2:
                # Function-level node (depth >= 2): always expose a signature interface block
                entry_node["signature"] = {"inputs": [], "outputs": "", "side_effects": []}
            path_view.append(entry_node)

        siblings: list[dict[str, str]] = []
        if len(chain) >= 2:
            parent = chain[-2]
            for sib in parent.children:
                if sib.id != target.id:
                    entry = {"id": sib.id, "title": sib.title, "status": sib.status}
                    if sib.status == "done" and sib.all_children_done():
                        entry["summary"] = f"гілка {sib.title} завершена"
                    siblings.append(entry)

        return {
            "current": path_view[-1],
            "path": path_view,
            "siblings": siblings,
        }

    def compact_completed_branches(self, is_root: bool = True) -> list[str]:
        """Collapse any completed child branch (where all children are done) into a single summary line."""
        collapsed: list[str] = []
        for child in self.children:
            collapsed.extend(child.compact_completed_branches(is_root=False))
        if not is_root and self.children and self.all_children_done():
            self.status = "done"
            self.description = f"гілка {self.title} завершена"
            self.children = []
            collapsed.append(self.id)
        return collapsed

    def to_dict(self) -> dict[str, Any]:
        data: dict[str, Any] = {
            "id": self.id,
            "title": self.title,
            "description": self.description,
            "status": self.status,
            "validation_rules": list(self.validation_rules),
            "children": [c.to_dict() for c in self.children],
        }
        if self.target_file:
            data["target_file"] = self.target_file
        if self.signature is not None:
            data["signature"] = dict(self.signature)
        return data

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> "PlanNode":
        children = [cls.from_dict(c) for c in (data.get("children") or [])]
        return cls(
            id=str(data["id"]),
            title=str(data["title"]),
            description=str(data.get("description", "")),
            status=str(data.get("status", "pending")),
            children=children,
            validation_rules=list(data.get("validation_rules") or []),
            signature=data.get("signature"),
            target_file=str(data.get("target_file", "")),
        )


class PlanMigrator:
    """Reconstructs a PlanNode tree from JSONL `plan_event` entries, or falls back to flat steps."""

    @staticmethod
    def from_events(events: list[dict[str, Any]]) -> tuple[PlanNode | None, PlanNode | None, list[dict[str, Any]]]:
        """Return (plan_root, active_node, flat_steps).

        If no `plan_event` entries exist (legacy flat session), `plan_root` is None
        and `flat_steps` contains the recorded tool/step events.
        """
        root: PlanNode | None = None
        flat_steps: list[dict[str, Any]] = []

        for entry in events:
            data = entry.get("data") or {}
            pe = entry.get("plan_event") or data.get("plan_event")
            if not pe:
                if entry.get("kind") in ("tool_call", "tool_result", "tool_error", "turn_end"):
                    flat_steps.append(entry)
                continue

            if pe == "create_root":
                root = PlanNode.from_dict(data["node"])
            elif pe == "add_children" and root is not None:
                parent = root.find(str(data["parent_id"]))
                if parent is not None:
                    for ch_data in data.get("children") or []:
                        ch = PlanNode.from_dict(ch_data)
                        if root.find(ch.id) is None:
                            parent.add_child(ch)
            elif pe == "status" and root is not None:
                node = root.find(str(data["node_id"]))
                if node is not None:
                    node.set_status(str(data["to"]))
            elif pe == "rewrite" and root is not None:
                node = root.find(str(data["node_id"]))
                if node is not None:
                    if "title" in data:
                        node.title = str(data["title"])
                    if "description" in data:
                        node.description = str(data["description"])
                    if "children" in data:
                        node.children = [PlanNode.from_dict(c) for c in data["children"]]
                    if "validation_rules" in data:
                        node.validation_rules = [ValidationRule.from_dict(r).to_dict() for r in data["validation_rules"]]
                    if "signature" in data:
                        node.signature = _normalize_signature(data["signature"])
                    node.set_status(str(data.get("to", "pending")))
            elif pe == "compact_branch" and root is not None:
                node = root.find(str(data["node_id"]))
                if node is not None:
                    node.status = "done"
                    node.description = f"гілка {node.title} завершена"
                    node.children = []

        if root is None:
            return None, None, flat_steps

        active = root.find_active()
        return root, active, flat_steps

    @classmethod
    def from_jsonl(cls, log_path: str | Path) -> tuple[PlanNode | None, PlanNode | None, list[dict[str, Any]]]:
        path = Path(log_path)
        if not path.exists():
            return None, None, []
        events = [
            json.loads(line)
            for line in path.read_text(encoding="utf-8").splitlines()
            if line.strip()
        ]
        return cls.from_events(events)
