---
name: editorial-paper-video-qa
description: Deterministically audit editorial paper outputs for 1-page fit, monochrome inversion, multi-chart sync, plain-language jargon, and DOM overlap.
---

# Editorial Paper Video QA (v2.0.0)

## When to Use
Use at the verification gate before accepting any generated editorial paper or unit benchmark run.

## Rules
1. **Strict Author/Auditor Separation:** Never edit UI or Motion files directly; emit structured `qa-report.json` findings (`check`, `status`, `root_cause`).
2. **5 Deterministic Checks:** Verify (a) zero opacity fade-in/out animations, (b) monochrome inversion CSS (`#111111` / `#FFFFFF`), (c) synchronized multi-chart `tick()` loop, (d) plain-language lint (zero unexplained banned jargon), and (e) SVG `<title>` + `prefers-reduced-motion` + DOM overlap/contrast safety.
3. **Patch Budget:** Allow at most 3 patch-and-recheck rounds before escalating to the Coordinator.
