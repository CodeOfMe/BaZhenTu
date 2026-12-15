"""主机与"阵"的配置:加载与保存 ``~/.config/bazhentu/hosts.json``。

配置格式示例::

    {
      "defaults": {"user": "hadoop", "password": "hadoop"},
      "hosts": [
        {"name": "node1", "ip": "192.168.81.42", "tags": ["gpu"]},
        {"name": "node2", "ip": "192.168.81.43"}
      ],
      "formations": [
        {"name": "前军", "members": ["192.168.81.42", "192.168.81.43"],
         "desc": "两台做数据并行"}
      ]
    }

``defaults`` 里的 user/password 会应用到未单独指定的主机。
"阵"(:class:`Formation`)是若干主机的命名组合,成员可以写单个 IP、
网段或压缩写法,解析任务目标时自动展开,便于把一组机器当作一个
单元来分发任务。
"""

from __future__ import annotations

import json
import os
import stat
from dataclasses import asdict, dataclass, field
from pathlib import Path

from .targets import Host


def config_path() -> Path:
    """返回 hosts.json 路径(尊重 ``BZT_CONFIG_DIR`` 环境变量)。"""
    base = Path(os.environ.get("BZT_CONFIG_DIR", str(Path.home() / ".config" / "bazhentu")))
    return base / "hosts.json"


def _read_raw(path: Path | None = None) -> dict:
    p = path or config_path()
    if not p.exists():
        return {}
    try:
        return json.loads(p.read_text(encoding="utf-8"))
    except json.JSONDecodeError as exc:
        raise ValueError(f"配置文件损坏: {p}: {exc}") from exc


def _write_raw(data: dict, path: Path | None = None) -> None:
    p = path or config_path()
    p.parent.mkdir(parents=True, exist_ok=True)
    tmp = p.with_suffix(".tmp")
    tmp.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
    tmp.replace(p)
    os.chmod(p, stat.S_IRUSR | stat.S_IWUSR)


# ---------------------------------------------------------------- defaults

def load_defaults(path: Path | None = None) -> dict:
    """读取配置中的 defaults 段。"""
    return _read_raw(path).get("defaults", {}) or {}


# ---------------------------------------------------------------- hosts

def load_hosts(path: Path | None = None) -> list[Host]:
    """加载全部已配置主机,合并 defaults。"""
    data = _read_raw(path)
    defaults = data.get("defaults", {}) or {}
    hosts = []
    for item in data.get("hosts", []):
        hosts.append(
            Host(
                name=item.get("name"),
                ip=item.get("ip", ""),
                port=int(item.get("port", defaults.get("port", 22))),
                user=item.get("user", defaults.get("user")),
                password=item.get("password", defaults.get("password")),
                tags=list(item.get("tags", [])),
            )
        )
    return hosts


def save_hosts(hosts: list[Host], path: Path | None = None) -> None:
    """保存主机列表(保留 defaults 与 formations)。"""
    data = _read_raw(path)
    data["hosts"] = [asdict(h) for h in hosts]
    _write_raw(data, path)


def add_host(
    ip: str,
    *,
    name: str | None = None,
    user: str | None = None,
    password: str | None = None,
    port: int = 22,
    tags: list[str] | None = None,
    path: Path | None = None,
) -> Host:
    """添加(或按 IP 覆盖)一台主机并保存,返回该主机。"""
    hosts = load_hosts(path)
    host = Host(
        ip=ip, name=name, user=user, password=password, port=port, tags=tags or []
    )
    hosts = [h for h in hosts if h.ip != ip]
    hosts.append(host)
    save_hosts(hosts, path)
    return host


def remove_host(ip: str, *, path: Path | None = None) -> bool:
    """按 IP 删除一台主机,返回是否删除成功。"""
    hosts = load_hosts(path)
    kept = [h for h in hosts if h.ip != ip]
    if len(kept) == len(hosts):
        return False
    save_hosts(kept, path)
    return True


def select_hosts(
    selector: str | None = None,
    *,
    tag: str | None = None,
    path: Path | None = None,
) -> list[Host]:
    """按选择器取主机子集。

    Args:
        selector: ``None`` 或 ``all`` 表示全部;否则按 IP 精确匹配。
        tag: 仅提供带有该标签的主机。
    """
    hosts = load_hosts(path)
    if selector and selector != "all":
        hosts = [h for h in hosts if h.ip == selector]
    if tag:
        hosts = [h for h in hosts if tag in h.tags]
    return hosts


# ---------------------------------------------------------------- formations

@dataclass
class Formation:
    """一个"阵":若干主机的命名组合,作为整体参与任务分发。

    Attributes:
        name: 阵名(唯一,展示用,可用中文)。
        members: 成员写法列表;每项可以是单个 IP、CIDR 或压缩写法,
            解析时自动展开并去重。
        desc: 一句话说明这个阵的用途。
    """

    name: str
    members: list[str] = field(default_factory=list)
    desc: str = ""


def load_formations(path: Path | None = None) -> list[Formation]:
    """加载全部已定义的阵。"""
    data = _read_raw(path)
    out = []
    for item in data.get("formations", []):
        out.append(
            Formation(
                name=item.get("name", ""),
                members=list(item.get("members", [])),
                desc=item.get("desc", ""),
            )
        )
    return out


def save_formations(formations: list[Formation], path: Path | None = None) -> None:
    """保存阵列表(保留 defaults 与 hosts)。"""
    data = _read_raw(path)
    data["formations"] = [asdict(f) for f in formations]
    _write_raw(data, path)


def add_formation(
    name: str,
    members: list[str],
    *,
    desc: str = "",
    path: Path | None = None,
) -> Formation:
    """创建或按名覆盖一个阵,返回该阵。"""
    if not name or not name.strip():
        raise ValueError("阵名不能为空")
    formations = [f for f in load_formations(path) if f.name != name]
    formation = Formation(name=name.strip(), members=list(members), desc=desc)
    formations.append(formation)
    save_formations(formations, path)
    return formation


def remove_formation(name: str, *, path: Path | None = None) -> bool:
    """按名删除一个阵,返回是否删除成功。"""
    formations = load_formations(path)
    kept = [f for f in formations if f.name != name]
    if len(kept) == len(formations):
        return False
    save_formations(kept, path)
    return True


def get_formation(name: str, *, path: Path | None = None) -> Formation | None:
    """按名查找一个阵。"""
    for f in load_formations(path):
        if f.name == name:
            return f
    return None