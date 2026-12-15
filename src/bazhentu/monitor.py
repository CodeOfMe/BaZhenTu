"""轻量实时监控探针:一次 SSH 连接采集单台主机的瞬时状态。

与 :mod:`bazhentu.resources` 的完整快照不同,这里只采集实时仪表盘
需要的少量指标(负载、内存、根分区磁盘、进程数、CPU 型号),用一次
SSH 连接完成,尽量压低开销,适合几秒级轮询。

所有探测命令都在远端以 ``LC_ALL=C`` 运行,避免本地化表头影响解析。
"""

from __future__ import annotations

import time
from dataclasses import dataclass, field

from .ssh import run_command
from .targets import Host

# 单次采集超时(秒):要明显小于前端轮询间隔,防止积压
_PROBE_TIMEOUT = 8.0

# 远端探测脚本:一次连接输出全部指标,用标记分段
_SCRIPT = r"""
export LC_ALL=C 2>/dev/null || true
echo "__BZT_BEGIN__"
echo "hostname=$(hostname 2>/dev/null)"
echo "uptime=$(cut -d' ' -f1 /proc/loadavg 2>/dev/null)"
echo "loadavg=$(cat /proc/loadavg 2>/dev/null | awk '{print $1,$2,$3}')"
echo "memtotal=$(awk '/MemTotal/ {print $2}' /proc/meminfo 2>/dev/null)"
echo "memavail=$(awk '/MemAvailable/ {print $2}' /proc/meminfo 2>/dev/null)"
echo "disk=$(df -P -x tmpfs -x devtmpfs -x overlay / 2>/dev/null | awk 'NR==2 {print $2,$3,$5}')"
echo "procs=$(ls /proc 2>/dev/null | grep -c '^[0-9]')"
# 网络:汇总物理网卡(排除 lo)的收/发字节数,用于计算速率
echo "net=$(awk -F: '/:/{iface=$1; gsub(/[ ]/,"",iface); if(iface!"lo"){n=split($2,f," "); rx+=f[1]; tx+=f[9]}} END{print rx+0,tx+0}' /proc/net/dev 2>/dev/null)"
echo "cpu=$(grep -m1 'model name' /proc/cpuinfo 2>/dev/null | cut -d: -f2 | sed 's/^ //')"
echo "cores=$(nproc 2>/dev/null)"
# GPU:优先 nvidia-smi(每张卡一行:型号|显存已用MiB|显存总量MiB|利用率%),
# 没有 nvidia-smi 时退回 lspci 数显卡个数(只报个数,无显存/利用率)
if command -v nvidia-smi >/dev/null 2>&1; then
  nvidia-smi --query-gpu=name,memory.used,memory.total,utilization.gpu \
    --format=csv,noheader,nounits 2>/dev/null | while IFS=, read -r name mu mt util; do
    echo "gpu=$name|$mu|$mt|$util"
  done
else
  cnt=$(lspci 2>/dev/null | grep -ciE 'VGA compatible controller|3D controller|Display controller')
  echo "gpu_count=$cnt"
fi
echo "__BZT_END__"
""".strip()


@dataclass
class LiveMetric:
    """一台主机的实时指标。

    Attributes:
        host: 主机展示名。
        ip: 主机地址。
        ok: 是否采集成功。
        online: SSH 是否连通(能读到标记即视为在线)。
        timestamp: 采集完成时的 Unix 时间戳(秒)。
        load1/load5/load15: 1/5/15 分钟负载;``None`` 表示未取到。
        cores: CPU 核数;``None`` 表示未取到。
        mem_total_kb/mem_avail_kb: 内存总量/可用量(KB)。
        mem_percent: 内存使用百分比(0-100),``None`` 表示未取到。
        disk_total/disk_used: 根分区磁盘总量/已用(KB 块)。
        disk_percent: 根分区使用百分比(0-100),``None`` 表示未取到。
        procs: 进程数;``None`` 表示未取到。
        cpu_model: CPU 型号字符串(可能为空)。
        error: 失败原因。
        duration: 采集耗时(秒)。
    """

    host: str
    ip: str
    ok: bool = False
    online: bool = False
    timestamp: float = 0.0
    load1: float | None = None
    load5: float | None = None
    load15: float | None = None
    cores: int | None = None
    mem_total_kb: int | None = None
    mem_avail_kb: int | None = None
    mem_percent: float | None = None
    disk_total: int | None = None
    disk_used: int | None = None
    disk_percent: float | None = None
    procs: int | None = None
    cpu_model: str = ""
    hostname: str = ""
    gpus: list[dict] = field(default_factory=list)
    gpu_count_hint: int | None = None
    net_rx_bytes: int | None = None
    net_tx_bytes: int | None = None
    net_rx_rate: float | None = None
    net_tx_rate: float | None = None
    error: str | None = None
    duration: float = 0.0


def _to_int(text: str) -> int | None:
    try:
        return int(text.strip())
    except (ValueError, AttributeError):
        return None


def _to_float(text: str) -> float | None:
    try:
        return float(text.strip())
    except (ValueError, AttributeError):
        return None


def _parse_block(text: str) -> dict[str, str]:
    """把 ``key=value`` 形式的探测输出解析为字典。"""
    out: dict[str, str] = {}
    for line in text.splitlines():
        if "=" in line:
            key, _, value = line.partition("=")
            out[key.strip()] = value.strip()
    return out


def collect_live(host: Host, *, backend: str = "auto") -> LiveMetric:
    """采集一台主机的实时指标(单次 SSH 连接)。

    任何一项解析失败都只影响对应字段,不影响其他字段;整体连接失败
    时 ``online`` 为 ``False``。
    """
    start = time.monotonic()
    metric = LiveMetric(host=host.display, ip=host.ip)
    result = run_command(host, _SCRIPT, timeout=_PROBE_TIMEOUT, backend=backend)
    metric.duration = time.monotonic() - start
    metric.timestamp = time.time()

    if result.exit_code is None or "__BZT_BEGIN__" not in result.stdout:
        metric.online = False
        metric.error = result.error or "无法连接或输出异常"
        return metric

    metric.online = True
    block = result.stdout.split("__BZT_BEGIN__", 1)[1]
    block = block.split("__BZT_END__", 1)[0]
    data = _parse_block(block)

    # 负载
    loadavg = data.get("loadavg", "")
    parts = loadavg.split()
    if len(parts) >= 3:
        metric.load1 = _to_float(parts[0])
        metric.load5 = _to_float(parts[1])
        metric.load15 = _to_float(parts[2])

    # CPU
    cores = _to_int(data.get("cores", ""))
    if cores:
        metric.cores = cores
    metric.cpu_model = data.get("cpu", "")

    # 内存
    mem_total = _to_int(data.get("memtotal", ""))
    mem_avail = _to_int(data.get("memavail", ""))
    if mem_total:
        metric.mem_total_kb = mem_total
    if mem_avail is not None:
        metric.mem_avail_kb = mem_avail
    if mem_total and mem_avail is not None:
        used = mem_total - mem_avail
        metric.mem_percent = round(100.0 * used / mem_total, 1)

    # 磁盘(df -P 输出:1K-blocks used available use% mount)
    disk = data.get("disk", "")
    dparts = disk.split()
    if len(dparts) >= 3:
        metric.disk_total = _to_int(dparts[0])
        metric.disk_used = _to_int(dparts[1])
        pct = dparts[2].rstrip("%")
        metric.disk_percent = _to_float(pct)

    # 进程数
    procs = _to_int(data.get("procs", ""))
    if procs is not None:
        metric.procs = procs

    # GPU:nvidia-smi 逐卡明细,或 lspci 个数提示
    gpu_count = _to_int(data.get("gpu_count", ""))
    if gpu_count is not None:
        metric.gpu_count_hint = gpu_count
    for line in block.splitlines():
        if line.startswith("gpu="):
            parts = line[4:].split("|")
            if len(parts) >= 4:
                metric.gpus.append(
                    {
                        "name": parts[0].strip(),
                        "mem_used_mib": _to_int(parts[1]),
                        "mem_total_mib": _to_int(parts[2]),
                        "util_percent": _to_float(parts[3].strip().rstrip("%")),
                    }
                )

    # 网络:记录收发字节计数器;速率由前端用相邻两次采样差分计算
    net = data.get("net", "")
    nparts = net.split()
    if len(nparts) >= 2:
        metric.net_rx_bytes = _to_int(nparts[0])
        metric.net_tx_bytes = _to_int(nparts[1])

    metric.hostname = data.get("hostname", "")
    metric.ok = True
    return metric


def to_dict(metric: LiveMetric) -> dict:
    """把实时指标转为可 JSON 序列化的字典(供 /api/live 使用)。"""
    return {
        "host": metric.host,
        "ip": metric.ip,
        "hostname": metric.hostname,
        "ok": metric.ok,
        "online": metric.online,
        "timestamp": round(metric.timestamp, 1),
        "load1": metric.load1,
        "load5": metric.load5,
        "load15": metric.load15,
        "cores": metric.cores,
        "cpu_model": metric.cpu_model,
        "mem_total_kb": metric.mem_total_kb,
        "mem_avail_kb": metric.mem_avail_kb,
        "mem_percent": metric.mem_percent,
        "disk_total_kb": metric.disk_total,
        "disk_used_kb": metric.disk_used,
        "disk_percent": metric.disk_percent,
        "procs": metric.procs,
        "gpus": metric.gpus,
        "gpu_count_hint": metric.gpu_count_hint,
        "net_rx_bytes": metric.net_rx_bytes,
        "net_tx_bytes": metric.net_tx_bytes,
        "net_rx_rate": metric.net_rx_rate,
        "net_tx_rate": metric.net_tx_rate,
        "error": metric.error,
        "duration": round(metric.duration, 2),
    }


def collect_live_many(
    hosts: list[Host],
    *,
    max_workers: int = 16,
    backend: str = "auto",
) -> list[LiveMetric]:
    """并发采集多台主机的实时指标,按 hosts 顺序返回。"""
    from .ssh import map_over_hosts

    return map_over_hosts(
        hosts,
        lambda h: collect_live(h, backend=backend),
        max_workers=max_workers,
    )
