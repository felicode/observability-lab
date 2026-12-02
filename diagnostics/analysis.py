"""Pure diagnosis logic: topology, path finding and verdict rules.

No network calls here, so every rule can be unit-tested with fake data
(see tests/). The collectors gather the inputs; this module decides.
"""
from __future__ import annotations

import time
from collections import deque
from dataclasses import dataclass, field


# ---------------------------------------------------------------- topology

@dataclass(frozen=True)
class Endpoint:
    router: str
    interface: str

    def __str__(self) -> str:
        return f"{self.router} {self.interface}"


@dataclass(frozen=True)
class Link:
    """A cable between two routers, oriented along the path (a -> b)."""
    a: Endpoint
    b: Endpoint

    def __str__(self) -> str:
        return f"{self.a} ↔ {self.b}"

    def reversed(self) -> "Link":
        return Link(self.b, self.a)

    def key(self) -> frozenset:
        return frozenset((self.a, self.b))


class Topology:
    """Last-known-good topology learned from LLDP.

    LLDP is live: when a link goes down, its neighbour disappears. If we
    rebuilt the graph from scratch on every alert, the broken link would be
    missing from exactly the diagnosis that needs it. So links are only
    ever added (or refreshed), never removed because they are down now.
    """

    def __init__(self) -> None:
        self._links: dict[frozenset, tuple[Link, float]] = {}

    def learn(self, router: str, neighbors: list[tuple[str, str, str]],
              now: float | None = None) -> None:
        """neighbors: (local_interface, neighbor_router, neighbor_interface)."""
        now = time.time() if now is None else now
        for local_if, nbr_router, nbr_if in neighbors:
            link = Link(Endpoint(router, local_if), Endpoint(nbr_router, nbr_if))
            self._links[link.key()] = (link, now)

    def links(self) -> list[Link]:
        return [link for link, _ in self._links.values()]

    def last_seen(self, link: Link) -> float | None:
        entry = self._links.get(link.key())
        return entry[1] if entry else None

    def path(self, src: str, dst: str) -> list[Link] | None:
        """Shortest path between two routers (BFS), links oriented src -> dst."""
        adjacency: dict[str, list[Link]] = {}
        for link in self.links():
            adjacency.setdefault(link.a.router, []).append(link)
            adjacency.setdefault(link.b.router, []).append(link.reversed())

        previous: dict[str, Link | None] = {src: None}
        queue = deque([src])
        while queue:
            node = queue.popleft()
            if node == dst:
                break
            for link in adjacency.get(node, []):
                if link.b.router not in previous:
                    previous[link.b.router] = link
                    queue.append(link.b.router)

        if dst not in previous:
            return None
        hops: list[Link] = []
        node = dst
        while previous[node] is not None:
            link = previous[node]
            hops.append(link)
            node = link.a.router
        return list(reversed(hops))


# ---------------------------------------------------------------- inputs

@dataclass
class InterfaceState:
    oper: str                      # "up" / "down"
    admin: str                     # "enable" / "disable"
    errors_5m: float | None = None  # errors + discards in the last 5 min


@dataclass
class HopProbe:
    node: str                  # router or host the probe targets
    rtt_ms: float | None       # median round trip over the last minute
    success: float | None      # share of probes answered (0..1)


# ---------------------------------------------------------------- verdict

@dataclass
class Verdict:
    kind: str                  # admin_down / link_down / link_errors / grey_failure / node_unreachable / healthy_now / beyond_network / inconclusive
    summary: str
    confidence: str            # high / medium / low
    segment: str | None = None
    evidence: list[str] = field(default_factory=list)
    next_steps: list[str] = field(default_factory=list)
    # What an automated system *could* do, and whether it is allowed to.
    # The service only recommends: acting is left to a human (or a future
    # agent with change-control approval).
    remediation: dict = field(default_factory=dict)


LATENCY_JUMP_MS = 25.0     # a jump this big between two hops localises the problem
MIN_SUCCESS = 0.9          # below this, a hop is "losing packets"
MIN_ERRORS_5M = 10         # fewer errors/discards than this in 5 min is background noise
RECOVERED_ERROR_RATIO = 0.05   # under 5% bad probes in the last 5 min = users are fine again


def _segment_for(hop_index: int, hops: list[HopProbe], path: list[Link],
                 source_host: str) -> tuple[str, Link | None]:
    """Describe the segment that ends at hops[hop_index]."""
    node = hops[hop_index].node
    for link in path:
        if link.b.router == node:
            return str(link), link
    previous = hops[hop_index - 1].node if hop_index > 0 else source_host
    return f"{previous} ↔ {node}", None


def localise(hops: list[HopProbe], path: list[Link], source_host: str
             ) -> tuple[int, str, Link | None, str] | None:
    """Find the first hop where loss appears or latency jumps, AND persists.

    Read it like a traceroute: a problem at one hop only counts if every
    hop after it is affected too. A router that is slow or silent itself,
    while the hops beyond it are fine, is just deprioritising pings to its
    own control plane; traffic *through* it is not affected.

    Returns (hop_index, segment description, link or None, reason).
    """
    def bad(hop: HopProbe, baseline: float) -> bool:
        lost = hop.success is not None and hop.success < MIN_SUCCESS
        slow = hop.rtt_ms is not None and hop.rtt_ms - baseline > LATENCY_JUMP_MS
        return lost or slow

    previous_rtt = 0.0
    for i, hop in enumerate(hops):
        if bad(hop, previous_rtt):
            if all(bad(later, previous_rtt) for later in hops[i + 1:]):
                seg, link = _segment_for(i, hops, path, source_host)
                if hop.success is not None and hop.success < MIN_SUCCESS:
                    reason = f"{(1 - hop.success):.0%} of probes to {hop.node} lost"
                else:
                    reason = f"latency jumps by {hop.rtt_ms - previous_rtt:.0f} ms at {hop.node}"
                return i, seg, link, reason
            continue        # not persistent: ignore this hop, keep the baseline
        if hop.rtt_ms is not None:
            previous_rtt = hop.rtt_ms
    return None


def _fmt_hops(hops: list[HopProbe]) -> str:
    parts = []
    for hop in hops:
        rtt = "n/a" if hop.rtt_ms is None else f"{hop.rtt_ms:.1f} ms"
        loss = "" if hop.success is None or hop.success >= 0.999 else f", {1 - hop.success:.0%} loss"
        parts.append(f"{hop.node} {rtt}{loss}")
    return " → ".join(parts)


def assess(path: list[Link] | None, interfaces: dict[tuple[str, str], InterfaceState],
           hops: list[HopProbe], source_host: str = "client",
           recent_error_ratio: float | None = None) -> Verdict:
    """Turn the collected signals into one probable cause.

    recent_error_ratio: share of bad SLO probes in the last 5 minutes. Used to
    tell "the network is fine, look elsewhere" from "it already recovered".
    """
    if not path:
        return Verdict("inconclusive", "No path known between the service endpoints",
                       "low", evidence=["Topology (LLDP) has no path yet"],
                       next_steps=["Check LLDP and gNMI connectivity to the routers"])

    evidence = ["Path (LLDP): " + ", ".join(str(link) for link in path),
                "Hop probes (median, 1 min): " + _fmt_hops(hops)]
    for link in path:
        for end in (link.a, link.b):
            st = interfaces.get((end.router, end.interface))
            if st is None:
                evidence.append(f"{end}: state unknown (gNMI unreachable?)")
                continue
            errors = "n/a" if st.errors_5m is None else f"{st.errors_5m:.0f}"
            evidence.append(f"{end}: oper {st.oper.upper()}, admin {st.admin}, errors/discards (5 min) {errors}")

    # Rule 0: a router on the path does not answer gNMI at all.
    routers = [path[0].a.router] + [link.b.router for link in path]
    for router in routers:
        known = [k for k in interfaces if k[0] == router]
        if not known:
            lost = next((h for h in hops if h.node == router and (h.success or 0) < MIN_SUCCESS), None)
            return Verdict(
                "node_unreachable",
                f"Router {router} is unreachable" + (" (no gNMI answer, and probes to it fail)" if lost
                                                     else " via gNMI (management plane)"),
                "high" if lost else "medium", router, evidence,
                next_steps=[f"Check power/console of {router}", "Check the management network"],
                remediation={"action": "none", "automatic": False, "reason": "node failure"})

    # Rule 1: a link on the path is down. Both ends report it; that is ONE fault.
    for link in path:
        a = interfaces.get((link.a.router, link.a.interface))
        b = interfaces.get((link.b.router, link.b.interface))
        if not (a and b) or (a.oper == "up" and b.oper == "up"):
            continue
        admin_side = next((end for end, st in ((link.a, a), (link.b, b)) if st.admin == "disable"), None)
        if admin_side:
            return Verdict(
                "admin_down", f"Link {link} is down: {admin_side} was administratively disabled",
                "high", str(link), evidence,
                next_steps=["Check recent changes / maintenance on " + admin_side.router,
                            "If unplanned, re-enable the interface"],
                remediation={"action": f"enable {admin_side}", "automatic": False,
                             "reason": "configuration change: needs human approval (change control)"})
        return Verdict(
            "link_down", f"Link {link} is down (both ends report it, admin enabled: physical or carrier fault)",
            "high", str(link), evidence,
            next_steps=["Check optics/cabling or the carrier circuit",
                        "Open a ticket with the WAN supplier if it is a provider circuit"],
            remediation={"action": "none", "automatic": False, "reason": "physical fault"})

    # Rule 2: hop-by-hop probes localise loss or latency to a segment.
    found = localise(hops, path, source_host)
    if found:
        _, segment, link, reason = found
        evidence.append(f"Localised: {reason}, on segment {segment}")
        ends = [interfaces.get((e.router, e.interface)) for e in (link.a, link.b)] if link else []
        errors = sum((st.errors_5m or 0) for st in ends if st)
        if link and errors >= MIN_ERRORS_5M:
            return Verdict(
                "link_errors", f"Errors on {segment}: {reason}, interfaces report {errors:.0f} errors/discards",
                "high", segment, evidence,
                next_steps=["Check CRC/FCS counters and optics on both ends", "Replace the cable/optic if errors persist"],
                remediation={"action": "none", "automatic": False, "reason": "physical fault"})
        if link:
            return Verdict(
                "grey_failure",
                f"Grey failure on {segment}: {reason}, but both interfaces are UP with no errors",
                "medium", segment, evidence,
                next_steps=["Devices look healthy: suspect the transmission path or WAN provider",
                            "Check provider status / open a ticket with the carrier",
                            "Consider rerouting traffic if an alternate path exists"],
                remediation={"action": "reroute via alternate path", "automatic": False,
                             "reason": "no alternate path in this topology"})
        return Verdict(
            "grey_failure", f"Degradation on access segment {segment}: {reason}",
            "medium", segment, evidence,
            next_steps=["Check the LAN switch / host network interface"],
            remediation={"action": "none", "automatic": False, "reason": "outside routed path"})

    # Rule 3: nothing wrong now, and users are fine now (healthy, or already recovered).
    # Burn-rate alerts look back over a window (30 min for the slow burn), so
    # they keep firing for a while after the fault is gone.
    if recent_error_ratio is not None and recent_error_ratio < RECOVERED_ERROR_RATIO:
        evidence.append(f"Recent SLO probes: {recent_error_ratio:.1%} bad in the last 5 min")
        return Verdict(
            "healthy_now", "No fault right now: the path is healthy and recent probes are good. "
                           "If an alert is still firing, it is counting errors from earlier in its window",
            "medium", None, evidence,
            next_steps=["Check the incident history and dashboard for what happened earlier",
                        "The alert clears by itself as its window rolls over"],
            remediation={"action": "none", "automatic": False, "reason": "already recovered"})

    # Rule 4: users are still affected but the network path looks clean.
    return Verdict(
        "beyond_network", "Network path looks healthy: all hops answer fast and interfaces are clean",
        "medium", None, evidence,
        next_steps=["Check the application/server at the target site",
                    "Check whether the probe itself is healthy"],
        remediation={"action": "none", "automatic": False, "reason": "not a network fault"})


def priority(severity: str | None, criticality: str | None) -> str:
    """Business context: the same alert matters more for a critical site."""
    if severity == "page":
        return "P1" if criticality == "high" else "P2"
    return "P3"
