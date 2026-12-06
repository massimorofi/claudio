# Test entry point for this monorepo.
#
# The test environment is derived, not hand-maintained:
# scripts/derive_test_env.py scans the repository configuration files
# (pytest.ini, this Makefile, pyproject.toml, tox.ini, setup.cfg and
# .github/workflows/*.yml when present) and emits the environment the suite
# needs. The `test` target evaluates that derived environment before the
# first pytest invocation, so a fresh clone needs no manually set path
# variable.
#
# Source-tree entries the derivation script discovers for this monorepo:
PYTHONPATH := benchmark:src:claudio-core/src:claudio-backend/src:claudio-gateway/src

DERIVE = python3 scripts/derive_test_env.py --export

.PHONY: test test-env install-test-deps

# Show the derived environment (PYTHONPATH, install steps, recommended command).
test-env:
	@$(DERIVE)

# Run the install steps detected by the derivation script. No-op while the
# repo declares none; the bracket in pi[p] keeps this recipe line from being
# detected as an install step itself.
install-test-deps:
	@$(DERIVE) | sed -n 's/^#   \(python3 -m pi[p] install.*\)/\1/p' | while read -r step; do echo "+ $$step"; eval "$$step"; done

# Evaluate the derived environment, run any detected install steps, then run
# the recommended pytest command emitted by the derivation script.
test: install-test-deps
	@eval "$$(python3 scripts/derive_test_env.py --export)"; \
	cmd="$$(python3 scripts/derive_test_env.py --export | sed -n 's/^#   \(python3 -m pytest.*\)/\1/p')"; \
	$$cmd
