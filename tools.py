"""Minimal 4-tool runtime (read, write, edit, exec), WorkingSet cache, and silent syntax checks."""

from __future__ import annotations

from collections import OrderedDict
from dataclasses import dataclass
from html.parser import HTMLParser
import json
import os
from pathlib import Path
import re
import subprocess
import sys
import tempfile
import time
from typing import Any


MAX_OUTPUT_CHARS = 4000
WORKING_SET_LIMIT = 3
WORKING_SET_PREVIEW_CHARS = 3000

TOOL_SCHEMAS: list[dict[str, Any]] = [
    {
        "type": "function",
        "function": {
            "name": "read",
            "description": "Read a text file or line range from workspace.",
            "parameters": {
                "type": "object",
                "properties": {
                    "path": {"type": "string"},
                    "offset": {"type": "integer", "default": 1},
                    "limit": {"type": "integer", "default": 200},
                },
                "required": ["path"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "write",
            "description": "Write full UTF-8 content to a file (creates parent dirs).",
            "parameters": {
                "type": "object",
                "properties": {
                    "path": {"type": "string"},
                    "content": {"type": "string"},
                },
                "required": ["path", "content"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "edit",
            "description": "Replace an exact unique substring in an existing file.",
            "parameters": {
                "type": "object",
                "properties": {
                    "path": {"type": "string"},
                    "find": {"type": "string"},
                    "replace": {"type": "string"},
                },
                "required": ["path", "find", "replace"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "exec",
            "description": "Run a shell/Python command (CodeAct) or start a background server (background=true).",
            "parameters": {
                "type": "object",
                "properties": {
                    "cmd": {"type": "string"},
                    "background": {"type": "boolean", "default": False},
                    "timeout": {"type": "integer", "default": 30},
                },
                "required": ["cmd"],
            },
        },
    },
]


class _BasicHTMLValidator(HTMLParser):
    def __init__(self) -> None:
        super().__init__()
        self.tags: list[str] = []
        self.open_counts: dict[str, int] = {}
        self.close_counts: dict[str, int] = {}

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        t = tag.lower()
        self.tags.append(t)
        self.open_counts[t] = self.open_counts.get(t, 0) + 1

    def handle_endtag(self, tag: str) -> None:
        t = tag.lower()
        self.close_counts[t] = self.close_counts.get(t, 0) + 1


def check_syntax(path: str | Path, content: str) -> str | None:
    """Silent deterministic syntax check by extension. Returns error string or None."""
    ext = Path(path).suffix.lower()
    if ext == ".py":
        try:
            compile(content, str(path), "exec")
        except SyntaxError as exc:
            return f"SyntaxError at line {exc.lineno}: {exc.msg}"
    elif ext == ".json":
        try:
            json.loads(content)
        except json.JSONDecodeError as exc:
            return f"JSONDecodeError at line {exc.lineno}: {exc.msg}"
    elif ext in (".html", ".htm"):
        if not content.strip():
            return "HTML file is empty"
        parser = _BasicHTMLValidator()
        try:
            parser.feed(content)
            parser.close()
        except Exception as exc:
            return f"HTML parse error: {exc}"
        if not parser.tags:
            return "HTML contains no valid tags"
        unclosed = [
            t for t in ("html", "head", "body", "style", "script")
            if parser.open_counts.get(t, 0) > parser.close_counts.get(t, 0)
        ]
        if unclosed:
            missing = ", ".join(f"</{t}>" for t in unclosed)
            return f"HTML looks truncated (missing {missing}; finish or append with edit/exec)"
    return None


def _clip_output(text: str, limit: int = MAX_OUTPUT_CHARS) -> str:
    if len(text) <= limit:
        return text
    head = limit // 2
    tail = limit - head
    omitted = len(text) - limit
    return f"{text[:head]}\n...[omitted {omitted} chars]...\n{text[-tail:]}"


class WorkingSet:
    """Bounded LRU map of active workspace files keeping only latest content per path."""

    def __init__(self, max_files: int = WORKING_SET_LIMIT) -> None:
        self.max_files = max(1, max_files)
        self._items: OrderedDict[str, str] = OrderedDict()

    def put(self, rel_path: str, content: str) -> None:
        key = rel_path.replace("\\", "/")
        if key in self._items:
            self._items.move_to_end(key)
        self._items[key] = content
        while len(self._items) > self.max_files:
            self._items.popitem(last=False)

    def keys(self) -> list[str]:
        return list(self._items.keys())

    def render(self) -> str:
        if not self._items:
            return ""
        parts: list[str] = []
        for path, content in self._items.items():
            snippet = _clip_output(content, WORKING_SET_PREVIEW_CHARS)
            parts.append(f"### {path}\n```\n{snippet}\n```")
        return "\n".join(parts)


@dataclass
class BackgroundProcess:
    pid: int
    cmd: str
    started_at: float
    proc: subprocess.Popen[Any]

    def is_alive(self) -> bool:
        return self.proc.poll() is None


class ToolRuntime:
    """Executes the 4 minimalist tools safely against a workspace directory."""

    def __init__(self, workdir: str | Path) -> None:
        self.workdir = Path(workdir).resolve()
        self.working_set = WorkingSet()
        self.modified_files: list[str] = []
        self.syntax_errors: dict[str, str] = {}
        self.processes: list[BackgroundProcess] = []

    def _resolve(self, raw_path: str) -> tuple[Path, str]:
        p = Path(raw_path)
        target = p.resolve() if p.is_absolute() else (self.workdir / p).resolve()
        try:
            rel = target.relative_to(self.workdir).as_posix()
        except ValueError:
            rel = str(target)
        return target, rel

    def _record_modified(self, rel: str, content: str) -> str | None:
        if rel not in self.modified_files:
            self.modified_files.append(rel)
        self.working_set.put(rel, content)
        err = check_syntax(rel, content)
        if err:
            self.syntax_errors[rel] = err
        else:
            self.syntax_errors.pop(rel, None)
        return err

    def read(self, path: str, offset: int = 1, limit: int = 200) -> dict[str, Any]:
        target, rel = self._resolve(path)
        if not target.exists():
            return {"ok": False, "error": f"File not found: {path}"}
        if target.is_dir():
            entries = sorted(p.name + ("/" if p.is_dir() else "") for p in target.iterdir())
            return {"ok": True, "path": rel, "type": "dir", "entries": entries[:200]}
        try:
            raw_head = target.read_bytes()[:4096]
            if b"\x00" in raw_head:
                return {"ok": False, "error": f"Binary file cannot be read as text: {rel}"}
            text = target.read_text(encoding="utf-8", errors="replace")
        except OSError as exc:
            return {"ok": False, "error": f"Cannot read {path}: {exc}"}
        self.working_set.put(rel, text)
        lines = text.splitlines()
        start = max(1, int(offset or 1))
        count = max(1, int(limit or 200))
        chunk = lines[start - 1 : start - 1 + count]
        numbered = "\n".join(f"{start + i}: {line}" for i, line in enumerate(chunk))
        return {
            "ok": True,
            "path": rel,
            "offset": start,
            "total_lines": len(lines),
            "content": _clip_output(numbered),
            "truncated": (start - 1 + count) < len(lines),
        }

    def write(self, path: str, content: str) -> dict[str, Any]:
        target, rel = self._resolve(path)
        try:
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_text(content, encoding="utf-8")
        except OSError as exc:
            return {"ok": False, "error": f"Cannot write {path}: {exc}"}
        syntax_err = self._record_modified(rel, content)
        out: dict[str, Any] = {
            "ok": True,
            "path": rel,
            "bytes": len(content.encode("utf-8")),
            "lines": len(content.splitlines()),
        }
        if syntax_err:
            out["syntax_warning"] = syntax_err
        return out

    def edit(self, path: str, find: str, replace: str) -> dict[str, Any]:
        target, rel = self._resolve(path)
        if not target.exists():
            return {"ok": False, "error": f"File not found: {path}"}
        if not find:
            return {"ok": False, "error": "'find' must be a non-empty exact string"}
        try:
            text = target.read_text(encoding="utf-8", errors="replace")
        except OSError as exc:
            return {"ok": False, "error": f"Cannot read {path}: {exc}"}
        matches = text.count(find)
        actual_find = find
        actual_replace = replace
        if matches == 0 and "\r\n" in text and "\r" not in find:
            crlf_find = find.replace("\n", "\r\n")
            matches = text.count(crlf_find)
            if matches == 1:
                actual_find = crlf_find
                actual_replace = replace.replace("\n", "\r\n") if "\r" not in replace else replace
        if matches == 0:
            return {
                "ok": False,
                "error": f"Target substring not found in {rel}. Read the file lines first to get exact text.",
            }
        if matches > 1:
            return {
                "ok": False,
                "error": f"Target substring matched {matches} times in {rel}; provide more surrounding lines.",
            }
        updated = text.replace(actual_find, actual_replace, 1)
        try:
            target.write_text(updated, encoding="utf-8")
        except OSError as exc:
            return {"ok": False, "error": f"Cannot write {path}: {exc}"}
        syntax_err = self._record_modified(rel, updated)
        out: dict[str, Any] = {"ok": True, "path": rel, "replaced": 1}
        if syntax_err:
            out["syntax_warning"] = syntax_err
        return out

    def exec(self, cmd: str, background: bool = False, timeout: int = 30) -> dict[str, Any]:
        if not str(cmd or "").strip():
            return {"ok": False, "error": "'cmd' must not be empty"}
        if background:
            return self._start_background(cmd)
        t_val = max(1, int(timeout or 30))
        tmp_script: Path | None = None
        try:
            # Handle python heredoc (`python - << 'EOF'`) cross-platform cleanly
            heredoc = re.match(
                r"^\s*(?:python3?|py)\s+(?:-\s+)?<<\s*['\"]?([A-Za-z_][A-Za-z0-9_]*)['\"]?\r?\n(.*?)\r?\n\1\s*$",
                cmd,
                re.DOTALL,
            )
            py_inline = (
                re.match(r"^\s*(?:python3?|py)\s+-c\s+(['\"])(.*)\1\s*$", cmd, re.DOTALL)
                if ("\n" in cmd or (os.name == "nt" and "\\n" in cmd and "'''" in cmd))
                else None
            )
            if heredoc:
                proc = subprocess.run(
                    [sys.executable, "-"],
                    input=heredoc.group(2),
                    cwd=str(self.workdir),
                    capture_output=True,
                    text=True,
                    encoding="utf-8",
                    errors="replace",
                    timeout=t_val,
                )
            elif py_inline:
                q_char, body = py_inline.group(1), py_inline.group(2)
                if q_char == '"':
                    body = body.replace('\\"', '"')
                else:
                    body = body.replace("\\'", "'")
                proc = subprocess.run(
                    [sys.executable, "-c", body],
                    cwd=str(self.workdir),
                    capture_output=True,
                    text=True,
                    encoding="utf-8",
                    errors="replace",
                    timeout=t_val,
                )
            elif os.name == "nt" and "\n" in cmd:
                fd, tmp_name = tempfile.mkstemp(suffix=".cmd", dir=str(self.workdir))
                tmp_script = Path(tmp_name)
                with os.fdopen(fd, "w", encoding="utf-8") as fh:
                    fh.write("@echo off\r\n" + cmd.replace("\r\n", "\n").replace("\n", "\r\n") + "\r\n")
                proc = subprocess.run(
                    ["cmd.exe", "/d", "/c", str(tmp_script)],
                    cwd=str(self.workdir),
                    capture_output=True,
                    text=True,
                    encoding="utf-8",
                    errors="replace",
                    timeout=t_val,
                )
            else:
                proc = subprocess.run(
                    cmd,
                    shell=True,
                    cwd=str(self.workdir),
                    capture_output=True,
                    text=True,
                    encoding="utf-8",
                    errors="replace",
                    timeout=t_val,
                )
            combined = proc.stdout or ""
            if proc.stderr:
                combined = f"{combined}\n[stderr]\n{proc.stderr}" if combined else proc.stderr
            return {
                "ok": proc.returncode == 0,
                "returncode": proc.returncode,
                "output": _clip_output(combined.strip()),
            }
        except subprocess.TimeoutExpired:
            return {"ok": False, "returncode": -1, "error": f"Command timed out after {timeout}s"}
        except OSError as exc:
            return {"ok": False, "returncode": -1, "error": str(exc)}
        finally:
            if tmp_script is not None:
                try:
                    tmp_script.unlink(missing_ok=True)
                except OSError:
                    pass

    def _start_background(self, cmd: str) -> dict[str, Any]:
        popen_kwargs: dict[str, Any] = {
            "shell": True,
            "cwd": str(self.workdir),
            "stdin": subprocess.DEVNULL,
            "stdout": subprocess.PIPE,
            "stderr": subprocess.PIPE,
            "text": True,
            "encoding": "utf-8",
            "errors": "replace",
        }
        if os.name == "nt":
            popen_kwargs["creationflags"] = getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0)
        else:
            popen_kwargs["start_new_session"] = True
        try:
            proc = subprocess.Popen(cmd, **popen_kwargs)
        except OSError as exc:
            return {"ok": False, "background": True, "error": str(exc)}

        time.sleep(0.25)
        rc = proc.poll()
        entry = BackgroundProcess(pid=proc.pid, cmd=cmd, started_at=time.monotonic(), proc=proc)
        self.processes.append(entry)
        if rc is not None:
            stderr = ""
            if proc.stderr is not None:
                try:
                    stderr = proc.stderr.read() or ""
                except Exception:
                    stderr = ""
            for stream in (proc.stdout, proc.stderr):
                if stream is not None:
                    try:
                        stream.close()
                    except Exception:
                        pass
            return {
                "ok": False,
                "background": True,
                "pid": proc.pid,
                "alive": False,
                "returncode": rc,
                "error": f"Background process exited immediately (code={rc}): {_clip_output(stderr, 800)}",
            }
        return {"ok": True, "background": True, "pid": proc.pid, "alive": True, "cmd": cmd}

    def alive_processes(self) -> list[dict[str, Any]]:
        return [{"pid": p.pid, "cmd": p.cmd} for p in self.processes if p.is_alive()]

    def dead_processes(self) -> list[dict[str, Any]]:
        out: list[dict[str, Any]] = []
        for p in self.processes:
            rc = p.proc.poll()
            if rc is not None:
                out.append({"pid": p.pid, "cmd": p.cmd, "returncode": rc})
        return out

    def cleanup_processes(self) -> None:
        for p in self.processes:
            if p.is_alive():
                try:
                    p.proc.terminate()
                    p.proc.wait(timeout=1.0)
                except Exception:
                    try:
                        p.proc.kill()
                        p.proc.wait(timeout=0.5)
                    except Exception:
                        pass
            for stream in (p.proc.stdout, p.proc.stderr):
                if stream is not None:
                    try:
                        stream.close()
                    except Exception:
                        pass

    def execute(self, name: str, args: dict[str, Any]) -> dict[str, Any]:
        if not isinstance(args, dict):
            return {"ok": False, "error": f"Invalid arguments for '{name}': expected JSON object"}
        if name == "read":
            return self.read(
                path=str(args.get("path", "")),
                offset=int(args.get("offset", 1) or 1),
                limit=int(args.get("limit", 200) or 200),
            )
        if name == "write":
            if "path" not in args or "content" not in args:
                return {"ok": False, "error": "'write' requires 'path' and 'content'"}
            return self.write(path=str(args["path"]), content=str(args["content"]))
        if name == "edit":
            if "path" not in args or "find" not in args or "replace" not in args:
                return {"ok": False, "error": "'edit' requires 'path', 'find', and 'replace'"}
            return self.edit(path=str(args["path"]), find=str(args["find"]), replace=str(args["replace"]))
        if name == "exec":
            return self.exec(
                cmd=str(args.get("cmd", "")),
                background=bool(args.get("background", False)),
                timeout=int(args.get("timeout", 30) or 30),
            )
        return {"ok": False, "error": f"Unknown tool: {name}"}

    def status_snapshot(self) -> dict[str, Any]:
        return {
            "modified_files": list(self.modified_files),
            "syntax_errors": dict(self.syntax_errors),
            "alive_processes": self.alive_processes(),
            "dead_processes": self.dead_processes(),
        }
