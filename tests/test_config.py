"""config 模块测试:主机与阵的增删改查、defaults 合并。"""

import json

import pytest

from bazhentu import config as cfg
from bazhentu.targets import Host


@pytest.fixture
def cfg_dir(tmp_path, monkeypatch):
    monkeypatch.setenv("BZT_CONFIG_DIR", str(tmp_path))
    # config_path 每次调用重新读取环境变量
    return tmp_path


class TestHosts:
    def test_add_and_load(self, cfg_dir):
        cfg.add_host("10.0.0.1", name="web1", user="root")
        hosts = cfg.load_hosts()
        assert len(hosts) == 1
        assert hosts[0].ip == "10.0.0.1"
        assert hosts[0].name == "web1"

    def test_add_overwrites_same_ip(self, cfg_dir):
        cfg.add_host("10.0.0.1", name="old")
        cfg.add_host("10.0.0.1", name="new")
        hosts = cfg.load_hosts()
        assert len(hosts) == 1
        assert hosts[0].name == "new"

    def test_remove(self, cfg_dir):
        cfg.add_host("10.0.0.1")
        assert cfg.remove_host("10.0.0.1") is True
        assert cfg.load_hosts() == []
        assert cfg.remove_host("10.0.0.1") is False

    def test_file_permission(self, cfg_dir):
        cfg.add_host("10.0.0.1")
        path = cfg.config_path()
        mode = path.stat().st_mode & 0o777
        assert mode == 0o600

    def test_defaults_merged(self, cfg_dir):
        path = cfg.config_path()
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(
            json.dumps(
                {
                    "defaults": {"user": "hadoop", "password": "hadoop"},
                    "hosts": [{"ip": "10.0.0.1"}],
                }
            ),
            encoding="utf-8",
        )
        hosts = cfg.load_hosts()
        assert hosts[0].user == "hadoop"
        assert hosts[0].password == "hadoop"

    def test_save_hosts_preserves_formations(self, cfg_dir):
        cfg.add_formation("前军", ["10.0.0.1"])
        cfg.save_hosts([Host(ip="10.0.0.2")])
        assert len(cfg.load_formations()) == 1
        assert len(cfg.load_hosts()) == 1

    def test_select_hosts_by_tag(self, cfg_dir):
        cfg.add_host("10.0.0.1", tags=["gpu"])
        cfg.add_host("10.0.0.2")
        picked = cfg.select_hosts(tag="gpu")
        assert [h.ip for h in picked] == ["10.0.0.1"]

    def test_corrupt_file(self, cfg_dir):
        path = cfg.config_path()
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("{not json", encoding="utf-8")
        with pytest.raises(ValueError):
            cfg.load_hosts()


class TestFormations:
    def test_add_and_list(self, cfg_dir):
        cfg.add_formation("前军", ["10.0.0.1", "10.0.0.2"], desc="数据并行")
        fs = cfg.load_formations()
        assert len(fs) == 1
        assert fs[0].name == "前军"
        assert fs[0].members == ["10.0.0.1", "10.0.0.2"]

    def test_add_overwrites_same_name(self, cfg_dir):
        cfg.add_formation("前军", ["10.0.0.1"])
        cfg.add_formation("前军", ["10.0.0.2", "10.0.0.3"])
        fs = cfg.load_formations()
        assert len(fs) == 1
        assert fs[0].members == ["10.0.0.2", "10.0.0.3"]

    def test_remove(self, cfg_dir):
        cfg.add_formation("前军", ["10.0.0.1"])
        assert cfg.remove_formation("前军") is True
        assert cfg.remove_formation("前军") is False

    def test_get(self, cfg_dir):
        cfg.add_formation("中军", ["10.0.0.9"])
        assert cfg.get_formation("中军") is not None
        assert cfg.get_formation("无此阵") is None

    def test_empty_name(self, cfg_dir):
        with pytest.raises(ValueError):
            cfg.add_formation("  ", ["10.0.0.1"])

    def test_chinese_name(self, cfg_dir):
        cfg.add_formation("天覆阵", ["192.168.81.0/24"])
        assert cfg.get_formation("天覆阵").members == ["192.168.81.0/24"]