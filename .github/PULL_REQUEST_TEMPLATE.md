## What and why

<!-- What does this change, and which problem or issue does it solve? "Fixes #123" closes the issue. -->

## How it was tested

<!-- Tests added or changed. Platforms you ran it on. For changes to the method or to a tool an
eval uses: which evals/ cases you ran and how they scored. Field runs on real disks: counts only,
no file names. -->

## Checklist

- [ ] `pytest` passes locally.
- [ ] Coverage stays above 80% (`pytest --cov=skills/legacy-windows-disk-search/scripts --cov-report=term-missing`).
- [ ] New behaviour has tests on synthetic fixtures (`tests/builders_*.py`), as plain pytest functions.
- [ ] **Only synthetic data:** fictitious names (Alice, Bob, ACME, Globex) and `example.com` addresses. No real disk image, mail store, file list, path with a real username, or screenshot of real files in code, tests, docs or this description.
- [ ] Sources are still opened read-only, and no output can land on the source or an evidence mount.
- [ ] Standard library only in the tools; any new external tool is optional, detected at runtime and listed in `lwds/deps.py`.
- [ ] Docs match the change: `SKILL.md`, `references/`, `README.md`, `docs/DESIGN.md` as needed.
- [ ] The README test-status section is still true (nothing moved to "tested" without a test or field report behind it).
- [ ] `CHANGELOG.md` has a line under `## [Unreleased]`.
- [ ] `claude plugin validate --strict .` passes, if `.claude-plugin/` or `SKILL.md` changed.
- [ ] No emojis in code, docs or commit messages.
