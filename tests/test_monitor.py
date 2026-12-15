"""monitor 模块测试:探测输出解析、实时采集、序列化。"""

import pytest

from bazhentu import monitor
from bazhentu.monitor import LiveMetric, _parse_block, to_dict
from bazhentu.targets import Host

# 一段真实的探测输出(模拟远端脚本的回显)
SAMPLE_OUTPUT = """\
__BZT_BEGIN__
hostname=node42
uptime=12:40:01
loadavg=0.53 0.41 0.39
memtotal=15843200
memavail=11020480
disk=123456789 45678910 70%
procs=517
net=123456789 98765432
cpu=AMD Ryzen 9 9950X 16-Core Processor
cores=32
gpu=NVIDIA GeForce RTX 4090|1024|24564|15
gpu=NVIDIA GeForce RTX 4090|2048|24564|30
__BZT_END__
"""


class TestParseBlock:
    def test_parses_key_value(self):
        data = _parse_block(SAMPLE_OUTPUT)
        assert data["hostname"] == "node42"
        assert data["loadavg"] == "0.53 0.41 0.39"
        assert data["cores"] == "32"

    def test_empty(self):
        assert _parse_block("") == {}

    def test_value_with_equals(self):
        data = _parse_block("key=a=b=c")
        assert data["key"] == "a=b=c"


class TestCollectLive:
    def _fake_run(self, monkeypatch, stdout, exit_code=0, error=None):
        from bazhentu.ssh import CommandResult

        def fake(host, command, **kwargs):
            return CommandResult(
                host=host.display,
                ip=host.ip,
                command=command,
                exit_code=exit_code,
                stdout=stdout,
                stderr="" if exit_code == 0 else "boom",
                error=error,
            )

        monkeypatch.setattr(monitor, "run_command", fake)

    def test_full_success(self, monkeypatch):
        self._fake_run(monkeypatch, SAMPLE_OUTPUT)
        m = monitor.collect_live(Host(ip="10.0.0.1", name="n1"))
        assert m.online is True
        assert m.ok is True
        assert m.load1 == pytest.approx(0.53)
        assert m.load5 == pytest.approx(0.41)
        assert m.cores == 32
        assert m.procs == 517
        assert m.mem_total_kb == 15843200
        assert m.mem_percent is not None
        assert 0 <= m.mem_percent <= 100
        assert m.disk_percent == pytest.approx(70.0)
        assert "Ryzen" in m.cpu_model
        assert m.net_rx_bytes == 123456789
        assert m.net_tx_bytes == 98765432

    def test_gpu_parsed(self, monkeypatch):
        self._fake_run(monkeypatch, SAMPLE_OUTPUT)
        m = monitor.collect_live(Host(ip="10.0.0.1"))
        assert len(m.gpus) == 2
        assert m.gpus[0]["name"] == "NVIDIA GeForce RTX 4090"
        assert m.gpus[0]["mem_used_mib"] == 1024
        assert m.gpus[0]["mem_total_mib"] == 24564
        assert m.gpus[0]["util_percent"] == pytest.approx(15.0)
        assert m.gpu_count_hint is None

    def test_gpu_count_fallback(self, monkeypatch):
        # 无 nvidia-smi 时只有 gpu_count 提示
        out = "__BZT_BEGIN__\ngpu_count=1\n__BZT_END__"
        self._fake_run(monkeypatch, out)
        m = monitor.collect_live(Host(ip="10.0.0.1"))
        assert m.gpus == []
        assert m.gpu_count_hint == 1

    def test_connection_failure(self, monkeypatch):
        self._fake_run(monkeypatch, "", exit_code=255, error="连接失败")
        m = monitor.collect_live(Host(ip="10.0.0.1"))
        assert m.online is False
        assert m.ok is False
        assert m.error == "连接失败"

    def test_partial_output(self, monkeypatch):
        # 只有负载,其余缺失:不应抛异常,缺失字段为 None
        partial = "__BZT_BEGIN__\nloadavg=1.0 2.0 3.0\n__BZT_END__"
        self._fake_run(monkeypatch, partial)
        m = monitor.collect_live(Host(ip="10.0.0.1"))
        assert m.online is True
        assert m.load1 == pytest.approx(1.0)
        assert m.cores is None
        assert m.mem_percent is None
        assert m.disk_percent is None

    def test_mem_zero_total(self, monkeypatch):
        out = "__BZT_BEGIN__\nmemtotal=0\nmemavail=0\n__BZT_END__"
        self._fake_run(monkeypatch, out)
        m = monitor.collect_live(Host(ip="10.0.0.1"))
        assert m.mem_percent is None  # 总量为 0 不算百分比


class TestToDict:
    def test_serializable(self):
        m = LiveMetric(host="n1", ip="10.0.0.1", ok=True, online=True)
        m.load1 = 0.5
        d = to_dict(m)
        assert d["host"] == "n1"
        assert d["load1"] == 0.5
        assert d["online"] is True
        # 确保能 JSON 序列化
        import json

        json.dumps(d)

    def test_none_fields_stay_none(self):
        d = to_dict(LiveMetric(host="n1", ip="10.0.0.1"))
        assert d["load1"] is None
        assert d["mem_percent"] is None


class TestCollectLiveMany:
    def test_order_preserved(self, monkeypatch):
        calls = []

        def fake(host, **kwargs):
            calls.append(host.ip)
            return LiveMetric(host=host.display, ip=host.ip, online=True)

        monkeypatch.setattr(monitor, "collect_live", fake)
        hosts = [Host(ip=f"10.0.0.{i}") for i in range(1, 6)]
        results = monitor.collect_live_many(hosts, max_workers=2)
        assert [r.ip for r in results] == [h.ip for h in hosts]
        assert len(calls) == 5