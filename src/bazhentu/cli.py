"""八阵图命令行界面。

子命令一览::

    bzt hosts add|remove|list     管理主机清单
    bzt snapshot [目标...]        采集多台主机的资源信息
    bzt run [目标...] -- <命令>   在多台主机上并发执行命令
    bzt script [目标...] --文件   把本地脚本下发到多台主机执行
    bzt push/pull                 向多台主机分发/回收文件
    bzt scan 网段                 扫描网段内的 SSH 主机

目标可以写成单个 IP、CIDR(如 ``192.168.81.0/24``)、压缩形式
(如 ``192.168.81.1,43``)、``all``(已配置主机),或用 ``名字=地址``
给主机起展示名。
"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

from . import __version__
from . import config as cfg
from . import resources, tasks
from .ssh import check_reachable
from .targets import Host, expand_target


# ---------------------------------------------------------------- 输出工具

def _c(text: str, code: str, color: bool) -> str:
    if not color or not sys.stdout.isatty():
        return text
    codes = {"red": "31", "green": "32", "yellow": "33", "dim": "2", "bold": "1"}
    return f"\033[{codes.get(code, '0')}m{text}\033[0m"


def _say(text: str = "", *, color: str | None = None) -> None:
    print(_c(text, color, True) if color else text)


def _die(message: str, code: int = 2) -> None:
    print(f"八阵图: {message}", file=sys.stderr)
    raise SystemExit(code)


# ---------------------------------------------------------------- 目标解析

def _resolve_hosts(
    targets: list[str],
    *,
    allow_scan: bool,
    user: str | None,
    password: str | None,
    port: int,
    probe: bool,
) -> list[Host]:
    """把命令行目标解析为 Host 列表。

    目标可以是:已配置主机 IP、``阵名``(自动展开成员)、``all``、
    单个 IP、CIDR、压缩写法或 ``名字=地址``。网段类目标默认做 TCP
    探测过滤(可用 ``--no-probe`` 关闭),探测通过的地址才会进入结果。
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
            _say(f"布阵「{formation.name}」: {len(formation.members)} 个成员写法", color="dim")
            for member in formation.members:
                _add_member(member, None, configured, seen, hosts, user, password, port)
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

    if probe and allow_scan:
        alive = [h for h in hosts if check_reachable(h, timeout=3)]
        skipped = len(hosts) - len(alive)
        if skipped:
            _say(
                f"(探测过滤: {skipped} 台不可达已跳过,{len(alive)} 台继续)",
                color="dim",
            )
        hosts = alive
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
        _die(str(exc))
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


# ---------------------------------------------------------------- 子命令实现

def _cmd_hosts(args: argparse.Namespace) -> int:
    if args.action == "add":
        cfg.add_host(
            args.ip,
            name=args.name,
            user=args.user,
            password=args.password,
            port=args.port,
            tags=args.tag or None,
        )
        _say(f"已添加 {args.ip}", color="green")
        return 0
    if args.action == "remove":
        if cfg.remove_host(args.ip):
            _say(f"已删除 {args.ip}", color="green")
            return 0
        _die(f"未找到主机 {args.ip}", 1)
    # list
    hosts = cfg.load_hosts()
    if not hosts:
        _say("(暂无已配置主机,用 bzt hosts add 添加,或直接用 IP 指定目标)")
        return 0
    _say(f"{'名字':<14}{'地址':<18}{'用户':<12}{'端口':<7}标签")
    for h in hosts:
        _say(
            f"{(h.name or '-'):<14}{h.ip:<18}{(h.user or '-'):<12}"
            f"{h.port:<7}{','.join(h.tags) or '-'}"
        )
    return 0


def _cmd_formations(args: argparse.Namespace) -> int:
    if args.action == "add":
        cfg.add_formation(args.name, args.members, desc=args.desc or "")
        _say(f"已布阵「{args.name}」,成员写法 {len(args.members)} 条", color="green")
        return 0
    if args.action == "remove":
        if cfg.remove_formation(args.name):
            _say(f"已撤阵「{args.name}」", color="green")
            return 0
        _die(f"未找到阵「{args.name}」", 1)
    # list / show
    formations = cfg.load_formations()
    if not formations:
        _say("(暂无已定义的阵,用 bzt formation add 创建)")
        return 0
    if args.action == "show":
        formation = cfg.get_formation(args.name)
        if formation is None:
            _die(f"未找到阵「{args.name}」", 1)
        hosts = _resolve_hosts(
            [formation.name],
            allow_scan=False,
            user=args.user,
            password=args.password,
            port=args.port,
            probe=False,
        )
        _say(f"阵「{formation.name}」展开后共 {len(hosts)} 台:")
        for h in hosts:
            _say(f"  {h.display}")
        return 0
    _say(f"{'阵名':<12}{'成员写法数':<10}说明")
    for f in formations:
        _say(f"{f.name:<12}{len(f.members):<12}{f.desc or '-'}")
    return 0


def _cmd_snapshot(args: argparse.Namespace) -> int:
    hosts = _resolve_hosts(
        args.targets or ["all"],
        allow_scan=True,
        user=args.user,
        password=args.password,
        port=args.port,
        probe=not args.no_probe,
    )
    if not hosts:
        _die("没有可用目标", 1)
    if args.json:
        from .ssh import map_over_hosts

        snaps = map_over_hosts(
            hosts,
            lambda h: resources.collect_snapshot(
                h, timeout=args.timeout, backend=args.backend
            ),
            max_workers=args.jobs,
        )
        payload = [resources.summarize(s) for s in snaps]
        print(json.dumps(payload, ensure_ascii=False, indent=2))
        return 0 if all(s.ok for s in snaps) else 1

    from .ssh import map_over_hosts

    snaps = map_over_hosts(
        hosts,
        lambda h: resources.collect_snapshot(
            h, timeout=args.timeout, backend=args.backend
        ),
        max_workers=args.jobs,
    )
    for snap in snaps:
        _render_snapshot(resources.summarize(snap), verbose=args.verbose)
    return 0 if all(s.ok for s in snaps) else 1


def _render_snapshot(info: dict, *, verbose: bool) -> None:
    host = info.get("host", "?")
    if not info.get("reachable", False):
        _say(f"[{host}] 不可达", color="red")
        return
    if not info.get("ok"):
        _say(f"[{host}] 已连接但采集失败", color="yellow")
        return
    _say(f"── {host} " + "─" * max(0, 40 - len(host)), color="bold")
    _say(f"  主机名 : {info.get('hostname', '?')}")
    _say(f"  系统   : {info.get('os', '?')}")
    load = info.get("load_average")
    if load:
        _say(f"  负载   : {load['1m']} / {load['5m']} / {load['15m']} (1/5/15 分钟)")
    mem = info.get("memory")
    if mem:
        _say(
            f"  内存   : 已用 {mem['used_mb']} / {mem['total_mb']} MB"
            f" ({mem['use_percent']}%)"
        )
    disks = info.get("disks") or []
    for d in disks[:5]:
        _say(f"  磁盘   : {d['mounted_on']} {d['used']}/{d['size']} ({d['use_percent']})")
    cores = resources.count_cores(info)
    if cores:
        _say(f"  CPU    : {cores} 核")
    if verbose:
        _say(f"  (采集耗时 {info.get('duration', 0):.1f}s)")


def _cmd_run(args: argparse.Namespace) -> int:
    # 从 REMAINDER 里切出目标与命令:以 "--" 为界
    raw = list(args.args)
    quiet = bool(getattr(args, "quiet", False))
    # 容错:选项可能被写在目标位置(如 bzt run 主机 -q -- 命令),
    # 这些不是主机名,从目标里剔除并按选项处理
    needs_value = {"-j", "--jobs", "--timeout", "--backend"}
    option_tokens = {"-q", "--quiet"} | needs_value
    targets: list[str] = []
    dash = -1
    i = 0
    while i < len(raw):
        tok = raw[i]
        if tok == "--":
            dash = i
            break
        if tok in option_tokens:
            if tok in ("-q", "--quiet"):
                quiet = True
            i += 2 if tok in needs_value else 1
            continue
        targets.append(tok)
        i += 1
    if dash < 0:
        _die("请用 -- 后接要执行的命令,如: bzt 192.168.81.42 -- uptime")
    command_parts = raw[dash + 1 :]
    if not command_parts:
        _die("请用 -- 后接要执行的命令,如: bzt 192.168.81.42 -- uptime")
    command = " ".join(command_parts)
    hosts = _resolve_hosts(
        targets or ["all"],
        allow_scan=False,
        user=args.user,
        password=args.password,
        port=args.port,
        probe=False,
    )
    if not hosts:
        _die("没有可用目标", 1)
    report = tasks.dispatch_command(
        hosts,
        command,
        timeout=args.timeout,
        max_workers=args.jobs,
        backend=args.backend,
    )
    return _print_report(report, show_output=not quiet, json_output=args.json)


def _cmd_script(args: argparse.Namespace) -> int:
    path = Path(args.file)
    if not path.is_file():
        _die(f"脚本文件不存在: {path}")
    script = path.read_text(encoding="utf-8")
    hosts = _resolve_hosts(
        args.targets or ["all"],
        allow_scan=False,
        user=args.user,
        password=args.password,
        port=args.port,
        probe=False,
    )
    if not hosts:
        _die("没有可用目标", 1)
    report = tasks.dispatch_script(
        hosts,
        script,
        timeout=args.timeout,
        max_workers=args.jobs,
        backend=args.backend,
    )
    return _print_report(report, show_output=not args.quiet, json_output=args.json)


def _cmd_file_transfer(args: argparse.Namespace, direction: str) -> int:
    hosts = _resolve_hosts(
        args.targets,
        allow_scan=False,
        user=args.user,
        password=args.password,
        port=args.port,
        probe=False,
    )
    if not hosts:
        _die("没有可用目标", 1)
    if direction == "push":
        results = tasks.push_file(
            hosts, args.local, args.remote, timeout=args.timeout
        )
    else:
        # pull:remote 是远端文件,local 是本地目录
        results = tasks.pull_file(
            hosts, args.remote, args.local, timeout=args.timeout
        )
    ok = sum(1 for r in results if r.ok)
    for r in results:
        mark = _c("✓", "green", True) if r.ok else _c("✗", "red", True)
        line = f"[{mark}] {r.host}: {r.command}"
        if not r.ok and r.error:
            line += f"  ({r.error})"
        _say(line)
    _say(f"完成: {ok}/{len(results)} 台成功", color="green" if ok == len(results) else "yellow")
    return 0 if ok == len(results) else 1


def _cmd_aggregate(args: argparse.Namespace) -> int:
    """把一个阵(或多台主机)的资源汇总成一张“总表”。

    输出集群层面的抽象视图:总核数、总内存、平均负载、总磁盘等,
    把多台机器当作一个更大算力单元来看待。
    """
    from .ssh import map_over_hosts

    hosts = _resolve_hosts(
        args.targets or ["all"],
        allow_scan=True,
        user=args.user,
        password=args.password,
        port=args.port,
        probe=not args.no_probe,
    )
    if not hosts:
        _die("没有可用目标", 1)
    snaps = map_over_hosts(
        hosts,
        lambda h: resources.collect_snapshot(
            h, timeout=args.timeout, backend=args.backend
        ),
        max_workers=args.jobs,
    )
    infos = [resources.summarize(s) for s in snaps]

    total_cores = 0
    total_mem_mb = 0
    total_disk_gb = 0.0
    total_disk_used_gb = 0.0
    nodes_ok = 0
    load_sum = 0.0
    for info in infos:
        if not info.get("ok"):
            continue
        nodes_ok += 1
        cores = resources.count_cores(info)
        if cores:
            total_cores += cores
        mem = info.get("memory")
        if mem:
            total_mem_mb += mem["total_mb"]
        for d in info.get("disks") or []:
            size = resources.human_to_gb(d["size"])
            used = resources.human_to_gb(d["used"])
            if size:
                total_disk_gb += size
                total_disk_used_gb += used
        load = info.get("load_average")
        if load:
            load_sum += load["1m"]

    summary = {
        "units": nodes_ok,
        "total_cores": total_cores,
        "total_memory_gb": round(total_mem_mb / 1024, 1),
        "avg_load_1m": round(load_sum / nodes_ok, 2) if nodes_ok else None,
        "total_disk_gb": round(total_disk_gb, 1),
        "disk_used_gb": round(total_disk_used_gb, 1),
    }
    if args.json:
        print(json.dumps({"summary": summary, "nodes": infos}, ensure_ascii=False, indent=2))
        return 0

    _say(f"集群汇总(可用作算单元): {nodes_ok} 台在线", color="bold")
    _say(f"  总 CPU 核数   : {total_cores}")
    _say(f"  总内存        : {summary['total_memory_gb']} GB")
    _say(f"  平均 1 分钟负载: {summary['avg_load_1m']}")
    _say(f"  总磁盘        : {summary['total_disk_gb']} GB (已用 {summary['disk_used_gb']} GB)")
    return 0


def _cmd_scan(args: argparse.Namespace) -> int:
    try:
        addrs = expand_target(args.cidr)
    except ValueError as exc:
        _die(str(exc))
    if addrs == ["all"]:
        _die("请给出网段,如 192.168.81.0/24")
    _say(f"扫描 {len(addrs)} 个地址 ...", color="dim")
    found = [
        addr for addr in addrs if check_reachable(Host(ip=addr, port=args.port), timeout=2)
    ]
    for addr in found:
        _say(f"  {addr}:{args.port} 开放 SSH", color="green")
    _say(f"共发现 {len(found)} 台", color="bold")
    return 0


def _print_report(
    report: tasks.DispatchReport,
    *,
    show_output: bool,
    json_output: bool,
) -> int:
    if json_output:
        payload = {
            "command": report.command,
            "results": [
                {
                    "host": r.host,
                    "ip": r.ip,
                    "exit_code": r.exit_code,
                    "stdout": r.stdout,
                    "stderr": r.stderr,
                    "error": r.error,
                    "duration": round(r.duration, 2),
                }
                for r in report.results
            ],
        }
        print(json.dumps(payload, ensure_ascii=False, indent=2))
    else:
        _say(f"命令: {report.command}", color="bold")
        for r in report.results:
            mark = _c("✓", "green", True) if r.ok else _c("✗", "red", True)
            head = f"[{mark}] {r.host} (exit={r.exit_code}, {r.duration:.1f}s)"
            if r.error:
                head += f"  {r.error}"
            _say(head)
            if show_output:
                if r.stdout.strip():
                    _say(_indent(r.stdout.rstrip()), color="dim")
                if r.stderr.strip() and not r.ok:
                    _say(_indent(r.stderr.rstrip()), color="dim")
    total, ok = report.total, len(report.succeeded)
    color = "green" if ok == total else ("yellow" if ok else "red")
    _say(f"完成: {ok}/{total} 台成功", color=color)
    return 0 if ok == total else 1


def _indent(text: str, prefix: str = "    | ") -> str:
    return "\n".join(prefix + line for line in text.splitlines())


# ---------------------------------------------------------------- 参数定义

def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="bzt",
        description="八阵图:批量管理主机资源,向多台机器分发命令与任务",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog=(
            "目标写法示例:\n"
            "  192.168.81.42            单台主机\n"
            "  192.168.81.0/24          整个网段(自动探测,跳过不可达)\n"
            "  192.168.81.1,43,44       压缩写法\n"
            "  node1=192.168.81.42      给主机起名字\n"
            "  前军                      已定义的阵（bzt formation add）\n"
            "  all                       所有已配置主机\n"
        ),
    )
    parser.add_argument("--version", action="version", version=f"八阵图 {__version__}")
    parser.add_argument(
        "-u", "--user", help="SSH 用户(覆盖配置 defaults)"
    )
    parser.add_argument(
        "-p", "--password", help="SSH 密码(覆盖配置 defaults;需要 sshpass)"
    )
    parser.add_argument(
        "--port", type=int, default=0, help="SSH 端口(默认取配置或 22)"
    )
    parser.add_argument(
        "-j", "--jobs", type=int, default=16, metavar="N", help="并发主机数(默认 16)"
    )
    parser.add_argument(
        "--timeout", type=float, default=120.0, metavar="秒", help="单机超时(默认 120)"
    )
    parser.add_argument(
        "--backend",
        choices=["auto", "ssh", "paramiko"],
        default="auto",
        help="SSH 后端(默认 auto:系统 ssh 优先)",
    )
    parser.add_argument("--json", action="store_true", help="以 JSON 输出结果")

    sub = parser.add_subparsers(dest="command", required=True)

    # hosts
    p_hosts = sub.add_parser("hosts", help="管理主机清单")
    hs = p_hosts.add_subparsers(dest="action", required=True)
    p_add = hs.add_parser("add", help="添加一台主机")
    p_add.add_argument("ip")
    p_add.add_argument("--name")
    p_add.add_argument("--user")
    p_add.add_argument("--password")
    p_add.add_argument("--port", type=int, default=22)
    p_add.add_argument("--tag", action="append", help="分组标签,可多次")
    p_rm = hs.add_parser("remove", help="删除一台主机")
    p_rm.add_argument("ip")
    hs.add_parser("list", help="列出已配置主机")
    p_hosts.set_defaults(func=_cmd_hosts)

    # formation
    p_form = sub.add_parser("formation", help="管理“阵”（主机的命名组合）")
    fs = p_form.add_subparsers(dest="action", required=True)
    p_fadd = fs.add_parser("add", help="创建或覆盖一个阵")
    p_fadd.add_argument("name", help="阵名，如“前军”")
    p_fadd.add_argument(
        "members",
        nargs="+",
        help="成员写法：IP、网段、压缩写法，可混合",
    )
    p_fadd.add_argument("--desc", help="一句话说明这个阵的用途")
    p_frm = fs.add_parser("remove", help="删除一个阵")
    p_frm.add_argument("name")
    p_flist = fs.add_parser("list", help="列出全部阵")
    p_fshow = fs.add_parser("show", help="查看某个阵展开后的主机列表")
    p_fshow.add_argument("name")
    p_form.set_defaults(func=_cmd_formations)

    # snapshot
    p_snap = sub.add_parser("snapshot", help="采集多台主机的资源信息")
    p_snap.add_argument("targets", nargs="*", help="目标(默认 all)")
    p_snap.add_argument(
        "--no-probe", action="store_true", help="网段目标不做存活探测"
    )
    p_snap.add_argument("-v", "--verbose", action="store_true")
    p_snap.set_defaults(func=_cmd_snapshot)

    # run
    p_run = sub.add_parser("run", help="在多台主机上并发执行命令")
    # targets 和 command 合并为一个 REMAINDER 参数,在 _cmd_run 里手工切分 "--"
    p_run.add_argument(
        "args",
        nargs=argparse.REMAINDER,
        help="目标列表 -- 要执行的命令",
    )
    p_run.add_argument("-q", "--quiet", action="store_true", help="不显示远端输出")
    p_run.set_defaults(func=_cmd_run)

    # script
    p_script = sub.add_parser("script", help="把本地脚本下发到多台主机执行")
    p_script.add_argument("targets", nargs="*")
    p_script.add_argument("-f", "--file", required=True, help="本地脚本路径")
    p_script.add_argument("-q", "--quiet", action="store_true")
    p_script.set_defaults(func=_cmd_script)

    # push / pull
    for name, help_text in (
        ("push", "把本地文件分发到多台主机"),
        ("pull", "从多台主机回收文件到本地目录"),
    ):
        p = sub.add_parser(name, help=help_text)
        p.add_argument("targets", nargs="+")
        if name == "push":
            p.add_argument("local", help="本地文件路径")
            p.add_argument("remote", help="远端目标路径")
        else:
            p.add_argument("remote", help="远端文件路径")
            p.add_argument("local", help="本地目录路径(自动创建)")
        p.set_defaults(func=lambda a, n=name: _cmd_file_transfer(a, n))

    # aggregate
    p_agg = sub.add_parser(
        "aggregate", help="把一个阵/多台的资源汇总成集群总表(抽象成更大算力单元)"
    )
    p_agg.add_argument("targets", nargs="*", help="目标(默认 all)")
    p_agg.add_argument(
        "--no-probe", action="store_true", help="网段目标不做存活探测"
    )
    p_agg.set_defaults(func=_cmd_aggregate)

    # scan
    p_scan = sub.add_parser("scan", help="扫描网段内开放 SSH 的主机")
    p_scan.add_argument("cidr", help="如 192.168.81.0/24")
    p_scan.set_defaults(func=_cmd_scan)

    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(list(sys.argv[1:] if argv is None else argv))
    return _dispatch(args)


def _dispatch(args: argparse.Namespace) -> int:
    try:
        return args.func(args)
    except KeyboardInterrupt:
        _say("\n已中断", color="yellow")
        return 130


if __name__ == "__main__":
    raise SystemExit(main())