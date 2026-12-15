"""资源快照:在远端执行一组只读命令,收集主机资源信息并整理成结构化数据。

采集项包括:主机名、内核与系统版本、运行时长与负载、CPU、内存、
磁盘、网络接口。全部基于 POSIX 常见工具(uname/uptime/free/df/ip 等),
不需要在远端安装任何 agent。
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field

from .ssh import CommandResult, run_command
from .targets import Host

# 一条采集命令:名称 + 远端命令。失败不影响其他项。
_PROBES: list[tuple[str, str]] = [
    ("hostname", "hostname 2>/dev/null || cat /etc/hostname 2>/dev/null"),
    ("os", "(uname -srm; . /etc/os-release 2>/dev/null && echo \"$PRETTY_NAME\") 2>/dev/null"),
    ("uptime", "uptime 2>/dev/null || cat /proc/loadavg 2>/dev/null"),
    ("cpu", "lscpu 2>/dev/null | head -25 || cat /proc/cpuinfo 2>/dev/null | grep -c processor"),
    ("memory", "free -m 2>/dev/null || vm_stat 2>/dev/null"),
    ("disk", "df -h -x tmpfs -x devtmpfs -x overlay 2>/dev/null | head -20"),
    ("network", "ip -brief addr 2>/dev/null || ifconfig 2>/dev/null | head -40"),
    ("top", "ps aux --sort=-%mem 2>/dev/null | head -8"),
]


@dataclass
class Snapshot:
    """一台主机的资源快照。

    Attributes:
        host: 主机展示名。
        ip: 主机地址。
        ok: 是否采集成功(至少 hostname 探测成功)。
        reached: SSH 是否可达。
        data: 各探测项的原始输出(键为探测名)。
        errors: 探测失败原因。
        duration: 总耗时(秒)。
    """

    host: str
    ip: str
    ok: bool = False
    reached: bool = True
    data: dict[str, str] = field(default_factory=dict)
    errors: dict[str, str] = field(default_factory=dict)
    duration: float = 0.0


def _parse_load(uptime_out: str) -> dict | None:
    """从 uptime 输出提取 1/5/15 分钟负载。"""
    m = re.search(r"load average[s]?:\s*([\d.]+),\s*([\d.]+),\s*([\d.]+)", uptime_out)
    if m:
        return {"1m": float(m.group(1)), "5m": float(m.group(2)), "15m": float(m.group(3))}
    m = re.search(r"([\d.]+)\s*([\d.]+)\s*([\d.]+)\s*([\d.]+)", uptime_out)
    if m:  # /proc/loadavg: 前三个是负载
        return {"1m": float(m.group(1)), "5m": float(m.group(2)), "15m": float(m.group(3))}
    return None


def _parse_memory(free_out: str) -> dict | None:
    """从 free -m 输出提取内存使用(MB)。"""
    lines = [l for l in free_out.splitlines() if l.strip()]
    for line in lines:
        if line.lower().startswith("mem"):
            parts = line.split()
            # total used free shared buff/cache available
            if len(parts) >= 7:
                return {
                    "total_mb": int(parts[1]),
                    "used_mb": int(parts[2]),
                    "free_mb": int(parts[3]),
                    "available_mb": int(parts[6]),
                }
    return None


def _parse_disks(df_out: str) -> list[dict]:
    """从 df -h 输出提取磁盘挂载点与使用率。"""
    disks = []
    for line in df_out.splitlines()[1:]:
        parts = line.split()
        if len(parts) >= 6 and (
            parts[0].startswith("/") or parts[0].startswith("/dev")
        ):
            disks.append(
                {
                    "filesystem": parts[0],
                    "size": parts[1],
                    "used": parts[2],
                    "avail": parts[3],
                    "use_percent": parts[4],
                    "mounted_on": parts[5],
                }
            )
    return disks


def human_to_gb(text: str) -> float | None:
    """把 ``df -h`` 风格的容量文本(如 ``59.6G``、``1.8T``)换算为 GB。

    解析失败返回 ``None``。
    """
    import re as _re

    m = _re.match(r"^([\d.]+)([KMGTP]?)i?B?$", (text or "").strip(), _re.IGNORECASE)
    if not m:
        return None
    value = float(m.group(1))
    unit = m.group(2).upper()
    factor = {"": 1 / (1024**3), "K": 1 / (1024**2), "M": 1 / 1024, "G": 1.0, "T": 1024.0, "P": 1024.0**2}
    return value * factor.get(unit, 1.0)


def count_cores(info: dict) -> int | None:
    """从快照摘要中解析 CPU 核数(解析 lscpu 的 CPU(s) 行)。"""
    cpu_text = (info.get("cpu_raw") or "").strip()
    if not cpu_text:
        return None
    m = re.search(r"^CPU\(s\):\s*(\d+)", cpu_text, re.MULTILINE)
    if m:
        return int(m.group(1))
    m = re.search(r"processor\s*:\s*\d+", cpu_text)
    if m:  # /proc/cpuinfo 回退路径只给了计数
        return len(re.findall(r"processor\s*:", cpu_text))
    return None


def summarize(snap: Snapshot) -> dict:
    """把快照整理为便于展示/比较的摘要(解析成功才有值)。"""
    out = {"host": snap.host, "ip": snap.ip, "reachable": snap.reached, "ok": snap.ok}
    if not snap.ok:
        return out
    out["hostname"] = snap.data.get("hostname", "").strip()
    out["os"] = snap.data.get("os", "").strip()
    out["cpu_raw"] = snap.data.get("cpu", "").strip()
    load = _parse_load(snap.data.get("uptime", ""))
    if load:
        out["load_average"] = load
    mem = _parse_memory(snap.data.get("memory", ""))
    if mem:
        total = mem["total_mb"]
        used = mem["used_mb"]
        out["memory"] = {
            **mem,
            "use_percent": round(100.0 * used / total, 1) if total else None,
        }
    disks = _parse_disks(snap.data.get("disk", ""))
    if disks:
        out["disks"] = disks
    return out


def collect_snapshot(
    host: Host,
    *,
    timeout: float = 30.0,
    backend: str = "auto",
) -> Snapshot:
    """采集一台主机的资源快照。

    逐项执行只读探测命令,单项失败记录在 ``errors`` 中,不影响其余项。
    """
    import time

    start = time.monotonic()
    snap = Snapshot(host=host.display, ip=host.ip)
    script = _wrap_probes()
    result = run_command(host, script, timeout=timeout, backend=backend)
    snap.duration = time.monotonic() - start
    if result.exit_code is None:
        snap.reached = False
        snap.ok = False
        snap.errors["_connect"] = result.error or "无法连接"
        return snap

    for name, _ in _PROBES:
        marker_out = _extract(result.stdout, name)
        if marker_out is None:
            snap.errors[name] = "未返回该探测项"
        else:
            snap.data[name] = marker_out
    snap.ok = bool(snap.data.get("hostname", "").strip())
    return snap


def _wrap_probes() -> str:
    """生成远端 shell 脚本:依次执行探测并打标记输出。

    统一 ``LC_ALL=C``,避免远端中文 locale 导致 lscpu/free 等工具
    输出本地化表头,影响本地解析。
    """
    lines = ["set +e", "export LC_ALL=C 2>/dev/null || true"]
    for name, cmd in _PROBES:
        lines.append(f'echo "__BZT_{name.upper()}__"')
        lines.append(f"{cmd} 2>/dev/null")
        lines.append(f'echo "__END_{name.upper()}__"')
    lines.append("exit 0")
    return "\n".join(lines)


def _extract(text: str, name: str) -> str | None:
    """从带标记的输出中截取某探测项的内容。"""
    begin = f"__BZT_{name.upper()}__"
    end = f"__END_{name.upper()}__"
    start_idx = text.find(begin)
    if start_idx < 0:
        return None
    rest = text[start_idx + len(begin) :]
    end_idx = rest.find(end)
    if end_idx < 0:
        return rest.strip("\n")
    return rest[:end_idx].strip("\n")