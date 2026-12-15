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
        if parsed.path != "/api/run":
            return self._send_json(404, {"error": f"未知路径: {parsed.path}"})
        try:
            length = int(self.headers.get("Content-Length") or 0)
            raw = self.rfile.read(length) if length else b"{}"
            payload = json.loads(raw.decode("utf-8"))
            self._send_json(200, api_run(payload))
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
  <h1>八阵图</h1>
  <span class="sub">集群实时监控</span>
  <span class="spacer"></span>
  <span class="pill" id="conn">连接中…</span>
  <span class="pill" id="clock"></span>
</header>
<main>
  <h2>集群总量 <span class="dim" id="totals-time" style="font-weight:400"></span></h2>
  <div class="totals" id="totals"><span class="dim">采集中…</span></div>

  <h2>实时总览 <span class="dim" id="summary" style="font-weight:400"></span>
    <label class="dim" style="font-weight:400;font-size:13px;margin-left:12px">
      <input type="checkbox" id="chk-offline"> 显示离线节点
    </label>
  </h2>
  <div class="grid" id="grid"><span class="dim">加载中…</span></div>

  <details>
    <summary>主机清单 / 阵 / 资源采集 / 命令分发</summary>
    <h2>主机清单</h2>
    <div id="hosts-table"><span class="dim">加载中…</span></div>
    <h2>阵</h2>
    <div id="formations"><span class="dim">加载中…</span></div>
    <h2>资源详情(完整快照)</h2>
    <div class="row">
      <label>目标 <select id="snap-target"></select></label>
      <button id="btn-snap">采集快照</button>
    </div>
    <div id="snap-out"><span class="dim">选择目标后点“采集快照”</span></div>
    <h2>命令分发</h2>
    <div class="row">
      <label>目标 <select id="run-target"></select></label>
      <input type="text" id="run-cmd" placeholder="要执行的命令,如 uptime" size="40">
      <button id="btn-run">执行</button>
    </div>
    <div id="run-out"></div>
  </details>
</main>

<script>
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
  el.textContent = state === "on" ? "实时刷新中" : state === "off" ? "连接断开" : "连接中…";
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
    return `累计 ↓${fmtBytes(node.net_rx_bytes)} ↑${fmtBytes(node.net_tx_bytes)}`;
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
    body = `<div class="errline">离线:${esc(node.error || "无法连接")}</div>`;
  } else {
    body = `
      <div class="metric">
        <div class="label"><span>负载(1 分钟)</span>
          <span class="val">${node.load1 != null ? node.load1.toFixed(2) : "?"}${cores ? " / " + cores + " 核" : ""}</span></div>
        ${bar(loadPct)}
        <div class="loadline">5 分钟 ${node.load5 != null ? node.load5.toFixed(2) : "?"} · 15 分钟 ${node.load15 != null ? node.load15.toFixed(2) : "?"}</div>
        <canvas class="spark" id="spark-${esc(ip)}"></canvas>
      </div>
      <div class="metric">
        <div class="label"><span>内存</span>
          <span class="val">${node.mem_percent != null ? node.mem_percent.toFixed(1) + "%" : "?"} / ${memGb} GB</span></div>
        ${bar(node.mem_percent)}
      </div>
      <div class="metric">
        <div class="label"><span>磁盘(根分区)</span>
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
        body += `
      <div class="metric">
        <div class="label"><span>GPU${gpus.length > 1 ? " " + (gi + 1) : ""} 利用率</span>
          <span class="val">${g.util_percent != null ? g.util_percent.toFixed(0) + "%" : "?"}</span></div>
        ${bar(g.util_percent)}
        <canvas class="spark" id="gpuspark-${esc(ip)}-${gi}"></canvas>
      </div>
      <div class="metric">
        <div class="label"><span>显存</span>
          <span class="val">${gUsedGb} / ${gMemGb} GB</span></div>
        ${bar(gMemPct)}
      </div>`;
      if (g.name) body += `<div class="cpuinfo" title="${esc(g.name)}">${esc(g.name.trim())}</div>`;
      });
    } else if (node.gpu_count_hint != null) {
      body += `<div class="loadline">显卡 ${node.gpu_count_hint} 块(无驱动详情)</div>`;
    }
    // 网络:收发速率 sparkline(首次采样无速率时显示累计字节)
    body += `
      <div class="metric">
        <div class="label"><span>网络</span>
          <span class="val" id="netval-${esc(ip)}">${netLabel(node)}</span></div>
        <canvas class="spark" id="netspark-${esc(ip)}"></canvas>
      </div>`;
    body += `
      <div class="loadline">进程数 ${node.procs != null ? node.procs : "?"} · 采集耗时 ${node.duration != null ? node.duration.toFixed(2) : "?"}s</div>
      ${node.cpu_model ? `<div class="cpuinfo" title="${esc(node.cpu_model)}">CPU:${esc(node.cpu_model.trim())}</div>` : ""}`;
  }
  return `
    <div class="card ${node.online ? "" : "offline"}" data-ip="${esc(ip)}">
      <div class="head">
        <span class="name">${esc(node.host)}</span>
        ${node.hostname ? `<span class="hostname" title="主机名">${esc(node.hostname)}</span>` : ""}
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
      <div class="k">${k}</div>
      <div class="v">${fmtGb(used)} / ${fmtGb(total)} <small>GB 已用</small></div>
      ${percent != null ? bar(percent) : ""}
    </div>`;
  let html = "";
  html += card("在线节点", online.length, `/ ${nodes.length} 台`, null);
  html += card("总 CPU 核心", cores || "?", cores ? "核" : "", null);
  html += usageCard("内存", memTotal - memAvail, memTotal, memPct);
  html += usageCard("存储", diskTotal - diskAvail, diskTotal, diskPct);
  html += card("集群负载比例", loadPct != null ? loadPct.toFixed(1) + "%" : "?",
    loadPct != null ? "负载/核数均值" : "", loadPct);
  const gpuMain = gpuCount || gpuHintOnly;
  html += card("显卡", gpuMain || "0", gpuMain ? (gpuCount ? `块(其中 ${gpuCount} 块有驱动详情)` : "块(仅 lspci 计数)") : "", null);
  if (gpuCount) {
    html += card("显存已用/总量", `${(gpuMemUsed / 1024).toFixed(1)} / ${(gpuMemTotal / 1024).toFixed(1)}`,
      "GB", gpuMemPct);
    html += card("GPU 平均利用率", gpuUtil != null ? gpuUtil.toFixed(0) + "%" : "?",
      gpuUtil != null ? "有驱动数据的卡" : "", gpuUtil);
  }
  $("totals").innerHTML = html;
  $("totals-time").textContent = `基于 ${online.length} 台在线主机,随实时刷新更新`;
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
      : '<span class="dim">当前没有在线节点(勾选“显示离线节点”可查看离线主机)</span>';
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
      `在线 ${online} / ${all.length} 台,每 ${REFRESH_MS / 1000} 秒刷新` +
      (hidden ? `(已隐藏 ${hidden} 台离线)` : "");
    setConn("on");
  } catch (e) {
    setConn("off");
    $("summary").textContent = "拉取失败:" + e.message;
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

async function loadHosts() {
  const data = await getJSON("/api/hosts");
  window.__hosts = data.hosts;
  const el = $("hosts-table");
  if (!data.hosts.length) {
    el.innerHTML = '<span class="dim">暂无已配置主机</span>';
    return;
  }
  let html = "<table><tr><th>名字</th><th>地址</th><th>用户</th><th>端口</th><th>标签</th></tr>";
  for (const h of data.hosts) {
    const tags = (h.tags || []).map((t) => `<span class="tag">${esc(t)}</span>`).join("");
    html += `<tr><td>${esc(h.name || "-")}</td><td>${esc(h.ip)}</td>` +
      `<td>${esc(h.user || "-")}</td><td>${h.port}</td><td>${tags || "-"}</td></tr>`;
  }
  el.innerHTML = html + "</table>";
}

async function loadFormations() {
  const data = await getJSON("/api/formations");
  const el = $("formations");
  const fs = data.formations || [];
  if (!fs.length) {
    el.innerHTML = '<span class="dim">暂无阵</span>';
    return;
  }
  let html = "<table><tr><th>阵名</th><th>成员</th><th>说明</th></tr>";
  for (const f of fs) {
    html += `<tr><td>${esc(f.name)}</td><td>${esc(f.members.join(", "))}</td>` +
      `<td>${esc(f.desc || "-")}</td></tr>`;
  }
  el.innerHTML = html + "</table>";
}

function fillTargets(select) {
  select.innerHTML = "";
  const opts = [["all", "all（所有已配置主机）"]];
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
  $("snap-out").innerHTML = '<span class="dim">采集进行中…</span>';
  try {
    const data = await getJSON("/api/snapshot?target=" + encodeURIComponent(target));
    let html = "";
    for (const n of data.nodes) {
      if (!n.reachable) { html += `<p><span class="bad">${esc(n.host)} 不可达</span></p>`; continue; }
      if (!n.ok) { html += `<p><span class="warn">${esc(n.host)} 已连接但采集失败</span></p>`; continue; }
      const mem = n.memory, load = n.load_average;
      html += `<pre><b>${esc(n.host)}</b>（${esc(n.ip)}）
主机名: ${esc(n.hostname)}
系统:   ${esc(n.os)}
负载:   ${load ? load["1m"] + " / " + load["5m"] + " / " + load["15m"] : "未知"}
内存:   ${mem ? mem.used_mb + " / " + mem.total_mb + " MB (" + mem.use_percent + "%)" : "未知"}
磁盘:
${(n.disks || []).map((d) => "  " + d.mounted_on + "  " + d.used + "/" + d.size + " (" + d.use_percent + ")").join("\\n") || "  无"}</pre>`;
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
  if (!command) { alert("请输入命令"); return; }
  $("btn-run").disabled = true;
  $("run-out").innerHTML = '<span class="dim">执行中…</span>';
  try {
    const res = await fetch("/api/run", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ targets: [target], command }),
    });
    const data = await res.json();
    if (!res.ok) throw new Error(data.error || res.statusText);
    let html = `<p class="dim">命令: ${esc(data.command)}</p>`;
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
  try {
    await loadHosts();
    await loadFormations();
    fillTargets($("snap-target"));
    fillTargets($("run-target"));
    $("btn-snap").onclick = refreshSnapshot;
    $("btn-run").onclick = runCommand;
  } catch (e) {
    $("grid").innerHTML = `<span class="bad">初始化失败:${esc(e.message)}</span>`;
  }
  startLive();
}
init();
</script>
</body>
</html>
"""