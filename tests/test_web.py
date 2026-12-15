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

class TestHostUpdate:
    """主机更新/刷新/定时自动更新的 API 测试(不真的 SSH)。"""

    def _fake_ok(self, monkeypatch):
        from bazhentu import ssh
        from bazhentu.ssh import CommandResult

        def fake_run(host, command, **kwargs):
            return CommandResult(
                host=host.display, ip=host.ip, command=command, exit_code=0,
                stdout="ok\n",
            )

        monkeypatch.setattr(ssh, "run_command", fake_run)

    def test_update_missing_ip(self, cfg_dir):
        with pytest.raises(ValueError):
            web.api_host_update({})

    def test_update_unknown_host(self, cfg_dir):
        _write_config(cfg.config_path(), hosts=[])
        with pytest.raises(ValueError):
            web.api_host_update({"ip": "10.9.9.9"})

    def test_update_preserves_fields(self, cfg_dir, monkeypatch):
        """只改端口,其余字段保持原值;验证登录成功。"""
        _write_config(
            cfg.config_path(),
            hosts=[{"name": "n1", "ip": "10.0.0.1", "user": "hadoop",
                    "password": "secret", "port": 22, "tags": ["lan"]}],
        )
        self._fake_ok(monkeypatch)
        result = web.api_host_update({"ip": "10.0.0.1", "port": 2222})
        assert result["ok"] is True
        saved = next(h for h in cfg.load_hosts() if h.ip == "10.0.0.1")
        assert saved.port == 2222
        assert saved.user == "hadoop"
        assert saved.password == "secret"
        assert saved.tags == ["lan"]

    def test_update_clear_password(self, cfg_dir, monkeypatch):
        """password 传空字符串表示清除密码(改用密钥)。"""
        _write_config(
            cfg.config_path(),
            hosts=[{"name": "n1", "ip": "10.0.0.1", "user": "hadoop",
                    "password": "secret", "port": 22}],
        )
        self._fake_ok(monkeypatch)
        web.api_host_update({"ip": "10.0.0.1", "password": ""})
        saved = next(h for h in cfg.load_hosts() if h.ip == "10.0.0.1")
        assert saved.password is None

    def test_update_reports_failure(self, cfg_dir, monkeypatch):
        """登录验证失败时返回 ok=False 与错误信息。"""
        from bazhentu import ssh
        from bazhentu.ssh import CommandResult

        _write_config(
            cfg.config_path(),
            hosts=[{"name": "n1", "ip": "10.0.0.1", "user": "hadoop"}],
        )

        def fake_fail(host, command, **kwargs):
            return CommandResult(
                host=host.display, ip=host.ip, command=command,
                exit_code=None, error="连接失败",
            )

        monkeypatch.setattr(ssh, "run_command", fake_fail)
        result = web.api_host_update({"ip": "10.0.0.1"})
        assert result["ok"] is False
        assert "连接失败" in result["message"]

    def test_refresh_counts_reachable(self, cfg_dir, monkeypatch):
        """刷新全部连接:统计可达/不可达。"""
        from bazhentu import ssh

        _write_config(
            cfg.config_path(),
            hosts=[
                {"name": "a", "ip": "10.0.0.1"},
                {"name": "b", "ip": "10.0.0.2"},
                {"name": "c", "ip": "10.0.0.3"},
            ],
        )
        reachable = {"10.0.0.1", "10.0.0.3"}
        monkeypatch.setattr(
            ssh, "check_reachable", lambda h, **k: h.ip in reachable
        )
        data = web.api_hosts_refresh()
        assert len(data["results"]) == 3
        ok = sum(1 for r in data["results"] if r["reachable"])
        assert ok == 2

    def test_refresh_config_toggle(self, cfg_dir):
        """定时开关:开启后线程启动,关闭后停止。"""
        web._refresh_state["enabled"] = False
        web._refresh_state["thread"] = None
        try:
            r = web.api_refresh_config({"enabled": True, "interval": 30})
            assert r["enabled"] is True
            assert r["interval"] == 30
            assert web._refresh_state["thread"] is not None
            r = web.api_refresh_config({"enabled": False})
            assert r["enabled"] is False
            assert web._refresh_state["thread"] is None
        finally:
            web._refresh_state["enabled"] = False
            web._refresh_state["thread"] = None


class TestHostUpdateRoutes:
    """通过真实 HTTP 路由验证主机更新/刷新/定时端点。"""

    def test_update_endpoint(self, server, cfg_dir, monkeypatch):
        from bazhentu import ssh
        from bazhentu.ssh import CommandResult

        _write_config(
            cfg.config_path(),
            hosts=[{"name": "n1", "ip": "10.0.0.1", "user": "hadoop"}],
        )
        monkeypatch.setattr(
            ssh, "run_command",
            lambda h, c, **k: CommandResult(
                host=h.display, ip=h.ip, command=c, exit_code=0, stdout="ok\n"
            ),
        )
        status, data = _post(
            server + "/api/hosts/update", {"ip": "10.0.0.1", "port": 2222}
        )
        assert status == 200
        assert data["ok"] is True

    def test_update_endpoint_bad_ip_400(self, server, cfg_dir):
        _write_config(cfg.config_path(), hosts=[])
        req = urllib.request.Request(
            server + "/api/hosts/update",
            data=json.dumps({"ip": "10.9.9.9"}).encode("utf-8"),
            headers={"Content-Type": "application/json"},
            method="POST",
        )
        try:
            urllib.request.urlopen(req, timeout=10)
            assert False, "应返回 400"
        except urllib.error.HTTPError as e:
            assert e.code == 400

    def test_refresh_endpoint(self, server, cfg_dir, monkeypatch):
        from bazhentu import ssh

        _write_config(
            cfg.config_path(),
            hosts=[{"name": "a", "ip": "10.0.0.1"}],
        )
        monkeypatch.setattr(ssh, "check_reachable", lambda h, **k: True)
        status, data = _post(server + "/api/hosts/refresh", {})
        assert status == 200
        assert data["results"][0]["reachable"] is True

    def test_refresh_config_endpoint(self, server, cfg_dir):
        web._refresh_state["enabled"] = False
        web._refresh_state["thread"] = None
        try:
            status, data = _post(
                server + "/api/refresh/config", {"enabled": True, "interval": 30}
            )
            assert status == 200
            assert data["enabled"] is True
        finally:
            web._refresh_state["enabled"] = False
            web._refresh_state["thread"] = None

    def test_unknown_post_path_404(self, server):
        req = urllib.request.Request(
            server + "/api/nope",
            data=b"{}",
            headers={"Content-Type": "application/json"},
            method="POST",
        )
        try:
            urllib.request.urlopen(req, timeout=10)
            assert False, "应返回 404"
        except urllib.error.HTTPError as e:
            assert e.code == 404
