# Team Playbook: editorial-paper-video

- **Problemklasse:** Automated Academic-Paper & Editorial Motion Explainer Videos (Remotion + SVG + TTS + QA-Gate)
- **Evidenz:** unit:editorial-paper-video v1.0.0 (2026-12-08)
- **Keywords:** editorial-video, academic-paper, remotion, svg-motion, storyboard, qa-gate

## Team-Rollenverteilung
- **Coordinator (Lead):** Orchestriert Phasen, friert `storyboard.json` + `design-tokens.json` ein, verwaltet das 3-Patch-Retry-Budget.
- `editorial-paper-video-storyboard`: Destilliert Kernaussagen, plant 2-Spalten-Layout-Zonen, Kamera-Zoom-Ziele und Sprechertext.
- `editorial-paper-video-ui`: Baut das Monochrom-Design-System (Weiß/Graustufen/Schwarz, Serif + Monospace, Tabellen, Algorithmus-Box, Highlight-Badges).
- `editorial-paper-video-motion`: Baut animierte SVGs (Flowcharts, Step-Charts, `stroke-dashoffset` Line-Drawing) und das `CameraRig` (`useCurrentFrame()` + `interpolate()`).
- **Audio & Sync Engineer:** Erzeugt Voiceover (TTS) inkl. `audio-timestamps.json` als Single Source of Truth für Szenen-Frames.
- `editorial-paper-video-qa`: Rendert Keyframes + MP4, prüft Überlappungen, Kontrast, Zoom-Lesbarkeit und Audio-Video-Sync.

## Erwiesene Synergien
- **Contract-First:** Nach Freeze von `storyboard.json` und `design-tokens.json` arbeiten UI, Motion und Audio parallel.
- **Audio treibt Timing:** Reale TTS-Längen aus `audio-timestamps.json` überschreiben geschätzte Szenen-Dauern.
- **Ersteller/Prüfer-Trennung:** Der QA-Auditor editiert keinen Render-Code selbst, sondern erzeugt präzise Fehler-Tickets (Frame, Komponente, Screenshot).

## Bekannte Blind Spots & Guardrails
- Maximal **3 Patch-Runden** pro Szene, danach Eskalation an den Coordinator.
- Benötigt im Zielprojekt Node.js/Remotion sowie einen konfigurierten TTS-Provider für finale MP4-Renders.
