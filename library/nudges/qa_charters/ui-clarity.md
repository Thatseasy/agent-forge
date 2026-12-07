# Charter: UI Clarity & Interactive Drawer Crawl (`ui-clarity`)

## Goal
Verify 0-USD deterministic UI clarity, layout geometry, and build freshness across all interactive overlays and desktop/web runtime targets.

## Procedure
1. Audit baseline desktop (`1280x800`) and mobile (`375x812`) viewports.
2. Crawl interactive triggers (`[aria-haspopup]`, `[aria-expanded]`, `details > summary`, `[role="tab"]`) up to bounded state caps using `checkVisibility()` and normalized DOM fingerprints, restoring each branch via `Escape`.
3. Per crawled state, isolate active modals/menus and check for:
   - viewport overflow (`scrollWidth > innerWidth`)
   - overlay clipping (`scrollHeight > clientHeight` or out-of-viewport bounds)
   - unrelated `<header>` collision
   - equal-sized button grids (`>= 3` sibling `<button>` outside `[role="tablist"]`)
   - compound `&`/`/` bucket labels and parenthetical specs in primary menu/drawer labels.
4. Check runtime-target freshness (`dist/` and `src-tauri` `.exe` vs frontend/Rust sources).
