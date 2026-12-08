---
description: Execute a declarative Agent-Graph workflow (preflight, validate, init, wave loop, ECT, resume).
argument-hint: "<graph.yaml> --target <repo> --objective \"...\" [--archetype <name>]"
---

# /forge-graph

Run a deterministic, cache-stable Agent-Graph orchestration loop over isolated Git worktrees and SQLite-WAL state.

## Steps

1. Run repository preflight and graph validation:
   - Call `forge_workspace(action="graph_preflight", target_path="<target>", options_json='{"fix": false}')`.
   - Call `forge_workspace(action="graph_validate", options_json='{"graph_path": "<graph.yaml>"}')`.
2. Initialize the run (`decide_context_contract` + SQLite-WAL + `state.json`):
   - Call `forge_workspace(action="graph_init", target_path="<target>", options_json='{"graph_path": "<graph.yaml>", "objective": "...", "archetype": "<optional>"}')`.
3. Execute the Wave Loop until `done=true`:
   - Call `forge_eval(action="graph_next_wave", spec_json='{"run_id": "<run_id>"}')` to compile cache-stable briefings and per-node manifests (`runs/<run_id>/manifests/<node_id>.json`).
   - Run each wave node in isolation with `FORGE_ACTIVE_NODE_MANIFEST` and `FORGE_PORT_BASE`..`FORGE_PORT_END`.
   - Record state/evidence via `forge_eval(action="graph_state_patch", spec_json='{"run_id": "<run_id>", "node_id": "<node_id>", "patch": {...}, "receipt": {...}}')`.
   - Verify the edge via `forge_eval(action="graph_ect_submit", spec_json='{"run_id": "<run_id>", "certificate": {...}}')`.
   - On partial failure / timeout, call `forge_eval(action="graph_resume", spec_json='{"run_id": "<run_id>"}')` to skip `ECT_VERIFIED` nodes and reconcile `INDETERMINATE_TIMEOUT` nodes.
4. **Diagnostics & Trace Bundles (on failure or archive):**
   - Call `forge_evolve(action="graph_diagnose", options_json='{"run_id": "<run_id>"}')` and `forge_evolve(action="graph_bundle", options_json='{"run_id": "<run_id>"}')`.
5. **CLI fallback**:
   - `agent-forge graph preflight --target <repo>` | `agent-forge graph validate <graph.yaml>`
   - `agent-forge graph init <graph.yaml> --target <repo> --objective "..."`
   - `agent-forge graph plan <run_id>` | `agent-forge graph resume <run_id>` | `agent-forge graph status <run_id>`
   - `agent-forge graph diagnose <run_id>` | `agent-forge graph bundle <run_id>` | `agent-forge graph bench <graph.yaml> --dry-run`

## Output Contract

- Return compact JSON: `{"status": "ok"|"error", "summary_one_line": "...", "metrics": {"run_id": "...", "wave_id": "...", "verdict": "complete"}, "artifact_paths": ["<AGENT_FORGE_HOME>/runs/<run_id>/state.json"]}`.
