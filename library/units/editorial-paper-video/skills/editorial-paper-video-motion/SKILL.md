---
name: editorial-paper-video-motion
description: Implement monochrome node inversion (#FFFFFF <-> #111111) and a synchronized round-tick heartbeat across flowchart, candidate bars, step-chart, and history strip.
---

# Editorial Paper Video Motion (v2.0.0)

## When to Use
Use when animating the SVG diagrams and charts inside the 1-page editorial paper.

## Rules
1. **Zero Fade-In / Fade-Out:** Keep every element at `opacity: 1` at all times. Indicate active focus strictly through **monochrome inversion** (`#FFFFFF` fill + `#111111` ink <-> `#111111` fill + `#FFFFFF` ink) and subtle `#E5E5E5` abstract text highlights.
2. **Synchronized Multi-Chart Heartbeat:** Drive all visuals from one central `tick(round)` state machine so each round simultaneously updates: (a) the active flowchart node, (b) candidate score bars, (c) the step-chart progression, (d) the versioned file strip, and (e) the role matrix.
3. **Accessibility:** Include `<title>` and `<desc>` inside SVGs and honor `@media (prefers-reduced-motion: reduce)`.
