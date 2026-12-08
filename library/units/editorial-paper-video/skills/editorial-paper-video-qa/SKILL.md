---
name: editorial-paper-video-qa
description: Audit rendered Remotion keyframes and MP4 output for text clipping, box overlaps, contrast, zoom readability, and audio-video sync.
---

# Editorial Paper Video QA

## When to Use
Use at the verification gate after rendering keyframes and test MP4s, before releasing the final video.

## Rules
1. **Strict Separation:** Never edit UI or Motion source files directly; emit structured `qa-report.json` tickets with `frame`, `component`, `screenshot`, and `root_cause`.
2. **Deterministic Checks:** Verify zero bounding-box overlaps, zero clipped text, sufficient contrast, legible zoomed text, and audio-to-scene alignment.
3. **Patch Budget:** Allow at most 3 patch-and-rerender rounds per scene before escalating to the Coordinator.
