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


@dataclass
class CloudConfig:
    path: Literal["rtc", "realtime"] = "rtc"


@dataclass
class Config:
    gateway: GatewayConfig = field(default_factory=GatewayConfig)
    session: SessionConfig = field(default_factory=SessionConfig)
    cloud: CloudConfig = field(default_factory=CloudConfig)
    secrets: dict[str, Any] = field(default_factory=dict)


SECTIONS = {"gateway": GatewayConfig, "session": SessionConfig, "cloud": CloudConfig}


def load_config(path: Path) -> Config:
    raw = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
    parts = {name: cls(**(raw.pop(name, None) or {})) for name, cls in SECTIONS.items()}
    config = Config(**parts, secrets=raw)
    if config.cloud.path not in ("rtc", "realtime"):
        raise ValueError(f"cloud.path must be rtc or realtime, got {config.cloud.path!r}")
    return config
