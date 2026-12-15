"""ssh 模块测试:错误判定、host key 修复、重试逻辑(不真的 SSH)。"""

import pytest

from bazhentu import ssh
from bazhentu.ssh import CommandResult
from bazhentu.targets import Host


class TestExplain:
    """_explain 把常见 ssh 报错翻译成中文提示。"""

    def test_permission_denied(self):
        assert "认证失败" in ssh._explain("Permission denied (publickey)", 255)

    def test_connection_refused(self):
        assert "连接被拒绝" in ssh._explain("Connection refused", 255)

    def test_kex_exchange_identification(self):
        """版本交换阶段被切断:提示检查网络路径(代理/VPN/防火墙)。"""
        msg = ssh._explain(
            "kex_exchange_identification: Connection closed by remote host\n"
            "Connection closed by 10.0.0.1 port 22",
            255,
        )
        assert "握手失败" in msg
        assert "网络路径" in msg

    def test_connection_closed(self):
        assert "连接被关闭" in ssh._explain("Connection closed by remote host", 255)

    def test_timeout(self):
        assert "连接超时" in ssh._explain("Connection timed out", 255)

    def test_resolve(self):
        assert "无法解析" in ssh._explain("Name or service not known", 255)

    def test_non_255_passthrough(self):
        """非 255 退出码(命令本身失败)不翻译,返回 None。"""
        assert ssh._explain("some error", 1) is None

    def test_empty_stderr_255(self):
        """255 且 stderr 为空:给出兜底提示。"""
        assert "连接失败" in ssh._explain("", 255)


class TestHostKeyChange:
    def test_detects_host_key_verification_failed(self):
        assert ssh._is_host_key_change("Host key verification failed.") is True

    def test_detects_remote_identification(self):
        assert ssh._is_host_key_change(
            "WARNING: REMOTE HOST IDENTIFICATION HAS CHANGED!"
        ) is True

    def test_not_host_key_change(self):
        assert ssh._is_host_key_change("Permission denied") is False
        assert ssh._is_host_key_change(None) is False
        assert ssh._is_host_key_change("") is False


class TestIsRetryable:
    @pytest.mark.parametrize(
        "err",
        [
            "认证失败(密码或密钥不正确)",
            "连接被关闭(主机可能宕机或 sshd 未就绪)",
            "连接超时",
            "Connection closed by remote host",
            "Connection timed out",
            "timed out",
        ],
    )
    def test_retryable(self, err):
        assert ssh._is_retryable(err) is True

    @pytest.mark.parametrize("err", [None, "", "某个业务错误", "exit status 1"])
    def test_not_retryable(self, err):
        assert ssh._is_retryable(err) is False


class TestRunViaSshRetry:
    """_run_via_ssh 的重试与 host key 修复(用假 _run_via_ssh_once)。"""

    def _host(self):
        return Host(ip="10.0.0.1", name="n1", user="hadoop")

    def test_host_key_change_triggers_removal(self, monkeypatch):
        calls = {"n": 0}
        removed = []

        def fake_once(host, command, timeout):
            calls["n"] += 1
            if calls["n"] == 1:
                return CommandResult(
                    host=host.display, ip=host.ip, command=command,
                    exit_code=255, error="Host key verification failed.",
                )
            return CommandResult(
                host=host.display, ip=host.ip, command=command, exit_code=0,
                stdout="ok\n",
            )

        monkeypatch.setattr(ssh, "_run_via_ssh_once", fake_once)
        monkeypatch.setattr(
            ssh, "_remove_known_host", lambda ip, port: removed.append((ip, port))
        )
        result = ssh._run_via_ssh(self._host(), "true", 10)
        assert result.ok is True
        assert removed == [("10.0.0.1", 22)]
        assert calls["n"] == 2  # 首次失败 + 清除后重试一次

    def test_retryable_error_retries(self, monkeypatch):
        calls = {"n": 0}
        sleeps = []

        def fake_once(host, command, timeout):
            calls["n"] += 1
            if calls["n"] < 3:
                return CommandResult(
                    host=host.display, ip=host.ip, command=command,
                    exit_code=255, error="连接被关闭(主机可能宕机或 sshd 未就绪)",
                )
            return CommandResult(
                host=host.display, ip=host.ip, command=command, exit_code=0,
                stdout="ok\n",
            )

        monkeypatch.setattr(ssh, "_run_via_ssh_once", fake_once)
        monkeypatch.setattr(ssh.time, "sleep", lambda s: sleeps.append(s))
        result = ssh._run_via_ssh(self._host(), "true", 10)
        assert result.ok is True
        assert calls["n"] == 3
        assert len(sleeps) == 2  # 重试两次,退避递增

    def test_non_retryable_error_not_retried(self, monkeypatch):
        calls = {"n": 0}

        def fake_once(host, command, timeout):
            calls["n"] += 1
            return CommandResult(
                host=host.display, ip=host.ip, command=command,
                exit_code=1, stdout="",  # 命令本身失败,不重试
            )

        monkeypatch.setattr(ssh, "_run_via_ssh_once", fake_once)
        result = ssh._run_via_ssh(self._host(), "false", 10)
        assert result.ok is False
        assert calls["n"] == 1
