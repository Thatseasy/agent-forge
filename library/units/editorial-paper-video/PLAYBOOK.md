# Team Playbook: editorial-paper-video (v2.0.0)

- **Problemklasse:** Portable 1-Page Academic-Paper & Editorial Motion Explainers (Monochrome Inversion + Multi-Chart Sync + Plain Language)
- **Evidenz:** unit:editorial-paper-video v2.0.0 (`evals/suites/editorial-paper-video/`) (2026-12-08)
- **Keywords:** editorial-paper, academic-paper, monochrome-inversion, multi-chart-sync, plain-language, svg-motion

## Team-Rollenverteilung
- **Coordinator (Lead):** Friert `storyboard.json` + `design-tokens.json` ein, prüft die 3 Qualitätsprozesse und begrenzt Patch-Loops auf max. 3 Runden.
- `editorial-paper-video-storyboard`: Führt den **Process-Coverage-Audit** durch (Trigger → Ablauf → Schutz/Fehlerpfad → Ergebnis + 1 konkretes Beispiel) und erzwingt den **Plain-Language-Lint**.
- `editorial-paper-video-ui`: Baut den ruhigen **1-Seiten-IEEE-Canvas** (2 Spalten, Weiß/Grau/Schwarz, Serif + Monospace, dezente Abstract-Markierung, keine ablenkenden UI-Docks im Hauptbild).
- `editorial-paper-video-motion`: Baut den **synchronen Runden-Takt (`tick(round)`)** mit **Monochrom-Invertierung** (`#FFFFFF` ↔ `#111111`), der Flowchart, Kandidaten-Balken, Step-Chart und Versions-Historie gleichzeitig antreibt — ohne Ein-/Ausblendanimationen.
- `editorial-paper-video-qa`: Prüft deterministisch auf 1-Seiten-Passform, Monochrom-Invertierung, Multi-Chart-Sync, Plain-Language-Score und DOM-Überlappungen.

## Die 3 verbindlichen Qualitätsprozesse
1. **Process-Coverage-Audit:** Kein Kernprozess und kein Schutz-/Fehlerpfad darf fehlen; jede Station braucht mindestens ein konkretes Praxis- oder Zahlenbeispiel.
2. **Visual-Motion-Rubric:** Alles bleibt dauerhaft sichtbar (`opacity: 1`); aktive Knoten invertieren sauber Schwarz/Weiß; mindestens Flowchart + Step-Chart/Balken laufen im selben Runden-Takt; `prefers-reduced-motion` wird respektiert.
3. **Plain-Language-Lint:** Aktive Verben, max. 2–3 kurze Sätze pro Box; unerklärtes Fach-Denglisch (z. B. *Ablation, Held-out, Egress, tainted, Schema-Bloat*) ist ohne 4-Wort-Alltagserklärung verboten.

## Bekannte Blind Spots & Guardrails
- Maximal **3 Patch-Runden** pro Artefakt vor Eskalation an den Coordinator.
- Für Live-Screenshot- und DOM-Overlap-Checks wird Playwright/Chromium benötigt; reines HTML/SVG-Rendering funktioniert in jedem Browser offline.
