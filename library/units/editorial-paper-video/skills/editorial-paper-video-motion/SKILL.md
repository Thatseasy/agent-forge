---
name: editorial-paper-video-motion
description: Implement animated SVG flowcharts, step charts, stroke-dashoffset line drawing, and Remotion camera pans/zooms driven by audio-timestamps.json.
---

# Editorial Paper Video Motion

## When to Use
Use when animating diagrams (`DiagramNodes`, `StepChart`, `CameraRig`) in Remotion according to `storyboard.json` and `audio-timestamps.json`.

## Rules
1. **Dry & Precise Motion:** Use crisp `ease-out` fades and `stroke-dashoffset` line drawing; avoid bouncy or playful spring overshoots.
2. **Audio Drives Timing:** Read scene start/end frames from `audio-timestamps.json` via `useCurrentFrame()` and `interpolate()`.
3. **Vector Crispness:** Render all nodes, arrows, and charts as resolution-independent SVGs so deep camera zooms stay razor-sharp.
