"""SSH 连接层。

默认使用系统 ``ssh``(以及密码登录时的 ``sshpass``);若安装了
``paramiko`` 且系统 ssh 不可用,自动回退到 paramiko。命令一律以非交互
方式执行:``BatchMode`` 优先,密码模式关闭 tty 探测。
"""

from __future__ import annotations

import os
import shutil
import subprocess
import threading
import time
from dataclasses import dataclass

from .targets import Host


@dataclass
class CommandResult:
    """一条命令在一台主机上的执行结果。

    Attributes:
        host: 主机展示名。
        ip: 主机地址。
        command: 执行的命令。
        exit_code: 退出码;``None`` 表示连接/执行失败(如超时、认证失败)。
        stdout: 标准输出。
        stderr: 标准错误。
        duration: 耗时(秒)。
        error: 失败原因(exit_code 为 None 时有值)。
        backend: 实际使用的后端(``ssh`` 或 ``paramiko``)。
    """

    host: str
    ip: str
    command: str
    exit_code: int | None
    stdout: str = ""
    stderr: str = ""
    duration: float = 0.0
    error: str | None = None
    backend: str = "ssh"

    @property
    def ok(self) -> bool:
        """命令是否成功执行(退出码为 0)。"""
        return self.exit_code == 0


def _have_paramiko():
    try:
        import paramiko  # noqa: F401

        return True
    except ImportError:
        return False


def _ssh_base_args(host: Host, *, password_mode: bool) -> list[str]:
    args = [
        "ssh",
        "-p",
        str(host.port),
        "-o",
        "StrictHostKeyChecking=accept-new",
        "-o",
        "ConnectTimeout=10",
        "-o",
        "LogLevel=FATAL",
    ]
    # 密码模式由 sshpass 接管认证,BatchMode=yes 会禁止一切交互,
    # 两者同时使用会让 sshpass 喂不进密码,因此密码模式不加 BatchMode。
    if not password_mode:
        args += ["-o", "BatchMode=yes"]
    user = host.user
    dest = host.ip if user is None else f"{user}@{host.ip}"
    return args + [dest]


def _run_via_ssh(
    host: Host, command: str, timeout: float, *, _retries: int = 3
) -> CommandResult:
    """通过系统 ssh 执行命令。

    认证/连接类失败(常见于密码登录与 sshd 的瞬时抖动、限流)自动重试
    ``_retries`` 次,退避间隔递增;远端命令本身返回非零不重试。

    主机密钥变更(重装系统/IP 复用后常见)会自动清除 known_hosts
    里的旧条目并重试一次,不需要用户手动 ssh-keygen -R。
    """
    result = _run_via_ssh_once(host, command, timeout)
    # 主机密钥变更:清掉旧密钥再试一次(只重试一次,避免循环)
    if result.exit_code == 255 and _is_host_key_change(result.error):
        _remove_known_host(host.ip, host.port)
        return _run_via_ssh_once(host, command, timeout)
    if _retries > 0 and result.exit_code == 255 and _is_retryable(result.error):
        # 退避间隔递增:0.5s, 1s, 1.5s…给限流中的 sshd 恢复时间
        time.sleep(0.5 * (4 - _retries))
        return _run_via_ssh(host, command, timeout, _retries=_retries - 1)
    return result


def _is_host_key_change(error: str | None) -> bool:
    """错误是否属于“主机密钥变更”(需要清除旧 known_hosts 条目)。"""
    if not error:
        return False
    return "Host key verification failed" in error or "REMOTE HOST IDENTIFICATION" in error


def _remove_known_host(ip: str, port: int) -> None:
    """从 known_hosts 清除指定主机的旧密钥(用 ssh-keygen -R)。"""
    target = f"[{ip}]:{port}" if port != 22 else ip
    try:
        subprocess.run(
            ["ssh-keygen", "-R", target],
            capture_output=True,
            timeout=10,
        )
    except (OSError, subprocess.TimeoutExpired):
        pass


def _is_retryable(error: str | None) -> bool:
    """判断错误是否属于可重试的连接/认证抖动。"""
    if not error:
        return False
    retryable = (
        "认证失败",
        "连接被关闭",
        "连接超时",
        "Connection",
        "timed out",
    )
    return any(k in error for k in retryable)


def _run_via_ssh_once(host: Host, command: str, timeout: float) -> CommandResult:
    start = time.monotonic()
    use_pass = bool(host.password)
    argv: list[str] = []
    env = dict(os.environ)
    if use_pass:
        if shutil.which("sshpass"):
            # 用 SSHPASS 环境变量传密码,避免命令行泄露,也避开
            # 个别 sshpass 版本对 -p 的处理差异
            env["SSHPASS"] = host.password
            argv = ["sshpass", "-e"]
        else:
            argv = []  # 无 sshpass 时退回 BatchMode 下必然失败
    argv += _ssh_base_args(host, password_mode=use_pass)
    argv += [command]

    try:
        proc = subprocess.run(
            argv,
            capture_output=True,
            text=True,
            timeout=timeout,
            env=env if use_pass else None,
        )
    except subprocess.TimeoutExpired:
        return CommandResult(
            host=host.display,
            ip=host.ip,
            command=command,
            exit_code=None,
            duration=time.monotonic() - start,
            error=f"超时({timeout:g}s)",
            backend="ssh",
        )
    except OSError as exc:
        return CommandResult(
            host=host.display,
            ip=host.ip,
            command=command,
            exit_code=None,
            duration=time.monotonic() - start,
            error=f"无法启动 ssh: {exc}",
            backend="ssh",
        )

    return CommandResult(
        host=host.display,
        ip=host.ip,
        command=command,
        exit_code=proc.returncode,
        stdout=proc.stdout,
        stderr=proc.stderr,
        duration=time.monotonic() - start,
        error=None if proc.returncode == 0 else _explain(proc.stderr, proc.returncode),
        backend="ssh",
    )


def _explain(stderr: str, code: int | None) -> str | None:
    """把常见 ssh 报错翻译成简短中文提示。"""
    s = stderr or ""
    if "Permission denied" in s:
        return "认证失败(密码或密钥不正确)"
    if "Connection refused" in s:
        return "连接被拒绝(SSH 端口未开放?)"
    # kex_exchange_identification 要放在 Connection closed 之前:
    # 这类错误多为中间层(代理/VPN/防火墙)在版本交换阶段切断连接,
    # 提示用户检查网络路径,而不是笼统地说“主机宕机”。
    if "kex_exchange_identification" in s:
        return "握手失败(连接在版本交换阶段被切断,常见于代理/VPN/防火墙干扰,请检查网络路径)"
    if "Connection closed" in s or "Connection reset" in s:
        return "连接被关闭(主机可能宕机或 sshd 未就绪)"
    if "timed out" in s.lower() or "timeout" in s.lower():
        return "连接超时"
    if "Name or service not known" in s or "Could not resolve" in s:
        return "无法解析主机名"
    if code not in (0, 255):
        return None
    return s.strip().splitlines()[-1] if s.strip() else "连接失败(主机不可达或 sshd 未响应)"


def _run_via_paramiko(host: Host, command: str, timeout: float) -> CommandResult:
    """通过 paramiko 执行命令(备用后端)。"""
    import paramiko

    start = time.monotonic()
    client = paramiko.SSHClient()
    client.load_system_host_keys()
    client.set_missing_host_key_policy(paramiko.AutoAddPolicy())
    try:
        client.connect(
            hostname=host.ip,
            port=host.port,
            username=host.user,
            password=host.password,
            timeout=min(timeout, 15),
            allow_agent=True,
            look_for_keys=True,
        )
        stdin, stdout, stderr = client.exec_command(command, timeout=timeout)
        out = stdout.read().decode("utf-8", "replace")
        err = stderr.read().decode("utf-8", "replace")
        code = stdout.channel.recv_exit_status()
        error = None if code == 0 else _explain(err, code)
        return CommandResult(
            host=host.display,
            ip=host.ip,
            command=command,
            exit_code=code,
            stdout=out,
            stderr=err,
            duration=time.monotonic() - start,
            error=error,
            backend="paramiko",
        )
    except Exception as exc:  # paramiko 抛出的异常种类很多,统一兜底
        return CommandResult(
            host=host.display,
            ip=host.ip,
            command=command,
            exit_code=None,
            duration=time.monotonic() - start,
            error=str(exc),
            backend="paramiko",
        )
    finally:
        client.close()


def run_command(
    host: Host,
    command: str,
    *,
    timeout: float = 120.0,
    backend: str = "auto",
) -> CommandResult:
    """在一台主机上执行一条命令。

    Args:
        host: 目标主机。
        command: 要执行的命令(远端 shell 解释,建议远端保持 POSIX sh)。
        timeout: 单条命令超时秒数。
        backend: ``auto``(系统 ssh 优先,必要时回退 paramiko)、
            ``ssh`` 或 ``paramiko``。
    """
    if backend == "paramiko":
        if not _have_paramiko():
            raise RuntimeError("未安装 paramiko:pip install 'bazhentu[ssh]'")
        return _run_via_paramiko(host, command, timeout)
    if backend == "ssh":
        return _run_via_ssh(host, command, timeout)
    # auto:系统有 ssh 就用它,否则尝试 paramiko
    if shutil.which("ssh"):
        return _run_via_ssh(host, command, timeout)
    if _have_paramiko():
        return _run_via_paramiko(host, command, timeout)
    raise RuntimeError("系统中没有 ssh,且未安装 paramiko:pip install 'bazhentu[ssh]'")


def check_reachable(host: Host, *, timeout: float = 5.0) -> bool:
    """探测主机 SSH 是否可达(不执行实际命令)。

    用 TCP 连接判断,速度快,适合网段扫描;能连上不等于能登录。
    """
    import socket

    try:
        with socket.create_connection((host.ip, host.port), timeout=timeout):
            return True
    except OSError:
        return False


def map_over_hosts(
    hosts: list[Host],
    func,
    *,
    max_workers: int = 16,
) -> list:
    """对每台主机并发执行 ``func(host)``,按 hosts 顺序返回结果。

    ``func`` 内部不应抛异常;若抛出,异常信息会记录在返回结果的
    ``error`` 语义中(由调用方决定),这里直接向上冒泡会中断整批,
    因此约定 ``func`` 自行捕获。
    """
    results: list = [None] * len(hosts)
    errors: dict[int, Exception] = {}

    def worker(idx: int, h: Host) -> None:
        try:
            results[idx] = func(h)
        except Exception as exc:  # 记录后继续,不让单台失败拖垮整批
            errors[idx] = exc

    threads = [
        threading.Thread(target=worker, args=(i, h), daemon=True)
        for i, h in enumerate(hosts)
    ]
    # 简单的分批调度,避免一次创建过多线程
    for i in range(0, len(threads), max_workers):
        batch = threads[i : i + max_workers]
        for t in batch:
            t.start()
        for t in batch:
            t.join()
    if errors:
        first_idx = min(errors)
        raise errors[first_idx]
    return results