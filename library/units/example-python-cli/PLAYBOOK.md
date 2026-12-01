# Team Playbook: example-python-cli

- **Problemklasse:** Cross-platform Python CLI & config tooling (Typer + Pydantic v2)
- **Evidenz:** unit:example-python-cli v1.0.0 (python-cli-refactor suite) (2026-12-01)
- **Keywords:** python, cli, typer, pydantic, example-python-cli

## Team-Rollenverteilung
- `example-python-cli-conventions`: CLI options, UTF-8 LF serialization, and safe subprocess rules
- `python-cli-clean`: Function decomposition and strict typing hygiene
- `uv-project-setup`: Reproducible uv lockfile and isolated test execution

## Erwiesene Synergien
- Combines Typer/Pydantic schema contracts with cross-platform Path/LF enforcement.
- Keeps subprocess execution safe without platform-specific shell drift.

## Bekannte Blind Spots & Guardrails
- Does not cover frontend CSS/DOM layouts or SQL row-level-security migrations.
