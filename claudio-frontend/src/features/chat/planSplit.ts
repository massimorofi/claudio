import type { CSSProperties } from 'react'

/**
 * Vertical split of the chat sidebar: session list on top, plan panel below,
 * with a draggable divider between them.
 *
 * This module holds the constants and the pure math that used to live inline in
 * ``ChatView.tsx``. It deliberately has no React *value* import (only a
 * type-only import, which is erased at compile time) so it can be unit-tested
 * under vitest's `node` environment without a DOM or a React runtime.
 */

/** localStorage key holding the sidebar split ratio (plan panel height, in %). */
export const PLAN_SPLIT_KEY = 'claudio.planSplitPct'

/** Smallest share either pane may take, in percent. */
export const SPLIT_MIN_PCT = 20
/** Largest share the plan pane may take, in percent. */
export const SPLIT_MAX_PCT = 80
/** Share used on first load (and whenever the stored value is unusable). */
export const SPLIT_DEFAULT_PCT = 45

/**
 * Normalise a raw percentage into a usable plan share.
 *
 * Anything non-finite (NaN / Infinity, which is what `Number(null)` and
 * `Number('abc')` produce) falls back to the default; everything else is
 * clamped into [SPLIT_MIN_PCT, SPLIT_MAX_PCT] and rounded to a whole percent
 * so the two flexGrow values always sum to exactly 100.
 */
export function clampPlanPct(value: number): number {
  if (!Number.isFinite(value)) return SPLIT_DEFAULT_PCT
  return Math.round(Math.min(SPLIT_MAX_PCT, Math.max(SPLIT_MIN_PCT, value)))
}

/**
 * Nudge the plan share by `deltaPct` percentage points (keyboard resize).
 *
 * The result goes back through `clampPlanPct`, so repeated nudges saturate at
 * the band edges instead of drifting out of range, and fractional deltas still
 * land on a whole percent.
 */
export function nudgePlanPct(current: number, deltaPct: number): number {
  return clampPlanPct(current + deltaPct)
}

/**
 * Read the persisted plan share through an injected getter, so callers can pass
 * `localStorage.getItem` in the browser and a stub in tests.
 * A missing or unparseable value yields SPLIT_DEFAULT_PCT; a number that is out
 * of range is clamped back into it.
 */
export function readStoredPlanPct(get: (k: string) => string | null): number {
  let raw: string | null
  try {
    raw = get(PLAN_SPLIT_KEY)
  } catch {
    return SPLIT_DEFAULT_PCT
  }
  if (raw === null || raw === '') return SPLIT_DEFAULT_PCT
  return clampPlanPct(Number(raw))
}

/** Persist the plan share. Failures (private mode, quota) are non-fatal. */
export function storePlanPct(set: (k: string, v: string) => void, pct: number): void {
  try {
    set(PLAN_SPLIT_KEY, String(clampPlanPct(pct)))
  } catch {
    /* non-fatal: the split just won't be remembered */
  }
}

/**
 * Percent of the sidebar height the *plan* pane should get from a drag:
 * measuring from the top of the split container downwards.
 */
export function planPctFromDrag(clientY: number, top: number, height: number): number {
  if (!Number.isFinite(clientY) || !Number.isFinite(top) || !(height > 0)) {
    return SPLIT_DEFAULT_PCT
  }
  return clampPlanPct(((clientY - top) / height) * 100)
}

/**
 * Inline styles for the two sidebar panes, keyed by which pane they belong to.
 *
 * WHY `flexBasis: '0%'` IS THE ACTUAL FIX
 * ---------------------------------------
 * A flex item's used basis is `flex-basis`, and the initial value is `auto`
 * (i.e. the pane's *content* height). With `flex-basis: auto` the two panes
 * start out at their natural content heights; `flexGrow` only distributes the
 * space that is *left over*. Once the session list / plan content is tall
 * enough to fill the sidebar there is no positive free space left to hand out,
 * so `flexGrow` is effectively ignored and dragging the divider changes nothing
 * — the symptom this module exists to kill.
 *
 * Setting `flexBasis: '0%'` makes both panes start from zero instead of from
 * their content, so the whole sidebar height becomes free space and `flexGrow`
 * alone decides the ratio: the divider then tracks the pointer 1:1 regardless
 * of how much text is inside either pane. `flexShrink: 1` plus `minHeight: 0`
 * are the companions that let a pane shrink below its content height instead of
 * overflowing (the default `min-height: auto` on a column flex item would
 * otherwise re-introduce the content-size floor).
 */
export function splitStyles(pct: number): { sessions: CSSProperties; plan: CSSProperties } {
  const plan = clampPlanPct(pct)
  const base: CSSProperties = { flexShrink: 1, flexBasis: '0%', minHeight: 0 }
  return {
    sessions: { ...base, flexGrow: 100 - plan },
    plan: { ...base, flexGrow: plan },
  }
}
