"""fleet 模块测试:目标解析(配置主机、阵、all、名字=地址、探测过滤)。"""

import json

import pytest

from bazhentu import config as cfg, fleet
from bazhentu.targets import Host


@pytest.fixture
def cfg_dir(tmp_path, monkeypatch):
    monkeypatch.setenv("BZT_CONFIG_DIR", str(tmp_path))
    return tmp_path


def _write_config(path, hosts=None, formations=None, defaults=None):
    data = {
        "defaults": defaults or {},
        "hosts": hosts or [],
        "formations": formations or [],
    }
    path.write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")


class TestResolveTargets:
    def test_configured_host_uses_config(self, cfg_dir):
        _write_config(
            cfg.config_path(),
            hosts=[{"name": "n1", "ip": "10.0.0.1", "user": "hadoop"}],
        )
        hosts = fleet.resolve_targets(["10.0.0.1"])
        assert len(hosts) == 1
        assert hosts[0].user == "hadoop"  # 来自配置
        assert hosts[0].name == "n1"

    def test_all_returns_configured(self, cfg_dir):
        _write_config(
            cfg.config_path(),
            hosts=[
                {"ip": "10.0.0.1"},
                {"ip": "10.0.0.2"},
            ],
        )
        hosts = fleet.resolve_targets(["all"])
        assert [h.ip for h in hosts] == ["10.0.0.1", "10.0.0.2"]

    def test_formation_expands(self, cfg_dir):
        _write_config(
            cfg.config_path(),
            hosts=[{"ip": "10.0.0.1"}, {"ip": "10.0.0.2"}],
            formations=[{"name": "前军", "members": ["10.0.0.1", "10.0.0.2"]}],
        )
        hosts = fleet.resolve_targets(["前军"])
        assert [h.ip for h in hosts] == ["10.0.0.1", "10.0.0.2"]

    def test_named_adhoc_host(self, cfg_dir):
        _write_config(cfg.config_path())
        hosts = fleet.resolve_targets(["web1=10.9.9.9"], user="root")
        assert len(hosts) == 1
        assert hosts[0].name == "web1"
        assert hosts[0].ip == "10.9.9.9"
        assert hosts[0].user == "root"

    def test_dedup_across_targets(self, cfg_dir):
        _write_config(cfg.config_path())
        hosts = fleet.resolve_targets(["10.0.0.1", "10.0.0.1"])
        assert len(hosts) == 1

    def test_invalid_target_raises(self, cfg_dir):
        _write_config(cfg.config_path())
        with pytest.raises(ValueError):
            fleet.resolve_targets(["not an ip !!"])

    def test_empty_after_probe_raises(self, cfg_dir, monkeypatch):
        _write_config(cfg.config_path())
        monkeypatch.setattr(fleet, "check_reachable", lambda h, timeout=5: False)
        with pytest.raises(ValueError):
            fleet.resolve_targets(["10.0.0.1"], probe=True)

    def test_probe_filters_unreachable(self, cfg_dir, monkeypatch):
        _write_config(cfg.config_path())
        alive = {"10.0.0.1"}
        monkeypatch.setattr(
            fleet, "check_reachable", lambda h, timeout=5: h.ip in alive
        )
        hosts = fleet.resolve_targets(["10.0.0.1", "10.0.0.2"], probe=True)
        assert [h.ip for h in hosts] == ["10.0.0.1"]

    def test_defaults_applied_to_adhoc(self, cfg_dir):
        _write_config(
            cfg.config_path(), defaults={"user": "hadoop", "password": "hadoop"}
        )
        hosts = fleet.resolve_targets(["10.9.9.9"])
        assert hosts[0].user == "hadoop"
        assert hosts[0].password == "hadoop"

    def test_cli_overrides_beat_defaults(self, cfg_dir):
        _write_config(cfg.config_path(), defaults={"user": "hadoop"})
        hosts = fleet.resolve_targets(["10.9.9.9"], user="root")
        assert hosts[0].user == "root"