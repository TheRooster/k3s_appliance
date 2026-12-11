# Lint baseline, 2026-12-10

First `make lint` run, audit Phase 0. Nothing here is fixed yet. `make lint` fails until it is.

| Tool | Findings |
|---|---|
| ruff | 41: 11 E702, 11 I001, 8 E501, 6 B904, 3 E741, 1 E401, 1 F401 |
| shellcheck | 3 errors (SC2148 in `installer/lib.sh`, `installer/join.sh`, `testenv/tests/lib.sh`: no shebang or `shell` directive), 44 warnings, 161 notes (145 SC2086) |
| ansible-playbook --syntax-check | passes |
| ansible-lint | 151 failures, 2 warnings: 86 var-naming[no-role-prefix], 28 risky-shell-pipe, 15 no-changed-when, 11 name[template], 5 yaml[line-length], 6 other |
