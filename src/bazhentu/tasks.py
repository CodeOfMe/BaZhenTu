"""任务分发:把命令或文件批量下发到多台主机。

- :func:`dispatch_command` 在多台主机并发执行同一条命令,汇总结果。
- :func:`dispatch_script` 把本地脚本经 stdin 送到每台主机执行(不落盘)。
- :func:`push_file` / :func:`pull_file` 基于 scp 做文件分发与回收。

所有函数返回按主机顺序排列的结果列表,单机失败不影响其他主机。
"""

from __future__ import annotations

import os
import shlex
import subprocess
import time
from dataclasses import dataclass, field

from .ssh import CommandResult, map_over_hosts, run_command
from .targets import Host


@dataclass
class DispatchReport:
    """一次批量分发任务的汇总。

    Attributes:
        command: 下发的命令(或脚本摘要)。
        results: 每台主机的执行结果(与主机顺序一致)。
    """

    command: str
    results: list[CommandResult] = field(default_factory=list)

    @property
    def total(self) -> int:
        return len(self.results)

    @property
    def succeeded(self) -> list[CommandResult]:
        return [r for r in self.results if r.ok]

    @property
    def failed(self) -> list[CommandResult]:
        return [r for r in self.results if not r.ok]


def dispatch_command(
    hosts: list[Host],
    command: str,
    *,
    timeout: float = 120.0,
    max_workers: int = 16,
    backend: str = "auto",
) -> DispatchReport:
    """在多台主机上并发执行同一条命令。

    Args:
        hosts: 目标主机列表。
        command: 命令字符串,远端 shell 解释。
        timeout: 每台主机的超时秒数。
        max_workers: 并发度。
        backend: SSH 后端,见 :func:`bazhentu.ssh.run_command`。
    """
    results = map_over_hosts(
        hosts,
        lambda h: run_command(h, command, timeout=timeout, backend=backend),
        max_workers=max_workers,
    )
    return DispatchReport(command=command, results=results)


def dispatch_script(
    hosts: list[Host],
    script: str,
    *,
    timeout: float = 300.0,
    max_workers: int = 16,
    backend: str = "auto",
) -> DispatchReport:
    """把本地脚本内容送到每台主机的 shell 执行(不写入远端磁盘)。"""
    return dispatch_command(
        hosts,
        f"sh -s\n{script}",
        timeout=timeout,
        max_workers=max_workers,
        backend=backend,
    )


def _scp_argv(host: Host, extra: list[str]) -> list[str]:
    """拼 scp 命令;目标地址(user@host)由调用方写在 extra 里。"""
    argv: list[str] = []
    if host.password:
        # scp 同样用 SSHPASS 环境变量(配合 sshpass -e)
        argv = ["sshpass", "-e"]
    argv += [
        "scp",
        "-P",
        str(host.port),
        "-o",
        "StrictHostKeyChecking=accept-new",
        "-o",
        "ConnectTimeout=10",
    ]
    if not host.password:
        argv += ["-o", "BatchMode=yes"]
    argv += extra
    return argv


def _scp_env(host: Host) -> dict | None:
    """scp 子进程环境:密码模式下注入 SSHPASS。"""
    if host.password:
        return {**os.environ, "SSHPASS": host.password}
    return None


def push_file(
    hosts: list[Host],
    local_path: str,
    remote_path: str,
    *,
    timeout: float = 120.0,
    backend: str = "auto",
) -> list[CommandResult]:
    """把本地文件分发(copy)到多台主机的同一路径。"""
    import os

    if not os.path.exists(local_path):
        raise FileNotFoundError(f"本地文件不存在: {local_path}")

    def worker(h: Host) -> CommandResult:
        start = time.monotonic()
        # scp 语法:scp [选项] 源... 目标;目标必须是 user@host:path
        dest_spec = f"{h.user}@{h.ip}:{remote_path}" if h.user else f"{h.ip}:{remote_path}"
        argv = _scp_argv(h, ["-r", local_path, dest_spec])
        try:
            proc = subprocess.run(
                argv, capture_output=True, text=True, timeout=timeout, env=_scp_env(h)
            )
        except subprocess.TimeoutExpired:
            return CommandResult(
                host=h.display, ip=h.ip, command=f"scp {local_path} -> {remote_path}",
                exit_code=None, error="超时", duration=time.monotonic() - start,
            )
        return CommandResult(
            host=h.display,
            ip=h.ip,
            command=f"scp {local_path} -> {remote_path}",
            exit_code=proc.returncode,
            stdout=proc.stdout,
            stderr=proc.stderr,
            duration=time.monotonic() - start,
            error=None if proc.returncode == 0 else proc.stderr.strip().splitlines()[-1],
        )

    return map_over_hosts(hosts, worker)


def pull_file(
    hosts: list[Host],
    remote_path: str,
    local_dir: str,
    *,
    timeout: float = 120.0,
) -> list[CommandResult]:
    """从多台主机回收同名文件到本地目录(以 ``ip_文件名`` 命名避免覆盖)。

    Args:
        hosts: 目标主机。
        remote_path: 远端文件路径。
        local_dir: 本地目录(自动创建)。
    """
    import os

    os.makedirs(local_dir, exist_ok=True)
    base = os.path.basename(remote_path)

    def worker(h: Host) -> CommandResult:
        start = time.monotonic()
        dest = os.path.join(local_dir, f"{h.ip.replace('.', '_')}_{base}")
        # scp 语法:scp [选项] 源... 目标;源必须是 user@host:path
        src_spec = f"{h.user}@{h.ip}:{remote_path}" if h.user else f"{h.ip}:{remote_path}"
        argv = _scp_argv(h, ["-r", src_spec, dest])
        try:
            proc = subprocess.run(
                argv, capture_output=True, text=True, timeout=timeout, env=_scp_env(h)
            )
        except subprocess.TimeoutExpired:
            return CommandResult(
                host=h.display, ip=h.ip, command=f"scp {remote_path} -> {dest}",
                exit_code=None, error="超时", duration=time.monotonic() - start,
            )
        return CommandResult(
            host=h.display,
            ip=h.ip,
            command=f"scp {remote_path} -> {dest}",
            exit_code=proc.returncode,
            stdout=proc.stdout,
            stderr=proc.stderr,
            duration=time.monotonic() - start,
            error=None if proc.returncode == 0 else proc.stderr.strip().splitlines()[-1],
        )

    return map_over_hosts(hosts, worker)