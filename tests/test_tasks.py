"""ssh/tasks 模块测试:并发调度、结果汇总、scp 参数(用假命令注入)。"""

import subprocess

import pytest

from bazhentu.ssh import CommandResult, map_over_hosts
from bazhentu.targets import Host


def _fake_result(host: Host, code: int = 0) -> CommandResult:
    return CommandResult(
        host=host.display, ip=host.ip, command="true", exit_code=code
    )


class TestMapOverHosts:
    def test_preserves_order(self):
        hosts = [Host(ip=f"10.0.0.{i}") for i in range(1, 11)]
        results = map_over_hosts(hosts, lambda h: h.ip)
        assert results == [h.ip for h in hosts]

    def test_concurrency_actually_parallel(self):
        import threading
        import time

        hosts = [Host(ip=f"10.0.0.{i}") for i in range(8)]
        barrier = threading.Barrier(8, timeout=5)

        def wait(h):
            barrier.wait()
            return h.ip

        results = map_over_hosts(hosts, wait, max_workers=8)
        assert len(results) == 8

    def test_batching_respects_max_workers(self):
        # max_workers=2 时 6 台主机应分 3 批,总耗时约为单批耗时
        import time

        hosts = [Host(ip=f"10.0.0.{i}") for i in range(6)]

        def slow(h):
            time.sleep(0.2)
            return h.ip

        start = time.monotonic()
        results = map_over_hosts(hosts, slow, max_workers=2)
        elapsed = time.monotonic() - start
        assert len(results) == 6
        assert elapsed < 1.0  # 3 批 x 0.2s = 0.6s 左右

    def test_exception_propagates(self):
        hosts = [Host(ip="10.0.0.1")]

        def boom(h):
            raise RuntimeError("失败")

        with pytest.raises(RuntimeError):
            map_over_hosts(hosts, boom)

    def test_empty(self):
        assert map_over_hosts([], lambda h: h) == []


class TestCommandResult:
    def test_ok_true(self):
        r = CommandResult(host="t", ip="1.2.3.4", command="x", exit_code=0)
        assert r.ok is True

    def test_ok_false_nonzero(self):
        r = CommandResult(host="t", ip="1.2.3.4", command="x", exit_code=1)
        assert r.ok is False

    def test_ok_false_none(self):
        r = CommandResult(host="t", ip="1.2.3.4", command="x", exit_code=None)
        assert r.ok is False


class TestDispatchCommand:
    def test_mixed_success_failure(self, monkeypatch):
        from bazhentu import tasks

        hosts = [Host(ip="10.0.0.1"), Host(ip="10.0.0.2"), Host(ip="10.0.0.3")]

        def fake_run(host, command, *, timeout=120.0, backend="auto"):
            code = 0 if host.ip != "10.0.0.2" else 1
            return _fake_result(host, code)

        monkeypatch.setattr(tasks, "run_command", fake_run)
        report = tasks.dispatch_command(hosts, "uptime")
        assert report.total == 3
        assert len(report.succeeded) == 2
        assert [r.ip for r in report.failed] == ["10.0.0.2"]

    def test_report_command_recorded(self, monkeypatch):
        from bazhentu import tasks

        monkeypatch.setattr(
            tasks,
            "run_command",
            lambda h, c, **k: _fake_result(h),
        )
        report = tasks.dispatch_command([Host(ip="10.0.0.1")], "whoami")
        assert report.command == "whoami"


class TestScpArgv:
    def test_with_user_and_password(self):
        from bazhentu.tasks import _scp_argv

        h = Host(ip="10.0.0.1", user="hadoop", password="hadoop")
        argv = _scp_argv(h, ["-r", "a.txt", "hadoop@10.0.0.1:/tmp/"])
        assert argv[0] == "sshpass"
        assert argv[1] == "-e"
        assert "-P" in argv
        assert argv[-1] == "hadoop@10.0.0.1:/tmp/"
        assert "a.txt" in argv

    def test_without_user(self):
        from bazhentu.tasks import _scp_argv

        h = Host(ip="10.0.0.1")
        argv = _scp_argv(h, ["-r", "a.txt", "10.0.0.1:/tmp/"])
        assert "sshpass" not in argv
        assert argv[-1] == "10.0.0.1:/tmp/"
        # BatchMode=yes 必须成对出现
        i = argv.index("BatchMode=yes")
        assert argv[i - 1] == "-o"

    def test_password_disables_batchmode(self):
        from bazhentu.tasks import _scp_argv

        h = Host(ip="10.0.0.1", password="x")
        argv = _scp_argv(h, ["-r", "a", "10.0.0.1:/tmp/"])
        # 密码模式下不应带 BatchMode=yes
        assert "BatchMode=yes" not in argv