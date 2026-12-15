"""web 模块测试:API 函数与 HTTP 路由(用随机端口起真实服务)。"""

import json
import threading
import urllib.request

import pytest

from bazhentu import config as cfg, web


@pytest.fixture
def cfg_dir(tmp_path, monkeypatch):
    monkeypatch.setenv("BZT_CONFIG_DIR", str(tmp_path))
    return tmp_path


def _write_config(path, hosts=None, formations=None):
    data = {
        "defaults": {},
        "hosts": hosts or [],
        "formations": formations or [],
    }
    path.write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")


@pytest.fixture
def server(cfg_dir):
    """在随机端口启动服务,yield base_url。"""
    httpd = web.serve("127.0.0.1", 0)
    port = httpd.server_address[1]
    thread = threading.Thread(target=httpd.serve_forever, daemon=True)
    thread.start()
    yield f"http://127.0.0.1:{port}"
    httpd.shutdown()
    httpd.server_close()


def _get(url, as_json=True):
    with urllib.request.urlopen(url, timeout=10) as resp:
        body = resp.read().decode("utf-8")
        return resp.status, (json.loads(body) if as_json else body)


def _post(url, payload):
    req = urllib.request.Request(
        url,
        data=json.dumps(payload).encode("utf-8"),
        headers={"Content-Type": "application/json"},
        method="POST",
    )
    with urllib.request.urlopen(req, timeout=30) as resp:
        return resp.status, json.loads(resp.read().decode("utf-8"))


class TestApiFunctions:
    def test_hosts_hides_password(self, cfg_dir):
        _write_config(
            cfg.config_path(),
            hosts=[{"name": "n1", "ip": "10.0.0.1", "user": "hadoop", "password": "hadoop"}],
        )
        data = web.api_hosts()
        assert data["hosts"][0]["has_password"] is True
        assert "password" not in data["hosts"][0]

    def test_formations(self, cfg_dir):
        _write_config(
            cfg.config_path(),
            formations=[{"name": "前军", "members": ["10.0.0.1"], "desc": "x"}],
        )
        data = web.api_formations()
        assert data["formations"][0]["name"] == "前军"

    def test_parse_targets_comma(self):
        assert web._parse_targets("target=10.0.0.1,10.0.0.2") == [
            "10.0.0.1",
            "10.0.0.2",
        ]

    def test_parse_targets_repeated(self):
        assert web._parse_targets("target=a&target=b") == ["a", "b"]

    def test_parse_targets_empty_defaults_all(self):
        assert web._parse_targets("") == ["all"]

    def test_api_run_empty_command(self, cfg_dir):
        with pytest.raises(ValueError):
            web.api_run({"targets": ["all"], "command": "  "})

    def test_api_aggregate_sums(self, cfg_dir, monkeypatch):
        """用假快照验证汇总累加逻辑(不真的 SSH)。"""
        from bazhentu import resources
        from bazhentu.resources import Snapshot

        snap = Snapshot(host="n1", ip="10.0.0.1", ok=True)
        snap.data = {
            "hostname": "n1",
            "os": "Linux test",
            "cpu": "CPU(s): 8\n",
            "uptime": "load average: 1.00, 0.50, 0.20\n",
            "memory": (
                "Mem: 16000 4000 10000 0 2000 11000\n"
            ),
            "disk": (
                "Filesystem Size Used Avail Use% Mounted on\n"
                "/dev/sda 100G 40G 60G 40% /\n"
            ),
        }
        monkeypatch.setattr(
            web.resources, "collect_snapshot", lambda h, **k: snap
        )
        data = web.api_aggregate("target=10.0.0.1")
        s = data["summary"]
        assert s["units"] == 1
        assert s["total_cores"] == 8
        assert s["total_memory_gb"] == round(16000 / 1024, 1)
        assert s["total_disk_gb"] == 100.0
        assert s["disk_used_gb"] == 40.0
        assert s["avg_load_1m"] == 1.0


class TestHttpRoutes:
    def test_index(self, server):
        status, body = _get(server + "/", as_json=False)
        assert status == 200
        assert "八阵图" in body

    def test_hosts_endpoint(self, server, cfg_dir):
        _write_config(cfg.config_path(), hosts=[{"ip": "10.0.0.1", "name": "n1"}])
        status, data = _get(server + "/api/hosts")
        assert status == 200
        assert data["hosts"][0]["ip"] == "10.0.0.1"

    def test_formations_endpoint(self, server, cfg_dir):
        _write_config(
            cfg.config_path(),
            formations=[{"name": "前军", "members": ["10.0.0.1"]}],
        )
        status, data = _get(server + "/api/formations")
        assert status == 200
        assert data["formations"][0]["name"] == "前军"

    def test_unknown_path_404(self, server):
        try:
            _get(server + "/nope")
            assert False, "应当 404"
        except urllib.error.HTTPError as exc:
            assert exc.code == 404

    def test_bad_target_400(self, server, cfg_dir):
        _write_config(cfg.config_path())
        try:
            _get(server + "/api/snapshot?target=not%20an%20ip%20!!")
            assert False, "应当 400"
        except urllib.error.HTTPError as exc:
            assert exc.code == 400

    def test_run_endpoint_rejects_empty(self, server, cfg_dir):
        _write_config(cfg.config_path())
        try:
            _post(server + "/api/run", {"targets": ["all"], "command": ""})
            assert False, "应当 400"
        except urllib.error.HTTPError as exc:
            assert exc.code == 400

    def test_run_endpoint_real(self, server, cfg_dir, monkeypatch):
        """用假的 dispatch 验证路由与序列化,不真的 SSH。"""
        from bazhentu import tasks
        from bazhentu.ssh import CommandResult
        from bazhentu.targets import Host

        _write_config(cfg.config_path(), hosts=[{"ip": "10.0.0.1", "name": "n1"}])

        def fake_dispatch(hosts, command, **kwargs):
            report = tasks.DispatchReport(command=command)
            report.results = [
                CommandResult(
                    host=h.display, ip=h.ip, command=command, exit_code=0,
                    stdout="ok\n",
                )
                for h in hosts
            ]
            return report

        monkeypatch.setattr(tasks, "dispatch_command", fake_dispatch)
        status, data = _post(
            server + "/api/run",
            {"targets": ["10.0.0.1"], "command": "uptime"},
        )
        assert status == 200
        assert data["results"][0]["ok"] is True
        assert data["results"][0]["stdout"] == "ok\n"