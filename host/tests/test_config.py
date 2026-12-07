from pathlib import Path

import pytest

from xiaodou_host.config import load_config

EXAMPLE = Path(__file__).parents[2] / "config" / "xiaodou.example.yaml"


def test_example_config_loads(tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path))
    cred = tmp_path / ".config" / "volcengine" / "credentials.yaml"
    cred.parent.mkdir(parents=True)
    cred.write_text("ark:\n  api_key: k\n")
    config = load_config(EXAMPLE)
    assert config.cloud.path == "realtime"
    assert config.gateway.port == 8765
    assert config.settings["ark"]["model"] == "deepseek-v4-1-flash-economy-261017"
    assert config.credentials["ark"]["api_key"] == "k"


def test_no_credentials_file(tmp_path):
    p = tmp_path / "c.yaml"
    p.write_text("cloud:\n  path: fake\n")
    assert load_config(p).credentials == {}


def test_bad_cloud_path(tmp_path):
    p = tmp_path / "c.yaml"
    p.write_text("cloud:\n  path: aliyun\n")
    with pytest.raises(ValueError):
        load_config(p)
