# ORB

Minimal, reversible Python agent harness (stdlib only) with:

- **Core (`harness.py`)**: dynamic plugin loader, Kahn topological dependency sorting (`top_sort` with cycle detection), reverse `teardown()` rollback, 5 safety layers (`safe_execute`, `StallDetector`, `DuplicateDetector`, `TokenCounter` + compaction, `CircuitBreaker`), versioned JSONL logging (`system` / `task`), `ctx.metrics`, and `ToolIndex`.
- **Plugins (`plugins/`)**: `net`, `read`, `write`, `edit`, `bash`, `check`, and `mcp` (JSON-RPC 2.0 stdio client).
- **Validators (`validators.py`)**: browserless HTML `StructuralValidator` and DOM-based `BehavioralValidator`.
- **Adapters (`adapter.py`)**: deterministic demo adapters + `OpenAICompatibleAdapter` with sliding-window `[Виконано]` progress compression.
- **Interfaces**:
  - `python orb.py` — terminal TUI with sticky bottom dock, italic thinking, tool blocks, and live spinner.
  - `python orb.py web --open` — local browser UI (`127.0.0.1:8787`).
  - `python orb.py run "task"` / `python orb.py agents` / `python orb.py status`.

## Setup

1. Copy `obert_config.example.json` to `obert_config.json` and set your OpenAI-compatible provider `base_url`, `api_key`, and `model`.
2. Optional: copy `mcp.example.json` to `mcp.json` to enable stdio MCP servers.
3. Run tests:
   ```bash
   python -m unittest discover -s tests -v
   ```
