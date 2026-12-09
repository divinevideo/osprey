# Coding-Box Rules for `divinevideo/osprey`

Follow these repository-specific rules when working in a Coding-Box container on `divinevideo/osprey`.

## Workspace & Checks

- The coding box runs `ruff format --check` and `ruff check` offline via the pre-installed Python stack image (`lockfiles: []`).
- Full `uv sync` installs native C extensions and external git/archive sources (`discord/erlpack`, `discord/greenlet`, `discord/gunicorn`, `hash-ring`) and is validated by GitHub Actions CI (`python-quality`, `integration-tests`, `divine-integration-tests`), not inside the offline validation container.
- For Buzz NIP-34 security dependency updates (when `uv` registry access is enabled in the coder turn), update the targeted dependency constraint in `pyproject.toml` and regenerate `uv.lock` with `uv lock --upgrade-package <pkg> --python /usr/bin/python3`. Do not make unrelated dependency upgrades.
- Keep edits tightly scoped to the issue. Do not rename, move, or delete check directories referenced in `.coding-box.json`.

## CI-Only Gates Not Run Inside the Box

- `semantic-pull-request`: pull request titles must use Conventional Commits (`type(scope): summary` or `type: summary`).
- `python-quality`: runs `uv run --locked pytest tests/test_image_dependencies.py -q`, `ruff`, and `mypy` via `pre-commit` on Python 3.11.
- `ui-quality`: runs `npm run format:check` and `npm run build` in `osprey_ui/` when UI files change.
- `rust-quality`: runs `cargo fmt --check`, `cargo clippy`, `cargo build`, and `cargo test` in `osprey_coordinator/` when Rust files change.
- `license/cla`: pull requests require a CLA-authorized author.

## Protected Files & Rule Stability

- Never edit files listed in `protectedTestPaths` (`.pre-commit-config.yaml`, `pyproject.toml`, `uv.lock`, workspace manifests, or rule docs) to weaken or silence a check. Explain any legitimate dependency or config edit clearly in the pull request summary.
- Never rename, move, delete, or grow any rule file declared in `.coding-box.json` past `16 KiB`.
- Never commit secrets, credentials, webhook URLs, or partner/customer names in public issues, PRs, branch names, or descriptions.
