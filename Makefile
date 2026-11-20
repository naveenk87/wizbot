# Repo-wide commands. Service-specific targets live in each service's own Makefile.

.PHONY: help test-acceptance test-acceptance-down

help:
	@echo "make test-acceptance            Start the stack, run every acceptance scenario, stop the stack"
	@echo "make test-acceptance TAG=WIZ-9  Only the scenarios tagged with one Jira key"
	@echo "make test-acceptance ARGS='-k health -x'   Any extra pytest arguments"
	@echo "make test-acceptance-down       Stop a stack left running with KEEP_STACK=1"

# TAG selects one Jira issue's scenarios; ARGS passes anything else to pytest.
test-acceptance:
	./tests/acceptance/run.sh $(if $(TAG),-m "$(TAG)") $(ARGS)

test-acceptance-down:
	docker compose -f tests/acceptance/docker-compose.yml down --volumes --remove-orphans
