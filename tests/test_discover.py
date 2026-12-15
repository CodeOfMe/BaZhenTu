"""discover 模块测试:banner 读取、网段扫描、登录验证、导入。"""

import socket
import threading

import pytest

from bazhentu import config as cfg, discover
from bazhentu.discover import DiscoveredHost, ssh_banner


class TestSshBanner:
    def test_reads_banner(self):
        server = socket.socket()
        server.bind(("127.0.0.1", 0))
        server.listen(1)
        port = server.getsockname()[1]

        def accept():
            conn, _ = server.accept()
            conn.sendall(b"SSH-2.0-OpenSSH_9.6\r\n")
            conn.close()

        t = threading.Thread(target=accept, daemon=True)
        t.start()
        banner = ssh_banner("127.0.0.1", port, timeout=3)
        t.join(timeout=5)
        server.close()
        assert banner is not None
        assert banner.startswith("SSH-2.0-OpenSSH")

    def test_non_ssh_service_returns_none(self):
        server = socket.socket()
        server.bind(("127.0.0.1", 0))
        server.listen(1)
        port = server.getsockname()[1]

        def accept():
            conn, _ = server.accept()
            conn.sendall(b"HTTP/1.1 200 OK\r\n")
            conn.close()

        t = threading.Thread(target=accept, daemon=True)
        t.start()
        assert ssh_banner("127.0.0.1", port, timeout=3) is None
        t.join(timeout=5)
        server.close()

    def test_closed_port_returns_none(self):
        # 随便挑一个几乎不可能开放的端口
        assert ssh_banner("127.0.0.1", 1, timeout=1) is None


class TestDiscoveredHost:
    def test_is_ssh_true(self):
        d = DiscoveredHost(ip="10.0.0.1", banner="SSH-2.0-OpenSSH_9.6")
        assert d.is_ssh is True

    def test_is_ssh_false(self):
        d = DiscoveredHost(ip="10.0.0.1", banner=None)
        assert d.is_ssh is False

    def test_login_ok_default_none(self):
        d = DiscoveredHost(ip="10.0.0.1")
        assert d.login_ok is None


class TestScanNetwork:
    def test_rejects_all(self):
        with pytest.raises(ValueError):
            discover.scan_network("all")

    def test_finds_real_ssh_on_loopback(self):
        # 起一个假 SSH 服务,扫描 127.0.0.0/30 应该能找到 127.0.0.1
        server = socket.socket()
        server.bind(("127.0.0.1", 0))
        server.listen(5)
        port = server.getsockname()[1]

        def accept_loop():
            while True:
                try:
                    conn, _ = server.accept()
                except OSError:
                    return
                conn.sendall(b"SSH-2.0-Fake\r\n")
                conn.close()

        t = threading.Thread(target=accept_loop, daemon=True)
        t.start()
        try:
            found = discover.scan_network("127.0.0.1/32", port=port, timeout=2)
            assert len(found) == 1
            assert found[0].ip == "127.0.0.1"
            assert found[0].is_ssh
        finally:
            server.close()
            t.join(timeout=2)


class TestDiscoverAndImport:
    def test_import_verifies_and_saves(self, tmp_path, monkeypatch):
        monkeypatch.setenv("BZT_CONFIG_DIR", str(tmp_path))
        # 假扫描:返回两台
        fake = [
            DiscoveredHost(ip="10.0.0.1", banner="SSH-2.0-Fake"),
            DiscoveredHost(ip="10.0.0.2", banner="SSH-2.0-Fake"),
        ]
        monkeypatch.setattr(discover, "scan_network", lambda cidr, **k: fake)
        # 假验证:10.0.0.1 通过,10.0.0.2 失败
        monkeypatch.setattr(
            discover, "verify_login", lambda d, **k: d.ip == "10.0.0.1"
        )
        imported = discover.discover_and_import(
            "10.0.0.0/30", user="hadoop", password="hadoop"
        )
        assert [h.ip for h in imported] == ["10.0.0.1"]
        hosts = cfg.load_hosts()
        assert len(hosts) == 1
        assert hosts[0].name == "node1"
        assert hosts[0].user == "hadoop"

    def test_skip_existing(self, tmp_path, monkeypatch):
        monkeypatch.setenv("BZT_CONFIG_DIR", str(tmp_path))
        cfg.add_host("10.0.0.1", name="already", user="root")
        fake = [DiscoveredHost(ip="10.0.0.1", banner="SSH-2.0-Fake")]
        monkeypatch.setattr(discover, "scan_network", lambda cidr, **k: fake)
        called = []
        monkeypatch.setattr(
            discover,
            "verify_login",
            lambda d, **k: called.append(d.ip) or True,
        )
        imported = discover.discover_and_import("10.0.0.0/30", user="hadoop")
        assert imported == []
        assert called == []  # 已登记的不验证
        assert cfg.load_hosts()[0].name == "already"  # 不覆盖

    def test_tag_applied(self, tmp_path, monkeypatch):
        monkeypatch.setenv("BZT_CONFIG_DIR", str(tmp_path))
        fake = [DiscoveredHost(ip="10.0.0.5", banner="SSH-2.0-Fake")]
        monkeypatch.setattr(discover, "scan_network", lambda cidr, **k: fake)
        monkeypatch.setattr(discover, "verify_login", lambda d, **k: True)
        imported = discover.discover_and_import(
            "10.0.0.0/30", user="hadoop", tag="gpu"
        )
        assert imported[0].tags == ["gpu"]

    def test_try_passwords_first_success_wins(self, tmp_path, monkeypatch):
        # 多候选密码:第一个失败、第二个成功,导入的密码应为成功的那个
        monkeypatch.setenv("BZT_CONFIG_DIR", str(tmp_path))
        fake = [DiscoveredHost(ip="10.0.0.9", banner="SSH-2.0-Fake")]
        monkeypatch.setattr(discover, "scan_network", lambda cidr, **k: fake)
        tried: list[str | None] = []

        def fake_verify(d, *, user, password=None, **k):
            tried.append(password)
            return password == "second"

        monkeypatch.setattr(discover, "verify_login", fake_verify)
        imported = discover.discover_and_import(
            "10.0.0.0/30",
            user="hadoop",
            password="first",
            try_passwords=["second"],
        )
        assert [h.ip for h in imported] == ["10.0.0.9"]
        assert tried == ["first", "second"]  # 按顺序尝试,命中即停
        hosts = cfg.load_hosts()
        assert hosts[0].password == "second"

    def test_falls_back_to_keyless(self, tmp_path, monkeypatch):
        # 所有候选密码都失败时,回退试一次免密登录
        monkeypatch.setenv("BZT_CONFIG_DIR", str(tmp_path))
        fake = [DiscoveredHost(ip="10.0.0.7", banner="SSH-2.0-Fake")]
        monkeypatch.setattr(discover, "scan_network", lambda cidr, **k: fake)
        tried: list[str | None] = []

        def fake_verify(d, *, user, password=None, **k):
            tried.append(password)
            return password is None  # 只有免密能过

        monkeypatch.setattr(discover, "verify_login", fake_verify)
        imported = discover.discover_and_import(
            "10.0.0.0/30", user="hadoop", try_passwords=["bad1", "bad2"]
        )
        assert [h.ip for h in imported] == ["10.0.0.7"]
        assert tried == ["bad1", "bad2", None]  # 候选失败后回退免密
        hosts = cfg.load_hosts()
        assert hosts[0].password is None

    def test_all_fail_skips_host(self, tmp_path, monkeypatch):
        # 候选密码与免密都失败:不导入
        monkeypatch.setenv("BZT_CONFIG_DIR", str(tmp_path))
        fake = [DiscoveredHost(ip="10.0.0.8", banner="SSH-2.0-Fake")]
        monkeypatch.setattr(discover, "scan_network", lambda cidr, **k: fake)
        monkeypatch.setattr(discover, "verify_login", lambda d, **k: False)
        imported = discover.discover_and_import(
            "10.0.0.0/30", user="hadoop", try_passwords=["bad"]
        )
        assert imported == []
        assert cfg.load_hosts() == []


class TestDefaultName:
    def test_numeric_ip(self):
        assert discover._default_name("192.168.81.42") == "node42"

    def test_non_ip_falls_back(self):
        assert discover._default_name("myhost.local") == "myhost.local"