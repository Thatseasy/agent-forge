# Editorial Paper Video Harness Architecture

## Visual Style Spec
- **Palette:** Monochrome grayscale (`#FFFFFF` canvas, `#F4F4F4` subtle panels, `#111111` ink, inverted black highlight badges).
- **Typography:** Serif for editorial titles & body, Monospace for algorithm boxes, metrics, and code labels.
- **Layout:** IEEE/LaTeX-inspired 2-column paper canvas with numbered sections, crisp tables, and vector figures.
- **Motion:** Dry, precise `ease-out` fades, `stroke-dashoffset` line drawing, step-by-step chart reveals, and camera pans/zooms across the paper board.

## Contracts (Shared Artifacts)
1. `design-tokens.json`: Colors, font families, 2-column grid metrics, stroke widths.
2. `storyboard.json`: Scene IDs, text slots, figure specs, camera target rects, estimated durations.
3. `audio-timestamps.json`: Actual TTS durations per scene/sentence driving Remotion frame counts.
4. `qa-report.json`: Deterministic pass/fail checks (overflow, overlap, contrast, min-font-size on zoom, sync) + keyframe screenshot paths.

## 4-Milestone Build Plan
1. **Contracts & Scaffolding:** Define JSON schemas + initialize Remotion project.
2. **15s Vertical Prototype:** Render 1 sample paper page (Title + Flowchart + StepChart + TTS) to MP4.
3. **Deterministic QA-Gate:** Automated keyframe export + DOM/layout/sync checks.
4. **Orchestrated CLI Loop:** Ingest any topic/paper, fan out workers, run QA gate with max-3-patch self-healing.
