---
name: editorial-paper-video-ui
description: Build a 1-page monochrome IEEE 2-column paper canvas (#FFFFFF, #F4F4F4, #111111) with serif/mono typography, inverted badges, and zero UI clutter.
---

# Editorial Paper Video UI (v2.0.0)

## When to Use
Use when rendering the static paper structure (`PaperCanvas`, `AlgorithmBox`, `PaperTable`, `HighlightBadge`, `TakeawayBox`) in HTML/CSS or React.

## Rules
1. **Strict Monochrome Palette:** Use `#FFFFFF` paper, `#F4F4F4` subtle fills, `#111111` ink, `#555555` muted labels, and `#D4D4D4` hairlines. Emphasize title keywords with inverted `#111111` badges (`#FFFFFF` text).
2. **1-Page Quiet Canvas:** Keep the entire paper visible on one clean sheet without scrollbars or intrusive bottom control bars obscuring the page (use only a tiny, unobtrusive corner play/pause toggle if needed).
3. **Typography & Abstract Highlight:** Pair Serif (`Georgia`, `Times New Roman`) for headlines/prose with Monospace (`JetBrains Mono`, `Consolas`) for algorithm boxes and node IDs. Support a subtle `#E5E5E5` inline highlight in the abstract.
