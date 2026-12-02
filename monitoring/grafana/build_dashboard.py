"""Generate the Grafana dashboard JSON (the dashboard's source of truth).

    python3 monitoring/grafana/build_dashboard.py monitoring/grafana/dashboards/netobs.json

Grafana reloads the provisioned file automatically within a few seconds.
"""
import json, sys
DS = {"type": "prometheus", "uid": "prometheus"}
panels, pid = [], [0]
def nid():
    pid[0] += 1; return pid[0]
def row(title, y):
    panels.append({"type": "row", "title": title, "id": nid(), "collapsed": False,
                   "gridPos": {"x": 0, "y": y, "w": 24, "h": 1}, "panels": []})
def tgt(expr, legend=""):
    return {"datasource": DS, "expr": expr, "legendFormat": legend, "refId": chr(64 + 1)}
def stat(title, expr, x, y, unit, steps, desc, decimals=2, w=6):
    panels.append({"type": "stat", "title": title, "id": nid(), "datasource": DS, "description": desc,
        "gridPos": {"x": x, "y": y, "w": w, "h": 5}, "targets": [tgt(expr)],
        "options": {"reduceOptions": {"calcs": ["lastNotNull"]}, "colorMode": "background", "graphMode": "area", "textMode": "value"},
        "fieldConfig": {"defaults": {"unit": unit, "decimals": decimals,
            "thresholds": {"mode": "absolute", "steps": steps}}, "overrides": []}})
def ts(title, targets, x, y, w, unit, desc, thresholds=None, extra=None):
    d = {"unit": unit, "custom": {"lineWidth": 2, "fillOpacity": 10, "showPoints": "never"}}
    if thresholds:
        d["thresholds"] = {"mode": "absolute", "steps": thresholds}
        d["custom"]["thresholdsStyle"] = {"mode": "line+area"}
    if extra: d.update(extra)
    t = []
    for i, (e, l) in enumerate(targets):
        x_ = tgt(e, l); x_["refId"] = chr(65 + i); t.append(x_)
    panels.append({"type": "timeseries", "title": title, "id": nid(), "datasource": DS, "description": desc,
        "gridPos": {"x": x, "y": y, "w": w, "h": 8}, "targets": t,
        "options": {"legend": {"displayMode": "list", "placement": "bottom"}, "tooltip": {"mode": "multi"}},
        "fieldConfig": {"defaults": d, "overrides": []}})

G, Y, R = "green", "yellow", "red"
row("SLO scorecard: Lisbon → Erlangen connectivity (target 99.5% of probes OK and < 50 ms, 30 days)", 0)
stat("SLI (last 1h)", "1 - sli:error_ratio:1h", 0, 1, "percentunit",
     [{"color": R, "value": None}, {"color": Y, "value": 0.99}, {"color": G, "value": 0.995}],
     "Share of good probes in the last hour. Good = reply received AND round trip under 50 ms.", 3)
stat("Error budget remaining (30d)", "slo:error_budget_remaining:30d", 6, 1, "percentunit",
     [{"color": R, "value": None}, {"color": Y, "value": 0.25}, {"color": G, "value": 0.5}],
     "Budget = 0.5% of 30 days = 3.6 h of bad probes. Each bad probe spends 5 s. 100% = untouched, 0% = SLO breached.", 1)
stat("Burn rate (1h)", "slo:burn_rate:1h", 12, 1, "x",
     [{"color": G, "value": None}, {"color": Y, "value": 6}, {"color": R, "value": 14.4}],
     "How fast the budget is being spent. 1x = lasts exactly 30 days. 6x = slow-burn alert, 14.4x = fast-burn page.", 1)
stat("Firing SLO alerts", 'count(ALERTS{alertstate="firing", slo!=""}) or vector(0)', 18, 1, "none",
     [{"color": G, "value": None}, {"color": R, "value": 1}], "Burn-rate alerts currently firing.", 0)

row("User experience: synthetic probe from client-a (Lisbon) to server-b (Erlangen)", 6)
ts("Round-trip time vs SLO threshold", [('probe_duration_seconds{job="slo-probe"}', "RTT")], 0, 7, 12, "s",
   "Probe duration (log scale). The red area is above the 50 ms SLO threshold. Spikes to ~2 s are timeouts (lost probes).",
   [{"color": "transparent", "value": None}, {"color": R, "value": 0.05}],
   extra={"custom": {"lineWidth": 2, "fillOpacity": 0, "showPoints": "never",
                     "scaleDistribution": {"type": "log", "log": 10},
                     "thresholdsStyle": {"mode": "line+area"}}})
ts("Good probes (1 = good, 0 = bad)", [("sli:probe_good", "good"), ('probe_success{job="slo-probe"}', "reply received")],
   12, 7, 12, "none", "A probe can get a reply and still be bad if it is too slow.", extra={"min": 0, "max": 1})

row("Golden signals: devices (gNMI streaming telemetry)", 15)
ts("Traffic", [("rate(gnmic_interface_counters_in_octets[1m]) * 8", "{{site}} {{interface_name}} in"),
               ("rate(gnmic_interface_counters_out_octets[1m]) * 8", "{{site}} {{interface_name}} out")],
   0, 16, 8, "bps", "Bits per second per interface, from in/out-octets counters.")
ts("Errors and discards", [("rate(gnmic_interface_counters_in_error_packets[1m]) + rate(gnmic_interface_counters_in_discarded_packets[1m])",
                            "{{site}} {{interface_name}} in"),
                           ("rate(gnmic_interface_counters_out_error_packets[1m]) + rate(gnmic_interface_counters_out_discarded_packets[1m])",
                            "{{site}} {{interface_name}} out")],
   8, 16, 8, "pps", "Packets per second dropped or errored. Note: netem loss on the wan does NOT show here, it happens outside the router.")
ts("Saturation (utilisation of 25G ports)", [("rate(gnmic_interface_counters_out_octets[1m]) * 8 / 25e9", "{{site}} {{interface_name}}")],
   16, 16, 8, "percentunit", "Output utilisation against port speed (25 Gbps).")

row("Device state", 24)
panels.append({"type": "state-timeline", "title": "Interface oper-state (on-change telemetry)", "id": nid(), "datasource": DS,
    "description": "Pushed by the router the moment the state changes (gNMI ON_CHANGE).",
    "gridPos": {"x": 0, "y": 25, "w": 24, "h": 8},
    "targets": [tgt("gnmic_interface_state_oper_state", "{{site}} ({{role}}) {{interface_name}}")],
    "options": {"showValue": "auto", "mergeValues": True, "rowHeight": 0.8, "legend": {"showLegend": False}},
    "fieldConfig": {"defaults": {"color": {"mode": "fixed", "fixedColor": "text"},
        "mappings": [{"type": "range", "options": {"from": 0.5, "to": 1.5, "result": {"text": "UP", "color": G, "index": 0}}},
                     {"type": "range", "options": {"from": -0.5, "to": 0.49, "result": {"text": "DOWN", "color": R, "index": 1}}}]},
        "overrides": []}})

dash = {"uid": "netobs-slo", "title": "Network Observability: Lisbon ↔ Erlangen", "tags": ["netobs", "slo"],
        "timezone": "browser", "schemaVersion": 39, "version": 1, "refresh": "5s",
        "time": {"from": "now-30m", "to": "now"}, "panels": panels,
        # Incidents posted by the diagnostics service show up as red regions
        "annotations": {"list": [{
            "name": "Incidents (diagnostics)", "enable": True, "iconColor": "red",
            "datasource": {"type": "grafana", "uid": "-- Grafana --"},
            "target": {"type": "tags", "tags": ["incident"], "matchAny": True, "limit": 100}}]}}
json.dump(dash, open(sys.argv[1], "w"), indent=2, ensure_ascii=False)
print(len(panels), "panels")
