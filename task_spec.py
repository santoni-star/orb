"""Structured task specification parser (YAML / JSON / string wrapper) and ArtifactType registry."""

from __future__ import annotations

from dataclasses import dataclass, field
import json
from pathlib import Path
import re
import sys
from typing import Any


VALID_SPEC_EXTENSIONS = (".yaml", ".yml", ".json")
_FILE_TOKEN_RE = re.compile(
    r"(?<![A-Za-z0-9_./-])([A-Za-z0-9_./-]*[A-Za-z0-9_-]+\.(?:html?|jsx?|tsx?|s?css|py|json|md|txt|ya?ml|sql|sh))(?![A-Za-z0-9_])"
)


@dataclass(frozen=True)
class ArtifactProfile:
    """Metadata describing how an artifact type is validated and executed."""

    kind: str
    profile: str
    executable: bool
    runner: tuple[str, ...] | None = None
    default_rule_type: str = "contains"


class ArtifactType:
    """Registry of supported artifact profiles mapped by file extension."""

    _REGISTRY: dict[str, ArtifactProfile] = {
        ".html": ArtifactProfile("html", "general", executable=False, runner=None, default_rule_type="exists"),
        ".htm": ArtifactProfile("html", "general", executable=False, runner=None, default_rule_type="exists"),
        ".css": ArtifactProfile("css", "css", executable=False, runner=None, default_rule_type="contains"),
        ".scss": ArtifactProfile("css", "css", executable=False, runner=None, default_rule_type="contains"),
        ".py": ArtifactProfile("python", "python", executable=True, runner=(sys.executable,), default_rule_type="output_contains"),
        ".js": ArtifactProfile("javascript", "javascript", executable=True, runner=("node",), default_rule_type="output_contains"),
        ".mjs": ArtifactProfile("javascript", "javascript", executable=True, runner=("node",), default_rule_type="output_contains"),
        ".sh": ArtifactProfile("shell", "shell", executable=True, runner=("sh",), default_rule_type="output_contains"),
        ".json": ArtifactProfile("json", "json", executable=False, runner=None, default_rule_type="contains"),
    }
    _DEFAULT = ArtifactProfile("text", "general", executable=False, runner=None, default_rule_type="contains")

    @classmethod
    def for_path(cls, path: str | Path) -> ArtifactProfile:
        ext = Path(str(path)).suffix.lower()
        return cls._REGISTRY.get(ext, cls._DEFAULT)

    @classmethod
    def is_executable(cls, path: str | Path) -> bool:
        return cls.for_path(path).executable

    @classmethod
    def build_command(cls, path: str | Path) -> list[str] | None:
        prof = cls.for_path(path)
        if not prof.executable or not prof.runner:
            return None
        return [*prof.runner, str(path)]

    @classmethod
    def rule_from_criterion(cls, criterion: "AcceptanceCriterion", artifact_path: str = "") -> dict[str, Any]:
        prof = cls.for_path(artifact_path) if artifact_path else cls._DEFAULT
        rtype = str(criterion.type or prof.default_rule_type).strip()
        target = str(criterion.target or "")
        if rtype in ("output_contains", "output_equals") and not target and artifact_path:
            target = artifact_path
        elif rtype == "exists" and not target and criterion.expected not in ("", "true", True):
            # When acceptance omits `target` and puts selector in `expected`
            exp_str = str(criterion.expected)
            if exp_str.startswith(("#", ".", "[")):
                target = exp_str
        return {
            "type": rtype,
            "target": target,
            "expected": criterion.expected,
            "artifact_profile": prof.profile,
        }


@dataclass
class ArtifactSpec:
    target_file: str
    kind: str = ""
    description: str = ""

    def __post_init__(self) -> None:
        self.target_file = str(self.target_file).strip()
        if not self.kind and self.target_file:
            self.kind = ArtifactType.for_path(self.target_file).kind

    @classmethod
    def from_raw(cls, item: Any) -> "ArtifactSpec":
        if isinstance(item, str):
            return cls(target_file=item)
        if isinstance(item, dict):
            tf = item.get("target_file") or item.get("path") or item.get("file") or item.get("name") or ""
            if not str(tf).strip():
                raise ValueError("ArtifactSpec: відсутній 'target_file'.")
            return cls(
                target_file=str(tf),
                kind=str(item.get("kind") or ""),
                description=str(item.get("description") or ""),
            )
        raise ValueError(f"ArtifactSpec: некоректний формат артефакту: {item!r}")


@dataclass
class AcceptanceCriterion:
    type: str
    expected: Any = ""
    target: str = ""

    @classmethod
    def from_raw(cls, item: Any) -> "AcceptanceCriterion":
        if not isinstance(item, dict):
            raise ValueError(f"AcceptanceCriterion має бути об'єктом із 'type' і 'expected': {item!r}")
        if "type" not in item or not str(item["type"]).strip():
            raise ValueError("AcceptanceCriterion: відсутнє поле 'type'.")
        return cls(
            type=str(item["type"]).strip(),
            expected=item.get("expected", ""),
            target=str(item.get("target", "")),
        )


@dataclass
class TaskSpec:
    """Validated structured task input."""

    task: str
    artifacts: list[ArtifactSpec] = field(default_factory=list)
    acceptance: list[AcceptanceCriterion] = field(default_factory=list)
    spec_used: bool = True
    source_path: str | None = None

    def __post_init__(self) -> None:
        self.validate()

    def validate(self) -> None:
        if not isinstance(self.task, str) or not self.task.strip():
            raise ValueError("TaskSpec: поле 'task' є обов'язковим і не може бути порожнім.")

    @classmethod
    def from_dict(cls, data: dict[str, Any], *, spec_used: bool = True, source_path: str | None = None) -> "TaskSpec":
        if not isinstance(data, dict):
            raise ValueError("TaskSpec: дані мають бути словником.")
        raw_task = data.get("task")
        if not isinstance(raw_task, str) or not raw_task.strip():
            raise ValueError("TaskSpec: поле 'task' є обов'язковим і не може бути порожнім.")
        artifacts = [ArtifactSpec.from_raw(a) for a in (data.get("artifacts") or [])]
        acceptance = [AcceptanceCriterion.from_raw(c) for c in (data.get("acceptance") or [])]
        return cls(
            task=raw_task.strip(),
            artifacts=artifacts,
            acceptance=acceptance,
            spec_used=spec_used,
            source_path=source_path,
        )

    @classmethod
    def from_string(cls, text: str) -> "TaskSpec":
        """Wrap a plain CLI/API prompt string into the default 1-artifact TaskSpec structure."""
        if not isinstance(text, str) or not text.strip():
            raise ValueError("TaskSpec: поле 'task' є обов'язковим і не може бути порожнім.")
        cleaned = text.strip()
        m = _FILE_TOKEN_RE.search(cleaned)
        default_file = m.group(1) if m else "index.html"
        return cls(
            task=cleaned,
            artifacts=[ArtifactSpec(target_file=default_file)],
            acceptance=[],
            spec_used=False,
            source_path=None,
        )


# --- Minimal stdlib YAML parser (mappings, scalars, lists of scalars or dicts) ---

def _strip_yaml_comment(line: str) -> str:
    in_single = False
    in_double = False
    for idx, ch in enumerate(line):
        if ch == "'" and not in_double:
            in_single = not in_single
        elif ch == '"' and not in_single:
            in_double = not in_double
        elif ch == "#" and not in_single and not in_double:
            if idx == 0 or line[idx - 1].isspace():
                return line[:idx]
    return line


def _parse_yaml_scalar(raw: str) -> Any:
    val = raw.strip()
    if val in ("", "~", "null", "None"):
        return ""
    if val in ("true", "True"):
        return True
    if val in ("false", "False"):
        return False
    if (val.startswith('"') and val.endswith('"')) or (val.startswith("'") and val.endswith("'")):
        return val[1:-1]
    if val.startswith("[") and val.endswith("]"):
        inner = val[1:-1].strip()
        if not inner:
            return []
        return [_parse_yaml_scalar(part) for part in inner.split(",")]
    if re.fullmatch(r"-?\d+", val):
        return int(val)
    if re.fullmatch(r"-?\d+\.\d+", val):
        return float(val)
    return val


def parse_yaml_lite(text: str) -> dict[str, Any]:
    """Parse a clean subset of YAML (mappings + lists of scalars or mappings) using stdlib only."""
    lines: list[tuple[int, str]] = []
    for raw_line in text.splitlines():
        cleaned = _strip_yaml_comment(raw_line).rstrip()
        if not cleaned.strip():
            continue
        indent = len(cleaned) - len(cleaned.lstrip(" "))
        lines.append((indent, cleaned.lstrip(" ")))

    if not lines:
        return {}

    def _parse_block(idx: int, min_indent: int) -> tuple[Any, int]:
        if idx >= len(lines):
            return {}, idx
        indent0, content0 = lines[idx]
        if content0.startswith("- ") or content0 == "-":
            items: list[Any] = []
            while idx < len(lines):
                ind, cont = lines[idx]
                if ind < indent0 or (not cont.startswith("- ") and cont != "-"):
                    break
                if ind > indent0:
                    break
                rest = cont[1:].strip() if cont != "-" else ""
                idx += 1
                if not rest:
                    nested, idx = _parse_block(idx, ind + 1)
                    items.append(nested)
                elif ":" in rest and not rest.startswith(('"', "'")):
                    key, _, val_part = rest.partition(":")
                    item_dict: dict[str, Any] = {}
                    if val_part.strip():
                        item_dict[key.strip()] = _parse_yaml_scalar(val_part)
                    else:
                        nested_val, idx = _parse_block(idx, ind + 2)
                        item_dict[key.strip()] = nested_val
                    # Read additional sibling keys inside this list-item mapping
                    while idx < len(lines) and lines[idx][0] > ind and not lines[idx][1].startswith("- "):
                        k_ind, k_cont = lines[idx]
                        if ":" not in k_cont:
                            break
                        k_name, _, k_val = k_cont.partition(":")
                        idx += 1
                        if k_val.strip():
                            item_dict[k_name.strip()] = _parse_yaml_scalar(k_val)
                        else:
                            nested_val, idx = _parse_block(idx, k_ind + 1)
                            item_dict[k_name.strip()] = nested_val
                    items.append(item_dict)
                else:
                    items.append(_parse_yaml_scalar(rest))
            return items, idx

        mapping: dict[str, Any] = {}
        while idx < len(lines):
            ind, cont = lines[idx]
            if ind < min_indent:
                break
            if cont.startswith("- "):
                break
            if ":" not in cont:
                idx += 1
                continue
            key, _, val_part = cont.partition(":")
            key = key.strip()
            idx += 1
            if val_part.strip():
                mapping[key] = _parse_yaml_scalar(val_part)
            else:
                if idx < len(lines) and (lines[idx][0] > ind or (lines[idx][0] == ind and lines[idx][1].startswith("- "))):
                    nested, idx = _parse_block(idx, lines[idx][0])
                    mapping[key] = nested
                else:
                    mapping[key] = []
        return mapping, idx

    parsed, _ = _parse_block(0, 0)
    if not isinstance(parsed, dict):
        raise ValueError("YAML root must be a mapping.")
    return parsed


def parse_task_spec(input_value: str | Path | dict[str, Any] | TaskSpec) -> TaskSpec:
    """Parse TaskSpec from dict, YAML/JSON file path, inline YAML/JSON string, or wrap plain prompt string."""
    if isinstance(input_value, TaskSpec):
        input_value.validate()
        return input_value

    if isinstance(input_value, dict):
        return TaskSpec.from_dict(input_value, spec_used=True)

    if isinstance(input_value, Path):
        if not input_value.exists():
            raise FileNotFoundError(f"Spec файл не знайдено: {input_value}")
        raw_text = input_value.read_text(encoding="utf-8")
        if input_value.suffix.lower() == ".json":
            return TaskSpec.from_dict(json.loads(raw_text), spec_used=True, source_path=str(input_value))
        return TaskSpec.from_dict(parse_yaml_lite(raw_text), spec_used=True, source_path=str(input_value))

    if isinstance(input_value, str):
        text = input_value.strip()
        if not text:
            raise ValueError("TaskSpec: поле 'task' є обов'язковим і не може бути порожнім.")

        # Explicit file path check (.yaml / .yml / .json or existing file)
        p = Path(text)
        has_spec_ext = p.suffix.lower() in VALID_SPEC_EXTENSIONS
        if has_spec_ext or (len(text) < 260 and "\n" not in text and p.exists() and p.is_file()):
            if not p.exists():
                raise FileNotFoundError(f"Spec файл не знайдено: {p}")
            raw_text = p.read_text(encoding="utf-8")
            if p.suffix.lower() == ".json":
                return TaskSpec.from_dict(json.loads(raw_text), spec_used=True, source_path=str(p))
            return TaskSpec.from_dict(parse_yaml_lite(raw_text), spec_used=True, source_path=str(p))

        if text.startswith("{"):
            return TaskSpec.from_dict(json.loads(text), spec_used=True)

        if "\n" in text and re.search(r"(?m)^\s*(?:task|artifacts|acceptance)\s*:", text):
            return TaskSpec.from_dict(parse_yaml_lite(text), spec_used=True)

        return TaskSpec.from_string(text)

    raise ValueError(f"Непідтримуваний тип входу для TaskSpec: {type(input_value).__name__}")
