TOPO := topology/netobs.clab.yml
GNMIC := telemetry/gnmic/gnmic.yaml

.PHONY: deploy destroy inspect subscribe capabilities flap

# Run on the Linux host. On macOS with OrbStack, prefix with: orb -m netobs

deploy:        ## Start the lab
	sudo containerlab deploy -t $(TOPO)

destroy:       ## Stop the lab and remove its files
	sudo containerlab destroy -t $(TOPO) --cleanup

inspect:       ## Show running nodes and their management IPs
	sudo containerlab inspect -t $(TOPO)

capabilities:  ## Ask site-a which YANG models and encodings it supports
	gnmic --config $(GNMIC) -a clab-netobs-site-a:57400 capabilities

subscribe:     ## Stream live telemetry from all nodes to the terminal
	gnmic --config $(GNMIC) subscribe

flap:          ## Failure injection: shut wan e1-1 for 10s, then restore
	sudo docker exec clab-netobs-wan sr_cli -ec "set / interface ethernet-1/1 admin-state disable"
	sleep 10
	sudo docker exec clab-netobs-wan sr_cli -ec "set / interface ethernet-1/1 admin-state enable"
