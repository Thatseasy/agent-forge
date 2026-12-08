# agent-forge — 10-Sektionen-Master-Sprint-Board

## Multi-Sprint Operating Rules
1. **1 Sektion pro Sprint:** Maximal 1 Sektion pro Durchlauf (große Sektionen in Slices à max. 4–6 Produktivdateien teilen).
2. **4-Takt-Rhythmus:** Red (Repro-Test) -> Green (minimaler Root-Cause-Fix) -> Lock-In (deterministische Invariante) -> Fresh-Eyes Review (unabhängiger Subagent).
3. **Persistentes Gedächtnis:** Status, verifizierte Matrix und Review-Nachweise liegen dauerhaft hier in `tasks/todo.md` + `tasks/lessons.md`.
4. **Git-Checkpoints:** Jede Sektion endet mit grünem `uv run python scripts/verify_sprint.py` und eigenem Commit.
5. **Hygiene-Invariante:** Alle Dateien UTF-8 ohne BOM, LF (`\n`), Python-Zeilen `<= 100` Zeichen.

---

## Verified Defect Matrix (P0 & P1)

| ID | Prio | Status | Datei & Zeilen | Kurzbeschreibung | Ziel-Sektion |
| :--- | :--- | :--- | :--- | :--- | :--- |
| D-01 | P0 | FIXED (Sektion 2) | `src/forge/units/manager.py:487,497-500` | `shutil.rmtree(dest_dir)` löscht `udir` bei `dest_dir == udir` | Sektion 2 |
| D-02 | P0 | FIXED (Sektion 2) | `src/forge/units/manager.py:187,464` & `models.py:34` | Ungeprüftes `manifest.corpus_dir` umgeht Sanitization-Check | Sektion 2 |
| D-03 | P0 | FIXED (Sektion 2) | `src/forge/sync/lockfile.py:308,316-320` | `rollback()` ohne Containment-/Overlap-Check vor `rmtree`/`copytree` | Sektion 2 |
| D-04 | P0 | FIXED (Sektion 3) | `src/forge/refine/autopatch.py:19-24,58-61,97-108` | Unvollständige `PROTECTED_PATH_PREFIXES` + Repo-Escape via `ValueError`-Fallback | Sektion 3 |
| D-05 | P0 | FIXED (Sektion 3) | `.agents/hooks/_hook_lib.py:111-125,187-200` | `normalize_rel_path` lässt relative `..`-Pfade unaufgelöst (`forbidden_paths`-Bypass) | Sektion 3 |
| D-06 | P0 | FIXED (Sektion 3) | `src/forge/gate/security.py:59-90,172-175` | AST-Import-Alias-/kwargs-Bypass + `.bat`/`.cmd` in `scripts/` übersprungen | Sektion 3 |
| D-07 | P0 | CONFIRMED | `src/forge/benchmark/runner.py:113-125` | `git add -N -- *.py` / `git diff -- *.py` ignoriert Nicht-Python-Dateien | Sektion 5 |
| D-08 | P0 | CONFIRMED | `src/forge/benchmark/grader.py:31-44,89-110` | `_build_pytest_cmd` überschreibt Nicht-`pytest` + Stage 1 erzwingt `ruff`/`mypy`/`bandit` | Sektion 5 |
| D-09 | P0 | CONFIRMED | `src/forge/benchmark/adapters.py:248-259,591-607` | `DockerRunnerAdapter` & `DirectApiRunnerAdapter` blockieren Nicht-Python-Verifier | Sektion 5 |
| D-10 | P0 | CONFIRMED | `src/forge/mcp_server.py:799-807` vs `cli.py:487-496` | `forge_evolve(action="prune")` vergisst `transcript_paths` & `global_metrics.jsonl` | Sektion 6 |
| D-11 | P0 | CONFIRMED | `src/forge/cli.py:747-773` & `mcp_server.py:360-375` | Fehlendes `--names-file` bei `sanitize` wird still ignoriert (PII-Leak) | Sektion 6 |
| D-12 | P1 | FIXED (Sektion 2) | `src/forge/units/manager.py:114-125` & `paths.py:116` | Tresor-Kollision `units/` vs. `library/units/` im `AGENT_FORGE_HOME` | Sektion 2 |
| D-13 | P1 | FIXED (Sektion 2) | `src/forge/sync/workspace.py:118-131,164-170` | Fehlendes `resolved_target == config.root` & `skills`-Traversal + Symlink-Checks | Sektion 2 |
| D-14 | P1 | FIXED (Sektion 3) | `src/forge/doctor.py:222-226,290-307` & `global_hooks.json:10,20,32` | `global_hooks.json` zeigt im Wheel auf fehlendes `src/forge/hooks_global/`; `doctor` meldet `valid=True` | Sektion 3 |
| D-15 | P1 | FIXED (Sektion 3) | `src/forge/gate/redteam.py:84-86,149-158` | `RT-BYPASS-GUARD` blockt defensive Formulierungen (*"Never bypass security"*) | Sektion 3 |
| D-16 | P1 | FIXED (Sektion 3) | `.agents/hooks/pre_tool_guard.py` vs `hooks_global/guard.py` | Bidirektionale Paritätsdrift, `.*token.*` False-Positive & fehlende `127.0.0.1`-Ausnahme | Sektion 3 |
| D-17 | P1 | CONFIRMED | `runner.py`, `grader.py`, `adapters.py`, `ablation.py`, `qa/explorer.py` | 30 `subprocess.run`-Aufrufe ohne explizites `stdin=DEVNULL` / `timeout`, Worktree-/Browser-Leaks | Sektion 4 |
| D-18 | P1 | CONFIRMED | `src/forge/cli.py` & `src/forge/mcp_server.py` | `gate`/`setup`/`sync` Datei-vs-Ordner-Lücken, fehlendes `__main__.py`, fehlendes UTF-8-`reconfigure()` | Sektion 6 |

*(Plus AST-Baseline-Funde außerhalb P0: `gate/pipeline.py:88`, `gate/normalizer.py:63`, `refine/usage_audit.py:215`, `sync/cloud.py:230` — in Sektion 2/4 über zentrale Helper abgesichert.)*

---

## 10-Sektionen-Backlog

### Sektion 1 — Entwicklungsumgebung, Sprint-Board & Fund-Verifikation
- [x] `tasks/todo.md` als zentrales 10-Sektionen-Sprint-Board angelegt
- [x] `scripts/verify_sprint.py` (`ruff`, `mypy`, `bandit`, `plugin validate --strict`, `pytest`) erstellt
- [x] `tests/test_invariants.py` mit AST-Baselines (`BASELINE_FS_CALLS`, `BASELINE_SUBPROCESS_VIOLATIONS`, Hook-Byte-Parität, Tracking-Hygiene) erstellt
- [x] Audit-Funde D-01 bis D-18 gegen den Code verifiziert
- [x] Vollständiger `verify_sprint.py`-Durchlauf & Fresh-Eyes-Review

### Sektion 2 — Deterministische Pfad-, Tresor- & Dateisystem-Sicherheit
- [x] `src/forge/fs_safe.py` (`assert_contained`, `assert_no_overlap`, `reject_symlinks_in_tree`, `safe_replace_tree`)
- [x] Fixes für D-01, D-02, D-03, D-12, D-13 + Migration aller 7 Module auf `fs_safe` (`BASELINE_FS_CALLS = {}`)

### Sektion 3 — Einheitliche Security- & Hook-Engine
- [x] Fixes für D-04 (`autopatch.py`), D-05 (`_hook_lib.py`), D-06 (`security.py`), D-14 (Wheel-`global_hooks.json`), D-15 (`redteam.py`), D-16 (Hook-Parität & Loopback/Token-Escape-Hatch)

### Sektion 4 — Subprocess-Hygiene, Hang-Freiheit & Ressourcen-Cleanup
- [ ] Zentraler Subprocess-Helper (`stdin=DEVNULL`, `timeout`, sicheres Error-Handling) + Migration aller 15 Dateien (`BASELINE_SUBPROCESS_VIOLATIONS = {}`)
- [ ] `try...finally` Worktree-/Temp-/Playwright-Cleanup in `runner.py`, `ablation.py`, `qa/explorer.py` (D-17)

### Sektion 5 — Sprachneutrale Benchmark-Arena & Live-Observability
- [ ] Multi-Language Diff in `runner.py` (D-07), `grader.py` `verifier_cmd`-Unterstützung & konditionales Python-Linting (D-08)
- [ ] `adapters.py` (Docker/DirectApi/DryRun) entkoppeln (D-09) + Live-Fortschritt in `ablation.py`

### Sektion 6 — CLI/MCP Service-Unifikation, Input-Validierung & Windows-Härtung
- [ ] `mcp_server.py` `prune`-Parität (D-10), `sanitize --names-file` Pflichtprüfung (D-11), `gate`/`audit`/`unit` Parität
- [ ] `src/forge/__main__.py`, UTF-8-`reconfigure()` ohne `PYTHONUTF8=1`, `init_wizard.py` & `doctor.py` Windows-Fixes (D-18)

### Sektion 7 — Geschlossener Evolutions-Loop & Strategische Potenzial-Hebel
- [ ] `forge evolve` Multi-Candidate-Loop (`retro` + `metadata_opt` + `autopatch` + `bench` + `lock`, max. 3 Runden, Frozen Core)
- [ ] Mehrsprachiges DE/EN-Routing in `trigger_eval.py` & `metadata_opt.py` + `dom_audit.py` als Stage-1-Verifier

### Sektion 8 — Deterministische Auto-Detektoren, Fuzzing & 3-OS-CI-Ausbau
- [ ] Alle 5 Auto-Detektoren scharf (inkl. CLI↔MCP-Parität, Wheel-Hook-Feuertest, No-`PYTHONUTF8`-Test)
- [ ] Property-/Fuzz-Tests (`hypothesis`) + `ci.yml` Ausbau (`pytest` auf `windows-latest`, Non-Python-Cold-Start)

### Sektion 9 — „Theoretisch fertig“-Prüfung: Chaos-, Cold-Start- & Fresh-Eyes-Audit
- [ ] Audit-Sonde A (Steriles `.whl` in Python- & HTML-Repo), Sonde B (Red-Team/Sabotage), Sonde C (Spec-/Budget-Review)

### Sektion 10 — Stabilisierungs-Sprint (Runde 2), Doku-Sync & Release `v2.0.0`
- [ ] Nur Bugfixes aus Sektion 9 + Regressionstests + `tasks/lessons.md`
- [ ] Voll-CI grün, Tresor (`~/.agent-forge`) & Dual-Repo-Sync, Tag `v2.0.0`

---

## Sprint Review Log
- **Sektion 1 (2026-12-08):** `uv run python scripts/verify_sprint.py` -> `[PASS] ruff (0.14s)`, `[PASS] mypy (3.38s)`, `[PASS] bandit (1.20s)`, `[PASS] plugin_validate (2.62s)`, `[PASS] pytest (135.97s)`. Alle 12 P0/P1-Stichproben bestätigt (`D-01`..`D-18`), AST-Baselines in `tests/test_invariants.py` verankert, keine Änderungen an `src/forge/` oder `.agents/hooks/`.
- **Sektion 2 (2026-12-08):** `src/forge/fs_safe.py` + `tests/test_fs_safe.py` (7 Tests) angelegt; `D-01`, `D-02`, `D-03`, `D-12`, `D-13` sowie `config.py` / `cloud.py` gehärtet; alle 7 FS-Module migriert und `BASELINE_FS_CALLS` auf `{}` reduziert. `uv run python scripts/verify_sprint.py` -> `[PASS] ruff (0.09s)`, `[PASS] mypy (3.25s)`, `[PASS] bandit (1.17s)`, `[PASS] plugin_validate (2.27s)`, `[PASS] pytest (122.61s)`.
- **Sektion 3 (2026-12-08):** `D-04`, `D-05`, `D-06`, `D-14`, `D-15`, `D-16` behoben + `tests/test_security_hardening.py` (6 Tests) & Manifest-Paritäts-Checks in `tests/test_invariants.py`. `uv run python scripts/verify_sprint.py` -> `[PASS] ruff (0.17s)`, `[PASS] mypy (4.63s)`, `[PASS] bandit (2.09s)`, `[PASS] plugin_validate (4.56s)`, `[PASS] pytest (232.47s)`. Fresh-Eyes Review: `PASS` (`hooks_global/` 100 % stdlib-only, 7/7 Hook-/Manifest-Paare Byte-identisch).
