"""主机发现:扫描网段、读取 SSH banner、验证登录并导入配置。

与 :func:`bazhentu.ssh.check_reachable` 的纯 TCP 探测不同,这里的
:func:`ssh_banner` 会真正读取服务端的 SSH 版本标识,能识别出"端口
开放但不是 SSH 服务"的情况(VPN/网关常对全部地址假应答),避免误报。

典型流程::

    bzt discover 192.168.81.0/24            # 只扫描,列出真实 SSH 主机
    bzt discover 192.168.81.0/24 --import  # 扫描并导入配置
"""

from __future__ import annotations

import socket
from dataclasses import dataclass
from concurrent.futures import ThreadPoolExecutor

from . import config as cfg
from .targets import Host, expand_target

_BANNER_TIMEOUT = 3.0


@dataclass
class DiscoveredHost:
    """一台被发现的主机。

    Attributes:
        ip: 主机地址。
        port: SSH 端口。
        banner: SSH 版本标识(如 ``SSH-2.0-OpenSSH_9.6``);非 SSH
            服务为 ``None``。
        login_ok: 用给定凭据登录验证是否通过;``None`` 表示未验证。
    """

    ip: str
    port: int = 22
    banner: str | None = None
    login_ok: bool | None = None

    @property
    def is_ssh(self) -> bool:
        """是否真的是 SSH 服务(banner 以 SSH- 开头)。"""
        return bool(self.banner and self.banner.startswith("SSH-"))


def ssh_banner(ip: str, port: int = 22, timeout: float = _BANNER_TIMEOUT) -> str | None:
    """连接并读取 SSH 版本标识,连不上或非 SSH 服务返回 ``None``。"""
    try:
        with socket.create_connection((ip, port), timeout=timeout) as sock:
            sock.settimeout(timeout)
            data = sock.recv(64)
    except OSError:
        return None
    if not data.startswith(b"SSH-"):
        return None
    return data.decode("utf-8", "replace").strip()


def scan_network(
    cidr: str,
    *,
    port: int = 22,
    workers: int = 64,
    timeout: float = _BANNER_TIMEOUT,
) -> list[DiscoveredHost]:
    """扫描网段,返回所有读到 SSH banner 的主机(按 IP 排序)。"""
    addrs = expand_target(cidr)
    if addrs == ["all"]:
        raise ValueError("discover 需要网段,如 192.168.81.0/24")
    found: list[DiscoveredHost] = []
    with ThreadPoolExecutor(max_workers=workers) as pool:
        results = pool.map(
            lambda ip: (ip, ssh_banner(ip, port, timeout)), addrs
        )
        for ip, banner in results:
            if banner is not None:
                found.append(DiscoveredHost(ip=ip, port=port, banner=banner))
    found.sort(key=lambda d: _ip_key(d.ip))
    return found


def _ip_key(ip: str) -> tuple:
    """按数字段排序 IP,避免字符串排序把 .10 排在 .2 前面。"""
    try:
        return tuple(int(x) for x in ip.split("."))
    except ValueError:
        return (999999,)


def verify_login(
    host: DiscoveredHost,
    *,
    user: str,
    password: str | None = None,
    timeout: float = 10.0,
) -> bool:
    """用给定凭据尝试验证登录(执行 ``true``)。"""
    from .ssh import run_command

    h = Host(ip=host.ip, port=host.port, user=user, password=password)
    result = run_command(h, "true", timeout=timeout, backend="auto")
    host.login_ok = result.ok
    return result.ok


def discover_and_import(
    cidr: str,
    *,
    user: str,
    password: str | None = None,
    try_passwords: list[str] | None = None,
    port: int = 22,
    tag: str | None = None,
    skip_existing: bool = True,
    on_note=lambda msg: None,
) -> list[Host]:
    """扫描网段、验证登录,把通过的主机导入配置,返回导入的主机列表。

    Args:
        cidr: 网段写法。
        user/password: 用于验证登录的凭据。
        try_passwords: 候选密码列表;给定后逐个尝试,首个成功的生效。
            与 ``password`` 合并去重(顺序:password 在前)。
        tag: 给导入的主机打的标签(便于以后按标签筛选)。
        skip_existing: 已登记的主机是否跳过(默认跳过,不覆盖)。
    """
    discovered = scan_network(cidr, port=port)
    on_note(f"发现 {len(discovered)} 台 SSH 主机,开始验证登录 …")
    candidates: list[str] = []
    for pw in [password, *(try_passwords or [])]:
        if pw is not None and pw not in candidates:
            candidates.append(pw)
    imported: list[Host] = []
    for d in discovered:
        if skip_existing and any(h.ip == d.ip for h in cfg.load_hosts()):
            on_note(f"  跳过已登记: {d.ip}")
            continue
        # 逐个尝试候选密码;全部失败后再试一次免密(密钥/空密码)
        ok_pw: str | None = None
        for pw in candidates:
            if verify_login(d, user=user, password=pw):
                ok_pw = pw
                break
        if ok_pw is None and not verify_login(d, user=user, password=None):
            on_note(f"  登录失败: {d.ip}")
            continue
        h = cfg.add_host(
            d.ip,
            name=_default_name(d.ip),
            user=user,
            password=ok_pw,
            port=port,
            tags=[tag] if tag else None,
        )
        imported.append(h)
        on_note(f"  导入成功: {d.ip} ({d.banner})")
    return imported


def _default_name(ip: str) -> str:
    """未指定名字时的默认展示名:node + 最后一段数字。

    末段不是数字(如域名)时,回退为原始地址。
    """
    last = ip.rsplit(".", 1)[-1]
    if last.isdigit():
        return f"node{last}"
    return ip