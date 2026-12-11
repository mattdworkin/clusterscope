# Convenience wrappers. ClusterScope itself needs only python3 (3.11+).
.PHONY: quickstart quickstart-docker quickstart-local lab-up lab-down incident test check

quickstart:          ## real PostgreSQL lab (Docker if available) + real-SQL run
	scripts/quickstart.sh

quickstart-docker:
	scripts/quickstart.sh docker

quickstart-local:
	scripts/quickstart.sh local

lab-up:              ## local PostgreSQL lab on 127.0.0.1:5433, no Docker
	scripts/local-pg.sh up

lab-down:            ## remove the local lab and/or the compose lab, whichever exists
	-scripts/local-pg.sh destroy
	-if command -v docker >/dev/null 2>&1; then docker compose down -v; fi

incident:            ## crashes and restarts the LOCAL lab mid-workload (real fault)
	scripts/local-pg.sh up
	CLUSTERSCOPE_PG_PASSWORD=$${CLUSTERSCOPE_PG_PASSWORD:-clusterscope-lab} \
	    python3 -m clusterscope run examples/postgres-crash-restart.yaml --i-understand-this-is-a-lab

test:
	python3 -m unittest discover -s tests

check: test
	git diff --check
