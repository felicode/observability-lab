"""Diagnostics service: turns an SLO alert into a probable cause.

    Alertmanager --POST /alerts--> diagnose() --> incident page (/)
                                              --> Grafana annotation
                                              --> /metrics (how fast, how often)

Endpoints
    POST /alerts               Alertmanager webhook
    GET  /                     incident page (auto-refresh)
    GET  /api/incidents        incidents as JSON
    GET  /api/diagnose/<svc>   run a diagnosis now, without an alert
    GET  /metrics              Prometheus metrics of the service itself
    GET  /health
"""
from __future__ import annotations

import logging
import os
import threading
import time
from dataclasses import asdict
from datetime import datetime, timezone

import requests
import yaml
from flask import Flask, Response, jsonify, render_template_string, request
from prometheus_client import CONTENT_TYPE_LATEST, Counter, Histogram, generate_latest

from analysis import InterfaceState, Topology, assess, priority
from collectors import GnmiCollector, PrometheusCollector

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
log = logging.getLogger("diagnostics")

HERE = os.path.dirname(os.path.abspath(__file__))
with open(os.path.join(HERE, "services.yaml")) as f:
    CATALOG = yaml.safe_load(f)

GRAFANA_URL = os.environ.get("GRAFANA_URL", "http://grafana:3000")
gnmi = GnmiCollector(os.environ.get("GNMI_USERNAME", "admin"), os.environ.get("GNMI_PASSWORD", ""))
prom = PrometheusCollector(os.environ.get("PROMETHEUS_URL", "http://prometheus:9090"))
topology = Topology()

# ---------------------------------------------------------------- metrics
# The feedback loop: is automation actually making recovery faster?
DIAGNOSES = Counter("diagnostics_runs_total", "Diagnoses run", ["verdict"])
DIAGNOSIS_SECONDS = Histogram("diagnostics_duration_seconds", "Time to collect signals and decide",
                              buckets=(0.5, 1, 2, 5, 10, 30))
TIME_TO_DIAGNOSIS = Histogram("diagnostics_time_to_diagnosis_seconds",
                              "From alert firing to probable cause available",
                              buckets=(5, 10, 20, 30, 60, 120, 300))
INCIDENT_SECONDS = Histogram("diagnostics_incident_duration_seconds",
                             "From alert firing to resolved (time to recover)",
                             buckets=(60, 300, 600, 1800, 3600, 7200))

# ---------------------------------------------------------------- topology

def refresh_topology() -> None:
    for router in CATALOG["routers"]:
        try:
            topology.learn(router, gnmi.lldp_neighbors(router))
        except Exception as exc:
            log.warning("LLDP refresh failed for %s: %s", router, exc)


def topology_refresher() -> None:
    while True:
        refresh_topology()
        time.sleep(60)


# ---------------------------------------------------------------- diagnosis

def diagnose(service_name: str) -> dict:
    service = CATALOG["services"][service_name]
    started = time.monotonic()
    refresh_topology()   # learn anything new; links that are down now stay known

    path = topology.path(service["source"]["router"], service["target"]["router"])
    endpoints = [(e.router, e.interface) for link in (path or []) for e in (link.a, link.b)]

    states = gnmi.many_interface_states(endpoints)
    try:
        errors = prom.interface_errors_5m()
        hops = prom.hop_probes()
        slo = prom.slo_snapshot()
    except Exception as exc:
        log.warning("Prometheus query failed: %s", exc)
        errors, hops, slo = {}, [], {}

    interfaces = {ep: InterfaceState(st[0], st[1], errors.get(ep))
                  for ep, st in states.items() if st is not None}
    verdict = assess(path, interfaces, hops, service["source"]["host"], slo.get("error_ratio_5m"))

    elapsed = time.monotonic() - started
    DIAGNOSIS_SECONDS.observe(elapsed)
    DIAGNOSES.labels(verdict.kind).inc()
    log.info("diagnosis %s: %s (%.1fs)", service_name, verdict.summary, elapsed)
    return {"service": service_name, "verdict": asdict(verdict), "slo": slo,
            "diagnosed_at": now_iso(), "took_seconds": round(elapsed, 2)}


# ---------------------------------------------------------------- incidents

incidents: list[dict] = []          # newest first
open_by_key: dict[str, dict] = {}
lock = threading.Lock()


def now_iso() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def parse_time(value: str) -> datetime:
    # Alertmanager sends RFC3339 with nanoseconds: trim to microseconds
    value = value.replace("Z", "+00:00")
    if "." in value:
        head, tail = value.split(".", 1)
        frac, _, tz = tail.partition("+")
        value = f"{head}.{frac[:6]}+{tz}"
    return datetime.fromisoformat(value)


def grafana_annotation(incident: dict) -> None:
    """Mark the incident on the dashboard timeline (a region once resolved)."""
    try:
        if incident.get("annotation_id") is None:
            verdict = incident["diagnosis"]["verdict"]
            r = requests.post(f"{GRAFANA_URL}/api/annotations", timeout=5, json={
                "time": int(parse_time(incident["started_at"]).timestamp() * 1000),
                "tags": ["incident", incident["priority"], verdict["kind"]],
                "text": f"{incident['priority']} {verdict['kind']}: {verdict['summary']}"})
            r.raise_for_status()
            incident["annotation_id"] = r.json().get("id")
        elif incident["status"] == "resolved":
            requests.patch(f"{GRAFANA_URL}/api/annotations/{incident['annotation_id']}", timeout=5,
                           json={"timeEnd": int(parse_time(incident["resolved_at"]).timestamp() * 1000)})
    except Exception as exc:
        log.warning("Grafana annotation failed: %s", exc)


def run_diagnosis(incident: dict) -> None:
    result = diagnose(incident["service"])
    with lock:
        if incident["status"] != "open":
            return
        first = incident.get("diagnosis") is None
        incident["diagnosis"] = result
        # History records changes of cause only, not every re-check
        if not incident["history"] or incident["history"][-1]["kind"] != result["verdict"]["kind"]:
            incident["history"].append({"at": result["diagnosed_at"], "kind": result["verdict"]["kind"],
                                        "summary": result["verdict"]["summary"]})
        if first:
            ttd = (parse_time(result["diagnosed_at"]) - parse_time(incident["started_at"])).total_seconds()
            incident["time_to_diagnosis_seconds"] = round(ttd)
            TIME_TO_DIAGNOSIS.observe(max(ttd, 0))
    if first:
        grafana_annotation(incident)


def rediagnose_open_incidents() -> None:
    """Alertmanager only re-notifies when the set of alerts changes, so a
    cause that changes mid-incident (delay -> outage) would go unnoticed.
    Re-check open incidents every minute instead."""
    while True:
        time.sleep(60)
        with lock:
            still_open = list(open_by_key.values())
        for incident in still_open:
            try:
                run_diagnosis(incident)
            except Exception as exc:
                log.warning("re-diagnosis failed: %s", exc)


# ---------------------------------------------------------------- web

app = Flask(__name__)


@app.post("/alerts")
def alerts():
    payload = request.get_json(force=True)
    key = payload.get("groupLabels", {}).get("slo") or payload.get("groupKey", "unknown")
    firing = [a for a in payload.get("alerts", []) if a.get("status") == "firing"]
    service_name = key if key in CATALOG["services"] else None

    with lock:
        incident = open_by_key.get(key)
        if payload.get("status") == "firing" and firing and service_name:
            names = sorted({a["labels"]["alertname"] for a in firing})
            severity = "page" if any(a["labels"].get("severity") == "page" for a in firing) else "ticket"
            if incident is None:
                incident = {
                    "id": len(incidents) + 1, "service": service_name, "status": "open",
                    "started_at": min(a["startsAt"] for a in firing), "opened_at": now_iso(),
                    "alerts": names, "severity": severity,
                    "priority": priority(severity, CATALOG["services"][service_name].get("criticality")),
                    "diagnosis": None, "history": [], "annotation_id": None}
                incidents.insert(0, incident)
                open_by_key[key] = incident
                log.info("incident #%s opened for %s (%s)", incident["id"], key, ", ".join(names))
            else:
                incident["alerts"] = sorted(set(incident["alerts"]) | set(names))
                # Escalate: a page joining an open ticket raises the priority
                if severity == "page" and incident["severity"] != "page":
                    incident["severity"] = "page"
                    incident["priority"] = priority("page", CATALOG["services"][service_name].get("criticality"))
                    incident["history"].append({"at": now_iso(), "kind": "escalated",
                                                "summary": f"escalated to {incident['priority']}: {', '.join(names)} firing"})
                    log.info("incident #%s escalated to %s", incident["id"], incident["priority"])
            # Diagnose in the background: Alertmanager should not wait for us
            threading.Thread(target=run_diagnosis, args=(incident,), daemon=True).start()

        elif payload.get("status") == "resolved" and incident is not None:
            incident["status"] = "resolved"
            incident["resolved_at"] = max(a.get("endsAt", now_iso()) for a in payload["alerts"])
            duration = (parse_time(incident["resolved_at"]) - parse_time(incident["started_at"])).total_seconds()
            incident["duration_seconds"] = round(duration)
            INCIDENT_SECONDS.observe(max(duration, 0))
            del open_by_key[key]
            log.info("incident #%s resolved after %ss", incident["id"], incident["duration_seconds"])
            threading.Thread(target=grafana_annotation, args=(incident,), daemon=True).start()

    return {"status": "accepted"}


@app.get("/api/incidents")
def api_incidents():
    with lock:
        return jsonify(incidents)


@app.get("/api/diagnose/<service_name>")
def api_diagnose(service_name: str):
    if service_name not in CATALOG["services"]:
        return {"error": f"unknown service {service_name}"}, 404
    return jsonify(diagnose(service_name))


@app.get("/metrics")
def metrics():
    return Response(generate_latest(), mimetype=CONTENT_TYPE_LATEST)


@app.get("/health")
def health():
    return {"status": "ok", "links_known": len(topology.links())}


PAGE = """<!doctype html>
<html lang="en"><head><meta charset="utf-8"><meta http-equiv="refresh" content="10">
<title>Incidents · Network Observability Lab</title>
<style>
 body{font:15px/1.5 system-ui,sans-serif;background:#111217;color:#d8d9da;margin:0;padding:24px 32px}
 h1{font-size:20px;margin:0 0 4px} .sub{color:#8e8e8e;margin-bottom:24px}
 .card{background:#181b1f;border:1px solid #2c3235;border-radius:6px;padding:16px 20px;margin-bottom:16px}
 .open{border-left:4px solid #f2495c} .resolved{border-left:4px solid #73bf69;opacity:.85}
 .row{display:flex;gap:10px;align-items:center;flex-wrap:wrap}
 .tag{font-size:12px;padding:2px 8px;border-radius:3px;background:#2c3235}
 .P1{background:#c4162a;color:#fff} .P2{background:#ff9830;color:#111} .P3{background:#5794f2;color:#111}
 .summary{font-size:17px;font-weight:600;margin:10px 0}
 .meta{color:#8e8e8e;font-size:13px} ul{margin:6px 0 0;padding-left:20px} li{margin:2px 0}
 h3{font-size:13px;text-transform:uppercase;letter-spacing:.05em;color:#8e8e8e;margin:14px 0 2px}
 code{background:#22252b;padding:1px 5px;border-radius:3px}
</style></head><body>
<h1>Incidents</h1>
<div class="sub">Alerts from Alertmanager, diagnosed automatically from gNMI device state, LLDP topology and hop-by-hop probes. Refreshes every 10 s.</div>
{% if not incidents %}<div class="card">No incidents yet. Try <code>make degrade</code> or <code>make outage</code>.</div>{% endif %}
{% for i in incidents %}{% set d = i.diagnosis %}
<div class="card {{ i.status }}">
 <div class="row">
  <span class="tag {{ i.priority }}">{{ i.priority }}</span>
  <span class="tag">#{{ i.id }} · {{ i.status | upper }}</span>
  <span class="tag">{{ i.service }}</span>
  {% if d %}<span class="tag">{{ d.verdict.kind }} · confidence {{ d.verdict.confidence }}</span>{% endif %}
 </div>
 <div class="summary">{{ d.verdict.summary if d else "Diagnosing…" }}</div>
 <div class="meta">
  Alerts: {{ i.alerts | join(", ") }} · firing since {{ i.started_at[:19] | replace("T", " ") }} UTC
  {% if i.time_to_diagnosis_seconds is not none %} · diagnosed {{ i.time_to_diagnosis_seconds }} s after firing{% endif %}
  {% if i.status == "resolved" %} · resolved after {{ (i.duration_seconds // 60) }} min {{ i.duration_seconds % 60 }} s{% endif %}
  {% if d and d.slo.burn_rate_1h is not none %} · burn rate {{ "%.0f" | format(d.slo.burn_rate_1h) }}× · budget left {{ "%.1f" | format(d.slo.budget_remaining * 100) }}%{% endif %}
 </div>
 {% if d %}
 <h3>Evidence</h3><ul>{% for e in d.verdict.evidence %}<li>{{ e }}</li>{% endfor %}</ul>
 <h3>Next steps</h3><ul>{% for s in d.verdict.next_steps %}<li>{{ s }}</li>{% endfor %}</ul>
 {% if d.verdict.remediation %}<h3>Automation</h3><ul><li>Possible action: <code>{{ d.verdict.remediation.action }}</code>
   · automatic: <b>{{ "yes" if d.verdict.remediation.automatic else "no" }}</b> ({{ d.verdict.remediation.reason }})</li></ul>{% endif %}
 {% if i.history | length > 1 %}<h3>Diagnosis history</h3><ul>{% for h in i.history %}<li>{{ h.at[11:19] }} {{ h.kind }}: {{ h.summary }}</li>{% endfor %}</ul>{% endif %}
 {% endif %}
</div>{% endfor %}
</body></html>"""


@app.get("/")
def index():
    with lock:
        return render_template_string(PAGE, incidents=incidents)


threading.Thread(target=topology_refresher, daemon=True).start()
threading.Thread(target=rediagnose_open_incidents, daemon=True).start()
