"""Unit tests for the diagnosis rules: no lab needed.

Run:  make test
"""
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from analysis import Endpoint, HopProbe, InterfaceState, Link, Topology, assess, priority  # noqa: E402

# The lab's LLDP view: site-a e1-1 <-> wan e1-1, wan e1-2 <-> site-b e1-1
LLDP = {
    "site-a": [("ethernet-1/1", "wan", "ethernet-1/1")],
    "wan": [("ethernet-1/1", "site-a", "ethernet-1/1"), ("ethernet-1/2", "site-b", "ethernet-1/1")],
    "site-b": [("ethernet-1/1", "wan", "ethernet-1/2")],
}


def topology():
    topo = Topology()
    for router, neighbors in LLDP.items():
        topo.learn(router, neighbors)
    return topo


def healthy_interfaces():
    return {(r, i): InterfaceState("up", "enable", 0.0) for r, i in [
        ("site-a", "ethernet-1/1"), ("wan", "ethernet-1/1"),
        ("wan", "ethernet-1/2"), ("site-b", "ethernet-1/1")]}


def hops(site_a=1.0, wan=1.5, site_b=2.0, server=2.5, loss_at=()):
    """loss_at: nodes whose probes lose 60% (real path loss affects every later hop)."""
    values = {"site-a": site_a, "wan": wan, "site-b": site_b, "server-b": server}
    return [HopProbe(n, rtt, 0.4 if n in loss_at else 1.0) for n, rtt in values.items()]


# ---------------------------------------------------------------- topology

def test_path_follows_lldp_in_order():
    path = topology().path("site-a", "site-b")
    assert [str(link) for link in path] == [
        "site-a ethernet-1/1 ↔ wan ethernet-1/1",
        "wan ethernet-1/2 ↔ site-b ethernet-1/1",
    ]


def test_link_is_remembered_when_lldp_neighbor_disappears():
    topo = topology()
    # The link wan e1-2 <-> site-b goes down: LLDP no longer reports it
    topo.learn("wan", [("ethernet-1/1", "site-a", "ethernet-1/1")])
    topo.learn("site-b", [])
    assert topo.path("site-a", "site-b") is not None


def test_both_directions_of_a_link_are_one_link():
    assert len(topology().links()) == 2


# ---------------------------------------------------------------- verdicts

def test_admin_down_is_identified_as_a_change():
    ifs = healthy_interfaces()
    ifs[("wan", "ethernet-1/2")] = InterfaceState("down", "disable", 0.0)
    ifs[("site-b", "ethernet-1/1")] = InterfaceState("down", "enable", 0.0)
    v = assess(topology().path("site-a", "site-b"), ifs, hops(site_b=None, server=None))
    assert v.kind == "admin_down"
    assert "wan ethernet-1/2" in v.summary
    assert v.remediation["automatic"] is False


def test_physical_link_down():
    ifs = healthy_interfaces()
    ifs[("site-a", "ethernet-1/1")] = InterfaceState("down", "enable")
    ifs[("wan", "ethernet-1/1")] = InterfaceState("down", "enable")
    v = assess(topology().path("site-a", "site-b"), ifs, hops())
    assert v.kind == "link_down"
    assert v.segment == "site-a ethernet-1/1 ↔ wan ethernet-1/1"


def test_grey_failure_latency_on_healthy_link():
    v = assess(topology().path("site-a", "site-b"), healthy_interfaces(),
               hops(site_b=82.0, server=83.0))
    assert v.kind == "grey_failure"
    assert v.segment == "wan ethernet-1/2 ↔ site-b ethernet-1/1"


def test_loss_with_errors_points_at_physical_layer():
    ifs = healthy_interfaces()
    ifs[("wan", "ethernet-1/2")].errors_5m = 340
    v = assess(topology().path("site-a", "site-b"), ifs, hops(loss_at=("site-b", "server-b")))
    assert v.kind == "link_errors"


def test_problem_on_last_lan_segment():
    v = assess(topology().path("site-a", "site-b"), healthy_interfaces(), hops(server=90.0), "client-a")
    assert v.kind == "grey_failure"
    assert v.segment == "site-b ↔ server-b"


def test_clean_network_points_beyond_it():
    v = assess(topology().path("site-a", "site-b"), healthy_interfaces(), hops(), recent_error_ratio=0.6)
    assert v.kind == "beyond_network"


def test_alert_still_firing_after_recovery():
    # The slow-burn alert looks back 30 min: it fires after the fault is gone
    v = assess(topology().path("site-a", "site-b"), healthy_interfaces(), hops(), recent_error_ratio=0.0)
    assert v.kind == "healthy_now"


def test_silent_intermediate_hop_is_not_a_fault():
    # site-b does not answer pings to itself, but server-b behind it is fine:
    # traffic through site-b works (found on the live lab, see Build Log)
    probes = hops()
    probes[2] = HopProbe("site-b", None, 0.0)
    v = assess(topology().path("site-a", "site-b"), healthy_interfaces(), probes)
    assert v.kind == "beyond_network"


def test_slow_intermediate_hop_is_not_a_fault():
    v = assess(topology().path("site-a", "site-b"), healthy_interfaces(), hops(wan=160.0))
    assert v.kind == "beyond_network"


def test_a_few_errors_are_noise():
    ifs = healthy_interfaces()
    for st in ifs.values():
        st.errors_5m = 1
    v = assess(topology().path("site-a", "site-b"), ifs, hops(site_b=82.0, server=83.0))
    assert v.kind == "grey_failure"


def test_router_that_does_not_answer_gnmi():
    ifs = {k: v for k, v in healthy_interfaces().items() if k[0] != "wan"}
    v = assess(topology().path("site-a", "site-b"), ifs, hops(loss_at=("wan", "site-b", "server-b")))
    assert v.kind == "node_unreachable"
    assert v.confidence == "high"


def test_no_path_is_inconclusive():
    assert assess(None, {}, []).kind == "inconclusive"


def test_priority_uses_business_criticality():
    assert priority("page", "high") == "P1"
    assert priority("page", "medium") == "P2"
    assert priority("ticket", "high") == "P3"


def test_endpoint_str():
    assert str(Link(Endpoint("a", "e1"), Endpoint("b", "e2"))) == "a e1 ↔ b e2"
