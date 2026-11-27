# Network Observability Lab

A hands-on lab that makes the health of a small WAN visible from the **user experience** down to the **device and interface**, using streaming telemetry and SRE practices.

```
            ┌──────────────────── telemetry (gNMI) ─────────────────────┐
            ▼                                                           │
  ┌────────────────┐     ┌────────────┐     ┌─────────┐       ┌─────────┴─────────────────┐
  │ gNMIc collector│ ──▶ │ Prometheus │ ──▶ │ Grafana │       │  site-a ── wan ── site-b  │
  └────────────────┘     └─────┬──────┘     └─────────┘       │  (Nokia SR Linux routers) │
                               ▼                              └───────────────────────────┘
                         Alertmanager ──▶ diagnostics webhook (Python)
```

## Why

Traditional network monitoring polls devices with SNMP every few minutes and alerts on static thresholds. This lab shows a more modern approach:

- **Streaming telemetry (gNMI):** devices push data in seconds, not minutes.
- **SLOs and error budgets:** alert on what users experience, not on every metric.
- **Automated diagnostics:** when an alert fires, gather the context automatically to cut time to recovery.

## Roadmap

- [ ] **Part 1: Telemetry.** 3-node SR Linux lab in Containerlab, live interface telemetry with gNMIc
- [ ] **Part 2: SLO.** Prometheus + Grafana, synthetic probes as the SLI, burn-rate alert, failure injection
- [ ] **Part 3: Diagnostics.** Alertmanager webhook (Flask) that correlates the alert with device state, topology and logs
- [ ] Extras: sFlow, SNMP vs gNMI comparison, OpenTelemetry Collector, BGP, alert suppression, postmortem

## Quick start

Requirements: a Linux host (or a Linux VM on macOS) with Docker, [Containerlab](https://containerlab.dev) and [gNMIc](https://gnmic.openconfig.net).

```bash
make deploy        # start the 3 routers
make inspect       # list nodes and management IPs
make capabilities  # see which YANG models the routers support
make subscribe     # stream live interface telemetry
make destroy       # tear everything down
```

## Repository layout

| Path | What it is |
|---|---|
| `topology/` | Containerlab topology (the network) |
| `telemetry/gnmic/` | gNMI subscriptions (what data we collect and how) |
