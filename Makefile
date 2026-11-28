TOPO  := topology/netobs.clab.yml
GNMIC := telemetry/gnmic/gnmic.yaml
PROM  := http://localhost:9090

# Keep Containerlab's runtime files (router configs, certs) on the Linux disk,
# not on the macOS shared folder: SR Linux writes many small files at boot and
# a lost write over the shared mount left a router stuck without its config.
CLAB  := sudo env CLAB_LABDIR_BASE=/var/lib/clab containerlab

# Run on the Linux host. On macOS with OrbStack, prefix with: orb -m netobs

.PHONY: deploy destroy inspect subscribe capabilities flap wait-ready slo-reset \
        degrade outage restore

# ---------- Lab lifecycle ----------

deploy:        ## Start the lab, wait for the network, then start SLO measurement
	$(CLAB) deploy -t $(TOPO)
	@$(MAKE) --no-print-directory wait-ready slo-reset
	@echo "Grafana:    http://localhost:3000"
	@echo "Prometheus: http://localhost:9090"

destroy:       ## Stop the lab and remove its files
	-$(CLAB) destroy -t $(TOPO) --cleanup
	@# SR Linux routers can take longer to stop than Docker waits ("did not
	@# receive an exit event"), leaving stopped containers that break the next
	@# deploy. Remove anything still labelled with this lab.
	@sleep 5; ids=$$(sudo docker ps -aq --filter label=containerlab=netobs); \
	  if [ -n "$$ids" ]; then sudo docker rm -f $$ids >/dev/null && echo "Removed leftover router containers."; fi
	@echo "Lab destroyed."

inspect:       ## Show running nodes and their management IPs
	$(CLAB) inspect -t $(TOPO)

wait-ready:    ## Wait until the Lisbon -> Erlangen probe succeeds
	@echo "Waiting for the network to come up..."
	@for i in $$(seq 1 60); do \
	  curl -sf "$(PROM)/api/v1/query" --data-urlencode 'query=probe_success{job="slo-probe"}' \
	    | grep -q '"1"\]' && echo "Network is up." && exit 0; \
	  sleep 5; \
	done; echo "Timed out waiting for the probe to succeed" && exit 1

slo-reset:     ## Lab only: drop probe/SLO history so boot time doesn't spend the error budget
	@curl -sf -X POST -g '$(PROM)/api/v1/admin/tsdb/delete_series?match[]={job="slo-probe"}&match[]={__name__=~"sli:.*|slo:.*"}'
	@curl -sf -X POST '$(PROM)/api/v1/admin/tsdb/clean_tombstones'
	@echo "SLO measurement reset."

# ---------- Telemetry (Part 1) ----------

capabilities:  ## Ask site-a which YANG models and encodings it supports
	gnmic --config $(GNMIC) -a clab-netobs-site-a:57400 capabilities

subscribe:     ## Stream live telemetry from all nodes to the terminal
	gnmic --config $(GNMIC) subscribe

# ---------- Failure injection ----------

flap:          ## Shut wan e1-1 for 10s, then restore
	sudo docker exec clab-netobs-wan sr_cli -ec "set / interface ethernet-1/1 admin-state disable"
	sleep 10
	sudo docker exec clab-netobs-wan sr_cli -ec "set / interface ethernet-1/1 admin-state enable"

degrade:       ## Add 80 ms delay + 5% loss on the wan -> site-b link (SLO violation, link stays up)
	@# "|| true": netem is applied, but Containerlab 0.83 fails to *display* the
	@# resulting qdisc stats ("unsupported kind: netem") and exits non-zero.
	@sudo containerlab tools netem set -n clab-netobs-wan -i e1-2 --delay 80ms --loss 5 >/dev/null 2>&1 || true
	@echo "Degradation applied on wan e1-2: +80 ms delay, 5% loss. Watch the probe RTT in Grafana."

outage:        ## Take the wan -> site-b link down (hard failure)
	sudo docker exec clab-netobs-wan sr_cli -ec "set / interface ethernet-1/2 admin-state disable"

restore:       ## Undo degrade and outage
	@sudo containerlab tools netem reset -n clab-netobs-wan -i e1-2 >/dev/null 2>&1 || true
	sudo docker exec clab-netobs-wan sr_cli -ec "set / interface ethernet-1/2 admin-state enable"
