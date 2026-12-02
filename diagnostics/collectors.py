"""Collectors: gather live signals from the routers (gNMI) and Prometheus.

- gNMI Get:   topology (LLDP) and current interface state, straight from the
              device: the source of truth at the moment of the alert.
- Prometheus: history and rates (hop probes over the last minute, error
              counters over the last 5 minutes), already collected by gNMIc.
"""
from __future__ import annotations

import logging
from concurrent.futures import ThreadPoolExecutor

import requests
from pygnmi.client import gNMIclient

from analysis import HopProbe, InterfaceState

log = logging.getLogger(__name__)


class GnmiCollector:
    def __init__(self, username: str, password: str, port: int = 57400, timeout: int = 5):
        self.username, self.password = username, password
        self.port, self.timeout = port, timeout

    def _get(self, router: str, paths: list[str]) -> list[dict]:
        """Return the list of {path, val} updates for a gNMI Get."""
        with gNMIclient(target=(router, self.port), username=self.username,
                        password=self.password, skip_verify=True,
                        timeout=self.timeout) as client:
            response = client.get(path=paths, encoding="json_ietf")
        updates = []
        for notification in response.get("notification", []):
            updates.extend(notification.get("update") or [])
        return updates

    def lldp_neighbors(self, router: str) -> list[tuple[str, str, str]]:
        """[(local_interface, neighbor_router, neighbor_interface)]"""
        neighbors = []
        for update in self._get(router, ["/system/lldp"]):
            for interface in (update.get("val") or {}).get("interface", []):
                if not interface.get("name", "").startswith("ethernet"):
                    continue
                for nbr in interface.get("neighbor", []):
                    if nbr.get("system-name") and nbr.get("port-id"):
                        neighbors.append((interface["name"], nbr["system-name"], nbr["port-id"]))
        return neighbors

    def interface_state(self, router: str, interface: str) -> tuple[str, str]:
        """(oper-state, admin-state) right now."""
        state = {"oper-state": "unknown", "admin-state": "unknown"}
        paths = [f"/interface[name={interface}]/{leaf}" for leaf in state]
        for update in self._get(router, paths):
            leaf = update["path"].rsplit("/", 1)[-1]
            if leaf in state:
                state[leaf] = str(update["val"])
        return state["oper-state"], state["admin-state"]

    def many_interface_states(self, endpoints: list[tuple[str, str]]) -> dict[tuple[str, str], tuple[str, str] | None]:
        """Query several (router, interface) pairs in parallel; None if unreachable."""
        def one(endpoint):
            try:
                return endpoint, self.interface_state(*endpoint)
            except Exception as exc:  # a router that is down must not stop the diagnosis
                log.warning("gNMI get failed for %s: %s", endpoint, exc)
                return endpoint, None
        with ThreadPoolExecutor(max_workers=8) as pool:
            return dict(pool.map(one, endpoints))


class PrometheusCollector:
    def __init__(self, url: str, timeout: int = 5):
        self.url, self.timeout = url.rstrip("/"), timeout

    def query(self, expr: str) -> list[tuple[dict, float]]:
        r = requests.get(f"{self.url}/api/v1/query", params={"query": expr}, timeout=self.timeout)
        r.raise_for_status()
        return [(s["metric"], float(s["value"][1])) for s in r.json()["data"]["result"]]

    def hop_probes(self) -> list[HopProbe]:
        """Hop-by-hop probes from the source site, ordered by hop number."""
        rtt = {m["hop"]: v * 1000 for m, v in self.query(
            'quantile_over_time(0.5, probe_duration_seconds{job="path-probe"}[1m])')}
        ok = {m["hop"]: v for m, v in self.query(
            'avg_over_time(probe_success{job="path-probe"}[1m])')}
        nodes = {m["hop"]: m["node"] for m, _ in self.query('probe_success{job="path-probe"}')}
        probes = []
        for hop in sorted(nodes, key=int):
            success = ok.get(hop)
            # A failed probe's duration is just the timeout: not a real latency
            rtt_ms = rtt.get(hop) if success is None or success >= 0.5 else None
            probes.append(HopProbe(nodes[hop], rtt_ms, success))
        return probes

    def interface_errors_5m(self) -> dict[tuple[str, str], float]:
        """Errors + discards (in and out) per interface over the last 5 minutes."""
        expr = " + ".join(
            f'sum by (source, interface_name) (increase(gnmic_interface_counters_{c}[5m]))'
            for c in ("in_error_packets", "out_error_packets", "in_discarded_packets", "out_discarded_packets"))
        return {(m["source"].split(":")[0], m["interface_name"]): v for m, v in self.query(expr)}

    def slo_snapshot(self) -> dict[str, float | None]:
        out = {}
        for name, expr in {"sli_1h": "1 - sli:error_ratio:1h", "error_ratio_5m": "sli:error_ratio:5m",
                           "burn_rate_1h": "slo:burn_rate:1h",
                           "budget_remaining": "slo:error_budget_remaining:30d"}.items():
            result = self.query(expr)
            out[name] = result[0][1] if result else None
        return out
