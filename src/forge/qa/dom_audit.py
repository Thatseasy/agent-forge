"""Deterministic 0-USD Playwright UI state-crawler and DOM clarity assertions."""

from __future__ import annotations

import json
from typing import Any

from pydantic import BaseModel, Field


class DOMAuditIssue(BaseModel):
    """Single deterministic DOM geometry or menu-clarity finding."""

    state_id: str
    trigger_label: str = "baseline"
    category: str  # "layout_overflow" | "layout_clipping" | "layout_overlap" | "dom_clarity"
    severity: str = "medium"
    selector_hint: str = ""
    bounding_box: dict[str, float] = Field(default_factory=dict)
    message: str


class StateCrawlSummary(BaseModel):
    """Aggregate result of bounded Playwright UI state-graph crawling."""

    states_crawled: int = 0
    viewports_checked: list[str] = Field(default_factory=list)
    issues: list[DOMAuditIssue] = Field(default_factory=list)
    actions: list[dict[str, Any]] = Field(default_factory=list)


_DISCOVER_CONTROLS_JS = """() => {
  const isVisible = (el) => {
    if (typeof el.checkVisibility === 'function') {
      if (!el.checkVisibility({ checkOpacity: true, checkVisibilityCSS: true })) return false;
    }
    const r = el.getBoundingClientRect();
    const s = getComputedStyle(el);
    return r.width > 1 && r.height > 1 && s.display !== 'none' && s.visibility !== 'hidden';
  };
  const scope = (() => {
    const overlays = Array.from(
      document.querySelectorAll('[role="dialog"], [role="menu"]')
    ).filter(isVisible);
    return overlays.length > 0 ? overlays[overlays.length - 1] : document;
  })();
  const candidates = Array.from(scope.querySelectorAll(
    'button, [role="button"], [role="menuitem"], [role="tab"], summary, '
    + '[aria-haspopup], [aria-expanded]'
  ));
  const out = [];
  for (const el of candidates) {
    if (!isVisible(el)) continue;
    if (el.matches(':disabled, [aria-disabled="true"]')) continue;
    if (el.closest('[data-tauri-drag-region]') && el.closest('[aria-label="Window controls"]')) {
      continue;
    }
    const hasPopup = el.getAttribute('aria-haspopup');
    const expanded = el.getAttribute('aria-expanded');
    const role = el.getAttribute('role') || '';
    const isSummary = el.tagName === 'SUMMARY';
    const isTab = role === 'tab';
    const rawLabel = (
      el.getAttribute('aria-label') || el.getAttribute('title') || el.innerText || ''
    ).trim().replace(/\\s+/g, ' ');
    const isDrawerHint = /\\b(settings|preferences|diagnostics)\\b/i.test(rawLabel);
    const isTrigger = Boolean(
      hasPopup || expanded !== null || isSummary || isTab || isDrawerHint
    );
    if (!isTrigger) continue;
    const r = el.getBoundingClientRect();
    out.push({
      label: rawLabel.slice(0, 60) || el.tagName.toLowerCase(),
      expanded: expanded,
      haspopup: hasPopup,
      role: role,
      is_summary: isSummary,
      x: Math.round(r.left + r.width / 2),
      y: Math.round(r.top + r.height / 2),
    });
  }
  return out;
}"""

_FINGERPRINT_JS = """() => {
  const isVisible = (el) => {
    if (typeof el.checkVisibility === 'function') {
      return el.checkVisibility({ checkOpacity: true, checkVisibilityCSS: true });
    }
    const r = el.getBoundingClientRect();
    return r.width > 0 && r.height > 0;
  };
  const parts = [];
  document.querySelectorAll('aside, header, [role="dialog"], [role="menu"], h1, h2')
    .forEach(el => {
      if (!isVisible(el)) return;
      const txt = (el.innerText || '').trim().replace(/\\s+/g, ' ').slice(0, 80);
      parts.push(`${el.tagName}:${el.getAttribute('role') || ''}:${txt}`);
    });
  return parts.join('|');
}"""

_DOM_AUDIT_JS = """() => {
  const issues = [];
  const vw = window.innerWidth;
  const vh = window.innerHeight;
  const sw = document.documentElement.scrollWidth;
  const isVisible = (el) => {
    if (typeof el.checkVisibility === 'function') {
      if (!el.checkVisibility({ checkOpacity: true, checkVisibilityCSS: true })) return false;
    }
    const r = el.getBoundingClientRect();
    const s = getComputedStyle(el);
    return r.width > 1 && r.height > 1 && s.display !== 'none' && s.visibility !== 'hidden';
  };
  const toBox = (r) => ({
    x: Math.round(r.left), y: Math.round(r.top),
    width: Math.round(r.width), height: Math.round(r.height),
  });

  if (sw > vw + 1) {
    issues.push({
      category: 'layout_overflow',
      severity: 'medium',
      selector_hint: 'document.documentElement',
      bounding_box: { x: 0, y: 0, width: sw, height: vh },
      message: `Horizontal viewport overflow: scrollWidth=${sw} > innerWidth=${vw}`,
    });
  }

  const overlays = Array.from(
    document.querySelectorAll('[role="menu"], [role="dialog"], [role="listbox"]')
  ).filter(isVisible);

  // 1. Popover / modal clipping & viewport bounds
  for (const ov of overlays) {
    const r = ov.getBoundingClientRect();
    const isBackdrop = r.width >= vw * 0.92 && r.height >= vh * 0.92;
    if (isBackdrop) continue;
    const label = ov.getAttribute('aria-label') || ov.getAttribute('role') || 'overlay';
    if (r.top < -1 || r.left < -1 || r.bottom > vh + 1 || r.right > vw + 1) {
      const boxStr = `${Math.round(r.left)},${Math.round(r.top)}->`
        + `${Math.round(r.right)},${Math.round(r.bottom)}`;
      issues.push({
        category: 'layout_clipping',
        severity: 'high',
        selector_hint: `[aria-label="${label}"]`,
        bounding_box: toBox(r),
        message: `Overlay '${label}' extends outside viewport (${boxStr} in ${vw}x${vh})`,
      });
    }
    const st = getComputedStyle(ov);
    const clipsY = ['hidden', 'clip', 'auto', 'scroll'].includes(st.overflowY);
    if (clipsY && ov.scrollHeight > ov.clientHeight + 4) {
      const ch = ov.clientHeight;
      issues.push({
        category: 'layout_clipping',
        severity: 'medium',
        selector_hint: `[aria-label="${label}"]`,
        bounding_box: toBox(r),
        message: `Overlay '${label}' clips vertically: scrollHeight=${ov.scrollHeight} > ${ch}`,
      });
    }
  }

  // 2. Unrelated header collision for non-modal popovers
  const headers = Array.from(document.querySelectorAll('header')).filter(isVisible);
  for (const ov of overlays) {
    const r = ov.getBoundingClientRect();
    const isModal = ov.getAttribute('aria-modal') === 'true' || r.width >= vw * 0.92;
    if (isModal) continue;
    for (const hdr of headers) {
      if (hdr.contains(ov) || ov.contains(hdr)) continue;
      const hr = hdr.getBoundingClientRect();
      const hit = !(
        r.right <= hr.left || r.left >= hr.right || r.bottom <= hr.top || r.top >= hr.bottom
      );
      if (hit) {
        const label = ov.getAttribute('aria-label') || 'popover';
        issues.push({
          category: 'layout_overlap',
          severity: 'medium',
          selector_hint: `[aria-label="${label}"]`,
          bounding_box: toBox(r),
          message: `Popover '${label}' overlaps <header> bounds`,
        });
      }
    }
  }

  // 3. Equal-sized button-grid detector in aside, dialogs & settings sections
  const gridRoots = new Set();
  const scopeSelectors = 'aside, [role="dialog"]';
  document.querySelectorAll(scopeSelectors).forEach(root => {
    if (!isVisible(root)) return;
    root.querySelectorAll('div, section').forEach(el => {
      if (
        isVisible(el) &&
        !el.closest('[role="tablist"]') &&
        !el.closest('[role="menu"]') &&
        !el.closest('[role="listbox"]')
      ) {
        gridRoots.add(el);
      }
    });
  });
  const flaggedGrids = new Set();
  for (const container of gridRoots) {
    const st = getComputedStyle(container);
    const isMenuItem = (el) => (el.getAttribute('role') || '').startsWith('menuitem');
    const directBtns = Array.from(container.children).filter(
      el => el.tagName === 'BUTTON' && isVisible(el) && !isMenuItem(el)
    );
    const gridBtns = st.display === 'grid'
      ? Array.from(container.querySelectorAll('button')).filter(
          b => isVisible(b) && !isMenuItem(b)
        )
      : [];
    const candidateBtns = directBtns.length >= 3 ? directBtns : gridBtns;
    if (candidateBtns.length < 3) continue;
    const rects = candidateBtns.map(b => b.getBoundingClientRect());
    const w0 = rects[0].width;
    const h0 = rects[0].height;
    if (w0 < 36) continue;  // skip small icon-only toolbars
    const allSame = rects.every(
      r => Math.abs(r.width - w0) <= 2 && Math.abs(r.height - h0) <= 2
    );
    const hasHorizontalRow = rects.slice(1).some(r => Math.abs(r.top - rects[0].top) <= 2);
    if (allSame && (st.display === 'grid' || hasHorizontalRow) && !flaggedGrids.has(container)) {
      flaggedGrids.add(container);
      const labels = candidateBtns.slice(0, 4).map(b => (b.innerText || '').trim()).join(', ');
      const cls = container.className ? `.${String(container.className).split(' ')[0]}` : 'div';
      const sz = `${candidateBtns.length}x ${Math.round(w0)}x${Math.round(h0)}`;
      issues.push({
        category: 'dom_clarity',
        severity: 'medium',
        selector_hint: cls,
        bounding_box: toBox(container.getBoundingClientRect()),
        message: `Equal-sized button grid (${sz}: ${labels}); use 1-line dropdown or toggle`,
      });
    }
  }

  // 4. Compound '&'/'/' labels and parenthetical specs in primary menu/drawer labels
  const primaryLabelOf = (el) => {
    const firstChild = el.querySelector('span, div');
    if (el.getAttribute('role')?.startsWith('menuitem') && firstChild) {
      const lines = (el.innerText || '').split('\\n').map(s => s.trim()).filter(Boolean);
      return lines[0] || '';
    }
    return (el.innerText || '').split('\\n')[0].trim();
  };
  const labelTargets = document.querySelectorAll(
    '[role="dialog"] h2, aside button, [role="menu"] [role="menuitem"], '
    + '[role="menu"] [role="menuitemcheckbox"], [role="menu"] [role="menuitemradio"]'
  );
  const compoundRe = new RegExp(
    '\\\\b(settings|tools|options|preferences|hardware|diagnostics|priority)\\\\s*[&/]\\\\s*',
    'i'
  );
  const parenSpecRe = /\\([^)]{3,}\\)/;
  for (const el of labelTargets) {
    if (!isVisible(el)) continue;
    if (el.closest('aside') && !el.closest('[role="menu"]') && el.tagName === 'BUTTON') {
      // Skip queue/history list item cards unless they look like nav/utility triggers
      if ((el.innerText || '').includes('\\n')) continue;
    }
    const label = primaryLabelOf(el);
    if (!label) continue;
    if (compoundRe.test(label)) {
      issues.push({
        category: 'dom_clarity',
        severity: 'medium',
        selector_hint: el.tagName.toLowerCase(),
        bounding_box: toBox(el.getBoundingClientRect()),
        message: `Compound '&'/'/' bucket label '${label}'; use a single canonical noun`,
      });
    }
    if (parenSpecRe.test(label) && !/\\b(ctrl|cmd|alt|shift)\\+/i.test(label)) {
      issues.push({
        category: 'dom_clarity',
        severity: 'low',
        selector_hint: el.tagName.toLowerCase(),
        bounding_box: toBox(el.getBoundingClientRect()),
        message: `Parenthetical spec in primary label '${label}'; move details to subline/tooltip`,
      });
    }
  }

  return issues;
}"""


def _dedupe_issues(issues: list[DOMAuditIssue]) -> list[DOMAuditIssue]:
    seen: set[tuple[str, str]] = set()
    unique: list[DOMAuditIssue] = []
    for issue in issues:
        key = (issue.category, issue.message)
        if key not in seen:
            seen.add(key)
            unique.append(issue)
    return unique


def audit_current_state(
    page: Any,
    *,
    state_id: str,
    trigger_label: str = "baseline",
) -> list[DOMAuditIssue]:
    """Run deterministic DOM clarity & geometry assertions on the currently rendered page."""
    raw = page.evaluate(_DOM_AUDIT_JS)
    issues: list[DOMAuditIssue] = []
    if not isinstance(raw, list):
        return issues
    for item in raw:
        if not isinstance(item, dict):
            continue
        issues.append(
            DOMAuditIssue(
                state_id=state_id,
                trigger_label=trigger_label,
                category=str(item.get("category") or "dom_clarity"),
                severity=str(item.get("severity") or "medium"),
                selector_hint=str(item.get("selector_hint") or ""),
                bounding_box=dict(item.get("bounding_box") or {}),
                message=str(item.get("message") or ""),
            )
        )
    return issues


def crawl_and_audit_ui_states(
    page: Any,
    *,
    url: str,
    viewports: list[tuple[int, int]] | None = None,
    max_states: int = 12,
) -> StateCrawlSummary:
    """Explore menus, drawers, modals, and tabs in a bounded state-graph and audit each state."""
    targets = viewports or [(1280, 800), (375, 812)]
    all_issues: list[DOMAuditIssue] = []
    actions: list[dict[str, Any]] = []
    seen_fingerprints: set[str] = set()
    states_crawled = 0

    for width, height in targets:
        vp_tag = f"{width}x{height}"
        page.set_viewport_size({"width": width, "height": height})
        page.goto(url, wait_until="domcontentloaded", timeout=15_000)
        page.wait_for_timeout(250)

        base_fp = f"{vp_tag}:{page.evaluate(_FINGERPRINT_JS)}"
        seen_fingerprints.add(base_fp)
        states_crawled += 1
        all_issues.extend(
            audit_current_state(page, state_id=f"{vp_tag}:baseline", trigger_label="baseline")
        )
        actions.append({"action": "audit_state", "state": f"{vp_tag}:baseline"})

        if width < 768:
            continue

        triggers = page.evaluate(_DISCOVER_CONTROLS_JS)
        if not isinstance(triggers, list):
            continue

        for idx, trig in enumerate(triggers):
            if states_crawled >= max_states:
                break
            label = str(trig.get("label") or f"trigger-{idx}")
            x = int(trig.get("x") or 0)
            y = int(trig.get("y") or 0)
            if x <= 0 or y <= 0:
                continue

            page.mouse.click(x, y)
            page.wait_for_timeout(180)
            fp = f"{vp_tag}:{page.evaluate(_FINGERPRINT_JS)}"
            if fp not in seen_fingerprints:
                seen_fingerprints.add(fp)
                states_crawled += 1
                state_id = f"{vp_tag}:state-{states_crawled}"
                all_issues.extend(
                    audit_current_state(page, state_id=state_id, trigger_label=label)
                )
                actions.append({"action": "click_trigger", "label": label, "state": state_id})

                # Explore 1 level deeper inside newly opened menus/dialogs (e.g. '>' submenus)
                nested = page.evaluate(_DISCOVER_CONTROLS_JS)
                if isinstance(nested, list):
                    for sub in nested[:5]:
                        if states_crawled >= max_states:
                            break
                        sub_label = str(sub.get("label") or "")
                        if sub_label == label:
                            continue
                        sx, sy = int(sub.get("x") or 0), int(sub.get("y") or 0)
                        if sx <= 0 or sy <= 0:
                            continue
                        page.mouse.click(sx, sy)
                        page.wait_for_timeout(150)
                        sub_fp = f"{vp_tag}:{page.evaluate(_FINGERPRINT_JS)}"
                        if sub_fp not in seen_fingerprints:
                            seen_fingerprints.add(sub_fp)
                            states_crawled += 1
                            sub_state = f"{vp_tag}:state-{states_crawled}"
                            all_issues.extend(
                                audit_current_state(
                                    page,
                                    state_id=sub_state,
                                    trigger_label=f"{label} > {sub_label}",
                                )
                            )
                            actions.append(
                                {
                                    "action": "click_nested",
                                    "label": f"{label} > {sub_label}",
                                    "state": sub_state,
                                }
                            )

            # Restore baseline state cleanly before testing the next branch
            page.keyboard.press("Escape")
            page.wait_for_timeout(120)
            restored_fp = f"{vp_tag}:{page.evaluate(_FINGERPRINT_JS)}"
            if restored_fp != base_fp:
                page.mouse.click(x, y)
                page.wait_for_timeout(120)

    return StateCrawlSummary(
        states_crawled=states_crawled,
        viewports_checked=[f"{w}x{h}" for w, h in targets],
        issues=_dedupe_issues(all_issues),
        actions=actions,
    )


def format_dom_issue_json(issue: DOMAuditIssue) -> str:
    """Serialize one DOM issue into a compact single-line summary for action tapes."""
    return json.dumps(issue.model_dump(), ensure_ascii=False)
