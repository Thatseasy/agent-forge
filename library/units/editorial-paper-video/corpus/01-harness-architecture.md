# Editorial Paper Video Harness Architecture (v2.0.0)

## Reference Style Spec (IEEE Monochrome Motion)
- **Canvas:** Single quiet 1-page IEEE 2-column paper (`#FFFFFF` paper, `#F4F4F4` subtle fills, `#111111` ink, `#555555` muted text, `#D4D4D4` hairlines). Zero scrollbars or cluttered player docks obstructing the paper.
- **Typography:** Serif (`Georgia`, `Times New Roman`) for headlines and prose; Monospace (`JetBrains Mono`, `Consolas`) for algorithm boxes, metrics, and node tags. Inverted black highlight badges (`#111111` bg, `#FFFFFF` text) for title emphasis.
- **Motion Language:** **Zero fade-in/fade-out (`opacity` stays `1`)**. Active nodes invert cleanly (`#FFFFFF` <-> `#111111`). A single central `tick(round)` heartbeat drives the main flowchart, candidate score bars, step-chart progression, version strip, and role matrix simultaneously.
- **Abstract Highlight:** A subtle light-gray underline/highlight (`#E5E5E5`) steps sentence-by-sentence through the abstract in sync with the round.

## Three Quality Processes
1. **Process-Coverage-Audit:** Inventory the target repository/system first. Every documented workflow must cover `Trigger -> Execution -> Guard/Error Path -> Output` plus at least 1 concrete numerical or real-world example.
2. **Visual-Motion-Rubric:** No static decoration boxes. Every diagram must show live state change or data movement, include SVG `<title>`/`<desc>`, and honor `@media (prefers-reduced-motion: reduce)`.
3. **Plain-Language-Lint:** Active voice, max 2-3 short sentences per block, zero unexplained jargon (terms like `ablation`, `held-out`, `egress`, `tainted`, `bloat`, `PII` must be replaced or paired with a 4-word plain explanation).

## Contracts & Evaluation
- `design-tokens.json`, `storyboard.json`, `index.html` (portable self-contained paper), `qa-report.json`.
- Verified by `evals/suites/editorial-paper-video/` and `evals/held-out/editorial-paper-video/`.
