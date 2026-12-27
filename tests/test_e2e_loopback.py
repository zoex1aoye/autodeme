"""网络可见性策略与 Loopback Gate 单元测试。"""

from __future__ import annotations

import pytest

from autodeme.e2e.loopback import (
    LoopbackViolationError,
    NetworkExposurePolicy,
    audit_command_exposure,
    audit_docker_compose_ports,
    is_loopback_host,
    parse_lsof_listeners,
    parse_netstat_listeners,
    parse_ss_listeners,
    validate_bind_host,
    verify_ports_loopback_only,
)


def test_is_loopback_host_and_validate_policy() -> None:
    for ok in ("127.0.0.1", "127.0.0.2", "::1", "[::1]", "localhost", "LOCALHOST"):
        assert is_loopback_host(ok) is True
        assert validate_bind_host(ok) == ok

    for bad in ("0.0.0.0", "::", "*", "", "10.0.0.5", "192.168.1.20"):
        assert is_loopback_host(bad) is False

    for bad_bind in ("0.0.0.0", "::", "*", "10.0.0.5", "192.168.1.20"):
        with pytest.raises(LoopbackViolationError):
            validate_bind_host(bad_bind, policy=NetworkExposurePolicy.LOOPBACK_ONLY)

    # 开发/测试显式放开 lan_allowed 时允许非回环地址
    assert validate_bind_host("0.0.0.0", policy=NetworkExposurePolicy.LAN_ALLOWED) == "0.0.0.0"


def test_audit_command_and_docker_compose_exposure() -> None:
    ok, issues = audit_command_exposure("vite --host 127.0.0.1 --port 5173")
    assert ok and not issues

    ok_bad, issues_bad = audit_command_exposure("vite --host --port 5173")
    assert not ok_bad and any("vite --host" in i for i in issues_bad)

    ok_bad2, issues_bad2 = audit_command_exposure("uvicorn app:app --host 0.0.0.0 --port 8000")
    assert not ok_bad2 and any("通配监听" in i for i in issues_bad2)

    ok_bad3, issues_bad3 = audit_command_exposure("docker run -p 8080:80 nginx")
    assert not ok_bad3 and any("127.0.0.1:" in i for i in issues_bad3)

    ok_good_docker, _ = audit_command_exposure("docker run -p 127.0.0.1:8080:80 nginx")
    assert ok_good_docker

    # lan_allowed 下跳过阻断
    ok_lan, _ = audit_command_exposure(
        "uvicorn app:app --host 0.0.0.0", policy=NetworkExposurePolicy.LAN_ALLOWED
    )
    assert ok_lan

    # docker compose config --format json 审计
    bad_compose = {
        "services": {
            "db": {"ports": [{"published": "5432", "target": 5432}]},
            "web": {"ports": ["0:8080"]},
        }
    }
    ok_c, issues_c = audit_docker_compose_ports(bad_compose)
    assert not ok_c and len(issues_c) == 2

    good_compose = {
        "services": {
            "db": {"ports": [{"host_ip": "127.0.0.1", "published": "5432", "target": 5432}]},
            "web": {"ports": ["127.0.0.1:8080:8080"]},
        }
    }
    ok_cg, issues_cg = audit_docker_compose_ports(good_compose)
    assert ok_cg and not issues_cg


def test_parse_platform_listeners_and_loopback_gate() -> None:
    lsof_out = """COMMAND   PID USER   FD   TYPE             DEVICE SIZE/OFF NODE NAME
java    12345 user  123u  IPv6 0x1      0t0  TCP *:8080 (LISTEN)
node    12346 user   21u  IPv4 0x2      0t0  TCP 127.0.0.1:5173 (LISTEN)
Python  12347 user   12u  IPv6 0x3      0t0  TCP [::1]:8765 (LISTEN)
"""
    parsed_lsof = parse_lsof_listeners(lsof_out)
    assert ("*", 8080) in parsed_lsof
    assert ("127.0.0.1", 5173) in parsed_lsof
    assert ("::1", 8765) in parsed_lsof

    ok_good, violations_good = verify_ports_loopback_only({5173, 8765}, listeners=parsed_lsof)
    assert ok_good and not violations_good

    ok_bad, violations_bad = verify_ports_loopback_only({8080, 5173}, listeners=parsed_lsof)
    assert not ok_bad and len(violations_bad) == 1 and "8080" in violations_bad[0]

    ss_out = """LISTEN 0 128 127.0.0.1:8000 0.0.0.0:*
LISTEN 0 128 0.0.0.0:9000 0.0.0.0:*
"""
    assert parse_ss_listeners(ss_out) == [("127.0.0.1", 8000), ("0.0.0.0", 9000)]

    win_out = """  TCP    127.0.0.1:5173         0.0.0.0:0              LISTENING       1234
  TCP    0.0.0.0:8080           0.0.0.0:0              LISTENING       5678
"""
    assert parse_netstat_listeners(win_out) == [("127.0.0.1", 5173), ("0.0.0.0", 8080)]
