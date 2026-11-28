"""Pi-style minimal Web UI + local HTTP server for the Obert harness.

Run:
    python web_ui.py --open
"""

from __future__ import annotations

import argparse
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
from pathlib import Path
import tempfile
import urllib.parse
import webbrowser

from adapter import (
    AutoDemoAdapter,
    CalculatorAdapter,
    OpenAICompatibleAdapter,
    ProviderConfig,
    WeatherAdapter,
)
from harness import Context, Harness, JsonlLogger, Orchestrator

PLUGINS_DIR = Path(__file__).resolve().parent / "plugins"
CONFIG_PATH = Path(__file__).resolve().parent / "obert_config.json"

HTML_PAGE = r"""<!doctype html>
<html lang="uk">
<head>
<meta charset="utf-8"/>
<meta name="viewport" content="width=device-width, initial-scale=1"/>
<title>orb · harness</title>
<style>
  :root {
    --bg: #0c0d10;
    --panel: #13151a;
    --border: #232732;
    --text: #e6e9ef;
    --muted: #8b93a6;
    --accent: #7aa2f7;
    --green: #9ece6a;
    --red: #f7768e;
    --amber: #e0af68;
    --mono: ui-monospace, SFMono-Regular, Menlo, Monaco, Consolas, monospace;
  }
  * { box-sizing: border-box; }
  body {
    margin: 0; background: var(--bg); color: var(--text);
    font-family: var(--mono); font-size: 13px; line-height: 1.5;
  }
  header {
    display: flex; align-items: center; justify-content: space-between;
    padding: 10px 16px; border-bottom: 1px solid var(--border); background: var(--panel);
  }
  .brand { font-weight: 700; letter-spacing: 0.4px; }
  .brand span { color: var(--accent); }
  .pill {
    display: inline-block; padding: 2px 8px; border: 1px solid var(--border);
    border-radius: 999px; font-size: 11px; color: var(--muted);
  }
  .layout {
    display: grid; grid-template-columns: 340px 1fr; height: calc(100vh - 45px);
  }
  aside {
    border-right: 1px solid var(--border); padding: 14px; overflow-y: auto;
    display: flex; flex-direction: column; gap: 14px; background: var(--panel);
  }
  main {
    display: flex; flex-direction: column; overflow: hidden;
  }
  h3 {
    margin: 0 0 8px; font-size: 11px; text-transform: uppercase;
    letter-spacing: 0.8px; color: var(--muted);
  }
  label { display: block; font-size: 11px; color: var(--muted); margin-bottom: 4px; }
  input, select, textarea {
    width: 100%; background: var(--bg); color: var(--text);
    border: 1px solid var(--border); border-radius: 6px; padding: 7px 9px;
    font-family: var(--mono); font-size: 12px; margin-bottom: 8px;
  }
  button {
    background: var(--accent); color: #0c0d10; border: 0; border-radius: 6px;
    padding: 8px 12px; font-family: var(--mono); font-size: 12px; font-weight: 700;
    cursor: pointer;
  }
  button.secondary {
    background: transparent; color: var(--text); border: 1px solid var(--border);
  }
  button:disabled { opacity: 0.5; cursor: default; }
  .row { display: flex; gap: 8px; }
  .statusbar {
    display: flex; gap: 16px; padding: 8px 16px; border-bottom: 1px solid var(--border);
    font-size: 12px; color: var(--muted); background: #101217;
  }
  .statusbar b { color: var(--text); }
  .feed {
    flex: 1; overflow-y: auto; padding: 14px 16px; display: flex; flex-direction: column; gap: 6px;
  }
  .ev {
    border-left: 2px solid var(--border); padding: 4px 10px;
  }
  .ev.system { border-color: var(--amber); }
  .ev.task { border-color: var(--accent); }
  .ev .meta { font-size: 11px; color: var(--muted); }
  .ev .tag { font-weight: 700; margin-right: 6px; }
  .ev.system .tag { color: var(--amber); }
  .ev.task .tag { color: var(--accent); }
  .ev .detail { color: var(--muted); white-space: pre-wrap; word-break: break-word; }
  .status-done { color: var(--green); }
  .status-stall, .status-budget, .status-circuit_open { color: var(--red); }
  .preview-box {
    border-top: 1px solid var(--border); height: 240px; display: none; flex-direction: column;
  }
  .preview-box.visible { display: flex; }
  .preview-box iframe { flex: 1; border: 0; background: #000; }
  @media (max-width: 820px) {
    .layout { grid-template-columns: 1fr; height: auto; }
    aside { border-right: 0; border-bottom: 1px solid var(--border); }
  }
</style>
</head>
<body>
<header>
  <div class="brand"><span>orb</span> · harness</div>
  <div class="pill" id="provider-pill">provider: loading...</div>
</header>
<div class="layout">
  <aside>
    <section>
      <h3>Запуск</h3>
      <label>Режим адаптера</label>
      <select id="mode">
        <option value="auto">Auto (без ключа: діалог + демо)</option>
        <option value="openai">OpenAI-сумісний провайдер (live)</option>
        <option value="calc-gap">Детермінований: calc-gap (калькулятор без 7)</option>
        <option value="weather-ok">Детермінований: weather-ok (wttr.in)</option>
        <option value="weather-stall">Детермінований: weather-stall (stall)</option>
        <option value="budget">Детермінований: budget (maxSteps=1)</option>
      </select>
      <label>Задача</label>
      <textarea id="task" rows="3">Зроби калькулятор у стилі macOS на одній HTML-сторінці.</textarea>
      <div class="row">
        <div style="flex:1">
          <label>max_steps (0 = ∞)</label>
          <input id="max_steps" type="number" value="24" min="0" max="200"/>
        </div>
        <div style="flex:1">
          <label>allowlist (через кому, * = все)</label>
          <input id="allow" type="text" value="*" placeholder="wttr.in або *"/>
        </div>
      </div>
      <button id="run-btn" style="width:100%">Запустити хід</button>
    </section>

    <section>
      <h3>OpenAI-сумісний провайдер</h3>
      <label>Base URL</label>
      <input id="base_url" type="text" placeholder="https://api.openai.com/v1"/>
      <label>API Key</label>
      <input id="api_key" type="password" placeholder="sk-... (або OPENAI_API_KEY)"/>
      <label>Model</label>
      <input id="model" type="text" placeholder="gpt-4o-mini"/>
      <div class="row">
        <div style="flex:1">
          <label>Temperature</label>
          <input id="temperature" type="number" step="0.1" value="0.2" min="0" max="2"/>
        </div>
        <div style="flex:1; display:flex; align-items:flex-end; gap:6px;">
          <button id="save-cfg" class="secondary" style="flex:1; margin-bottom:8px;">Зберегти</button>
          <button id="test-cfg" class="secondary" style="flex:1; margin-bottom:8px;">Тест</button>
        </div>
      </div>
      <div id="cfg-msg" style="font-size:11px; color:var(--muted);"></div>
    </section>
  </aside>

  <main>
    <div class="statusbar">
      <span>status: <b id="st-status">idle</b></span>
      <span>steps: <b id="st-steps">0/0</b></span>
      <span>events: <b id="st-events">0</b></span>
      <span>metrics: <b id="st-metrics">—</b></span>
    </div>
    <div class="feed" id="feed">
      <div class="ev system">
        <div class="meta"><span class="tag">[system]</span>ready</div>
        <div class="detail">Обери режим ліворуч і натисни «Запустити хід».</div>
      </div>
    </div>
    <div class="preview-box" id="preview-box">
      <div class="statusbar"><span>HTML Preview (index.html)</span></div>
      <iframe id="preview-frame"></iframe>
    </div>
  </main>
</div>

<script>
const $ = (id) => document.getElementById(id);

async function loadConfig() {
  const res = await fetch('/api/config');
  const cfg = await res.json();
  $('base_url').value = cfg.base_url || '';
  $('model').value = cfg.model || '';
  $('temperature').value = cfg.temperature ?? 0.2;
  $('provider-pill').textContent = `${cfg.model} · ${cfg.has_api_key ? 'key: ' + cfg.api_key_masked : 'no key'}`;
}

$('save-cfg').onclick = async () => {
  const body = {
    base_url: $('base_url').value.trim(),
    api_key: $('api_key').value.trim(),
    model: $('model').value.trim(),
    temperature: parseFloat($('temperature').value || '0.2'),
  };
  const res = await fetch('/api/config', {
    method: 'POST',
    headers: {'Content-Type': 'application/json'},
    body: JSON.stringify(body),
  });
  const data = await res.json();
  $('cfg-msg').textContent = res.ok ? 'Збережено в obert_config.json' : (data.error || 'Помилка');
  $('api_key').value = '';
  loadConfig();
};

$('test-cfg').onclick = async () => {
  $('cfg-msg').textContent = 'Перевіряю з\'єднання...';
  const res = await fetch('/api/test', { method: 'POST', headers: {'Content-Type': 'application/json'}, body: '{}' });
  const data = await res.json();
  if (data.ok) {
    const models = (data.models || []).slice(0, 5).join(', ') || 'OK';
    $('cfg-msg').textContent = 'OK: ' + models;
  } else {
    $('cfg-msg').textContent = 'Помилка: ' + (data.error || 'невідома');
  }
};

$('mode').onchange = () => {
  const m = $('mode').value;
  if (m === 'weather-ok') {
    $('task').value = 'Яка зараз погода в Берліні?';
    $('allow').value = 'wttr.in';
    $('max_steps').value = '24';
  } else if (m === 'weather-stall') {
    $('task').value = 'Яка зараз погода в Берліні?';
    $('allow').value = '';
    $('max_steps').value = '24';
  } else if (m === 'budget') {
    $('task').value = 'Зроби калькулятор у стилі macOS на одній HTML-сторінці.';
    $('allow').value = '';
    $('max_steps').value = '1';
  } else {
    $('task').value = 'Зроби калькулятор у стилі macOS на одній HTML-сторінці.';
    $('allow').value = '';
    $('max_steps').value = '24';
  }
};

$('run-btn').onclick = async () => {
  $('run-btn').disabled = true;
  $('feed').innerHTML = '';
  $('preview-box').classList.remove('visible');
  try {
    const res = await fetch('/api/run', {
      method: 'POST',
      headers: {'Content-Type': 'application/json'},
      body: JSON.stringify({
        mode: $('mode').value,
        task: $('task').value,
        max_steps: Number.isNaN(parseInt($('max_steps').value, 10)) ? 24 : parseInt($('max_steps').value, 10),
        allow: $('allow').value.split(',').map(s => s.trim()).filter(Boolean),
      }),
    });
    const data = await res.json();
    const st = $('st-status');
    st.textContent = data.status || 'error';
    st.className = 'status-' + (data.status || '');
    $('st-steps').textContent = `${data.steps ?? 0}/${(data.max_steps ?? 0) > 0 ? data.max_steps : '∞'}`;
    $('st-events').textContent = String((data.events || []).length);
    $('st-metrics').textContent = JSON.stringify(data.metrics || {});
    for (const ev of (data.events || [])) {
      const div = document.createElement('div');
      div.className = `ev ${ev.tag}`;
      div.innerHTML = `<div class="meta"><span class="tag">[${ev.tag}]</span><b>${ev.kind}</b> · ${ev.title}</div>` +
        (ev.detail ? `<div class="detail"></div>` : '');
      if (ev.detail) div.querySelector('.detail').textContent = ev.detail;
      $('feed').appendChild(div);
    }
    if (data.error) {
      const div = document.createElement('div');
      div.className = 'ev system';
      div.innerHTML = `<div class="meta"><span class="tag">[system]</span>error</div><div class="detail"></div>`;
      div.querySelector('.detail').textContent = data.error;
      $('feed').appendChild(div);
    }
    if (data.preview_html) {
      $('preview-box').classList.add('visible');
      $('preview-frame').srcdoc = data.preview_html;
    }
  } finally {
    $('run-btn').disabled = false;
  }
};

loadConfig();
</script>
</body>
</html>
"""


def execute_run(payload: dict) -> dict:
    mode = payload.get("mode", "calc-gap")
    task = payload.get("task", "Зроби калькулятор у стилі macOS на одній HTML-сторінці.")
    max_steps = int(payload.get("max_steps", 24))
    allow = list(payload.get("allow") or [])
    mcp_servers = payload.get("mcp_servers")

    with tempfile.TemporaryDirectory() as tmp:
        workdir = Path(tmp)
        log_path = workdir / "run.jsonl"
        runner = (lambda _cmd: "Berlin: +7°C") if mode == "weather-ok" else None
        ctx = Context(
            workdir=workdir,
            allowlist=allow,
            mcp_servers=mcp_servers,
            logger=JsonlLogger(log_path),
            command_runner=runner,
        )
        harness = Harness(ctx=ctx)

        if mode == "openai":
            cfg = ProviderConfig.load(CONFIG_PATH)
            adapter = OpenAICompatibleAdapter(cfg)
            validate_path = None
            validate_profile = "general"
        elif mode == "auto":
            adapter = AutoDemoAdapter()
            validate_path = None
            validate_profile = "general"
        elif mode in ("weather-ok", "weather-stall"):
            adapter = WeatherAdapter()
            validate_path = None
            validate_profile = "general"
        else:
            adapter = CalculatorAdapter("index.html")
            validate_path = "index.html"
            validate_profile = "calculator"

        orch = Orchestrator(harness, adapter, max_steps=max_steps)
        try:
            res = orch.run(
                task,
                plugins_dir=PLUGINS_DIR,
                validate_path=validate_path,
                validate_profile=validate_profile,
                use_plan=(mode == "openai"),
            )
        except Exception as exc:
            return {
                "status": "error",
                "steps": 0,
                "max_steps": max_steps,
                "error": str(exc),
                "events": list(ctx.logger.events),
                "metrics": ctx.metrics.snapshot(),
            }

        html_file = workdir / "index.html"
        if html_file.exists():
            res["preview_html"] = html_file.read_text(encoding="utf-8")
        return res


class ObertWebHandler(BaseHTTPRequestHandler):
    def _send_json(self, code: int, data: dict) -> None:
        raw = json.dumps(data, ensure_ascii=False).encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(raw)))
        self.end_headers()
        self.wfile.write(raw)

    def log_message(self, format: str, *args) -> None:  # noqa: A002
        return

    def do_GET(self) -> None:  # noqa: N802
        parsed = urllib.parse.urlparse(self.path)
        if parsed.path == "/":
            raw = HTML_PAGE.encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Content-Length", str(len(raw)))
            self.end_headers()
            self.wfile.write(raw)
            return
        if parsed.path == "/api/config":
            cfg = ProviderConfig.load(CONFIG_PATH)
            self._send_json(200, cfg.masked_dict())
            return
        self._send_json(404, {"error": "Not found"})

    def do_POST(self) -> None:  # noqa: N802
        length = int(self.headers.get("Content-Length", "0"))
        body = json.loads(self.rfile.read(length).decode("utf-8") or "{}")
        if self.path == "/api/config":
            cfg = ProviderConfig.load(CONFIG_PATH)
            if body.get("base_url"):
                cfg.base_url = body["base_url"]
            if body.get("api_key"):
                cfg.api_key = body["api_key"]
            if body.get("model"):
                cfg.model = body["model"]
            if "temperature" in body:
                cfg.temperature = float(body["temperature"])
            cfg.save(CONFIG_PATH)
            self._send_json(200, cfg.masked_dict())
            return
        if self.path == "/api/test":
            cfg = ProviderConfig.load(CONFIG_PATH)
            self._send_json(200, OpenAICompatibleAdapter.test_connection(cfg))
            return
        if self.path == "/api/run":
            self._send_json(200, execute_run(body))
            return
        self._send_json(404, {"error": "Not found"})


def serve(host: str = "127.0.0.1", port: int = 8787, open_browser: bool = False) -> None:
    server = ThreadingHTTPServer((host, port), ObertWebHandler)
    url = f"http://{host}:{port}"
    print(f"obert web ui listening on {url}")
    if open_browser:
        webbrowser.open(url)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description="Obert Pi-style Web UI server")
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=8787)
    parser.add_argument("--open", action="store_true", help="Open in default browser")
    args = parser.parse_args()
    serve(host=args.host, port=args.port, open_browser=args.open)
