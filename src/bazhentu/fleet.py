"""主机清单(fleet)解析:把命令行/Web 的目标写法解析为 Host 列表。

CLI 与 Web 共用这一份逻辑,避免两处行为不一致。目标写法见
:mod:`bazhentu.targets`,另外支持:

- 已配置主机的 IP(使用配置里的账户密码与标签)
- 阵名(展开为成员主机)
- ``all``(全部已配置主机)
- ``名字=地址``(给未登记的主机起展示名)

网段类目标在 ``probe=True`` 时做 TCP 存活探测,不可达的地址被跳过。
"""

from __future__ import annotations

from . import config as cfg
from .ssh import check_reachable
from .targets import Host, expand_target


def resolve_targets(
    targets: list[str],
    *,
    user: str | None = None,
    password: str | None = None,
    port: int = 0,
    probe: bool = False,
    on_note=lambda msg: None,
) -> list[Host]:
    """把目标列表解析为 Host 列表。

    Args:
        targets: 目标写法列表(见模块文档)。
        user/password/port: 覆盖配置 defaults 的登录信息;``port=0``
            表示使用配置或 22。
        probe: 是否对结果做 TCP 存活探测(网段目标常用)。
        on_note: 提示信息回调(如探测过滤了多少台)。

    Returns:
        Host 列表,保持目标出现顺序并去重。

    Raises:
        ValueError: 目标写法无法识别,或探测后没有任何可用主机。
    """
    defaults = cfg.load_defaults()
    user = user or defaults.get("user")
    password = password if password is not None else defaults.get("password")
    port = port or int(defaults.get("port", 22))

    configured = {h.ip: h for h in cfg.load_hosts()}
    formations = {f.name: f for f in cfg.load_formations()}
    hosts: list[Host] = []
    seen: set[str] = set()

    for raw in targets:
        item = raw.strip()
        # 阵名优先:命中配置里的阵就展开其成员
        if item in formations:
            formation = formations[item]
            on_note(f"布阵「{formation.name}」: {len(formation.members)} 个成员写法")
            for member in formation.members:
                _add_member(
                    member, None, configured, seen, hosts, user, password, port
                )
            continue
        name = None
        if "=" in item and not item.startswith("="):
            name, item = (x.strip() for x in item.split("=", 1))
        if item == "all":
            for h in configured.values():
                if h.ip not in seen:
                    seen.add(h.ip)
                    hosts.append(h)
            continue
        _add_member(item, name, configured, seen, hosts, user, password, port)

    if probe:
        alive = [h for h in hosts if check_reachable(h, timeout=3)]
        skipped = len(hosts) - len(alive)
        if skipped:
            on_note(f"探测过滤: {skipped} 台不可达已跳过,{len(alive)} 台继续")
        hosts = alive
    if not hosts:
        raise ValueError("没有可用目标")
    return hosts


def _add_member(
    item: str,
    name: str | None,
    configured: dict,
    seen: set,
    hosts: list,
    user: str | None,
    password: str | None,
    port: int,
) -> None:
    """展开一个成员写法并加入结果(去重)。"""
    try:
        addrs = expand_target(item)
    except ValueError as exc:
        raise ValueError(str(exc)) from exc
    for addr in addrs:
        if addr in seen:
            continue
        seen.add(addr)
        known = configured.get(addr)
        if known is not None:
            hosts.append(known)
        else:
            hosts.append(
                Host(ip=addr, name=name, user=user, password=password, port=port)
            )