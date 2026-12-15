"""主机与任务目标的选择逻辑。

支持三种写法,可以混用:

- ``192.168.81.42``          单个主机(IP 或域名)
- ``192.168.81.0/24``       CIDR,展开为整段(默认探测 SSH 端口,跳过不可达)
- ``192.168.81.1,43,44``    同网段压缩写法,展开为三个 IP
- ``*.81.42`` / ``*.42``    通配符,``*`` 匹配任意数字段
- ``81``                     纯数字按 /24 处理(常见内网习惯)

另外支持 ``all``(所有已配置主机)。每个目标可以带名字,如 ``web1=10.0.0.1``,
名字只用于展示与结果分组。
"""

from __future__ import annotations

import ipaddress
import re
from dataclasses import dataclass, field

# 单个压缩段,如 "1,42,43-45"
_COMPACT_PART = r"\d+(?:-\d+)?(?:,\d+(?:-\d+)?)*"
# 通配段:包含 * 的任意点分形式,如 "192.168.81.*" 或 "192.168.*.42"
_WILDCARD_RE = re.compile(r"^[\d*]+(?:\.[\d*]+){1,4}$")
# 区间写法:如 "192.168.81.42-45",pre 最多三段,lo/hi 是尾号范围
_RANGE_RE = re.compile(r"^(?P<pre>\d+(?:\.\d+){0,3})\.(?P<lo>\d+)-(?P<hi>\d+)$")
# 压缩写法:逗号连接的多段尾号,如 "192.168.81.1,43,45-47"
_COMPACT_RE = re.compile(rf"^(?P<head>\d+(?:\.\d+){{0,3}}),(?P<tail>{_COMPACT_PART})$")


@dataclass
class Host:
    """一台目标主机。

    Attributes:
        name: 展示用名字;未提供时使用 ``ip``。
        ip: IP 地址或域名。
        port: SSH 端口。
        user: 登录用户;``None`` 表示用当前系统用户。
        password: 密码;``None`` 表示用密钥或交互输入。
        tags: 任意分组标签,用于 ``--tag`` 选择。
    """

    ip: str
    name: str | None = None
    port: int = 22
    user: str | None = None
    password: str | None = None
    tags: list[str] = field(default_factory=list)

    @property
    def display(self) -> str:
        """展示名,未设置时退化为 ip。"""
        return self.name or self.ip


def _expand_range(part: str) -> list[int]:
    """展开 ``42`` 或 ``42-45`` 为整数列表。"""
    if "-" in part:
        lo, hi = (int(x) for x in part.split("-", 1))
        return list(range(lo, hi + 1))
    return [int(part)]


def _compact_to_ips(head: str, tail: str) -> list[str]:
    """把 ``192.168.81.1,43,45-47`` 展开为完整 IP 列表。

    压缩段替换的是 IP 的最后一段;``head`` 为前缀。
    """
    if head.count(".") == 3:
        base, last = head.rsplit(".", 1)
        prefix = f"{base}."
        start = 0 if "-" in last or "," in last else int(last)
        # head 的最后一段若只是起始数字,一并作为展开起点
        first_parts = [start]
        for p in tail.split(","):
            first_parts.extend(_expand_range(p))
        # head 形如 "192.168.81.1" 时,"1" 就是第一个目标
        return [f"{prefix}{n}" for n in sorted(set(first_parts))]
    # head 段数少于 4(如 "81"),视作段前缀占位,不常见,原样加数字段
    parts = head.split(".")
    results = []
    for n in _expand_range(tail.split(",")[0]):
        results.append(".".join(parts + [str(n)]))
    return results


def _match_wildcard(pattern: str, ip: str) -> bool:
    """``*.81.42`` 形式的通配匹配,``*`` 代表一段数字。"""
    pat_parts = pattern.split(".")
    ip_parts = ip.split(".")
    if len(pat_parts) != len(ip_parts):
        return False
    for p, i in zip(pat_parts, ip_parts):
        if p == "*":
            if not i.isdigit():
                return False
        elif p != i:
            return False
    return True


def wildcard_candidates(pattern: str) -> list[str]:
    """列出通配模式下每个 ``*`` 可取的数字段(默认 0-255)。

    多个 ``*`` 时做笛卡尔积。
    """
    import itertools

    parts = pattern.split(".")
    per_part = [
        [str(n) for n in range(256)] if p == "*" else [p] for p in parts
    ]
    return [".".join(combo) for combo in itertools.product(*per_part)]


def expand_target(
    target: str,
    *,
    scan_unicast: bool = False,
) -> list[str]:
    """把一个目标字符串展开为主机地址列表。

    Args:
        target: 单个 IP、CIDR、压缩写法、通配符或 ``all``。
        scan_unicast: 对 CIDR 是否逐台探测(由调用方实现真正探测)。

    Returns:
        主机地址列表;``all`` 原样返回,由调用方替换为配置里的主机。
    """
    t = target.strip()
    if t == "all":
        return ["all"]

    # CIDR(允许 /8 - /32)
    if re.match(r"^\d+(?:\.\d+){3}/\d{1,2}$", t):
        net = ipaddress.ip_network(t, strict=False)
        if net.num_addresses > 4096:
            raise ValueError(f"网段过大({net.num_addresses} 个地址),请缩小范围: {t}")
        return [str(h) for h in net.hosts()] or [str(net.network_address)]

    # 区间:"192.168.81.42-45" 展开为 42 到 45
    m = _RANGE_RE.match(t)
    if m:
        lo = int(m.group("lo"))
        hi = int(m.group("hi"))
        if lo > hi:
            lo, hi = hi, lo
        if hi - lo > 4096:
            raise ValueError(f"区间过大({hi - lo + 1} 个地址),请缩小范围: {t}")
        prefix = m.group("pre")
        return [f"{prefix}.{n}" for n in range(lo, hi + 1)]

    # 通配:含 * 的点分数字形式,如 "192.168.81.*"
    if _WILDCARD_RE.match(t) and "*" in t:
        return wildcard_candidates(t)

    m = _COMPACT_RE.match(t)
    if m:
        return _compact_to_ips(m.group("head"), m.group("tail"))

    # 单个合法 IP/域名
    try:
        ipaddress.ip_address(t)
        return [t]
    except ValueError:
        pass
    if re.match(r"^[A-Za-z0-9._-]+$", t):
        return [t]
    raise ValueError(f"无法识别的目标: {t!r}")


def _all_digits_or_star(t: str) -> bool:
    return all(seg == "*" or seg.isdigit() for seg in t.split("."))


def parse_targets(
    targets: list[str],
    *,
    check_reachable=None,
) -> list[str]:
    """展开多个目标并合并去重,保持首次出现顺序。

    Args:
        targets: 目标列表,元素可为 ``expand_target`` 支持的写法,
            也可以是 ``name=ip`` 形式(名字部分原样保留等号左边)。
        check_reachable: 可选回调 ``(ip) -> bool``,对展开结果过滤。
    """
    seen: dict[str, str] = {}  # 展示地址 -> 实际地址(名字=地址时)
    for raw in targets:
        item = raw.strip()
        name = None
        if "=" in item and not item.startswith("="):
            name, addr = item.split("=", 1)
            item = addr.strip()
        for host in expand_target(item):
            key = host if name is None else f"{name}={host}"
            seen.setdefault(key, host)
    result = list(seen.values())
    if check_reachable is not None:
        result = [ip for ip in result if check_reachable(ip)]
    return result