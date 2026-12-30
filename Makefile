VENV := .venv
BIN := $(CURDIR)/$(VENV)/bin
# lint and test run every step, then fail if one failed.
SHELL_FILES := installer/*.sh testenv/*.sh testenv/tests/*.sh testenv/ui/*.sh \
               templates/worker/discover.sh worker-images/hook/k8s-appliance.start worker-images/hook/k8s-appliance-hook \
               worker-images/check-image.sh worker-images/recipes/*/build.sh \
               installer/ansible/roles/backup/files/k8s-appliance-backup

.PHONY: venv lint lint-python lint-shell lint-ansible test

venv: $(VENV)/.installed

$(VENV)/.installed: requirements-dev.txt requirements.txt
	python3 -m venv $(VENV)
	$(BIN)/pip -q install --upgrade pip
	$(BIN)/pip -q install -r requirements-dev.txt
	touch $@

lint:
	@$(MAKE) -k --no-print-directory lint-python lint-shell lint-ansible

lint-python: venv
	$(BIN)/ruff check .

lint-shell: venv
	$(BIN)/shellcheck -x -P SCRIPTDIR $(SHELL_FILES)

lint-ansible: venv
	cd installer/ansible && PATH=$(BIN):$$PATH ansible-playbook --syntax-check -i localhost, -e remove_target=syntax-check site.yml remove_admin.yml
	cd installer/ansible && PATH=$(BIN):$$PATH ansible-lint --offline site.yml remove_admin.yml

test: venv
	$(BIN)/pytest -q
