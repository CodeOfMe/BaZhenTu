# 八阵图 (BaZhenTu)

> 八阵图者,批量御主机之术也。

一个零依赖的 Python 命令行工具:把多台 Linux 主机的资源汇聚成一张总表,把命令、脚本、文件批量分发到多台机器并发执行。名字取自诸葛亮的八阵图:阵是主机的组合,分发任务就是布阵。

不需要在远端安装任何 agent,只要每台机器能用 SSH 登录即可。

## 特性

- **资源采集**:一条命令采集多台主机的 CPU、内存、磁盘、负载、系统版本,汇总为集群总表(总核数、总内存、总磁盘),把多台机器当作一个更大的算力单元来看待
- **命令分发**:同一条命令在多台主机并发执行,逐台返回退出码与输出,单机失败不影响其他机器
- **脚本分发**:把本地脚本经 stdin 送到每台机器执行,不在远端落盘
- **文件传输**:基于 scp 的文件批量推送与回收
- **阵(formation)**:把一组主机定义为命名组合,之后按阵名整体调度,成员可以写单个 IP、网段或压缩写法
- **目标写法灵活**:单个 IP、CIDR 网段(自动探测存活)、压缩写法 `192.168.81.1,43,45-47`、通配符 `192.168.81.*`、`all`(已配置主机)混用
- **两种后端**:默认走系统 `ssh`/`scp`(密码登录需 `sshpass`);安装 paramiko 后可切换为纯 Python 实现

## 安装

```bash
pip install bazhentu          # 从 PyPI 安装(零第三方依赖)
pip install "bazhentu[ssh]"   # 附带 paramiko 后端(可选)

# 或者从源码安装
pip install -e .
pip install -e ".[ssh]"
```

密码登录需要系统里有 `sshpass`(macOS: `brew install hudochenkov/sshpass/sshpass`;Debian/Ubuntu: `apt install sshpass`)。

## 快速上手

以 192.168.81 网段、账户 `hadoop` 为例:

```bash
# 1. 登记主机(账户密码写入配置,后续命令不用再带)
bzt hosts add 192.168.81.42 --name node42 --user hadoop --password hadoop
bzt hosts add 192.168.81.43 --name node43 --user hadoop --password hadoop

# 2. 布阵:把两台机器合成一个单元
bzt formation add 前军 192.168.81.42 192.168.81.43 --desc "数据并行组"

# 3. 看资源:逐台详情,或聚合成集群总表
bzt snapshot 前军
bzt aggregate 前军

# 4. 分发命令
bzt run 前军 -- uptime

# 5. 分发脚本(本地脚本经 stdin 执行,不落盘)
bzt script 前军 -f task.sh

# 6. 文件分发与回收
bzt push 前军 ./data.txt /tmp/data.txt
bzt pull 前军 /tmp/result.txt ./collected/
```

不给目标时默认 `all`(所有已配置主机)。也可以直接写 IP 或网段,不必先登记:

```bash
bzt snapshot 192.168.81.0/24          # 网段,自动探测存活主机
bzt snapshot 192.168.81.42,43         # 压缩写法
bzt -u hadoop -p hadoop run 192.168.81.42 -- uptime   # 临时指定账户密码
bzt scan 192.168.81.0/24              # 扫描网段内开放 SSH 的主机
```

## 发现并导入网段内的主机

网段里机器很多时,不用一台台登记,直接扫描导入:

```bash
# 只扫描:列出网段内真实的 SSH 主机(读 banner,不会被 VPN 假应答欺骗)
bzt discover 192.168.81.0/24

# 扫描 + 验证登录 + 导入配置(只导入能登上的,打标签便于筛选)
bzt -u hadoop -p hadoop discover 192.168.81.0/24 --import --tag lan81

# 多个网段密码不同时,用 --try-password 给多个候选密码逐个尝试
# (首个成功的生效;全部失败还会回退试一次免密登录)
bzt -u hadoop discover 192.168.111.0/24 --import --tag lan111 \
  --try-password yaominghou --try-password hadoop
```

导入后这些主机就出现在 `bzt hosts list` 与 Web 页面的主机清单里,可以直接参与快照、汇总与分发。

## 命令一览

| 命令 | 作用 |
|------|------|
| `bzt hosts add/remove/list` | 管理主机清单 |
| `bzt formation add/remove/list/show` | 管理"阵"(主机的命名组合) |
| `bzt snapshot [目标...]` | 采集资源信息(可 `--json`) |
| `bzt aggregate [目标...]` | 把多台主机汇总为集群总表 |
| `bzt run [目标...] -- 命令` | 批量并发执行命令 |
| `bzt script [目标...] -f 脚本` | 批量下发脚本执行 |
| `bzt push/pull 目标 本地 远端` | 文件分发/回收 |
| `bzt discover 网段 [--import] [--try-password 密码]` | 发现网段内 SSH 主机,可验证登录并导入;多候选密码逐个尝试 |
| `bzt scan 网段` | 扫描开放 SSH 的主机 |

全局选项:`-u/--user`、`-p/--password`、`--port`、`-j/--jobs`(并发度)、`--timeout`、`--backend`、`--json`。放在子命令之前,如 `bzt --json snapshot all`。

## 目标写法

| 写法 | 含义 |
|------|------|
| `192.168.81.42` | 单台主机 |
| `192.168.81.0/24` | CIDR 网段(snapshot/aggregate 自动探测存活) |
| `192.168.81.42-45` | 尾号区间 |
| `192.168.81.1,43,45-47` | 逗号压缩写法 |
| `192.168.81.*` | 通配符(展开为 256 个候选) |
| `node42=192.168.81.42` | 给主机起展示名 |
| `前军` | 已定义的阵,自动展开成员 |
| `all` | 所有已配置主机 |

## 配置

配置在 `~/.config/bazhentu/hosts.json`(可用环境变量 `BZT_CONFIG_DIR` 改位置),文件权限自动收紧为 600:

```json
{
  "defaults": {"user": "hadoop", "password": "***"},
  "hosts": [
    {"name": "node42", "ip": "192.168.81.42"},
    {"name": "node43", "ip": "192.168.81.43", "tags": ["gpu"]}
  ],
  "formations": [
    {"name": "前军", "members": ["192.168.81.42", "192.168.81.43"], "desc": "数据并行组"}
  ]
}
```

`defaults` 里的 user/password 应用到所有未单独指定的主机。

## Web 页面

不想用命令行的时候,可以起一个本地 Web 页面,在浏览器里查看与管理所有可管理的资源。界面支持十种语言(中文、英语、日语、法语、俄语、德语、西班牙语、葡萄牙语、意大利语、韩语),页面右上角可手动切换,默认跟随浏览器语言,选择会记住:

```bash
bzt serve --port 8800
# 启动后自动在本机默认浏览器打开页面;不想自动打开加 --no-browser
```

首页顶部是**集群总量看板**:在线节点数、总 CPU 核心、内存(已用/总量与占比)、存储(已用/总量与占比)、集群负载比例(负载/核数均值)、显卡数量与显存已用/总量、GPU 平均利用率,随实时刷新更新。下面是**逐台实时监控**:每台主机一张卡片,每项指标都带线性进度条与趋势曲线:负载(1/5/15 分钟,核数归一)、内存、磁盘(根分区)、GPU(逐卡利用率与显存,附型号)、网络(收发速率双线,首次采样前显示累计字节)、进程数与 CPU 型号;卡片头部同时显示节点编号与采集到的真实主机名。离线节点默认隐藏(标题旁可勾选显示),行末只剩一台时自动占满整行。每 5 秒自动刷新(页面不可见时自动暂停)。再下方的折叠区保留主机清单、阵列表、完整资源快照与命令分发。主机清单里每台主机都有“编辑”按钮,可直接修改登录账户、密码、端口与名字,保存后立即重新验证登录;主机密钥变更(重装系统、IP 复用)会自动清除旧的 known_hosts 条目并重试,无需手动 `ssh-keygen -R`。主机清单上方还有“刷新全部连接”按钮与“定时自动更新”开关(可选 30 秒到 10 分钟的间隔),开启后服务端后台线程会按间隔重新探测所有主机的可达性。服务零依赖(标准库 http.server),默认只监听本机,加 `--host 0.0.0.0` 可让局域网访问。

GPU 采集优先用 `nvidia-smi`(逐卡报型号、显存、利用率),没有时退回 `lspci` 只报显卡个数。

另外提供 JSON 接口,便于脚本或第三方前端对接:

| 接口 | 作用 |
|------|------|
| `GET /api/live` | 实时指标(负载/内存/磁盘/进程,带 3 秒缓存) |
| `GET /api/hosts` | 主机清单 |
| `POST /api/hosts/update` | 手动更新某台主机的连接信息并验证登录 |
| `POST /api/hosts/refresh` | 手动刷新全部主机的可达性 |
| `POST /api/refresh/config` | 开启/关闭定时自动更新及间隔 |
| `GET /api/formations` | 阵清单 |
| `GET /api/snapshot?target=...` | 资源快照 |
| `GET /api/aggregate?target=...` | 集群汇总 |
| `POST /api/run` | 批量执行命令 |

## 作为库使用

```python
from bazhentu.targets import Host
from bazhentu.tasks import dispatch_command
from bazhentu import resources

hosts = [Host(ip="192.168.81.42", user="had…word"), ...]

report = dispatch_command(hosts, "uptime", timeout=60)
for r in report.results:
    print(r.host, r.ok, r.stdout)

snap = resources.collect_snapshot(hosts[0])
print(resources.summarize(snap))
```

## 开发

```bash
pip install -e ".[dev]"
pytest            # 120 个单元测试,不需要真实主机
```

## 已知限制

- 资源采集依赖远端有 `lscpu`/`free`/`df` 等常见工具,缺失时对应项留空
- 远端中文 locale 已用 `LC_ALL=C` 规避,但个别定制发行版仍可能影响解析
- 大网段(>4096 地址)需显式缩小范围,防止误操作
- Windows 目标机不支持(命令按 POSIX sh 解释)

## 许可

GPLv3,见 [LICENSE](LICENSE)。