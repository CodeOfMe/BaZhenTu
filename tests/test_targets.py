"""targets 模块测试:目标展开、压缩写法、通配符、去重。"""

import pytest

from bazhentu.targets import (
    Host,
    expand_target,
    parse_targets,
    wildcard_candidates,
)


class TestExpandTarget:
    def test_single_ip(self):
        assert expand_target("192.168.81.42") == ["192.168.81.42"]

    def test_hostname(self):
        assert expand_target("node1.local") == ["node1.local"]

    def test_all_sentinel(self):
        assert expand_target("all") == ["all"]

    def test_cidr(self):
        result = expand_target("10.0.0.0/30")
        assert result == ["10.0.0.1", "10.0.0.2"]

    def test_cidr_too_big(self):
        with pytest.raises(ValueError):
            expand_target("10.0.0.0/8")

    def test_compact_list(self):
        result = expand_target("192.168.81.1,43,44")
        assert result == ["192.168.81.1", "192.168.81.43", "192.168.81.44"]

    def test_compact_range(self):
        result = expand_target("192.168.81.42-45")
        assert result == [
            "192.168.81.42",
            "192.168.81.43",
            "192.168.81.44",
            "192.168.81.45",
        ]

    def test_compact_mixed(self):
        result = expand_target("192.168.81.1,43,45-47")
        assert result == [
            "192.168.81.1",
            "192.168.81.43",
            "192.168.81.45",
            "192.168.81.46",
            "192.168.81.47",
        ]

    def test_wildcard_single(self):
        result = expand_target("192.168.81.*")
        assert len(result) == 256
        assert result[0] == "192.168.81.0"
        assert result[-1] == "192.168.81.255"

    def test_wildcard_middle(self):
        result = expand_target("192.168.*.42")
        assert len(result) == 256
        assert "192.168.0.42" in result
        assert "192.168.81.42" in result

    def test_wildcard_candidates(self):
        cands = wildcard_candidates("10.*.0.1")
        assert "10.0.0.1" in cands
        assert "10.255.0.1" in cands
        assert len(cands) == 256

    def test_invalid(self):
        with pytest.raises(ValueError):
            expand_target("not an ip !!")

    def test_ipv6_single(self):
        # 目前按域名/主机名处理也可
        assert expand_target("fe80::1") == ["fe80::1"]


class TestParseTargets:
    def test_dedup(self):
        result = parse_targets(["10.0.0.1", "10.0.0.1"])
        assert result == ["10.0.0.1"]

    def test_overlap_cidr_and_single(self):
        result = parse_targets(["10.0.0.0/30", "10.0.0.1"])
        assert result == ["10.0.0.1", "10.0.0.2"]

    def test_named_target_keeps_name_key(self):
        # name=ip 形式:值仍是 ip,名字在 parse 层仅用于展示
        result = parse_targets(["web1=10.0.0.1"])
        assert result == ["10.0.0.1"]

    def test_reachable_filter(self):
        result = parse_targets(
            ["10.0.0.1", "10.0.0.2", "10.0.0.3"],
            check_reachable=lambda ip: ip != "10.0.0.2",
        )
        assert result == ["10.0.0.1", "10.0.0.3"]

    def test_order_preserved(self):
        result = parse_targets(["10.0.0.3", "10.0.0.1", "10.0.0.2"])
        assert result == ["10.0.0.3", "10.0.0.1", "10.0.0.2"]


class TestHost:
    def test_display_without_name(self):
        h = Host(ip="10.0.0.1")
        assert h.display == "10.0.0.1"

    def test_display_with_name(self):
        h = Host(ip="10.0.0.1", name="web1")
        assert h.display == "web1"

    def test_defaults(self):
        h = Host(ip="10.0.0.1")
        assert h.port == 22
        assert h.user is None
        assert h.password is None
        assert h.tags == []