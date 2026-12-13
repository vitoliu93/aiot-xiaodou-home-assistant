from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Literal

import yaml


@dataclass
class GatewayConfig:
    host: str = "0.0.0.0"
    port: int = 8765


@dataclass
class SessionConfig:
    idle_timeout_s: float = 30
    max_listen_s: float = 120


@dataclass
class CloudConfig:
    path: Literal["realtime", "fake"] = "realtime"


@dataclass
class Config:
    gateway: GatewayConfig = field(default_factory=GatewayConfig)
    session: SessionConfig = field(default_factory=SessionConfig)
    cloud: CloudConfig = field(default_factory=CloudConfig)
    settings: dict[str, Any] = field(default_factory=dict)
    credentials: dict[str, Any] = field(default_factory=dict)


SECTIONS = {"gateway": GatewayConfig, "session": SessionConfig, "cloud": CloudConfig}


def _read(path: Path) -> dict[str, Any]:
    return yaml.safe_load(path.read_text(encoding="utf-8")) or {}


def load_config(path: Path) -> Config:
    raw = _read(path)
    cred_file = raw.pop("credentials_file", None)
    credentials = _read(Path(cred_file).expanduser()) if cred_file else {}
    parts = {name: cls(**(raw.pop(name, None) or {})) for name, cls in SECTIONS.items()}
    config = Config(**parts, settings=raw, credentials=credentials)
    if config.cloud.path not in ("realtime", "fake"):
        raise ValueError(f"cloud.path must be realtime or fake, got {config.cloud.path!r}")
    return config
