---
name: editorial-paper-video-ui
description: Build monochrome academic-paper UI layouts in React/CSS (2-column grid, serif/mono typography, tables, algorithm boxes, highlight badges).
---

# Editorial Paper Video UI

## When to Use
Use when implementing the static and structural paper components (`PaperCanvas`, `AlgorithmBox`, `PaperTable`, `HighlightBadge`) from `design-tokens.json`.

## Rules
1. **Monochrome Only:** Use `#FFFFFF` background, `#F4F4F4` subtle fills, `#111111` primary ink, and inverted black badges with white text for key terms.
2. **Typography Pairing:** Serif for titles and prose; Monospace for algorithm pseudocode, metrics, and figure labels.
3. **Zoom-Safe Sizing:** Ensure body and label font sizes remain legible at both full-page overview and zoomed-in camera rects.
