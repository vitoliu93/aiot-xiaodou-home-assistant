from pathlib import Path

import pytest

from xiaodou_host.config import load_config

EXAMPLE = Path(__file__).parents[2] / "config" / "xiaodou.example.yaml"


def test_example_config_loads():
    config = load_config(EXAMPLE)
    assert config.cloud.path == "rtc"
    assert config.gateway.port == 8765
    assert config.secrets["ark"]["model"] == "doubao-seed-2-1-pro-260915"


def test_bad_cloud_path(tmp_path):
    p = tmp_path / "c.yaml"
    p.write_text("cloud:\n  path: aliyun\n")
    with pytest.raises(ValueError):
        load_config(p)
