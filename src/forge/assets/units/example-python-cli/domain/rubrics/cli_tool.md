# Context Rubric — `cli_tool`

- **Optimization Target:** Deterministic CLI UX, exit codes (`0` / non-zero), `--json` machine output, UTF-8 LF I/O.
- **Priorities:**
  1. Typer type-annotated commands with explicit `--help` and `--json` flags.
  2. Fail-closed path validation (`validate_single_segment`, `assert_contained`).
  3. Zero shell injection (`stdin=DEVNULL`, explicit `timeout`).
