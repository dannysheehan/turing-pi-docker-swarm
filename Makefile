.PHONY: setup validate versions inventory syntax lint scripts secrets guard

UV_RUN := uv run --frozen

setup:
	@command -v git >/dev/null || { echo "git is required to install collections from upstream Git repositories" >&2; exit 1; }
	uv sync --frozen
	$(UV_RUN) ansible-galaxy collection install --no-deps \
		--collections-path collections \
		-r collections/requirements.yml

validate: versions inventory syntax lint scripts secrets guard

versions:
	@$(UV_RUN) python -c 'import importlib.metadata as m, pathlib, platform, tomllib; p = tomllib.loads(pathlib.Path("pyproject.toml").read_text()); expected = dict(x.split("==", 1) for x in p["project"]["dependencies"]); assert platform.python_version() == pathlib.Path(".python-version").read_text().strip(); assert all(m.version(k) == v for k, v in expected.items())'
	@$(UV_RUN) python scripts/check-collections.py

inventory:
	$(UV_RUN) ansible-inventory --graph >/dev/null

syntax:
	@for playbook in $$(find . -maxdepth 1 -name '*.yml' ! -name 'hosts.yml' -print | sort); do \
		$(UV_RUN) ansible-playbook --syntax-check "$$playbook"; \
	done

lint:
	$(UV_RUN) ansible-lint --offline

scripts:
	$(UV_RUN) python -m py_compile scripts/check-secrets scripts/check-collections.py scripts/supply-chain-guard.py

secrets:
	$(UV_RUN) python scripts/check-secrets

guard:
	$(UV_RUN) python scripts/supply-chain-guard.py
