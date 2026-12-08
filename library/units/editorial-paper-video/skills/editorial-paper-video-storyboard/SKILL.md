---
name: editorial-paper-video-storyboard
description: Plan editorial/academic-paper video storyboards, 2-column paper zones, camera zoom targets, and voiceover scripts into storyboard.json.
---

# Editorial Paper Video Storyboard

## When to Use
Use at Stage 1 of the editorial-paper-video harness to turn a paper, notes, or topic into a frozen `storyboard.json` contract.

## Rules
1. **Contract-First:** Output `storyboard.json` with explicit `scene_id`, `layout_zone` (`header`, `abstract`, `fig_1`, `algorithm`, `fig_2`, `table`, `takeaway`), `camera_rect`, `voiceover_text`, and `estimated_sec`.
2. **Editorial Density:** Keep each scene focused on one claim or figure; avoid walls of text.
3. **No Hardcoded Frames:** Leave final frame counts to `audio-timestamps.json` once TTS runs.
