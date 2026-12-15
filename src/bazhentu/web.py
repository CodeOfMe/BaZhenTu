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

from . import __version__, config as cfg, fleet, resources, tasks
from .ssh import map_over_hosts

# 采集/汇总/执行共用的默认超时与并发
_TIMEOUT = 60.0
_JOBS = 16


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


def run_forever(host: str = "127.0.0.1", port: int = 8800) -> None:
    """启动服务并阻塞,Ctrl-C 退出。"""
    httpd = serve(host, port)
    actual = httpd.server_address[1]
    print(f"八阵图 Web 已启动: http://{host}:{actual}/  (Ctrl-C 退出)")
    try:
        httpd.serve_forever()
    except KeyboardInterrupt:
        print("\n已停止")
    finally:
        httpd.server_close()


# ---------------------------------------------------------------- 单页前端

PAGE = """<!doctype html>
<html lang="zh">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>八阵图</title>
<style>
  :root {
    --bg: #0f1420; --panel: #171e2e; --panel2: #1e2740;
    --text: #d7dce8; --dim: #8a93a8; --line: #2a3550;
    --ok: #3fb96cf; --bad: #e5534b; --warn: #d29922; --accent: #58a6ff;
  }
  * { box-sizing: border-box; }
  body {
    margin: 0; background: var(--bg); color: var(--text);
    font: 14px/1.6 -apple-system, "PingFang SC", "Microsoft YaHei", sans-serif;
  }
  header {
    display: flex; align-items: baseline; gap: 12px;
    padding: 14px 22px; border-bottom: 1px solid var(--line);
    background: var(--panel);
  }
  header h1 { font-size: 18px; margin: 0; letter-spacing: 2px; }
  header .sub { color: var(--dim); font-size: 12px; }
  main { padding: 18px 22px 60px; max-width: 1100px; margin: 0 auto; }
  section { margin-bottom: 26px; }
  h2 {
    font-size: 15px; margin: 0 0 10px; color: var(--accent);
    border-left: 3px solid var(--accent); padding-left: 8px;
  }
  .cards { display: flex; flex-wrap: wrap; gap: 12px; }
  .card {
    background: var(--panel); border: 1px solid var(--line); border-radius: 8px;
    padding: 12px 16px; min-width: 150px;
  }
  .card .k { color: var(--dim); font-size: 12px; }
  .card .v { font-size: 22px; font-weight: 600; margin-top: 2px; }
  table { border-collapse: collapse; width: 100%; }
  th, td {
    text-align: left; padding: 6px 10px; border-bottom: 1px solid var(--line);
    font-size: 13px; vertical-align: top;
  }
  th { color: var(--dim); font-weight: 500; }
  .ok { color: var(--ok); } .bad { color: var(--bad); } .warn { color: var(--warn); }
  .dim { color: var(--dim); }
  button {
    background: var(--panel2); color: var(--text); border: 1px solid var(--line);
    border-radius: 6px; padding: 6px 14px; cursor: pointer; font-size: 13px;
  }
  button:hover { border-color: var(--accent); }
  button:disabled { opacity: .5; cursor: default; }
  input[type=text], select {
    background: var(--panel2); color: var(--text); border: 1px solid var(--line);
    border-radius: 6px; padding: 6px 10px; font-size: 13px;
  }
  .row { display: flex; gap: 10px; align-items: center; flex-wrap: wrap; margin-bottom: 10px; }
  pre {
    background: var(--panel); border: 1px solid var(--line); border-radius: 6px;
    padding: 10px; overflow-x: auto; font-size: 12px; margin: 6px 0;
    white-space: pre-wrap; word-break: break-all;
  }
  .tag {
    display: inline-block; background: var(--panel2); border: 1px solid var(--line);
    border-radius: 10px; padding: 0 8px; font-size: 12px; color: var(--dim);
    margin-right: 4px;
  }
  #status { color: var(--dim); font-size: 12px; }
</style>
</head>
<body>
<header>
  <h1>八阵图</h1>
  <span class="sub">批量管理主机资源与分发任务</span>
  <span style="flex:1"></span>
  <span id="status">加载中…</span>
</header>
<main>
  <section>
    <h2>集群汇总</h2>
    <div class="row">
      <label>目标 <select id="agg-target"></select></label>
      <button id="btn-agg">刷新汇总</button>
      <span class="dim" id="agg-time"></span>
    </div>
    <div class="cards" id="agg-cards"><span class="dim">点击“刷新汇总”查看</span></div>
  </section>

  <section>
    <h2>主机清单</h2>
    <div id="hosts-table"><span class="dim">加载中…</span></div>
  </section>

  <section>
    <h2>阵</h2>
    <div id="formations"><span class="dim">加载中…</span></div>
  </section>

  <section>
    <h2>资源详情</h2>
    <div class="row">
      <label>目标 <select id="snap-target"></select></label>
      <button id="btn-snap">采集快照</button>
    </div>
    <div id="snap-out"><span class="dim">选择目标后点“采集快照”</span></div>
  </section>

  <section>
    <h2>命令分发</h2>
    <div class="row">
      <label>目标 <select id="run-target"></select></label>
      <input type="text" id="run-cmd" placeholder="要执行的命令,如 uptime" size="40">
      <button id="btn-run">执行</button>
    </div>
    <div id="run-out"></div>
  </section>
</main>

<script>
const $ = (id) => document.getElementById(id);
let formations = [];

function setStatus(text, cls) {
  const el = $("status");
  el.textContent = text;
  el.className = cls || "";
}

async function getJSON(url) {
  const res = await fetch(url);
  const data = await res.json();
  if (!res.ok) throw new Error(data.error || res.statusText);
  return data;
}

function esc(s) {
  return String(s ?? "").replace(/[&<>"']/g, (c) => ({
    "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;",
  }[c]));
}

function fillTargets(select, withAll) {
  select.innerHTML = "";
  const opts = [];
  if (withAll) opts.push(["all", "all（所有已配置主机）"]);
  for (const h of window.__hosts || []) opts.push([h.ip, h.name || h.ip]);
  for (const f of formations) opts.push([f.name, `阵：${f.name}`]);
  for (const [value, label] of opts) {
    const o = document.createElement("option");
    o.value = value; o.textContent = label;
    select.appendChild(o);
  }
}

async function loadHosts() {
  const data = await getJSON("/api/hosts");
  window.__hosts = data.hosts;
  const el = $("hosts-table");
  if (!data.hosts.length) {
    el.innerHTML = '<span class="dim">暂无已配置主机,用 bzt hosts add 添加</span>';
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
  formations = data.formations;
  const el = $("formations");
  if (!formations.length) {
    el.innerHTML = '<span class="dim">暂无阵,用 bzt formation add 创建</span>';
    return;
  }
  let html = "<table><tr><th>阵名</th><th>成员</th><th>说明</th></tr>";
  for (const f of formations) {
    html += `<tr><td>${esc(f.name)}</td><td>${esc(f.members.join(", "))}</td>` +
      `<td>${esc(f.desc || "-")}</td></tr>`;
  }
  el.innerHTML = html + "</table>";
}

async function refreshAggregate() {
  const target = $("agg-target").value || "all";
  $("btn-agg").disabled = true;
  setStatus("汇总采集中…");
  try {
    const data = await getJSON("/api/aggregate?target=" + encodeURIComponent(target));
    const s = data.summary;
    $("agg-cards").innerHTML = `
      <div class="card"><div class="k">在线节点</div><div class="v">${s.units}</div></div>
      <div class="card"><div class="k">总 CPU 核数</div><div class="v">${s.total_cores}</div></div>
      <div class="card"><div class="k">总内存</div><div class="v">${s.total_memory_gb} GB</div></div>
      <div class="card"><div class="k">平均 1 分钟负载</div><div class="v">${s.avg_load_1m ?? "-"}</div></div>
      <div class="card"><div class="k">总磁盘</div><div class="v">${s.total_disk_gb} GB</div></div>`;
    $("agg-time").textContent = "更新于 " + new Date().toLocaleTimeString();
    setStatus("就绪", "ok");
  } catch (e) {
    setStatus("汇总失败: " + e.message, "bad");
  } finally {
    $("btn-agg").disabled = false;
  }
}

async function refreshSnapshot() {
  const target = $("snap-target").value || "all";
  $("btn-snap").disabled = true;
  $("snap-out").innerHTML = '<span class="dim">采集进行中（每台需要几秒）…</span>';
  try {
    const data = await getJSON("/api/snapshot?target=" + encodeURIComponent(target));
    let html = "";
    for (const n of data.nodes) {
      if (!n.reachable) { html += `<p><span class="bad">${esc(n.host)} 不可达</span></p>`; continue; }
      if (!n.ok) { html += `<p><span class="warn">${esc(n.host)} 已连接但采集失败</span></p>`; continue; }
      const mem = n.memory;
      const load = n.load_average;
      html += `<pre><b>${esc(n.host)}</b>（${esc(n.ip)}）
主机名: ${esc(n.hostname)}
系统:   ${esc(n.os)}
负载:   ${load ? load["1m"] + " / " + load["5m"] + " / " + load["15m"] : "未知"}
内存:   ${mem ? mem.used_mb + " / " + mem.total_mb + " MB (" + mem.use_percent + "%)" : "未知"}
磁盘:
${(n.disks || []).map((d) => "  " + d.mounted_on + "  " + d.used + "/" + d.size + " (" + d.use_percent + ")").join("\\n") || "  无"}</pre>`;
    }
    $("snap-out").innerHTML = html;
    setStatus("就绪", "ok");
  } catch (e) {
    $("snap-out").innerHTML = `<span class="bad">${esc(e.message)}</span>`;
    setStatus("采集失败", "bad");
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
    setStatus("就绪", "ok");
  } catch (e) {
    $("run-out").innerHTML = `<span class="bad">${esc(e.message)}</span>`;
    setStatus("执行失败", "bad");
  } finally {
    $("btn-run").disabled = false;
  }
}

async function init() {
  try {
    await loadHosts();
    await loadFormations();
    fillTargets($("agg-target"), true);
    fillTargets($("snap-target"), true);
    fillTargets($("run-target"), true);
    $("btn-agg").onclick = refreshAggregate;
    $("btn-snap").onclick = refreshSnapshot;
    $("btn-run").onclick = runCommand;
    setStatus("就绪", "ok");
  } catch (e) {
    setStatus("初始化失败: " + e.message, "bad");
  }
}
init();
</script>
</body>
</html>
"""