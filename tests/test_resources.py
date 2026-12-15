"""resources 模块测试:探测输出解析(负载/内存/磁盘/核数/容量换算)。"""

from bazhentu import resources
from bazhentu.resources import Snapshot


SAMPLE_UPTIME = (
    " 12:40:01 up 30 days,  4:20,  2 users,  load average: 0.53, 0.41, 0.39\n"
)

SAMPLE_FREE = """\
               total        used        free      shared  buff/cache   available
Mem:          15843        2048       11020         120        2775       13300
Swap:          2047           0        2047
"""

SAMPLE_DF = """\
Filesystem      Size  Used Avail Use% Mounted on
/dev/sda1        59G   20G   39G  34% /
/dev/sda2       900G  300G  600G  34% /data
tmpfs           1.6G     0  1.6G   0% /run
"""

SAMPLE_LSCPU = """\
Architecture:                         x86_64
CPU(s):                               16
On-line CPU(s) list:                  0-15
Model name:                           Intel(R) Core(TM) i7-10700 CPU @ 2.90GHz
"""

SAMPLE_CPUINFO_COUNT = "processor\t: 0\nprocessor\t: 1\nprocessor\t: 2\nprocessor\t: 3\n"


def _snap(**data) -> Snapshot:
    snap = Snapshot(host="t", ip="10.0.0.1", ok=True)
    snap.data = dict(data)
    return snap


class TestParseLoad:
    def test_uptime_format(self):
        result = resources._parse_load(SAMPLE_UPTIME)
        assert result == {"1m": 0.53, "5m": 0.41, "15m": 0.39}

    def test_loadavg_format(self):
        result = resources._parse_load("0.00 0.01 0.05 1/234 5678\n")
        assert result["1m"] == 0.0

    def test_empty(self):
        assert resources._parse_load("") is None


class TestParseMemory:
    def test_free_output(self):
        result = resources._parse_memory(SAMPLE_FREE)
        assert result["total_mb"] == 15843
        assert result["used_mb"] == 2048
        assert result["available_mb"] == 13300

    def test_no_mem_line(self):
        assert resources._parse_memory("no memory info here") is None


class TestParseDisks:
    def test_df_output(self):
        disks = resources._parse_disks(SAMPLE_DF)
        assert len(disks) == 2  # tmpfs 被 -x 排除后不应出现,这里输入已过滤?未过滤
        # 输入里 tmpfs 行 Filesystem 是 tmpfs 不以 / 或 /dev 开头,应被跳过
        assert all(d["mounted_on"] in ("/", "/data") for d in disks)

    def test_empty(self):
        assert resources._parse_disks("") == []


class TestHumanToGb:
    def test_gigabytes(self):
        assert resources.human_to_gb("59G") == 59.0

    def test_terabytes(self):
        assert resources.human_to_gb("1.8T") == 1.8 * 1024

    def test_megabytes(self):
        assert abs(resources.human_to_gb("500M") - 500 / 1024) < 1e-9

    def test_invalid(self):
        assert resources.human_to_gb("abc") is None
        assert resources.human_to_gb("") is None


class TestCountCores:
    def test_lscpu(self):
        assert resources.count_cores({"cpu_raw": SAMPLE_LSCPU}) == 16

    def test_cpuinfo_fallback(self):
        assert resources.count_cores({"cpu_raw": SAMPLE_CPUINFO_COUNT}) == 4

    def test_missing(self):
        assert resources.count_cores({"cpu_raw": ""}) is None
        assert resources.count_cores({}) is None


class TestSummarize:
    def test_full_snapshot(self):
        snap = _snap(
            hostname="node1",
            os="Linux 5.15.0 x86_64",
            uptime=SAMPLE_UPTIME,
            memory=SAMPLE_FREE,
            disk=SAMPLE_DF,
            cpu=SAMPLE_LSCPU,
        )
        info = resources.summarize(snap)
        assert info["ok"] is True
        assert info["hostname"] == "node1"
        assert info["load_average"]["1m"] == 0.53
        assert info["memory"]["use_percent"] is not None
        assert len(info["disks"]) == 2
        assert resources.count_cores(info) == 16

    def test_unreachable(self):
        snap = Snapshot(host="t", ip="10.0.0.1", ok=False, reached=False)
        info = resources.summarize(snap)
        assert info["ok"] is False
        assert "memory" not in info

    def test_partial(self):
        snap = _snap(hostname="node1", uptime=SAMPLE_UPTIME)
        info = resources.summarize(snap)
        assert info["ok"] is True
        assert "memory" not in info
        assert "disks" not in info


class TestExtract:
    def test_extracts_between_markers(self):
        text = (
            "__BZT_HOSTNAME__\nnode1\n__END_HOSTNAME__\n"
            "__BZT_OS__\nLinux\n__END_OS__\n"
        )
        assert resources._extract(text, "hostname") == "node1"
        assert resources._extract(text, "os") == "Linux"

    def test_missing_marker(self):
        assert resources._extract("nothing here", "hostname") is None

    def test_unclosed_marker(self):
        # 没有结束标记时,截取到文本末尾(去掉尾部空白)
        text = "__BZT_HOSTNAME__\nnode1\n"
        assert resources._extract(text, "hostname") == "node1"