# v2.1 TaskDesk harness targets. No-Make equivalent: python scripts/v2_ops.py <target>
PY ?= .venv/Scripts/python.exe
.PHONY: doctor baseline integration-up migrate-test test-domain test-integration test-browser eval-offline chaos-local verify-migration restore-drill load-test helm-check secret-scan release-report
doctor: ; $(PY) scripts/v2_ops.py doctor
baseline: ; $(PY) scripts/v2_ops.py baseline
integration-up: ; $(PY) scripts/v2_ops.py integration-up
migrate-test: ; $(PY) scripts/v2_ops.py migrate-test
test-domain: ; $(PY) scripts/v2_ops.py test-domain
test-integration: ; $(PY) scripts/v2_ops.py test-integration
test-browser: ; $(PY) scripts/v2_ops.py test-browser
eval-offline: ; $(PY) scripts/v2_ops.py eval-offline
chaos-local: ; $(PY) scripts/v2_ops.py chaos-local
verify-migration: ; $(PY) scripts/v2_ops.py verify-migration
restore-drill: ; $(PY) scripts/v2_ops.py restore-drill
load-test: ; $(PY) scripts/v2_ops.py load-test
helm-check: ; $(PY) scripts/v2_ops.py helm-check
secret-scan: ; $(PY) scripts/v2_ops.py secret-scan
release-report: ; $(PY) scripts/v2_ops.py release-report
