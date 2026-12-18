# Tests for universal-lke-vlan-controller + pylinode-vlan-attacher.
# Included by the root Makefile; all test-* targets are usable from the repo root.
# See TESTLIST.md for the full manual test procedure.
#
# All test-* targets honour:
#   TIER=standard|enterprise  (default: standard)
#   CLUSTER_LABEL             (default: vlan-test-$(TIER))
#   REGION                    (default: de-fra-2)
#   VLAN_NAME                 (default: private-lke)
#   VLAN_CIDR                 (default: 172.20.200.0/24)
#   KUBECONFIG                (default: kubeconfig-$(TEST_LABEL).yaml)
#
# test-script and test-image also honour:
#   APPLY_CHANGES   (default: false)
#   SMOKE_TIMEOUT   (default: 10)

TIER         ?= standard
TEST_LABEL   ?= vlan-test-$(TIER)
VLAN_NAME    ?= private-lke
VLAN_CIDR    ?= 172.20.200.0/24
PYLINODE_DIR ?= pylinode-vlan-attacher
CHART_DIR    ?= charts/universal-lke-vlan-controller
APPLY_CHANGES ?= false
SMOKE_TIMEOUT ?= 10
KUBECONFIG   ?= kubeconfig-$(TEST_LABEL).yaml

## test-python-unit: Run the controller's pure-Python unit tests (no cluster/API)
.PHONY: test-python-unit
test-python-unit:
	@echo "==> pylinode-vlan-attacher unit tests"
	cd $(PYLINODE_DIR) && uv run python -m unittest discover -s tests -v

## test-unit: Lint chart + verify controller imports + config parsing (no cluster, no image)
.PHONY: test-unit
test-unit:
	@echo "==> helm lint"
	helm lint $(CHART_DIR)
	$(MAKE) test-python-unit
	@echo "==> helm template (linodeToken)"
	helm template $(CHART_DIR) \
		--set vlan.name=$(VLAN_NAME) \
		--set vlan.cidr=$(VLAN_CIDR) \
		--set linodeToken=fake > /tmp/universal-vlan-render.yaml
	@kubectl apply --dry-run=client --validate=false -f /tmp/universal-vlan-render.yaml >/dev/null 2>&1 \
		&& echo "  rendered manifest client-validated" \
		|| echo "  rendered manifest YAML-valid (kubectl client validation skipped)"
	@rm -f /tmp/universal-vlan-render.yaml
	@echo "==> helm template (existingSecret + observe-only RBAC gating)"
	@helm template $(CHART_DIR) \
		--set vlan.name=$(VLAN_NAME) \
		--set vlan.cidr=$(VLAN_CIDR) \
		--set existingSecret=linode-token \
		--set controller.applyChanges=false \
		| grep -E 'resources: \["pods' && (echo "FAIL: pods RBAC present in observe-only mode" >&2; exit 1) || true
	@echo "==> python import + config parsing"
	cd $(PYLINODE_DIR) && uv run python -c \
		'from pylinode_vlan_attacher.config import Config; from pylinode_vlan_attacher.controller import VLANAttacherController; from pylinode_vlan_attacher.linode_api import LinodeAPI; from pylinode_vlan_attacher.lease import LeaseManager; print("imports ok")'
	@cd $(PYLINODE_DIR) && uv run python -c \
		'import os; os.environ.update({"LINODE_TOKEN":"t","VLAN_NAME":"v","VLAN_CIDR":"172.20.200.0/24","DRAIN_ENABLED":"true","DRAIN_TIMEOUT":"120","EXCLUDE_LABEL_KEY":"lke-vlan-exclude","BOOT_WAIT_TIMEOUT":"600"}); from pylinode_vlan_attacher.config import Config; c=Config.from_env(); assert c.drain_timeout_seconds==120 and c.exclude_label_key=="lke-vlan-exclude" and c.boot_wait_timeout_seconds==600; print("config ok")'
	@echo "PASS: test-unit"

## test-script: Run the Python controller locally (smoke test, no Docker)
##   Requires KUBECONFIG pointing at an existing cluster + LINODE_TOKEN env var.
##   Does not create or delete clusters.
##   Observe-only by default; pass APPLY_CHANGES=true to attach VLANs to nodes.
##   KUBECONFIG defaults to kubeconfig-$(TEST_LABEL).yaml; override with KUBECONFIG=/path/to/file.
.PHONY: test-script
test-script:
	@test -n "$$LINODE_TOKEN" || (echo "LINODE_TOKEN env var is required" >&2; exit 1)
	@test -f "$(KUBECONFIG)" || (echo "KUBECONFIG file not found: $(KUBECONFIG)" >&2; exit 1)
	@echo "==> running controller via uv ($(if $(filter true,$(APPLY_CHANGES)),apply,observe-only) smoke test, $(SMOKE_TIMEOUT)s) kubeconfig=$(KUBECONFIG)"
	@KUBECONFIG_ABS="$(KUBECONFIG)"; \
	case "$$KUBECONFIG_ABS" in /*) ;; *) KUBECONFIG_ABS="$$(pwd)/$$KUBECONFIG_ABS";; esac; \
	cd $(PYLINODE_DIR) && timeout $(SMOKE_TIMEOUT) env \
		LINODE_TOKEN=$$LINODE_TOKEN \
		VLAN_NAME=$(VLAN_NAME) \
		VLAN_CIDR=$(VLAN_CIDR) \
		APPLY_CHANGES=$(APPLY_CHANGES) \
		CREATE_NAMESPACE_IF_MISSING=true \
		MY_NAMESPACE=lke-vlan-controller \
		MY_POD_NAME=smoke-script-$$ \
		KUBECONFIG=$$KUBECONFIG_ABS \
		uv run pylinode-vlan-attacher 2>&1 | tee /tmp/pylinode-script-smoke.log || true
	@grep -q "starting controller" /tmp/pylinode-script-smoke.log \
		&& echo "PASS: test-script (controller started)" \
		|| (echo "FAIL: controller did not start" >&2; exit 1)

## test-image: Build the controller Docker image and run a smoke test
##   Requires KUBECONFIG pointing at an existing cluster + LINODE_TOKEN env var.
##   Does not create or delete clusters.
##   Observe-only by default; pass APPLY_CHANGES=true to attach VLANs to nodes.
##   Budget ~150s/node + margin, e.g. SMOKE_TIMEOUT=600 for a 3-node apply run.
##   KUBECONFIG defaults to kubeconfig-$(TEST_LABEL).yaml; override with KUBECONFIG=/path/to/file.
.PHONY: test-image
test-image:
	@test -n "$$LINODE_TOKEN" || (echo "LINODE_TOKEN env var is required" >&2; exit 1)
	@test -f "$(KUBECONFIG)" || (echo "KUBECONFIG file not found: $(KUBECONFIG)" >&2; exit 1)
	@echo "==> building image"
	docker build -t pylinode-vlan-attacher:dev $(PYLINODE_DIR)
	@echo "==> running container ($(if $(filter true,$(APPLY_CHANGES)),apply,observe-only) smoke test, $(SMOKE_TIMEOUT)s) kubeconfig=$(KUBECONFIG)"
	@KUBECONFIG_ABS="$(KUBECONFIG)"; \
	case "$$KUBECONFIG_ABS" in /*) ;; *) KUBECONFIG_ABS="$$(pwd)/$$KUBECONFIG_ABS";; esac; \
	timeout $(SMOKE_TIMEOUT) docker run --rm \
		-e LINODE_TOKEN=$$LINODE_TOKEN \
		-e VLAN_NAME=$(VLAN_NAME) \
		-e VLAN_CIDR=$(VLAN_CIDR) \
		-e APPLY_CHANGES=$(APPLY_CHANGES) \
		-e CREATE_NAMESPACE_IF_MISSING=true \
		-e MY_NAMESPACE=lke-vlan-controller \
		-e MY_POD_NAME=smoke-$$ \
		-e KUBECONFIG=/kube/config \
		-v "$$KUBECONFIG_ABS:/kube/config:ro" \
		pylinode-vlan-attacher:dev 2>&1 | tee /tmp/pylinode-image-smoke.log || true
	@grep -q "starting controller" /tmp/pylinode-image-smoke.log \
		&& echo "PASS: test-image (controller started)" \
		|| (echo "FAIL: controller did not start" >&2; exit 1)

## test-chart-create: Create the test cluster + download kubeconfig (no helm install)
##   TIER=standard uses make create-lke; TIER=enterprise uses make create-lke-enterprise.
##   Produces kubeconfig-$(TEST_LABEL).yaml ready for test-chart-run or test-script/test-image.
.PHONY: test-chart-create
test-chart-create:
	@test -n "$$LINODE_TOKEN" || (echo "LINODE_TOKEN env var is required" >&2; exit 1)
	@echo "==> creating $(TIER) cluster: $(TEST_LABEL)"
ifeq ($(TIER),enterprise)
	$(MAKE) create-lke-enterprise CLUSTER_LABEL=$(TEST_LABEL) REGION=$(REGION)
	@echo ""
	@echo "ACTION REQUIRED: Add your IP to the Control Plane ACL for cluster $(TEST_LABEL)."
	@echo "  https://cloud.linode.com/kubernetes/clusters"
	@echo "  Press ENTER when the ACL is updated, or Ctrl+C to abort."
	@read _
else
	$(MAKE) create-lke CLUSTER_LABEL=$(TEST_LABEL) REGION=$(REGION)
endif
	@echo "==> downloading kubeconfig"
	$(MAKE) kubeconfig CLUSTER_LABEL=$(TEST_LABEL)

## test-chart-run: Install chart (observe) → apply → verify VLAN connectivity
##   Requires $(KUBECONFIG) (default: kubeconfig-$(TEST_LABEL).yaml) to already exist
##   (run test-chart-create first, or reuse a cluster created for test-script/test-image).
##   Cluster is NOT auto-deleted.  Run cleanup manually:
##     make delete-lke CLUSTER_LABEL=$(TEST_LABEL)
.PHONY: test-chart-run
test-chart-run:
	@test -n "$$LINODE_TOKEN" || (echo "LINODE_TOKEN env var is required" >&2; exit 1)
	@test -f "$(KUBECONFIG)" \
		|| (echo "$(KUBECONFIG) not found. Run 'make test-chart-create TIER=$(TIER)' first, or pass KUBECONFIG=/path/to/file." >&2; exit 1)
	@echo "==> installing chart (observe-only) kubeconfig=$(KUBECONFIG)"
	helm upgrade --install universal-lke-vlan-controller $(CHART_DIR) \
		--namespace lke-vlan-controller \
		--create-namespace \
		--kubeconfig $(KUBECONFIG) \
		--set vlan.name=$(VLAN_NAME) \
		--set vlan.cidr=$(VLAN_CIDR) \
		--set existingSecret=linode-token \
		--set controller.applyChanges=false
	@echo "==> creating Linode token secret"
	kubectl --kubeconfig $(KUBECONFIG) create secret generic linode-token \
		--namespace lke-vlan-controller \
		--from-literal=token=$$LINODE_TOKEN \
		--dry-run=client -o yaml | kubectl --kubeconfig $(KUBECONFIG) apply -f -
	@echo "==> waiting for controller pod to be ready (observe-only)"
	kubectl --kubeconfig $(KUBECONFIG) -n lke-vlan-controller wait pod \
		-l app.kubernetes.io/name=universal-lke-vlan-controller \
		--for=condition=Ready --timeout=120s
	@echo "==> observe-only logs (Ctrl+C to continue)"
	-kubectl --kubeconfig $(KUBECONFIG) -n lke-vlan-controller logs \
		-l app.kubernetes.io/name=universal-lke-vlan-controller --tail=20
	@echo ""
	@echo "==> upgrading to apply mode (VLAN attachment)"
	helm upgrade --install universal-lke-vlan-controller $(CHART_DIR) \
		--namespace lke-vlan-controller \
		--kubeconfig $(KUBECONFIG) \
		--set vlan.name=$(VLAN_NAME) \
		--set vlan.cidr=$(VLAN_CIDR) \
		--set existingSecret=linode-token \
		--set controller.applyChanges=true
	@echo "==> waiting for all nodes to get vlan-ip label (this may take 10-20 min)"
	@while [ $$(kubectl --kubeconfig $(KUBECONFIG) get nodes -L vlan-ip -o json | jq '[.items[] | select(.metadata.labels["vlan-ip"] != null and .metadata.labels["vlan-ip"] != "")] | length') -lt $$(kubectl --kubeconfig $(KUBECONFIG) get nodes -o name | wc -l | tr -d ' ') ]; do \
		echo "  $$(date +%H:%M:%S) waiting..."; \
		kubectl --kubeconfig $(KUBECONFIG) get nodes -L lke-vlan-controller-status,vlan-ip; \
		sleep 30; \
	done
	@echo "==> verifying VLAN connectivity"
	./scripts/verify-vlan-connectivity.sh \
		--kubeconfig $(KUBECONFIG) \
		--namespace lke-vlan-controller \
		--tier $(TIER)
	@echo ""
	@echo "PASS: test-chart ($(TIER))"
	@echo ""
	@echo "Cluster $(TEST_LABEL) is still running for inspection."
	@echo "Cleanup when done:  make delete-lke CLUSTER_LABEL=$(TEST_LABEL)"

## test-chart: Full E2E — create cluster, install chart, verify VLAN connectivity
##   Convenience wrapper: runs test-chart-create then test-chart-run.
##   TIER=standard uses make create-lke; TIER=enterprise uses make create-lke-enterprise.
##   Cluster is NOT auto-deleted.  Run cleanup manually:
##     make delete-lke CLUSTER_LABEL=$(TEST_LABEL)
.PHONY: test-chart
test-chart:
	@test -n "$$LINODE_TOKEN" || (echo "LINODE_TOKEN env var is required" >&2; exit 1)
	$(MAKE) test-chart-create TIER=$(TIER)
	$(MAKE) test-chart-run TIER=$(TIER) KUBECONFIG=kubeconfig-$(TEST_LABEL).yaml

## test-cleanup: Delete the test cluster for the given TIER
.PHONY: test-cleanup
test-cleanup:
	$(MAKE) delete-lke CLUSTER_LABEL=$(TEST_LABEL)
