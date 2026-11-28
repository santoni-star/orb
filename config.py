"""Provider configuration loader/saver for ORB v2."""

from __future__ import annotations

from dataclasses import asdict, dataclass
import json
import os
from pathlib import Path
from typing import Any


DEFAULT_CONFIG_PATH = Path(__file__).resolve().parent / "orb_config.json"


@dataclass
class ProviderConfig:
    """OpenAI-compatible API settings."""

    base_url: str = "https://api.openai.com/v1"
    api_key: str = ""
    model: str = "gpt-4o-mini"
    temperature: float = 0.2
    timeout: int = 60

    @classmethod
    def load(cls, path: str | Path | None = None) -> "ProviderConfig":
        cfg_path = Path(path) if path is not None else DEFAULT_CONFIG_PATH
        data: dict[str, Any] = {}
        if cfg_path.exists():
            try:
                loaded = json.loads(cfg_path.read_text(encoding="utf-8"))
                if isinstance(loaded, dict):
                    data = loaded
            except (json.JSONDecodeError, OSError):
                data = {}
        return cls(
            base_url=str(data.get("base_url") or os.environ.get("OPENAI_BASE_URL") or "https://api.openai.com/v1"),
            api_key=str(data.get("api_key") or os.environ.get("OPENAI_API_KEY") or ""),
            model=str(data.get("model") or os.environ.get("OPENAI_MODEL") or "gpt-4o-mini"),
            temperature=float(data.get("temperature", 0.2)),
            timeout=int(data.get("timeout", 60)),
        )

    def save(self, path: str | Path | None = None) -> None:
        cfg_path = Path(path) if path is not None else DEFAULT_CONFIG_PATH
        cfg_path.parent.mkdir(parents=True, exist_ok=True)
        cfg_path.write_text(json.dumps(asdict(self), indent=2, ensure_ascii=False) + "\n", encoding="utf-8")

    def masked_dict(self) -> dict[str, Any]:
        d = asdict(self)
        key = self.api_key
        if key:
            d["api_key_masked"] = f"{key[:4]}...{key[-4:]}" if len(key) > 8 else "****"
        else:
            d["api_key_masked"] = ""
        d["has_api_key"] = bool(key)
        d.pop("api_key", None)
        return d
