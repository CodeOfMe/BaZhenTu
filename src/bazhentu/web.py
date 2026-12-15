"""八阵图 Web 服务:浏览器里查看与管理所有可管理的资源。

零第三方依赖,基于标准库 :mod:`http.server`。启动方式::

    bzt serve --port 8800

提供的接口(JSON):

- ``GET  /api/hosts``       主机清单(已配置)
- ``GET  /api/formations``  阵清单
- ``GET  /api/snapshot?target=...``   资源快照(逗号分隔多目标)
- ``GET  /api/aggregate?target=...``  集群资源汇总
- ``POST /api/run``         批量执行命令 {"targets": [...], "command": "..."}

页面 ``/`` 是一个单文件前端,轮询上述接口渲染仪表盘。
"""

from __future__ import annotations

import json
import urllib.parse
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

from . import __version__, config as cfg, fleet, monitor, resources, tasks
from .ssh import map_over_hosts

# 采集/汇总/执行共用的默认超时与并发
_TIMEOUT = 60.0
_JOBS = 16

# 实时指标的缓存时长(秒):多个浏览器同时打开时避免重复 SSH 采集
_LIVE_CACHE_TTL = 3.0
_live_cache: dict = {"ts": 0.0, "data": None}


def api_live(max_age: float = _LIVE_CACHE_TTL) -> dict:
    """实时指标:采集所有已配置主机的瞬时状态,带短时缓存。

    缓存只按时间失效,不按目标区分:仪表盘始终展示全部主机,
    缓存命中时直接返回上次结果,避免多客户端并发重复采集。
    """
    import time

    now = time.monotonic()
    if _live_cache["data"] is not None and now - _live_cache["ts"] < max_age:
        return _live_cache["data"]
    hosts = cfg.load_hosts()
    metrics = monitor.collect_live_many(hosts, max_workers=_JOBS)
    payload = {
        "server_time": time.time(),
        "nodes": [monitor.to_dict(m) for m in metrics],
    }
    _live_cache["ts"] = now
    _live_cache["data"] = payload
    return payload


# ---------------------------------------------------------------- API 实现

def api_hosts() -> dict:
    """主机清单(隐藏密码)。"""
    hosts = []
    for h in cfg.load_hosts():
        hosts.append(
            {
                "name": h.name,
                "ip": h.ip,
                "port": h.port,
                "user": h.user,
                "has_password": bool(h.password),
                "tags": h.tags,
            }
        )
    return {"hosts": hosts}


def api_host_update(payload: dict) -> dict:
    """手动更新一台主机的连接信息(账户/密码/端口/名字/标签)。

    payload: {ip, name?, user?, password?, port?, tags?}。字段缺省时
    保持原值;password 传空字符串表示清除密码(改用密钥)。
    更新后立即验证登录,返回验证结果。
    """
    from .ssh import run_command

    ip = (payload.get("ip") or "").strip()
    if not ip:
        raise ValueError("缺少 ip")
    old = next((h for h in cfg.load_hosts() if h.ip == ip), None)
    if old is None:
        raise ValueError(f"未登记的主机: {ip}")
    name = payload.get("name", old.name)
    user = payload.get("user", old.user)
    port = int(payload.get("port", old.port))
    tags = payload.get("tags", old.tags)
    if "password" in payload:
        pw = payload["password"]
        password = pw if pw else None  # 空字符串清除密码
    else:
        password = old.password
    saved = cfg.add_host(
        ip,
        name=name,
        user=user,
        password=password,
        port=port,
        tags=tags,
    )
    # 更新后立即验证登录(同时会触发 host key 自动修复)
    result = run_command(saved, "true", timeout=15)
    return {
        "ok": result.ok,
        "ip": ip,
        "error": result.error,
        "message": "登录验证通过" if result.ok else f"登录验证失败: {result.error}",
    }


def api_hosts_refresh() -> dict:
    """手动触发一次全部主机的连接验证(更新在线状态)。"""
    from .ssh import check_reachable

    results = []
    for h in cfg.load_hosts():
        ok = check_reachable(h, timeout=5)
        results.append({"ip": h.ip, "name": h.name, "reachable": ok})
    return {"results": results}


# 定时自动更新:后台线程定期重验证主机可达性,结果存入共享状态
_refresh_state = {"enabled": False, "interval": 60, "last": None, "thread": None}


def _refresh_loop():
    import time

    while _refresh_state["enabled"]:
        results = api_hosts_refresh()["results"]
        _refresh_state["last"] = {"time": time.time(), "results": results}
        time.sleep(_refresh_state["interval"])


def api_refresh_config(payload: dict) -> dict:
    """开启/关闭定时自动更新,或调整间隔。payload: {enabled, interval?}。"""
    import threading

    if "enabled" in payload:
        _refresh_state["enabled"] = bool(payload["enabled"])
    if "interval" in payload:
        _refresh_state["interval"] = max(10, int(payload["interval"]))
    if _refresh_state["enabled"] and _refresh_state["thread"] is None:
        t = threading.Thread(target=_refresh_loop, daemon=True)
        _refresh_state["thread"] = t
        t.start()
    elif not _refresh_state["enabled"] and _refresh_state["thread"] is not None:
        _refresh_state["thread"] = None  # 循环自行退出
    return {
        "enabled": _refresh_state["enabled"],
        "interval": _refresh_state["interval"],
        "last": _refresh_state["last"],
    }


def api_formations() -> dict:
    """阵清单(含成员写法)。"""
    return {
        "formations": [
            {"name": f.name, "members": f.members, "desc": f.desc}
            for f in cfg.load_formations()
        ]
    }


def _parse_targets(query: str) -> list[str]:
    """从查询串解析目标列表:``?target=a,b`` 或 ``?target=a&target=b``。"""
    parsed = urllib.parse.parse_qs(query)
    raw: list[str] = []
    for value in parsed.get("target", []):
        raw.extend(x.strip() for x in value.split(",") if x.strip())
    if not raw:
        raw = ["all"]
    return raw


def api_snapshot(query: str) -> dict:
    """资源快照:每个目标一台主机,返回解析后的摘要列表。"""
    targets = _parse_targets(query)
    hosts = fleet.resolve_targets(targets, probe=False)
    snaps = map_over_hosts(
        hosts,
        lambda h: resources.collect_snapshot(h, timeout=_TIMEOUT),
        max_workers=_JOBS,
    )
    return {"nodes": [resources.summarize(s) for s in snaps]}


def api_aggregate(query: str) -> dict:
    """集群汇总:总核数、总内存、平均负载、总磁盘。"""
    data = api_snapshot(query)
    nodes = data["nodes"]
    total_cores = 0
    total_mem_mb = 0
    total_disk_gb = 0.0
    disk_used_gb = 0.0
    nodes_ok = 0
    load_sum = 0.0
    for info in nodes:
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
                disk_used_gb += used
        load = info.get("load_average")
        if load:
            load_sum += load["1m"]
    return {
        "summary": {
            "units": nodes_ok,
            "total_cores": total_cores,
            "total_memory_gb": round(total_mem_mb / 1024, 1),
            "avg_load_1m": round(load_sum / nodes_ok, 2) if nodes_ok else None,
            "total_disk_gb": round(total_disk_gb, 1),
            "disk_used_gb": round(disk_used_gb, 1),
        },
        "nodes": nodes,
    }


def api_run(payload: dict) -> dict:
    """批量执行命令:``{"targets": [...], "command": "..."}``。"""
    targets = payload.get("targets") or ["all"]
    command = (payload.get("command") or "").strip()
    if not command:
        raise ValueError("命令不能为空")
    hosts = fleet.resolve_targets(targets, probe=False)
    report = tasks.dispatch_command(
        hosts, command, timeout=_TIMEOUT, max_workers=_JOBS
    )
    return {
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
                "ok": r.ok,
            }
            for r in report.results
        ],
    }


# ---------------------------------------------------------------- HTTP 处理

class BztHandler(BaseHTTPRequestHandler):
    """把 /api/* 路由到上面的函数,其余路径返回单页前端。"""

    server_version = f"BaZhenTu/{__version__}"

    def log_message(self, fmt, *args):  #  quieter
        pass

    def _send(self, code: int, body: bytes, ctype: str) -> None:
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(body)

    def _send_json(self, code: int, obj) -> None:
        body = json.dumps(obj, ensure_ascii=False).encode("utf-8")
        self._send(code, body, "application/json; charset=utf-8")

    def do_GET(self):  # noqa: N802
        parsed = urllib.parse.urlparse(self.path)
        path = parsed.path
        try:
            if path == "/api/hosts":
                return self._send_json(200, api_hosts())
            if path == "/api/formations":
                return self._send_json(200, api_formations())
            if path == "/api/snapshot":
                return self._send_json(200, api_snapshot(parsed.query))
            if path == "/api/aggregate":
                return self._send_json(200, api_aggregate(parsed.query))
            if path == "/api/live":
                return self._send_json(200, api_live())
            if path in ("/", "/index.html"):
                return self._send(200, PAGE.encode("utf-8"), "text/html; charset=utf-8")
            self._send_json(404, {"error": f"未知路径: {path}"})
        except ValueError as exc:
            self._send_json(400, {"error": str(exc)})
        except Exception as exc:  # 兜底,避免单个请求打挂服务
            self._send_json(500, {"error": f"内部错误: {exc}"})

    def do_POST(self):  # noqa: N802
        parsed = urllib.parse.urlparse(self.path)
        routes = {
            "/api/run": api_run,
            "/api/hosts/update": api_host_update,
            "/api/hosts/refresh": lambda p: api_hosts_refresh(),
            "/api/refresh/config": api_refresh_config,
        }
        handler = routes.get(parsed.path)
        if handler is None:
            return self._send_json(404, {"error": f"未知路径: {parsed.path}"})
        try:
            length = int(self.headers.get("Content-Length") or 0)
            raw = self.rfile.read(length) if length else b"{}"
            payload = json.loads(raw.decode("utf-8"))
            self._send_json(200, handler(payload))
        except ValueError as exc:
            self._send_json(400, {"error": str(exc)})
        except Exception as exc:
            self._send_json(500, {"error": f"内部错误: {exc}"})


def serve(host: str = "127.0.0.1", port: int = 8800) -> ThreadingHTTPServer:
    """创建(不启动)Web 服务,便于测试注入端口 0。"""
    return ThreadingHTTPServer((host, port), BztHandler)


def run_forever(
    host: str = "127.0.0.1",
    port: int = 8800,
    *,
    open_browser: bool = False,
) -> None:
    """启动服务并阻塞,Ctrl-C 退出。

    Args:
        open_browser: 服务就绪后在本机默认浏览器打开页面。
    """
    httpd = serve(host, port)
    actual = httpd.server_address[1]
    print(f"八阵图 Web 已启动: http://{host}:{actual}/  (Ctrl-C 退出)")
    if open_browser:
        open_browser_tab(host, actual)
    try:
        httpd.serve_forever()
    except KeyboardInterrupt:
        print("\n已停止")
    finally:
        httpd.server_close()


def open_browser_tab(host: str, port: int) -> None:
    """在本机默认浏览器打开页面(标准库 webbrowser,零依赖)。

    host 为 0.0.0.0 时浏览器要用 127.0.0.1 访问;打不开也不报错,
    只提示手动访问地址。
    """
    import webbrowser

    # 监听 0.0.0.0 时,浏览器用回环地址访问
    browse_host = "127.0.0.1" if host in ("0.0.0.0", "") else host
    url = f"http://{browse_host}:{port}/"
    try:
        if not webbrowser.open(url):
            print(f"浏览器未自动打开,请手动访问: {url}")
    except Exception:
        print(f"浏览器未自动打开,请手动访问: {url}")


# ---------------------------------------------------------------- 单页前端

PAGE = """<!doctype html>
<html lang="zh">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>八阵图 · 实时监控</title>
<style>
  :root {
    --bg: #0b1020; --panel: #141b2e; --panel2: #1c2740; --line: #2a3550;
    --text: #d7dce8; --dim: #8a93a8;
    --ok: #3fb96c; --warn: #d29922; --bad: #e5534b; --accent: #58a6ff;
    --offline: #555f75;
  }
  * { box-sizing: border-box; }
  body {
    margin: 0; background: var(--bg); color: var(--text);
    font: 14px/1.5 -apple-system, "PingFang SC", "Microsoft YaHei", sans-serif;
  }
  header {
    position: sticky; top: 0; z-index: 10;
    display: flex; align-items: center; gap: 14px;
    padding: 12px 20px; background: var(--panel);
    border-bottom: 1px solid var(--line);
  }
  header h1 { font-size: 17px; margin: 0; letter-spacing: 2px; }
  header .sub { color: var(--dim); font-size: 12px; }
  header .spacer { flex: 1; }
  .pill {
    font-size: 12px; padding: 3px 10px; border-radius: 12px;
    border: 1px solid var(--line); color: var(--dim);
  }
  .pill.on { color: var(--ok); border-color: var(--ok); }
  .pill.off { color: var(--bad); border-color: var(--bad); }
  main { padding: 16px 20px 60px; max-width: 1280px; margin: 0 auto; }
  h2 {
    font-size: 14px; margin: 22px 0 10px; color: var(--accent);
    border-left: 3px solid var(--accent); padding-left: 8px;
  }
  .grid {
    display: grid; gap: 12px;
    grid-template-columns: repeat(auto-fill, minmax(280px, 1fr));
  }
  /* 行末只剩一台时让它占满整行,避免右侧留大片空白 */
  .card.lonely {
    grid-column: 1 / -1;
  }
  .card.lonely .card-body { max-width: 720px; }
  .card {
    background: var(--panel); border: 1px solid var(--line);
    border-radius: 10px; padding: 12px 14px; position: relative;
  }
  .card.offline { opacity: .55; }
  .card .head { display: flex; align-items: baseline; gap: 8px; margin-bottom: 8px; flex-wrap: wrap; }
  .card .name { font-weight: 600; font-size: 14px; }
  .card .hostname { color: var(--accent); font-size: 12px; font-family: ui-monospace, monospace; }
  .card .ip { color: var(--dim); font-size: 12px; }
  .dot { width: 9px; height: 9px; border-radius: 50%; margin-left: auto; }
  .dot.on { background: var(--ok); box-shadow: 0 0 6px var(--ok); }
  .dot.off { background: var(--bad); }
  .metric { margin: 7px 0; }
  .metric .label {
    display: flex; justify-content: space-between;
    font-size: 12px; color: var(--dim); margin-bottom: 3px;
  }
  .metric .label .val { color: var(--text); font-variant-numeric: tabular-nums; }
  .bar { height: 7px; background: var(--panel2); border-radius: 4px; overflow: hidden; }
  .bar .fill { height: 100%; border-radius: 4px; transition: width .4s; }
  .fill.ok { background: var(--ok); }
  .fill.warn { background: var(--warn); }
  .fill.bad { background: var(--bad); }
  .loadline { font-size: 12px; color: var(--dim); font-variant-numeric: tabular-nums; }
  .loadline b { color: var(--text); font-size: 13px; }
  canvas.spark { width: 100%; height: 34px; margin-top: 6px; display: block; }
  .cpuinfo { font-size: 11px; color: var(--dim); margin-top: 6px;
    white-space: nowrap; overflow: hidden; text-overflow: ellipsis; }
  .errline { font-size: 12px; color: var(--bad); margin-top: 6px; }
  .totals {
    display: grid; gap: 12px;
    grid-template-columns: repeat(auto-fill, minmax(210px, 1fr));
  }
  .tcard {
    background: var(--panel); border: 1px solid var(--line);
    border-radius: 10px; padding: 12px 14px;
  }
  .tcard .k { color: var(--dim); font-size: 12px; margin-bottom: 4px; }
  .tcard .v { font-size: 21px; font-weight: 600; font-variant-numeric: tabular-nums; }
  .tcard .v small { font-size: 12px; color: var(--dim); font-weight: 400; }
  .tcard .bar { margin-top: 8px; }
  button, select, input[type=text] {
    background: var(--panel2); color: var(--text); border: 1px solid var(--line);
    border-radius: 6px; padding: 6px 12px; font-size: 13px;
  }
  button { cursor: pointer; }
  button:hover { border-color: var(--accent); }
  button:disabled { opacity: .5; cursor: default; }
  .row { display: flex; gap: 10px; align-items: center; flex-wrap: wrap; margin-bottom: 10px; }
  table { border-collapse: collapse; width: 100%; }
  th, td { text-align: left; padding: 6px 10px; border-bottom: 1px solid var(--line); font-size: 13px; }
  th { color: var(--dim); font-weight: 500; }
  pre {
    background: var(--panel); border: 1px solid var(--line); border-radius: 6px;
    padding: 10px; overflow-x: auto; font-size: 12px; margin: 6px 0;
    white-space: pre-wrap; word-break: break-all;
  }
  .ok { color: var(--ok); } .bad { color: var(--bad); } .warn { color: var(--warn); }
  .dim { color: var(--dim); }
  .tag { display: inline-block; background: var(--panel2); border: 1px solid var(--line);
    border-radius: 10px; padding: 0 8px; font-size: 12px; color: var(--dim); margin-right: 4px; }
  details { margin-top: 8px; }
  summary { cursor: pointer; color: var(--dim); font-size: 13px; }
</style>
</head>
<body>
<header>
  <h1 data-i18n="title">八阵图 · 实时监控</h1>
  <span class="sub" data-i18n="subtitle">集群实时监控</span>
  <span class="spacer"></span>
  <select id="lang-select" title="Language" style="font-size:12px;padding:3px 6px"></select>
  <span class="pill" id="conn" data-i18n="connConnecting">连接中…</span>
  <span class="pill" id="clock"></span>
</header>
<main>
  <h2><span data-i18n="totals">集群总量</span> <span class="dim" id="totals-time" style="font-weight:400"></span></h2>
  <div class="totals" id="totals"><span class="dim" data-i18n="collecting">采集中…</span></div>

  <h2><span data-i18n="live">实时总览</span> <span class="dim" id="summary" style="font-weight:400"></span>
    <label class="dim" style="font-weight:400;font-size:13px;margin-left:12px">
      <input type="checkbox" id="chk-offline"> <span data-i18n="showOffline">显示离线节点</span>
    </label>
  </h2>
  <div class="grid" id="grid"><span class="dim" data-i18n="loading">加载中…</span></div>

  <details>
    <summary data-i18n="details">主机清单 / 阵 / 资源采集 / 命令分发</summary>
    <h2 data-i18n="hosts">主机清单</h2>
    <div class="row" style="margin-bottom:8px">
      <button id="btn-refresh-hosts" data-i18n="refreshHosts">刷新全部连接</button>
      <label class="dim" style="font-weight:400;font-size:13px">
        <input type="checkbox" id="chk-auto-refresh"> <span data-i18n="autoRefresh">定时自动更新</span>
      </label>
      <select id="sel-refresh-interval" style="font-size:12px;padding:3px 6px">
        <option value="30" data-i18n="interval30">每 30 秒</option>
        <option value="60" selected data-i18n="interval60">每 60 秒</option>
        <option value="300" data-i18n="interval300">每 5 分钟</option>
        <option value="600" data-i18n="interval600">每 10 分钟</option>
      </select>
      <span class="dim" id="refresh-status" style="font-size:12px"></span>
    </div>
    <div id="host-edit-panel" style="display:none"></div>
    <div id="hosts-table"><span class="dim" data-i18n="loading">加载中…</span></div>
    <h2 data-i18n="formations">阵</h2>
    <div id="formations"><span class="dim" data-i18n="loading">加载中…</span></div>
    <h2 data-i18n="snapshot">资源详情(完整快照)</h2>
    <div class="row">
      <label><span data-i18n="target">目标</span> <select id="snap-target"></select></label>
      <button id="btn-snap" data-i18n="collectSnap">采集快照</button>
    </div>
    <div id="snap-out"><span class="dim" data-i18n="snapHint">选择目标后点“采集快照”</span></div>
    <h2 data-i18n="dispatch">命令分发</h2>
    <div class="row">
      <label><span data-i18n="target">目标</span> <select id="run-target"></select></label>
      <input type="text" id="run-cmd" data-i18n="cmdPlaceholder" data-i18n-attr="placeholder" placeholder="要执行的命令,如 uptime" size="40">
      <button id="btn-run" data-i18n="run">执行</button>
    </div>
    <div id="run-out"></div>
  </details>
</main>

<script>
// ---------- i18n:多语言支持(中/英/日/法/俄/德/西/葡/意/韩) ----------
// 翻译表:每种语言一个对象,键名一致;缺失键回退到英文
const I18N = {
  zh: {
    title: "八阵图 · 实时监控",
    subtitle: "集群实时监控",
    connConnecting: "连接中…",
    connLive: "实时刷新中",
    connOff: "连接断开",
    totals: "集群总量",
    totalsTime: "基于 {n} 台在线主机,随实时刷新更新",
    live: "实时总览",
    showOffline: "显示离线节点",
    loading: "加载中…",
    collecting: "采集中…",
    noOnline: "当前没有在线节点(勾选“显示离线节点”可查看离线主机)",
    hosts: "主机清单",
    formations: "阵",
    snapshot: "资源详情(完整快照)",
    dispatch: "命令分发",
    details: "主机清单 / 阵 / 资源采集 / 命令分发",
    target: "目标",
    allHosts: "all（所有已配置主机）",
    collectSnap: "采集快照",
    snapHint: "选择目标后点“采集快照”",
    cmdPlaceholder: "要执行的命令,如 uptime",
    run: "执行",
    name: "名字",
    address: "地址",
    user: "用户",
    port: "端口",
    tags: "标签",
    formationName: "阵名",
    members: "成员",
    desc: "说明",
    noHosts: "暂无已配置主机",
    noFormations: "暂无阵",
    snapRunning: "采集进行中…",
    unreachable: "不可达",
    connectedButFail: "已连接但采集失败",
    hostname: "主机名",
    os: "系统",
    loadAvg: "负载",
    memory: "内存",
    disk: "磁盘",
    unknown: "未知",
    none: "无",
    enterCommand: "请输入命令",
    running: "执行中…",
    command: "命令",
    initFail: "初始化失败",
    fetchFail: "拉取失败",
    onlineNodes: "在线节点",
    units: "台",
    totalCores: "总 CPU 核心",
    cores: "核",
    memUsed: "内存",
    storage: "存储",
    gbUsed: "GB 已用",
    clusterLoad: "集群负载比例",
    loadPerCore: "负载/核数均值",
    gpu: "显卡",
    gpuDriver: "块(其中 {n} 块有驱动详情)",
    gpuLspci: "块(仅 lspci 计数)",
    gpuMemUsed: "显存已用/总量",
    gpuAvgUtil: "GPU 平均利用率",
    gpuDriverCards: "有驱动数据的卡",
    hiddenOffline: "(已隐藏 {n} 台离线)",
    refreshEvery: "每 {n} 秒刷新",
    offlinePrefix: "离线:",
    cannotConnect: "无法连接",
    load1m: "负载(1 分钟)",
    load5m: "5 分钟",
    load15m: "15 分钟",
    coresUnit: "核",
    diskRoot: "磁盘(根分区)",
    gpuUtil1: "GPU 利用率",
    gpuUtilN: "GPU{i} 利用率",
    gpuMem: "显存",
    gpuHint: "显卡 {n} 块(无驱动详情)",
    network: "网络",
    cumulative: "累计",
    procs: "进程数",
    collectTime: "采集耗时",
    cpu: "CPU",
    hostnameTitle: "主机名",
    language: "语言",
    password: "密码",
    save: "保存",
    cancel: "取消",
    actions: "操作",
    editHost: "编辑",
    passUnchanged: "留空则不变",
    saving: "保存中…",
    updateOk: "更新并验证通过",
    updateFail: "更新失败",
    refreshing: "刷新中…",
    refreshDone: "刷新完成",
    refreshHosts: "刷新全部连接",
    autoRefresh: "定时自动更新",
    interval30: "每 30 秒",
    interval60: "每 60 秒",
    interval300: "每 5 分钟",
    interval600: "每 10 分钟",
  },
  en: {
    title: "BaZhenTu · Live Monitor",
    subtitle: "Cluster live monitoring",
    connConnecting: "Connecting…",
    connLive: "Live refresh",
    connOff: "Connection lost",
    totals: "Cluster totals",
    totalsTime: "Based on {n} online hosts, updates live",
    live: "Live overview",
    showOffline: "Show offline nodes",
    loading: "Loading…",
    collecting: "Collecting…",
    noOnline: "No online nodes (check \\\"Show offline nodes\\\" to view offline hosts)",
    hosts: "Host list",
    formations: "Formations",
    snapshot: "Resource details (full snapshot)",
    dispatch: "Command dispatch",
    details: "Host list / Formations / Snapshots / Dispatch",
    target: "Target",
    allHosts: "all (all configured hosts)",
    collectSnap: "Collect snapshot",
    snapHint: "Pick a target then click \\"Collect snapshot\\"",
    cmdPlaceholder: "Command to run, e.g. uptime",
    run: "Run",
    name: "Name",
    address: "Address",
    user: "User",
    port: "Port",
    tags: "Tags",
    formationName: "Formation name",
    members: "Members",
    desc: "Description",
    noHosts: "No configured hosts",
    noFormations: "No formations",
    snapRunning: "Collecting…",
    unreachable: "Unreachable",
    connectedButFail: "Connected but collection failed",
    hostname: "Hostname",
    os: "OS",
    loadAvg: "Load",
    memory: "Memory",
    disk: "Disk",
    unknown: "Unknown",
    none: "None",
    enterCommand: "Enter a command",
    running: "Running…",
    command: "Command",
    initFail: "Init failed",
    fetchFail: "Fetch failed",
    onlineNodes: "Online nodes",
    units: "hosts",
    totalCores: "Total CPU cores",
    cores: "cores",
    memUsed: "Memory",
    storage: "Storage",
    gbUsed: "GB used",
    clusterLoad: "Cluster load ratio",
    loadPerCore: "load/cores mean",
    gpu: "GPUs",
    gpuDriver: "{n} cards (with driver details)",
    gpuLspci: "cards (lspci count only)",
    gpuMemUsed: "VRAM used/total",
    gpuAvgUtil: "GPU average utilization",
    gpuDriverCards: "cards with driver data",
    hiddenOffline: "({n} offline hidden)",
    refreshEvery: "refresh every {n}s",
    offlinePrefix: "Offline:",
    cannotConnect: "cannot connect",
    load1m: "Load (1 min)",
    load5m: "5 min",
    load15m: "15 min",
    coresUnit: "cores",
    diskRoot: "Disk (root partition)",
    gpuUtil1: "GPU utilization",
    gpuUtilN: "GPU{i} utilization",
    gpuMem: "VRAM",
    gpuHint: "{n} GPU(s) (no driver details)",
    network: "Network",
    cumulative: "cumulative",
    procs: "Processes",
    collectTime: "collect time",
    cpu: "CPU",
    hostnameTitle: "Hostname",
    language: "Language",
    password: "Password",
    save: "Save",
    cancel: "Cancel",
    actions: "Actions",
    editHost: "Edit",
    passUnchanged: "leave blank to keep",
    saving: "Saving…",
    updateOk: "Updated and verified",
    updateFail: "Update failed",
    refreshing: "Refreshing…",
    refreshDone: "Refresh done",
    refreshHosts: "Refresh all connections",
    autoRefresh: "Auto refresh",
    interval30: "Every 30s",
    interval60: "Every 60s",
    interval300: "Every 5 min",
    interval600: "Every 10 min",
  },
  ja: {
    title: "八阵図 · リアルタイム監視",
    subtitle: "クラスタリアルタイム監視",
    connConnecting: "接続中…",
    connLive: "リアルタイム更新中",
    connOff: "接続切断",
    totals: "クラスタ合計",
    totalsTime: "オンライン {n} ホスト基于、随時更新",
    live: "リアルタイム概要",
    showOffline: "オフラインノードを表示",
    loading: "読み込み中…",
    collecting: "収集中…",
    noOnline: "オンラインノードがありません(「オフラインノードを表示」にチェックでオフラインホストも表示)",
    hosts: "ホスト一覧",
    formations: "陣",
    snapshot: "リソース詳細(完全スナップショット)",
    dispatch: "コマンド配信",
    details: "ホスト一覧 / 陣 / スナップショット / コマンド配信",
    target: "ターゲット",
    allHosts: "all(設定済み全ホスト)",
    collectSnap: "スナップショット収集",
    snapHint: "ターゲットを選んで「スナップショット収集」をクリック",
    cmdPlaceholder: "実行するコマンド(例: uptime)",
    run: "実行",
    name: "名前",
    address: "アドレス",
    user: "ユーザー",
    port: "ポート",
    tags: "タグ",
    formationName: "陣名",
    members: "メンバー",
    desc: "説明",
    noHosts: "設定済みホストなし",
    noFormations: "陣なし",
    snapRunning: "収集中…",
    unreachable: "到達不可",
    connectedButFail: "接続したが収集失敗",
    hostname: "ホスト名",
    os: "OS",
    loadAvg: "負荷",
    memory: "メモリ",
    disk: "ディスク",
    unknown: "不明",
    none: "なし",
    enterCommand: "コマンドを入力してください",
    running: "実行中…",
    command: "コマンド",
    initFail: "初期化失敗",
    fetchFail: "取得失敗",
    onlineNodes: "オンラインノード",
    units: "台",
    totalCores: "総 CPU コア",
    cores: "コア",
    memUsed: "メモリ",
    storage: "ストレージ",
    gbUsed: "GB 使用中",
    clusterLoad: "クラスタ負荷比率",
    loadPerCore: "負荷/コア平均",
    gpu: "GPU",
    gpuDriver: "{n} 枚(ドライバー詳細あり)",
    gpuLspci: "枚(lspci カウントのみ)",
    gpuMemUsed: "VRAM 使用/合計",
    gpuAvgUtil: "GPU 平均使用率",
    gpuDriverCards: "ドラリバーデータのあるカード",
    hiddenOffline: "(オフライン {n} 台を隠す)",
    refreshEvery: "{n} 秒ごとに更新",
    offlinePrefix: "オフライン:",
    cannotConnect: "接続できません",
    load1m: "負荷(1 分)",
    load5m: "5 分",
    load15m: "15 分",
    coresUnit: "コア",
    diskRoot: "ディスク(ルートパーティション)",
    gpuUtil1: "GPU 使用率",
    gpuUtilN: "GPU{i} 使用率",
    gpuMem: "VRAM",
    gpuHint: "GPU {n} 枚(ドラリバー詳細なし)",
    network: "ネットワーク",
    cumulative: "累計",
    procs: "プロセス数",
    collectTime: "収集所要時間",
    cpu: "CPU",
    hostnameTitle: "ホスト名",
    language: "言語",
    password: "パスワード",
    save: "保存",
    cancel: "キャンセル",
    actions: "操作",
    editHost: "編集",
    passUnchanged: "空欄なら変更しない",
    saving: "保存中…",
    updateOk: "更新して検証しました",
    updateFail: "更新に失敗",
    refreshing: "更新中…",
    refreshDone: "更新完了",
    refreshHosts: "すべての接続を更新",
    autoRefresh: "自動更新",
    interval30: "30秒ごと",
    interval60: "60秒ごと",
    interval300: "5分ごと",
    interval600: "10分ごと",
  },
  fr: {
    title: "BaZhenTu · Surveillance en direct",
    subtitle: "Surveillance du cluster en direct",
    connConnecting: "Connexion…",
    connLive: "Actualisation en direct",
    connOff: "Connexion perdue",
    totals: "Totaux du cluster",
    totalsTime: "Basé sur {n} hôtes en ligne, mis à jour en direct",
    live: "Aperçu en direct",
    showOffline: "Afficher les nœuds hors ligne",
    loading: "Chargement…",
    collecting: "Collecte…",
    noOnline: "Aucun nœud en ligne (cochez « Afficher les nœuds hors ligne » pour voir les hôtes hors ligne)",
    hosts: "Liste des hôtes",
    formations: "Formations",
    snapshot: "Détails des ressources (instantané complet)",
    dispatch: "Diffusion de commandes",
    details: "Liste des hôtes / Formations / Instantanés / Diffusion",
    target: "Cible",
    allHosts: "all (tous les hôtes configurés)",
    collectSnap: "Collecter l'instantané",
    snapHint: "Choisissez une cible puis cliquez « Collecter l'instantané »",
    cmdPlaceholder: "Commande à exécuter, ex. uptime",
    run: "Exécuter",
    name: "Nom",
    address: "Adresse",
    user: "Utilisateur",
    port: "Port",
    tags: "Étiquettes",
    formationName: "Nom de la formation",
    members: "Membres",
    desc: "Description",
    noHosts: "Aucun hôte configuré",
    noFormations: "Aucune formation",
    snapRunning: "Collecte en cours…",
    unreachable: "Inaccessible",
    connectedButFail: "Connecté mais collecte échouée",
    hostname: "Nom d'hôte",
    os: "OS",
    loadAvg: "Charge",
    memory: "Mémoire",
    disk: "Disque",
    unknown: "Inconnu",
    none: "Aucun",
    enterCommand: "Saisissez une commande",
    running: "Exécution…",
    command: "Commande",
    initFail: "Échec de l'init",
    fetchFail: "Échec de la récupération",
    onlineNodes: "Nœuds en ligne",
    units: "hôtes",
    totalCores: "Cœurs CPU au total",
    cores: "cœurs",
    memUsed: "Mémoire",
    storage: "Stockage",
    gbUsed: "Go utilisés",
    clusterLoad: "Ratio de charge du cluster",
    loadPerCore: "moyenne charge/cœur",
    gpu: "GPU",
    gpuDriver: "{n} cartes (avec détails du pilote)",
    gpuLspci: "cartes (comptage lspci seul)",
    gpuMemUsed: "VRAM utilisée/total",
    gpuAvgUtil: "Utilisation moyenne du GPU",
    gpuDriverCards: "cartes avec données du pilote",
    hiddenOffline: "({n} hors ligne masqués)",
    refreshEvery: "actualisation toutes les {n} s",
    offlinePrefix: "Hors ligne :",
    cannotConnect: "connexion impossible",
    load1m: "Charge (1 min)",
    load5m: "5 min",
    load15m: "15 min",
    coresUnit: "cœurs",
    diskRoot: "Disque (partition racine)",
    gpuUtil1: "Utilisation GPU",
    gpuUtilN: "Utilisation GPU{i}",
    gpuMem: "VRAM",
    gpuHint: "{n} GPU (pas de détails du pilote)",
    network: "Réseau",
    cumulative: "cumul",
    procs: "Processus",
    collectTime: "durée de collecte",
    cpu: "CPU",
    hostnameTitle: "Nom d'hôte",
    language: "Langue",
    password: "Mot de passe",
    save: "Enregistrer",
    cancel: "Annuler",
    actions: "Actions",
    editHost: "Modifier",
    passUnchanged: "laisser vide pour conserver",
    saving: "Enregistrement…",
    updateOk: "Mis à jour et vérifié",
    updateFail: "Échec de la mise à jour",
    refreshing: "Actualisation…",
    refreshDone: "Actualisation terminée",
    refreshHosts: "Actualiser toutes les connexions",
    autoRefresh: "Actualisation auto",
    interval30: "Toutes les 30 s",
    interval60: "Toutes les 60 s",
    interval300: "Toutes les 5 min",
    interval600: "Toutes les 10 min",
  },
  ru: {
    title: "БаЧжэнЬу · Мониторинг в реальном времени",
    subtitle: "Мониторинг кластера в реальном времени",
    connConnecting: "Подключение…",
    connLive: "Обновление в реальном времени",
    connOff: "Соединение потеряно",
    totals: "Итоги кластера",
    totalsTime: "На основе {n} онлайн-хостов, обновляется в реальном времени",
    live: "Обзор в реальном времени",
    showOffline: "Показать офлайн-узлы",
    loading: "Загрузка…",
    collecting: "Сбор…",
    noOnline: "Нет онлайн-узлов (отметьте «Показать офлайн-узлы», чтобы увидеть офлайн-хосты)",
    hosts: "Список хостов",
    formations: "Формации",
    snapshot: "Детали ресурсов (полный снимок)",
    dispatch: "Диспетч команд",
    details: "Список хостов / Формации / Снимки / Диспетч",
    target: "Цель",
    allHosts: "all (все настроенные хосты)",
    collectSnap: "Собрать снимок",
    snapHint: "Выберите цель и нажмите «Собрать снимок»",
    cmdPlaceholder: "Команда для выполнения, например uptime",
    run: "Выполнить",
    name: "Имя",
    address: "Адрес",
    user: "Пользователь",
    port: "Порт",
    tags: "Метки",
    formationName: "Имя формации",
    members: "Участники",
    desc: "Описание",
    noHosts: "Нет настроенных хостов",
    noFormations: "Нет формаций",
    snapRunning: "Идёт сбор…",
    unreachable: "Недоступен",
    connectedButFail: "Подключено, но сбор не удался",
    hostname: "Имя хоста",
    os: "ОС",
    loadAvg: "Нагрузка",
    memory: "Память",
    disk: "Диск",
    unknown: "Неизвестно",
    none: "Нет",
    enterCommand: "Введите команду",
    running: "Выполняется…",
    command: "Команда",
    initFail: "Сбой инициализации",
    fetchFail: "Сбой выборки",
    onlineNodes: "Онлайн-узлы",
    units: "хостов",
    totalCores: "Всего ядер CPU",
    cores: "ядер",
    memUsed: "Память",
    storage: "Хранилище",
    gbUsed: "ГБ использовано",
    clusterLoad: "Доля нагрузки кластера",
    loadPerCore: "нагрузка/ядра в среднем",
    gpu: "GPU",
    gpuDriver: "{n} карт (с данными драйвера)",
    gpuLspci: "карт (только счёт lspci)",
    gpuMemUsed: "Видеопамять использовано/всего",
    gpuAvgUtil: "Средняя загрузка GPU",
    gpuDriverCards: "карты с данными драйвера",
    hiddenOffline: "(скрыто {n} офлайн)",
    refreshEvery: "обновление каждые {n} с",
    offlinePrefix: "Офлайн:",
    cannotConnect: "не подключиться",
    load1m: "Нагрузка (1 мин)",
    load5m: "5 мин",
    load15m: "15 мин",
    coresUnit: "ядер",
    diskRoot: "Диск (корневой раздел)",
    gpuUtil1: "Загрузка GPU",
    gpuUtilN: "Загрузка GPU{i}",
    gpuMem: "Видеопамять",
    gpuHint: "GPU {n} шт (без данных драйвера)",
    network: "Сеть",
    cumulative: "накопительно",
    procs: "Процессы",
    collectTime: "время сбора",
    cpu: "CPU",
    hostnameTitle: "Имя хоста",
    language: "Язык",
    password: "Пароль",
    save: "Сохранить",
    cancel: "Отмена",
    actions: "Действия",
    editHost: "Изменить",
    passUnchanged: "оставьте пустым, чтобы сохранить",
    saving: "Сохранение…",
    updateOk: "Обновлено и проверено",
    updateFail: "Ошибка обновления",
    refreshing: "Обновление…",
    refreshDone: "Обновление завершено",
    refreshHosts: "Обновить все подключения",
    autoRefresh: "Автообновление",
    interval30: "Каждые 30 с",
    interval60: "Каждые 60 с",
    interval300: "Каждые 5 мин",
    interval600: "Каждые 10 мин",
  },
  de: {
    title: "BaZhenTu · Live-Überwachung",
    subtitle: "Cluster Live-Überwachung",
    connConnecting: "Verbindung wird hergestellt…",
    connLive: "Live-Aktualisierung",
    connOff: "Verbindung verloren",
    totals: "Cluster-Gesamtsumme",
    totalsTime: "Basierend auf {n} Online-Hosts, live aktualisiert",
    live: "Live-Übersicht",
    showOffline: "Offline-Knoten anzeigen",
    loading: "Wird geladen…",
    collecting: "Erfassung…",
    noOnline: "Keine Online-Knoten (Aktivieren Sie «Offline-Knoten anzeigen», um Offline-Hosts zu sehen)",
    hosts: "Hostliste",
    formations: "Formationen",
    snapshot: "Ressourgendetails (vollständiger Snapshot)",
    dispatch: "Befehlsverteilung",
    details: "Hostliste / Formationen / Snapshots / Befehlsverteilung",
    target: "Ziel",
    allHosts: "all (alle konfigurierten Hosts)",
    collectSnap: "Snapshot erfassen",
    snapHint: "Ziel wählen und auf «Snapshot erfassen» klicken",
    cmdPlaceholder: "Auszuführender Befehl, z. B. uptime",
    run: "Ausführen",
    name: "Name",
    address: "Adresse",
    user: "Benutzer",
    port: "Port",
    tags: "Tags",
    formationName: "Name der Formation",
    members: "Mitglieder",
    desc: "Beschreibung",
    noHosts: "Keine konfigurierten Hosts",
    noFormations: "Keine Formationen",
    snapRunning: "Erfassung läuft…",
    unreachable: "Nicht erreichbar",
    connectedButFail: "Verbunden, aber Erfassung fehlgeschlagen",
    hostname: "Hostname",
    os: "BS",
    loadAvg: "Last",
    memory: "Speicher",
    disk: "Festplatte",
    unknown: "Unbekannt",
    none: "Keine",
    enterCommand: "Bitte Befehl eingeben",
    running: "Wird ausgeführt…",
    command: "Befehl",
    initFail: "Initialisierung fehlgeschlagen",
    fetchFail: "Abruf fehlgeschlagen",
    onlineNodes: "Online-Knoten",
    units: "Hosts",
    totalCores: "CPU-Kerne gesamt",
    cores: "Kerne",
    memUsed: "Speicher",
    storage: "Speicherplatz",
    gbUsed: "GB belegt",
    clusterLoad: "Cluster-Lastverhältnis",
    loadPerCore: "Last/Kerne-Mittel",
    gpu: "GPUs",
    gpuDriver: "{n} Karten (mit Treiberdetails)",
    gpuLspci: "Karten (nur lspci-Zählung)",
    gpuMemUsed: "VRAM belegt/gesamt",
    gpuAvgUtil: "Durchschnittliche GPU-Auslastung",
    gpuDriverCards: "Karten mit Treiberdaten",
    hiddenOffline: "({n} offline ausgeblendet)",
    refreshEvery: "Aktualisierung alle {n} s",
    offlinePrefix: "Offline:",
    cannotConnect: "Verbindung nicht möglich",
    load1m: "Last (1 Min)",
    load5m: "5 Min",
    load15m: "15 Min",
    coresUnit: "Kerne",
    diskRoot: "Festplatte (Wurzelportion)",
    gpuUtil1: "GPU-Auslastung",
    gpuUtilN: "GPU{i}-Auslastung",
    gpuMem: "VRAM",
    gpuHint: "{n} GPU(s) (keine Treiberdetails)",
    network: "Netzwerk",
    cumulative: "kumulativ",
    procs: "Prozesse",
    collectTime: "Erfassungsdauer",
    cpu: "CPU",
    hostnameTitle: "Hostname",
    language: "Sprache",
    password: "Passwort",
    save: "Speichern",
    cancel: "Abbrechen",
    actions: "Aktionen",
    editHost: "Bearbeiten",
    passUnchanged: "leer lassen zum Behalten",
    saving: "Speichern…",
    updateOk: "Aktualisiert und geprüft",
    updateFail: "Aktualisierung fehlgeschlagen",
    refreshing: "Aktualisiere…",
    refreshDone: "Aktualisierung fertig",
    refreshHosts: "Alle Verbindungen aktualisieren",
    autoRefresh: "Auto-Aktualisierung",
    interval30: "Alle 30 s",
    interval60: "Alle 60 s",
    interval300: "Alle 5 Min",
    interval600: "Alle 10 Min",
  },
  es: {
    title: "BaZhenTu · Monitor en vivo",
    subtitle: "Monitoreo del clúster en vivo",
    connConnecting: "Conectando…",
    connLive: "Actualización en vivo",
    connOff: "Conexión perdida",
    totals: "Totales del clúster",
    totalsTime: "Basado en {n} hosts en línea, se actualiza en vivo",
    live: "Resumen en vivo",
    showOffline: "Mostrar nodos sin conexión",
    loading: "Cargando…",
    collecting: "Recolectando…",
    noOnline: "No hay nodos en línea (marque «Mostrar nodos sin conexión» para ver hosts fuera de línea)",
    hosts: "Lista de hosts",
    formations: "Formaciones",
    snapshot: "Detalles de recursos (instantánea completa)",
    dispatch: "Distribución de comandos",
    details: "Lista de hosts / Formaciones / Instantáneas / Distribución",
    target: "Destino",
    allHosts: "all (todos los hosts configurados)",
    collectSnap: "Recolectar instantánea",
    snapHint: "Elija un destino y pulse «Recolectar instantánea»",
    cmdPlaceholder: "Comando a ejecutar, p. ej. uptime",
    run: "Ejecutar",
    name: "Nombre",
    address: "Dirección",
    user: "Usuario",
    port: "Puerto",
    tags: "Etiquetas",
    formationName: "Nombre de la formación",
    members: "Miembros",
    desc: "Descripción",
    noHosts: "No hay hosts configurados",
    noFormations: "No hay formaciones",
    snapRunning: "Recolectando…",
    unreachable: "Inalcanzable",
    connectedButFail: "Conectado pero la recolección falló",
    hostname: "Nombre de host",
    os: "SO",
    loadAvg: "Carga",
    memory: "Memoria",
    disk: "Disco",
    unknown: "Desconocido",
    none: "Ninguno",
    enterCommand: "Introduzca un comando",
    running: "Ejecutando…",
    command: "Comando",
    initFail: "Fallo de inicialización",
    fetchFail: "Fallo de obtención",
    onlineNodes: "Nodos en línea",
    units: "hosts",
    totalCores: "Núcleos CPU totales",
    cores: "núcleos",
    memUsed: "Memoria",
    storage: "Almacenamiento",
    gbUsed: "GB usados",
    clusterLoad: "Proporción de carga del clúster",
    loadPerCore: "media carga/núcleo",
    gpu: "GPU",
    gpuDriver: "{n} tarjetas (con detalles del controlador)",
    gpuLspci: "tarjetas (solo conteo lspci)",
    gpuMemUsed: "VRAM usada/total",
    gpuAvgUtil: "Uso medio de GPU",
    gpuDriverCards: "tarjetas con datos del controlador",
    hiddenOffline: "({n} sin conexión ocultos)",
    refreshEvery: "actualización cada {n} s",
    offlinePrefix: "Sin conexión:",
    cannotConnect: "no se puede conectar",
    load1m: "Carga (1 min)",
    load5m: "5 min",
    load15m: "15 min",
    coresUnit: "núcleos",
    diskRoot: "Disco (partición raíz)",
    gpuUtil1: "Uso de GPU",
    gpuUtilN: "Uso de GPU{i}",
    gpuMem: "VRAM",
    gpuHint: "{n} GPU (sin detalles del controlador)",
    network: "Red",
    cumulative: "acumulado",
    procs: "Procesos",
    collectTime: "tiempo de recolección",
    cpu: "CPU",
    hostnameTitle: "Nombre de host",
    language: "Idioma",
    password: "Contraseña",
    save: "Guardar",
    cancel: "Cancelar",
    actions: "Acciones",
    editHost: "Editar",
    passUnchanged: "dejar en blanco para conservar",
    saving: "Guardando…",
    updateOk: "Actualizado y verificado",
    updateFail: "Error al actualizar",
    refreshing: "Actualizando…",
    refreshDone: "Actualización lista",
    refreshHosts: "Actualizar todas las conexiones",
    autoRefresh: "Actualización automática",
    interval30: "Cada 30 s",
    interval60: "Cada 60 s",
    interval300: "Cada 5 min",
    interval600: "Cada 10 min",
  },
  pt: {
    title: "BaZhenTu · Monitoramento ao vivo",
    subtitle: "Monitoramento do cluster ao vivo",
    connConnecting: "Conectando…",
    connLive: "Atualização ao vivo",
    connOff: "Conexão perdida",
    totals: "Totais do cluster",
    totalsTime: "Baseado em {n} hosts online, atualizado ao vivo",
    live: "Visão geral ao vivo",
    showOffline: "Mostrar nós offline",
    loading: "Carregando…",
    collecting: "Coletando…",
    noOnline: "Não há nós online (marque «Mostrar nós offline» para ver hosts offline)",
    hosts: "Lista de hosts",
    formations: "Formações",
    snapshot: "Detalhes de recursos (instantâneo completo)",
    dispatch: "Distribuição de comandos",
    details: "Lista de hosts / Formações / Instantâneos / Distribuição",
    target: "Destino",
    allHosts: "all (todos os hosts configurados)",
    collectSnap: "Coletar instantâneo",
    snapHint: "Escolha um destino e clique «Coletar instantâneo»",
    cmdPlaceholder: "Comando a executar, ex. uptime",
    run: "Executar",
    name: "Nome",
    address: "Endereço",
    user: "Usuário",
    port: "Porta",
    tags: "Etiquetas",
    formationName: "Nome da formação",
    members: "Membros",
    desc: "Descrição",
    noHosts: "Não há hosts configurados",
    noFormations: "Não há formações",
    snapRunning: "Coletando…",
    unreachable: "Inalcançável",
    connectedButFail: "Conectado mas a coleta falhou",
    hostname: "Nome do host",
    os: "SO",
    loadAvg: "Carga",
    memory: "Memória",
    disk: "Disco",
    unknown: "Desconhecido",
    none: "Nenhum",
    enterCommand: "Digite um comando",
    running: "Executando…",
    command: "Comando",
    initFail: "Falha na inicialização",
    fetchFail: "Falha na obtenção",
    onlineNodes: "Nós online",
    units: "hosts",
    totalCores: "Núcleos CPU totais",
    cores: "núcleos",
    memUsed: "Memória",
    storage: "Armazenamento",
    gbUsed: "GB usados",
    clusterLoad: "Proporção de carga do cluster",
    loadPerCore: "média carga/núcleo",
    gpu: "GPUs",
    gpuDriver: "{n} placas (com detalhes do driver)",
    gpuLspci: "placas (contagem lspci apenas)",
    gpuMemUsed: "VRAM usada/total",
    gpuAvgUtil: "Uso médio da GPU",
    gpuDriverCards: "placas com dados do driver",
    hiddenOffline: "({n} offline ocultos)",
    refreshEvery: "atualização a cada {n} s",
    offlinePrefix: "Offline:",
    cannotConnect: "não é possível conectar",
    load1m: "Carga (1 min)",
    load5m: "5 min",
    load15m: "15 min",
    coresUnit: "núcleos",
    diskRoot: "Disco (partição raiz)",
    gpuUtil1: "Uso da GPU",
    gpuUtilN: "Uso da GPU{i}",
    gpuMem: "VRAM",
    gpuHint: "{n} GPU(s) (sem detalhes do driver)",
    network: "Rede",
    cumulative: "acumulado",
    procs: "Processos",
    collectTime: "tempo de coleta",
    cpu: "CPU",
    hostnameTitle: "Nome do host",
    language: "Idioma",
    password: "Senha",
    save: "Salvar",
    cancel: "Cancelar",
    actions: "Ações",
    editHost: "Editar",
    passUnchanged: "deixe em branco para manter",
    saving: "Salvando…",
    updateOk: "Atualizado e verificado",
    updateFail: "Falha ao atualizar",
    refreshing: "Atualizando…",
    refreshDone: "Atualização concluída",
    refreshHosts: "Atualizar todas as conexões",
    autoRefresh: "Atualização automática",
    interval30: "A cada 30 s",
    interval60: "A cada 60 s",
    interval300: "A cada 5 min",
    interval600: "A cada 10 min",
  },
  it: {
    title: "BaZhenTu · Monitoraggio in tempo reale",
    subtitle: "Monitoraggio del cluster in tempo reale",
    connConnecting: "Connessione…",
    connLive: "Aggiornamento in tempo reale",
    connOff: "Connessione persa",
    totals: "Totali del cluster",
    totalsTime: "Basato su {n} host online, aggiornato in tempo reale",
    live: "Panoramica in tempo reale",
    showOffline: "Mostra nodi offline",
    loading: "Caricamento…",
    collecting: "Raccolta…",
    noOnline: "Nessun nodo online (spunta «Mostra nodi offline» per vedere host offline)",
    hosts: "Lista host",
    formations: "Formazioni",
    snapshot: "Dettagli risorse (snapshot completo)",
    dispatch: "Distribuzione comandi",
    details: "Lista host / Formazioni / Snapshot / Distribuzione",
    target: "Destinazione",
    allHosts: "all (tutti gli host configurati)",
    collectSnap: "Raccogli snapshot",
    snapHint: "Scegli una destinazione e clicca «Raccogli snapshot»",
    cmdPlaceholder: "Comando da eseguire, es. uptime",
    run: "Esegui",
    name: "Nome",
    address: "Indirizzo",
    user: "Utente",
    port: "Porta",
    tags: "Etichette",
    formationName: "Nome della formazione",
    members: "Membri",
    desc: "Descrizione",
    noHosts: "Nessun host configurato",
    noFormations: "Nessuna formazione",
    snapRunning: "Raccolta in corso…",
    unreachable: "Irraggiungibile",
    connectedButFail: "Connesso ma raccolta fallita",
    hostname: "Nome host",
    os: "SO",
    loadAvg: "Carico",
    memory: "Memoria",
    disk: "Disco",
    unknown: "Sconosciuto",
    none: "Nessuno",
    enterCommand: "Inserisci un comando",
    running: "In esecuzione…",
    command: "Comando",
    initFail: "Inizializzazione fallita",
    fetchFail: "Recupero fallito",
    onlineNodes: "Nodi online",
    units: "host",
    totalCores: "Core CPU totali",
    cores: "core",
    memUsed: "Memoria",
    storage: "Archiviazione",
    gbUsed: "GB usati",
    clusterLoad: "Rapporto di carico del cluster",
    loadPerCore: "media carico/core",
    gpu: "GPU",
    gpuDriver: "{n} schede (con dettagli driver)",
    gpuLspci: "schede (conteggio lspci solo)",
    gpuMemUsed: "VRAM usata/totale",
    gpuAvgUtil: "Utilizzo medio GPU",
    gpuDriverCards: "schede con dati driver",
    hiddenOffline: "({n} offline nascosti)",
    refreshEvery: "aggiornamento ogni {n} s",
    offlinePrefix: "Offline:",
    cannotConnect: "impossibile connettersi",
    load1m: "Carico (1 min)",
    load5m: "5 min",
    load15m: "15 min",
    coresUnit: "core",
    diskRoot: "Disco (partizione radice)",
    gpuUtil1: "Utilizzo GPU",
    gpuUtilN: "Utilizzo GPU{i}",
    gpuMem: "VRAM",
    gpuHint: "{n} GPU (senza dettagli driver)",
    network: "Rete",
    cumulative: "cumulativo",
    procs: "Processi",
    collectTime: "tempo di raccolta",
    cpu: "CPU",
    hostnameTitle: "Nome host",
    language: "Lingua",
    password: "Password",
    save: "Salva",
    cancel: "Annulla",
    actions: "Azioni",
    editHost: "Modifica",
    passUnchanged: "lascia vuoto per mantenere",
    saving: "Salvataggio…",
    updateOk: "Aggiornato e verificato",
    updateFail: "Aggiornamento fallito",
    refreshing: "Aggiornamento…",
    refreshDone: "Aggiornamento completato",
    refreshHosts: "Aggiorna tutte le connessioni",
    autoRefresh: "Aggiornamento automatico",
    interval30: "Ogni 30 s",
    interval60: "Ogni 60 s",
    interval300: "Ogni 5 min",
    interval600: "Ogni 10 min",
  },
  ko: {
    title: "팔진도 · 실시간 모니터링",
    subtitle: "클러스터 실시간 모니터링",
    connConnecting: "연결 중…",
    connLive: "실시간 갱신 중",
    connOff: "연결 끊김",
    totals: "클러스터 합계",
    totalsTime: "온라인 {n}대 호스트 기반, 실시간 갱신",
    live: "실시간 개요",
    showOffline: "오프라인 노드 표시",
    loading: "로드 중…",
    collecting: "수집 중…",
    noOnline: "온라인 노드 없음(«오프라인 노드 표시»를 체크하면 오프라인 호스트도 표시)",
    hosts: "호스트 목록",
    formations: "진",
    snapshot: "리소스 상세(전체 스냅샷)",
    dispatch: "명령 배포",
    details: "호스트 목록 / 진 / 스냅샷 / 명령 배포",
    target: "대상",
    allHosts: "all(설정된 모든 호스트)",
    collectSnap: "스냅샷 수집",
    snapHint: "대상을 선택하고 «스냅샷 수집» 클릭",
    cmdPlaceholder: "실행할 명령, 예: uptime",
    run: "실행",
    name: "이름",
    address: "주소",
    user: "사용자",
    port: "포트",
    tags: "태그",
    formationName: "진 이름",
    members: "멤버",
    desc: "설명",
    noHosts: "설정된 호스트 없음",
    noFormations: "진 없음",
    snapRunning: "수집 중…",
    unreachable: "도달 불가",
    connectedButFail: "연결되었으나 수집 실패",
    hostname: "호스트명",
    os: "OS",
    loadAvg: "부하",
    memory: "메모리",
    disk: "디스크",
    unknown: "알 수 없음",
    none: "없음",
    enterCommand: "명령을 입력하세요",
    running: "실행 중…",
    command: "명령",
    initFail: "초기화 실패",
    fetchFail: "가져오기 실패",
    onlineNodes: "온라인 노드",
    units: "대",
    totalCores: "총 CPU 코어",
    cores: "코어",
    memUsed: "메모리",
    storage: "스토리지",
    gbUsed: "GB 사용됨",
    clusterLoad: "클러스터 부하 비율",
    loadPerCore: "부하/코어 평균",
    gpu: "GPU",
    gpuDriver: "{n}장(드라이버 상세 있음)",
    gpuLspci: "장(lspci 카운트만)",
    gpuMemUsed: "VRAM 사용/전체",
    gpuAvgUtil: "GPU 평균 사용률",
    gpuDriverCards: "드라이버 데이터 있는 카드",
    hiddenOffline: "(오프라인 {n}대 숨김)",
    refreshEvery: "{n}초마다 갱신",
    offlinePrefix: "오프라인:",
    cannotConnect: "연결할 수 없음",
    load1m: "부하(1분)",
    load5m: "5분",
    load15m: "15분",
    coresUnit: "코어",
    diskRoot: "디스크(루트 파티션)",
    gpuUtil1: "GPU 사용률",
    gpuUtilN: "GPU{i} 사용률",
    gpuMem: "VRAM",
    gpuHint: "GPU {n}장(드라이버 상세 없음)",
    network: "네트워크",
    cumulative: "누적",
    procs: "프로세스",
    collectTime: "수집 소요 시간",
    cpu: "CPU",
    hostnameTitle: "호스트명",
    language: "언어",
    password: "비밀번호",
    save: "저장",
    cancel: "취소",
    actions: "작업",
    editHost: "편집",
    passUnchanged: "비워 두면 변경하지 않음",
    saving: "저장 중…",
    updateOk: "업데이트 및 검증 완료",
    updateFail: "업데이트 실패",
    refreshing: "새로 고치는 중…",
    refreshDone: "새로 고침 완료",
    refreshHosts: "모든 연결 새로 고침",
    autoRefresh: "자동 새로 고침",
    interval30: "30초마다",
    interval60: "60초마다",
    interval300: "5분마다",
    interval600: "10분마다",
  },};

// 当前语言:默认跟随浏览器,其次中文;用户选择存 localStorage
const LANGS = ["zh", "en", "ja", "fr", "ru", "de", "es", "pt", "it", "ko"];
const LANG_NAMES = {
  zh: "中文", en: "English", ja: "日本語", fr: "Français", ru: "Русский",
  de: "Deutsch", es: "Español", pt: "Português", it: "Italiano", ko: "한국어",
};
function detectLang() {
  try {
    const saved = localStorage.getItem("bzt-lang");
    if (saved && LANGS.includes(saved)) return saved;
  } catch (e) { /* localStorage 不可用 */ }
  const nav = (navigator.language || "zh").slice(0, 2).toLowerCase();
  return LANGS.includes(nav) ? nav : "zh";
}
let lang = detectLang();

// 翻译查找:缺失键回退英文,再缺失回退键名本身;{n} 占位符用 args 替换
function t(key, args) {
  const dict = I18N[lang] || I18N.en;
  let s = dict[key] ?? I18N.en[key] ?? key;
  if (args) {
    for (const [k, v] of Object.entries(args)) {
      s = s.replaceAll("{" + k + "}", String(v));
    }
  }
  return s;
}

// 应用语言到静态 HTML(data-i18n 标记的元素)与页面标题
function applyLang() {
  document.documentElement.lang = lang;
  document.title = t("title");
  document.querySelectorAll("[data-i18n]").forEach((el) => {
    const key = el.getAttribute("data-i18n");
    const attr = el.getAttribute("data-i18n-attr"); // 如 placeholder
    if (attr) el.setAttribute(attr, t(key));
    else el.textContent = t(key);
  });
  // 动态区域(主机卡片/总量/清单等)由下次刷新重绘
}

// 语言切换器:填入选项并绑定事件
function initLangSwitcher() {
  const sel = $("lang-select");
  for (const code of LANGS) {
    const o = document.createElement("option");
    o.value = code;
    o.textContent = LANG_NAMES[code];
    if (code === lang) o.selected = true;
    sel.appendChild(o);
  }
  sel.onchange = () => {
    lang = sel.value;
    try { localStorage.setItem("bzt-lang", lang); } catch (e) { /* 忽略 */ }
    applyLang();
    refreshLive(); // 重绘动态区域
    loadHosts();
    loadFormations();
    fillTargets($("snap-target"));
    fillTargets($("run-target"));
  };
}

const $ = (id) => document.getElementById(id);
const REFRESH_MS = 5000;
let timer = null;
let paused = false;
// 离线节点默认隐藏;勾选后显示(会话内记忆)
let showOffline = false;
// 每台主机保留最近 40 个负载采样,用于 sparkline
const history = {};   // ip -> {load:[], mem:[], rx:[], tx:[], gpu:[]}
const MAX_HIST = 40;
// 上次采样的网络字节计数器,用于差分计算速率
const lastNet = {};   // ip -> {rx: number, tx: number, ts: number}

function esc(s) {
  return String(s ?? "").replace(/[&<>"']/g, (c) => ({
    "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;",
  }[c]));
}

function setConn(state) {
  const el = $("conn");
  el.className = "pill " + (state === "on" ? "on" : state === "off" ? "off" : "");
  el.textContent = state === "on" ? t("connLive") : state === "off" ? t("connOff") : t("connConnecting");
}

function tickClock() {
  $("clock").textContent = new Date().toLocaleTimeString();
}
setInterval(tickClock, 1000);
tickClock();

function levelClass(percent) {
  if (percent == null) return "ok";
  if (percent >= 90) return "bad";
  if (percent >= 70) return "warn";
  return "ok";
}

// 字节速率格式化为人类可读(autoscale)
function fmtRate(bytesPerSec) {
  if (bytesPerSec == null) return "?";
  const units = ["B/s", "KB/s", "MB/s", "GB/s"];
  let v = bytesPerSec, i = 0;
  while (v >= 1024 && i < units.length - 1) { v /= 1024; i += 1; }
  return v.toFixed(i === 0 ? 0 : 1) + " " + units[i];
}

function fmtBytes(b) {
  if (b == null) return "?";
  const units = ["B", "KB", "MB", "GB", "TB"];
  let v = b, i = 0;
  while (v >= 1024 && i < units.length - 1) { v /= 1024; i += 1; }
  return v.toFixed(1) + " " + units[i];
}

// 网络标签:有速率历史显示当前速率,否则显示累计字节
function netLabel(node) {
  const h = history[node.ip];
  if (h && h.rx.length) {
    const rx = h.rx[h.rx.length - 1];
    const tx = h.tx[h.tx.length - 1];
    return `↓${fmtRate(rx)} ↑${fmtRate(tx)}`;
  }
  if (node.net_rx_bytes != null) {
    return `${t("cumulative")} ↓${fmtBytes(node.net_rx_bytes)} ↑${fmtBytes(node.net_tx_bytes)}`;
  }
  return "?";
}

function bar(percent) {
  const p = Math.max(0, Math.min(100, percent ?? 0));
  return `<div class="bar"><div class="fill ${levelClass(percent)}" style="width:${p}%"></div></div>`;
}

// 行末只剩一张卡时让它占满整行:按卡片纵向位置分行,行内只有一张就标 lonely
function layoutGrid(grid) {
  const cards = Array.from(grid.querySelectorAll(".card"));
  if (cards.length < 2) return;
  // 先清掉旧标记,再按当前布局重新计算(窗口尺寸可能变了)
  cards.forEach((c) => c.classList.remove("lonely"));
  const rows = new Map(); // 行顶 y -> 该行的卡片
  for (const c of cards) {
    const y = Math.round(c.getBoundingClientRect().top);
    if (!rows.has(y)) rows.set(y, []);
    rows.get(y).push(c);
  }
  for (const group of rows.values()) {
    if (group.length === 1) group[0].classList.add("lonely");
  }
}

function drawSpark(canvas, series) {
  // series: [{values: number[], color: string}, ...]
  const ctx = canvas.getContext("2d");
  const w = canvas.width = canvas.offsetWidth * 2;
  const h = canvas.height = canvas.offsetHeight * 2;
  ctx.clearRect(0, 0, w, h);
  const all = series.flatMap((s) => s.values);
  if (all.length < 2) return;
  const max = Math.max(...all, 0.001);
  for (const s of series) {
    if (s.values.length < 2) continue;
    ctx.beginPath();
    s.values.forEach((v, i) => {
      const x = (i / (MAX_HIST - 1)) * w;
      const y = h - (v / max) * (h - 4) - 2;
      i === 0 ? ctx.moveTo(x, y) : ctx.lineTo(x, y);
    });
    ctx.strokeStyle = s.color;
    ctx.lineWidth = 2;
    ctx.stroke();
  }
}

function renderCard(node) {
  const ip = node.ip;
  const h = (history[ip] = history[ip] || { load: [], mem: [], rx: [], tx: [], gpu: [] });
  if (node.online) {
    if (node.load1 != null) h.load.push(node.load1);
    if (node.mem_percent != null) h.mem.push(node.mem_percent);
    // 网络速率:用相邻两次采样的字节差分 / 时间差
    if (node.net_rx_bytes != null && node.net_tx_bytes != null) {
      const prev = lastNet[ip];
      if (prev && node.timestamp > prev.ts) {
        const dt = node.timestamp - prev.ts;
        const rxRate = Math.max(0, (node.net_rx_bytes - prev.rx) / dt);
        const txRate = Math.max(0, (node.net_tx_bytes - prev.tx) / dt);
        h.rx.push(rxRate);
        h.tx.push(txRate);
      }
      lastNet[ip] = { rx: node.net_rx_bytes, tx: node.net_tx_bytes, ts: node.timestamp };
    }
    // GPU:取第一块卡的利用率历史,用于 sparkline
    const g0 = (node.gpus || [])[0];
    if (g0 && g0.util_percent != null) h.gpu.push(g0.util_percent);
    if (h.load.length > MAX_HIST) h.load.shift();
    if (h.mem.length > MAX_HIST) h.mem.shift();
    if (h.rx.length > MAX_HIST) h.rx.shift();
    if (h.tx.length > MAX_HIST) h.tx.shift();
    if (h.gpu.length > MAX_HIST) h.gpu.shift();
  }
  const cores = node.cores;
  const loadPct = cores && node.load1 != null
    ? Math.min(100, (node.load1 / cores) * 100) : null;
  const memGb = node.mem_total_kb != null
    ? (node.mem_total_kb / 1048576).toFixed(1) : "?";
  const diskGb = node.disk_total_kb != null
    ? (node.disk_total_kb / 1048576).toFixed(0) : "?";

  let body;
  if (!node.online) {
    body = `<div class="errline">${esc(t("offlinePrefix"))}${esc(node.error || t("cannotConnect"))}</div>`;
  } else {
    body = `
      <div class="metric">
        <div class="label"><span>${esc(t("load1m"))}</span>
          <span class="val">${node.load1 != null ? node.load1.toFixed(2) : "?"}${cores ? " / " + cores + " " + t("coresUnit") : ""}</span></div>
        ${bar(loadPct)}
        <div class="loadline">${esc(t("load5m"))} ${node.load5 != null ? node.load5.toFixed(2) : "?"} · ${esc(t("load15m"))} ${node.load15 != null ? node.load15.toFixed(2) : "?"}</div>
        <canvas class="spark" id="spark-${esc(ip)}"></canvas>
      </div>
      <div class="metric">
        <div class="label"><span>${esc(t("memory"))}</span>
          <span class="val">${node.mem_percent != null ? node.mem_percent.toFixed(1) + "%" : "?"} / ${memGb} GB</span></div>
        ${bar(node.mem_percent)}
      </div>
      <div class="metric">
        <div class="label"><span>${esc(t("diskRoot"))}</span>
          <span class="val">${node.disk_percent != null ? node.disk_percent.toFixed(0) + "%" : "?"} / ${diskGb} GB</span></div>
        ${bar(node.disk_percent)}
      </div>`;
    // GPU:有驱动数据时逐卡显示利用率与显存 bar
    const gpus = node.gpus || [];
    if (gpus.length) {
      gpus.forEach((g, gi) => {
        const gMemPct = g.mem_total_mib ? (100 * (g.mem_used_mib || 0) / g.mem_total_mib) : null;
        const gMemGb = g.mem_total_mib ? (g.mem_total_mib / 1024).toFixed(1) : "?";
        const gUsedGb = g.mem_used_mib != null ? (g.mem_used_mib / 1024).toFixed(1) : "?";
        const gpuLabel = gpus.length > 1 ? t("gpuUtilN", { i: gi + 1 }) : t("gpuUtil1");
        body += `
      <div class="metric">
        <div class="label"><span>${esc(gpuLabel)}</span>
          <span class="val">${g.util_percent != null ? g.util_percent.toFixed(0) + "%" : "?"}</span></div>
        ${bar(g.util_percent)}
        <canvas class="spark" id="gpuspark-${esc(ip)}-${gi}"></canvas>
      </div>
      <div class="metric">
        <div class="label"><span>${esc(t("gpuMem"))}</span>
          <span class="val">${gUsedGb} / ${gMemGb} GB</span></div>
        ${bar(gMemPct)}
      </div>`;
        if (g.name) body += `<div class="cpuinfo" title="${esc(g.name)}">${esc(g.name.trim())}</div>`;
      });
    } else if (node.gpu_count_hint != null) {
      body += `<div class="loadline">${esc(t("gpuHint", { n: node.gpu_count_hint }))}</div>`;
    }
    // 网络:收发速率 sparkline(首次采样无速率时显示累计字节)
    body += `
      <div class="metric">
        <div class="label"><span>${esc(t("network"))}</span>
          <span class="val" id="netval-${esc(ip)}">${netLabel(node)}</span></div>
        <canvas class="spark" id="netspark-${esc(ip)}"></canvas>
      </div>`;
    body += `
      <div class="loadline">${esc(t("procs"))} ${node.procs != null ? node.procs : "?"} · ${esc(t("collectTime"))} ${node.duration != null ? node.duration.toFixed(2) : "?"}s</div>
      ${node.cpu_model ? `<div class="cpuinfo" title="${esc(node.cpu_model)}">${esc(t("cpu"))}:${esc(node.cpu_model.trim())}</div>` : ""}`;
  }
  return `
    <div class="card ${node.online ? "" : "offline"}" data-ip="${esc(ip)}">
      <div class="head">
        <span class="name">${esc(node.host)}</span>
        ${node.hostname ? `<span class="hostname" title="${esc(t("hostnameTitle"))}">${esc(node.hostname)}</span>` : ""}
        <span class="ip">${esc(node.ip)}</span>
        <span class="dot ${node.online ? "on" : "off"}"></span>
      </div>
      ${body}
    </div>`;
}

function fmtGb(kb) {
  if (kb == null) return "?";
  return (kb / 1048576).toFixed(1);
}

function renderTotals(nodes) {
  const online = nodes.filter((n) => n.online);
  let cores = 0, memTotal = 0, memAvail = 0;
  let diskTotal = 0, diskAvail = 0, loadSum = 0, coresWithLoad = 0;
  let gpuCount = 0, gpuMemUsed = 0, gpuMemTotal = 0, gpuUtilSum = 0, gpuNodes = 0;
  let gpuHintOnly = 0;
  for (const n of online) {
    if (n.cores) cores += n.cores;
    if (n.mem_total_kb != null) memTotal += n.mem_total_kb;
    if (n.mem_avail_kb != null) memAvail += n.mem_avail_kb;
    if (n.disk_total_kb != null) diskTotal += n.disk_total_kb;
    if (n.disk_total_kb != null && n.disk_used_kb != null)
      diskAvail += n.disk_total_kb - n.disk_used_kb;
    if (n.load1 != null && n.cores) { loadSum += n.load1 / n.cores; coresWithLoad += 1; }
    for (const g of n.gpus || []) {
      gpuCount += 1;
      if (g.mem_total_mib != null) gpuMemTotal += g.mem_total_mib;
      if (g.mem_used_mib != null) gpuMemUsed += g.mem_used_mib;
      if (g.util_percent != null) { gpuUtilSum += g.util_percent; gpuNodes += 1; }
    }
    if (!(n.gpus || []).length && n.gpu_count_hint != null) gpuHintOnly += n.gpu_count_hint;
  }
  const memPct = memTotal ? (100 * (memTotal - memAvail) / memTotal) : null;
  const diskPct = diskTotal ? (100 * (diskTotal - diskAvail) / diskTotal) : null;
  const loadPct = coresWithLoad ? (100 * loadSum / coresWithLoad) : null;
  const gpuMemPct = gpuMemTotal ? (100 * gpuMemUsed / gpuMemTotal) : null;
  const gpuUtil = gpuNodes ? (gpuUtilSum / gpuNodes) : null;
  const card = (k, v, sub, percent) => `
    <div class="tcard">
      <div class="k">${k}</div>
      <div class="v">${v}${sub ? ` <small>${sub}</small>` : ""}</div>
      ${percent != null ? bar(percent) : ""}
    </div>`;
  // 内存/存储:合并为一张卡,显示已用比例与"已用/总量"
  const usageCard = (k, used, total, percent) => `
    <div class="tcard">
      <div class="k">${esc(k)}</div>
      <div class="v">${fmtGb(used)} / ${fmtGb(total)} <small>${esc(t("gbUsed"))}</small></div>
      ${percent != null ? bar(percent) : ""}
    </div>`;
  let html = "";
  html += card(t("onlineNodes"), online.length, `/ ${nodes.length} ${t("units")}`, null);
  html += card(t("totalCores"), cores || "?", cores ? t("cores") : "", null);
  html += usageCard(t("memUsed"), memTotal - memAvail, memTotal, memPct);
  html += usageCard(t("storage"), diskTotal - diskAvail, diskTotal, diskPct);
  html += card(t("clusterLoad"), loadPct != null ? loadPct.toFixed(1) + "%" : "?",
    loadPct != null ? t("loadPerCore") : "", loadPct);
  const gpuMain = gpuCount || gpuHintOnly;
  html += card(t("gpu"), gpuMain || "0", gpuMain ? (gpuCount ? t("gpuDriver", { n: gpuCount }) : t("gpuLspci")) : "", null);
  if (gpuCount) {
    html += card(t("gpuMemUsed"), `${(gpuMemUsed / 1024).toFixed(1)} / ${(gpuMemTotal / 1024).toFixed(1)}`,
      "GB", gpuMemPct);
    html += card(t("gpuAvgUtil"), gpuUtil != null ? gpuUtil.toFixed(0) + "%" : "?",
      gpuUtil != null ? t("gpuDriverCards") : "", gpuUtil);
  }
  $("totals").innerHTML = html;
  $("totals-time").textContent = t("totalsTime", { n: online.length });
}

async function refreshLive() {
  if (paused) return;
  try {
    const res = await fetch("/api/live");
    if (!res.ok) throw new Error("HTTP " + res.status);
    const data = await res.json();
    const all = data.nodes || [];
    // 默认隐藏离线节点;集群总量仍基于全部在线数据计算
    const nodes = showOffline ? all : all.filter((n) => n.online);
    const grid = $("grid");
    grid.innerHTML = nodes.length
      ? nodes.map(renderCard).join("")
      : `<span class="dim">${esc(t("noOnline"))}</span>`;
    layoutGrid(grid);
    renderTotals(all);
    // 画 sparkline:负载、网络(rx/tx 双线)、GPU 利用率
    nodes.forEach((node) => {
      const h = history[node.ip];
      if (!h) return;
      const loadCv = $("spark-" + node.ip);
      if (loadCv && h.load.length > 1)
        drawSpark(loadCv, [{ values: h.load, color: "#58a6ff" }]);
      const netCv = $("netspark-" + node.ip);
      if (netCv && (h.rx.length > 1 || h.tx.length > 1))
        drawSpark(netCv, [
          { values: h.rx, color: "#3fb96c" },
          { values: h.tx, color: "#d29922" },
        ]);
      const gpus = node.gpus || [];
      gpus.forEach((g, gi) => {
        const gCv = $("gpuspark-" + node.ip + "-" + gi);
        if (gCv && h.gpu.length > 1)
          drawSpark(gCv, [{ values: h.gpu, color: "#bc8cff" }]);
      });
    });
    const online = all.filter((n) => n.online).length;
    const hidden = showOffline ? 0 : all.length - online;
    $("summary").textContent =
      `${t("onlineNodes")} ${online} / ${all.length} ${t("units")}, ${t("refreshEvery", { n: REFRESH_MS / 1000 })}` +
      (hidden ? t("hiddenOffline", { n: hidden }) : "");
    setConn("on");
  } catch (e) {
    setConn("off");
    $("summary").textContent = t("fetchFail") + ":" + e.message;
  }
}

function startLive() {
  stopLive();
  refreshLive();
  timer = setInterval(refreshLive, REFRESH_MS);
}
function stopLive() {
  if (timer) { clearInterval(timer); timer = null; }
}
document.addEventListener("visibilitychange", () => {
  // 页面不可见时暂停轮询,回来再恢复,省电省连接
  if (document.hidden) { paused = true; stopLive(); }
  else { paused = false; startLive(); }
});
// “显示离线节点”开关:默认不勾选(隐藏离线),勾选后立即重绘
$("chk-offline").addEventListener("change", (e) => {
  showOffline = e.target.checked;
  refreshLive();
});
// 窗口尺寸变化会改变网格列数,行末单卡的判定需重算(防抖)
let resizeTimer = null;
window.addEventListener("resize", () => {
  clearTimeout(resizeTimer);
  resizeTimer = setTimeout(() => layoutGrid($("grid")), 200);
});

// ---------- 下方折叠区:清单/阵/快照/命令 ----------
async function getJSON(url) {
  const res = await fetch(url);
  const data = await res.json();
  if (!res.ok) throw new Error(data.error || res.statusText);
  return data;
}

async function postJSON(url, payload) {
  const res = await fetch(url, {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify(payload || {}),
  });
  const data = await res.json();
  if (!res.ok) throw new Error(data.error || res.statusText);
  return data;
}

// 打开某台主机的编辑面板(手动更新连接信息)
function openHostEdit(ip) {
  const h = (window.__hosts || []).find((x) => x.ip === ip);
  if (!h) return;
  const panel = $("host-edit-panel");
  panel.style.display = "block";
  panel.innerHTML = `
    <div class="card" style="margin:8px 0;padding:12px;border:1px solid var(--line)">
      <b>${esc(t("editHost"))}: ${esc(h.name || h.ip)}</b>
      <div class="row" style="margin-top:8px;flex-wrap:wrap;gap:8px">
        <label>${esc(t("user"))} <input type="text" id="he-user" value="${esc(h.user || "")}" size="12"></label>
        <label>${esc(t("port"))} <input type="number" id="he-port" value="${h.port}" size="5" min="1" max="65535"></label>
        <label>${esc(t("password"))} <input type="password" id="he-pass" placeholder="${esc(t("passUnchanged"))}" size="16"></label>
        <label>${esc(t("name"))} <input type="text" id="he-name" value="${esc(h.name || "")}" size="12"></label>
      </div>
      <div class="row" style="margin-top:8px">
        <button id="he-save">${esc(t("save"))}</button>
        <button id="he-cancel">${esc(t("cancel"))}</button>
        <span class="dim" id="he-status" style="font-size:12px"></span>
      </div>
    </div>`;
  $("he-cancel").onclick = () => { panel.style.display = "none"; };
  $("he-save").onclick = async () => {
    const status = $("he-status");
    status.textContent = t("saving");
    const payload = {
      ip: ip,
      user: $("he-user").value,
      port: parseInt($("he-port").value, 10) || 22,
      name: $("he-name").value,
    };
    const pw = $("he-pass").value;
    if (pw) payload.password = pw;
    try {
      const r = await postJSON("/api/hosts/update", payload);
      status.innerHTML = r.ok
        ? `<span class="good">${esc(t("updateOk"))}</span>`
        : `<span class="bad">${esc(r.message || t("updateFail"))}</span>`;
    } catch (e) {
      status.innerHTML = `<span class="bad">${esc(t("updateFail"))}: ${esc(e.message)}</span>`;
    }
  };
}

// 手动刷新全部主机连接
async function refreshAllHosts() {
  const btn = $("btn-refresh-hosts");
  const status = $("refresh-status");
  btn.disabled = true;
  status.textContent = t("refreshing");
  try {
    const data = await postJSON("/api/hosts/refresh", {});
    const rs = data.results || [];
    const ok = rs.filter((x) => x.reachable).length;
    status.innerHTML = `<span class="${ok === rs.length ? "good" : "warn"}">${esc(t("refreshDone"))}: ${ok}/${rs.length}</span>`;
  } catch (e) {
    status.innerHTML = `<span class="bad">${esc(e.message)}</span>`;
  } finally {
    btn.disabled = false;
  }
}

// 定时自动更新开关
function setAutoRefresh() {
  const enabled = $("chk-auto-refresh").checked;
  const interval = parseInt($("sel-refresh-interval").value, 10) || 60;
  postJSON("/api/refresh/config", { enabled, interval }).catch(() => {});
}

async function loadHosts() {
  const data = await getJSON("/api/hosts");
  window.__hosts = data.hosts;
  const el = $("hosts-table");
  if (!data.hosts.length) {
    el.innerHTML = `<span class="dim">${esc(t("noHosts"))}</span>`;
    return;
  }
  let html = `<table><tr><th>${esc(t("name"))}</th><th>${esc(t("address"))}</th><th>${esc(t("user"))}</th><th>${esc(t("port"))}</th><th>${esc(t("tags"))}</th><th>${esc(t("actions"))}</th></tr>`;
  for (const h of data.hosts) {
    const tags = (h.tags || []).map((tg) => `<span class="tag">${esc(tg)}</span>`).join("");
    html += `<tr><td>${esc(h.name || "-")}</td><td>${esc(h.ip)}</td>` +
      `<td>${esc(h.user || "-")}</td><td>${h.port}</td><td>${tags || "-"}</td>` +
      `<td><button class="btn-edit-host" data-ip="${esc(h.ip)}">${esc(t("editHost"))}</button></td></tr>`;
  }
  el.innerHTML = html + "</table>";
  el.querySelectorAll(".btn-edit-host").forEach((btn) => {
    btn.onclick = () => openHostEdit(btn.getAttribute("data-ip"));
  });
}

async function loadFormations() {
  const data = await getJSON("/api/formations");
  const el = $("formations");
  const fs = data.formations || [];
  if (!fs.length) {
    el.innerHTML = `<span class="dim">${esc(t("noFormations"))}</span>`;
    return;
  }
  let html = `<table><tr><th>${esc(t("formationName"))}</th><th>${esc(t("members"))}</th><th>${esc(t("desc"))}</th></tr>`;
  for (const f of fs) {
    html += `<tr><td>${esc(f.name)}</td><td>${esc(f.members.join(", "))}</td>` +
      `<td>${esc(f.desc || "-")}</td></tr>`;
  }
  el.innerHTML = html + "</table>";
}

function fillTargets(select) {
  select.innerHTML = "";
  const opts = [["all", t("allHosts")]];
  for (const h of window.__hosts || []) opts.push([h.ip, h.name || h.ip]);
  for (const [value, label] of opts) {
    const o = document.createElement("option");
    o.value = value; o.textContent = label;
    select.appendChild(o);
  }
}

async function refreshSnapshot() {
  const target = $("snap-target").value || "all";
  $("btn-snap").disabled = true;
  $("snap-out").innerHTML = `<span class="dim">${esc(t("snapRunning"))}</span>`;
  try {
    const data = await getJSON("/api/snapshot?target=" + encodeURIComponent(target));
    let html = "";
    for (const n of data.nodes) {
      if (!n.reachable) { html += `<p><span class="bad">${esc(n.host)} ${esc(t("unreachable"))}</span></p>`; continue; }
      if (!n.ok) { html += `<p><span class="warn">${esc(n.host)} ${esc(t("connectedButFail"))}</span></p>`; continue; }
      const mem = n.memory, load = n.load_average;
      html += `<pre><b>${esc(n.host)}</b>（${esc(n.ip)}）
${esc(t("hostname"))}: ${esc(n.hostname)}
${esc(t("os"))}:   ${esc(n.os)}
${esc(t("loadAvg"))}:   ${load ? load["1m"] + " / " + load["5m"] + " / " + load["15m"] : t("unknown")}
${esc(t("memory"))}:   ${mem ? mem.used_mb + " / " + mem.total_mb + " MB (" + mem.use_percent + "%)" : t("unknown")}
${esc(t("disk"))}:
${(n.disks || []).map((d) => "  " + d.mounted_on + "  " + d.used + "/" + d.size + " (" + d.use_percent + ")").join("\\n") || "  " + t("none")}</pre>`;
    }
    $("snap-out").innerHTML = html;
  } catch (e) {
    $("snap-out").innerHTML = `<span class="bad">${esc(e.message)}</span>`;
  } finally {
    $("btn-snap").disabled = false;
  }
}

async function runCommand() {
  const target = $("run-target").value || "all";
  const command = $("run-cmd").value.trim();
  if (!command) { alert(t("enterCommand")); return; }
  $("btn-run").disabled = true;
  $("run-out").innerHTML = `<span class="dim">${esc(t("running"))}</span>`;
  try {
    const res = await fetch("/api/run", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ targets: [target], command }),
    });
    const data = await res.json();
    if (!res.ok) throw new Error(data.error || res.statusText);
    let html = `<p class="dim">${esc(t("command"))}: ${esc(data.command)}</p>`;
    for (const r of data.results) {
      const mark = r.ok ? '<span class="ok">✓</span>' : '<span class="bad">✗</span>';
      html += `<p>${mark} ${esc(r.host)} <span class="dim">(exit=${r.exit_code}, ${r.duration}s)</span>` +
        (r.error ? ` <span class="bad">${esc(r.error)}</span>` : "") + "</p>";
      if (r.stdout) html += "<pre>" + esc(r.stdout) + "</pre>";
      if (r.stderr && !r.ok) html += "<pre>" + esc(r.stderr) + "</pre>";
    }
    $("run-out").innerHTML = html;
  } catch (e) {
    $("run-out").innerHTML = `<span class="bad">${esc(e.message)}</span>`;
  } finally {
    $("btn-run").disabled = false;
  }
}

async function init() {
  applyLang();
  initLangSwitcher();
  try {
    await loadHosts();
    await loadFormations();
    fillTargets($("snap-target"));
    fillTargets($("run-target"));
    $("btn-snap").onclick = refreshSnapshot;
    $("btn-run").onclick = runCommand;
    $("btn-refresh-hosts").onclick = refreshAllHosts;
    $("chk-auto-refresh").onchange = setAutoRefresh;
    $("sel-refresh-interval").onchange = setAutoRefresh;
  } catch (e) {
    $("grid").innerHTML = `<span class="bad">${esc(t("initFail"))}:${esc(e.message)}</span>`;
  }
  startLive();
}
init();
</script>
</body>
</html>
"""