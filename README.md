# Network Observability Lab

A hands-on lab that makes the health of a small WAN visible from the **user experience** down to the **device and interface**, using streaming telemetry and SRE practices.

```
                    synthetic probe (SLI): ping every 5 s, must answer in < 50 ms
            ┌───────────────────────────────────────────────────────────────────┐
            │      + hop-by-hop probes to every router on the path              ▼
       client-a ──── site-a ──────── wan ──────── site-b ──── server-b
       Lisbon LAN    (Nokia SR Linux routers, static routing)    Erlangen LAN
                         │            │             │
                         └──── gNMI streaming telemetry (push) ────┐
                                                                   ▼
   blackbox exporter ──▶ Prometheus ◀── gNMIc collector
                            │   SLO recording rules + burn-rate alerts
                  ┌─────────┴──────────┐
                  ▼                    ▼
               Grafana           Alertmanager (grouping, inhibition)
   (SLO scorecard, golden signals,     │ webhook
    device state, incident regions)    ▼
                  ▲              diagnostics service (Python/Flask)
                  └── annotation ─  LLDP topology + gNMI state + hop probes
                                    → probable cause, priority, next steps
```

## Why

Traditional network monitoring polls devices with SNMP every few minutes and alerts on static thresholds. This lab shows a more modern approach:

- **Streaming telemetry (gNMI):** devices push data in seconds, not minutes.
- **SLOs and error budgets:** alert on what users experience, not on every metric.
- **Automated diagnostics:** when an alert fires, gather the context automatically to cut time to recovery.

## Roadmap

- [x] **Part 1: Telemetry.** 3-node SR Linux lab in Containerlab, live interface telemetry with gNMIc
- [x] **Part 2: SLO.** Prometheus + Grafana, synthetic probes as the SLI, burn-rate alerts, failure injection
- [x] **Part 3: Diagnostics.** Alertmanager webhook (Flask) that correlates the alert with LLDP topology, gNMI device state and hop-by-hop probes
- [ ] Extras: sFlow, SNMP vs gNMI comparison, OpenTelemetry Collector, BGP, alert suppression, alert on missing probe data, postmortem

## Quick start

Requirements: a Linux host with Docker, [Containerlab](https://containerlab.dev) and [gNMIc](https://gnmic.openconfig.net), and about **5 GB of RAM** (each SR Linux router uses ~1.2 GB).
Tested with Containerlab 0.83, gNMIc 0.50 and SR Linux 24.10.1 on Ubuntu 26.04.

```bash
make deploy        # start the lab (~3-5 min), waits for the network, then starts SLO measurement
make destroy       # tear everything down
```

| URL | What |
|---|---|
| http://localhost:3000/d/netobs-slo | Grafana dashboard (no login) |
| http://localhost:9090/alerts | Prometheus alerts |

**Failure injection**

| Command | What it does | Device telemetry says | SLO says |
|---|---|---|---|
| `make degrade` | +80 ms delay, 5% loss on wan → site-b | all **UP** | **violated** |
| `make outage` | wan → site-b link down | **DOWN** on both ends | **violated** |
| `make flap` | wan → site-a link down for 10 s | DOWN, then UP | short dip |
| `make restore` | undo degrade/outage | | |

**Telemetry in the terminal (Part 1)**

```bash
make capabilities  # which YANG models the routers support
make subscribe     # stream live interface telemetry
```

<details>
<summary>Running on macOS</summary>

Containerlab needs Linux. With [OrbStack](https://orbstack.dev), create an Ubuntu machine and install the tools inside it:

```bash
orb config set memory_mib 5120   # the default 4 GB is not enough for 3 routers + monitoring
orb create ubuntu netobs
orb -m netobs bash -c 'curl -sL https://containerlab.dev/setup | sudo -E bash -s "all"'
orb -m netobs bash -c 'bash -c "$(curl -sL https://get-gnmic.openconfig.net)"'
orb -m netobs make deploy        # your Mac files are mounted at the same path
```

OrbStack forwards the ports, so Grafana and Prometheus open on `localhost` on the Mac.
</details>

## The SLO

> **99.5% of probes from Lisbon to Erlangen succeed with a round trip under 50 ms, over 30 days.**

| Concept | In this lab |
|---|---|
| **SLI** | `sli:probe_good`: 1 if the ping from client-a to server-b got a reply **and** took < 50 ms, else 0 |
| **SLO** | 99.5% good over 30 days |
| **Error budget** | 0.5% of 30 days ≈ **3.6 hours** of bad probes per month |
| **Burn rate** | error ratio ÷ 0.005. 1× = budget lasts exactly 30 days |
| **Fast-burn alert** (page) | burn > 14.4× over 1 h **and** 5 min, which spends 2% of the monthly budget in an hour |
| **Slow-burn alert** (ticket) | burn > 6× over 6 h **and** 30 min |

The alerts use the **multi-window, multi-burn-rate** pattern from the [Google SRE Workbook](https://sre.google/workbook/alerting-on-slos/). The long window shows the problem is significant, and the short window shows it is still happening, so the alert clears soon after a fix. Rules: [`monitoring/prometheus/rules/slo.yml`](monitoring/prometheus/rules/slo.yml).

Why a synthetic probe and not interface counters? Users don't experience "interface up". They experience "can I reach the application, and is it fast". The probe measures that, end to end, through every device on the path.

## Part 2 result: a grey failure that device monitoring misses

![Grafana dashboard during a degradation: SLO red, devices all UP](docs/dashboard.png)

*During `make degrade`: the probe round trip is above the 50 ms threshold, the SLI is 0%, the budget is burning at 200× and both SLO alerts are firing. Meanwhile every interface in the bottom panel reports **UP**. (The gaps are times when the host was asleep. Missing data is not counted as bad, which is why an alert on missing probe data is on the roadmap.)*

`make degrade` adds 80 ms of delay and 5% loss on the wan → site-b link. The link stays **up**.

| Time | wan e1-2 (gNMI) | Probe RTT | SLI (5 min) | Burn rate (1 h) | Alert |
|---|---|---|---|---|---|
| 15:02:18 | UP | 2 ms | 100% | 0× | none |
| 15:02:50 | **UP** | **82 ms** | 79% | 42× | FastBurn *pending* |
| 15:03:21 | **UP** | 82 ms | 61% | 77× | FastBurn *pending* |
| 15:03:52 | **UP** | 83 ms | 51% | 97× | **FastBurn firing** |

The device reported **UP, no errors** the whole time, so interface monitoring would show green. The SLO paged in about 90 seconds.

*Caveat:* the alert fired this quickly because the 1 h window held only a few minutes of history after the lab started. With a full hour of good history, a total failure needs about 4–5 minutes to reach 14.4×. That delay is intended: it keeps short blips from paging anyone.

With `make outage` (link down), device and user signals agree: gNMI reports **DOWN on both ends** of the link (wan e1-2 and site-b e1-1) and the probe fails.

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

## Lessons learned

| Problem | Cause | Fix |
|---|---|---|
| Error budget at **−107** right after deploy | Probes ran while routers were still booting, and those failures counted against the SLO | `make deploy` waits for the network, then resets SLO data. In production this would be a **maintenance-window exclusion** |
| gNMIc: `no such host` | SR Linux runs inside a helper "netns" container, which registers the **short** name (`site-a`) in Docker DNS, not `clab-netobs-site-a` | The collector uses short names |
| A router stuck booting, without its config | Lab runtime files were on the macOS shared folder; under heavy boot I/O one router never got its `config.json` | Runtime directory moved to the Linux disk (`CLAB_LABDIR_BASE=/var/lib/clab`) |
| Metric names 90 characters long | gNMI paths include the vendor model prefix | gNMIc processor strips it: `gnmic_interface_counters_in_octets` |
| Prometheus can't store `"up"`/`"down"` | Prometheus stores numbers only | gNMIc processor maps up → 1, down → 0 |
| Interface state vanished from the dashboard after 60 s | On-change telemetry only sends on change. The Prometheus output expires metrics not updated for 60 s | `heartbeat-interval: 30s`: the router re-sends the current value even when nothing changes |
| Error budget at **−15,804%** | Budget was calculated as a ratio over a "30-day" window that held only 30 minutes of data | Budget measured in **time spent**: bad evaluations × 5 s, out of the 3.6 h allowed |

## Repository layout

| Path | What it is |
|---|---|
| `topology/netobs.clab.yml` | Containerlab topology: routers, hosts and monitoring stack |
| `topology/configs/*.cli` | Router configs: interfaces, IPs, static routes |
| `telemetry/gnmic/gnmic.yaml` | gNMI subscriptions for the terminal (Part 1) |
| `telemetry/gnmic/collector.yaml` | Same subscriptions exported to Prometheus, with business-context tags |
| `monitoring/blackbox/` | Synthetic probe config |
| `monitoring/prometheus/` | Scrape config, SLO recording rules and burn-rate alerts |
| `monitoring/grafana/` | Provisioned datasource and dashboard |
