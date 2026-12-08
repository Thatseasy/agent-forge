# Ubiquitous Language — `example-python-cli`

- **Unit**: Versioned domain specialist bundle (`unit.yaml`, `graph.yaml`, `PLAYBOOK.md`, `domain/`).
- **Control Plane**: Deterministic Python/SQLite-WAL/Git orchestrator (`forge.graphs`); never an LLM framework.
- **Wave**: Ordered execution stage (`sequential` or bounded `parallel <= 4`) with disjoint `owned_paths`.
- **ECT Receipt (`E_t`)**: Immutable evidence record stored in SQLite `ect_receipts` with SHA-256 provenance.
- **ECT Certificate (`C_t`)**: Structured completion claim verified deterministically before `ECT_VERIFIED`.
- **SKILL.state**: O(1) JSON-Merge working memory (`known_facts`, `open_tasks`, `completed_nodes`, `constraints`).
- **UTF-8 LF Invariant**: All repo text/config files are encoded UTF-8 without BOM and LF (`\n`) line endings.
