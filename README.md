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

- [x] **Part 1: Telemetry.** 3-node SR Linux lab in Containerlab, live interface telemetry with gNMIc
- [ ] **Part 2: SLO.** Prometheus + Grafana, synthetic probes as the SLI, burn-rate alert, failure injection
- [ ] **Part 3: Diagnostics.** Alertmanager webhook (Flask) that correlates the alert with device state, topology and logs
- [ ] Extras: sFlow, SNMP vs gNMI comparison, OpenTelemetry Collector, BGP, alert suppression, postmortem

## Quick start

Requirements: a Linux host with Docker, [Containerlab](https://containerlab.dev) and [gNMIc](https://gnmic.openconfig.net).
Tested with Containerlab 0.83, gNMIc 0.50 and SR Linux 24.10.1 on Ubuntu 26.04.

```bash
make deploy        # start the 3 routers
make inspect       # list nodes and management IPs
make capabilities  # see which YANG models the routers support
make subscribe     # stream live interface telemetry
make flap          # failure injection: shut the wan link for 10 s
make destroy       # tear everything down
```

<details>
<summary>Running on macOS</summary>

Containerlab needs Linux. With [OrbStack](https://orbstack.dev), create an Ubuntu machine and install the tools inside it:

```bash
orb create ubuntu netobs
orb -m netobs bash -c 'curl -sL https://containerlab.dev/setup | sudo -E bash -s "all"'
orb -m netobs bash -c 'bash -c "$(curl -sL https://get-gnmic.openconfig.net)"'
orb -m netobs make deploy     # your Mac files are mounted at the same path
```
</details>

## Part 1 result: detecting a link failure with streaming telemetry

Subscribed to `oper-state` on **site-a** in `on-change` mode, then shut the **wan** end of the link:

| Time (UTC) | site-a `ethernet-1/1` | What happened |
|---|---|---|
| 13:42:00.8 | `up` | Initial sync: the router sends current state on subscribe |
| 13:42:12.3 | `down` | wan side shut. **site-a** reports it immediately, with no polling |
| 13:42:20.6 | `up` | Link restored |

Takeaways:
- **Push, not poll.** With SNMP polling every 5 minutes, a short outage like this one could be missed entirely.
- **One fault, many signals.** A failure on the far end shows up on the near end too. Correlation (Part 3) has to group these into one incident.
- **Collect only what matters.** A wildcard path returned 58 ports per router, almost all unused. The subscription is limited to the cabled ports.

## Repository layout

| Path | What it is |
|---|---|
| `topology/` | Containerlab topology (the network) |
| `telemetry/gnmic/` | gNMI subscriptions (what data we collect and how) |
