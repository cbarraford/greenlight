# Contributing

Issues and pull requests are welcome. For anything large, open an issue first.

- Setup, layout and tests are in [README.md](README.md). Run `make setup-hooks` once per clone.
- Development prerequisites for the full local verification suite (`make lint`, `make test-py`, `make test-js`, `make typecheck`): Python 3.12+, `ruff`, `mypy`, `pytest`, `shellcheck`, `node`, and `playwright-core` (optional: `uv` to manage Python test/typecheck tools automatically).
- The quality bar, the privacy rules for the diagnostic trail, and the checks to run before a PR are in [AGENTS.md](AGENTS.md). Coding agents read it too.
- `scripts/` is Python stdlib only. Keep functions small and add tests in `tests/test_<module>.py`.
- Changing the shape of a file in `$GREENLIGHT_HOME`? Add the old shape to `tests/fixtures/homes/` (made-up data only, never copied from a real home): `tests/test_home_migration.py` runs the CLIs on every folder there.
- CI on a PR from a fork waits for a maintainer's approval, then runs on GitHub-hosted runners.

By contributing you agree your work is released under the [MIT License](LICENSE).
