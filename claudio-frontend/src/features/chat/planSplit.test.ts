import { beforeEach, describe, expect, it } from 'vitest'
import {
  PLAN_SPLIT_KEY,
  SPLIT_DEFAULT_PCT,
  SPLIT_MAX_PCT,
  SPLIT_MIN_PCT,
  clampPlanPct,
  nudgePlanPct,
  planPctFromDrag,
  readStoredPlanPct,
  splitStyles,
  storePlanPct,
} from './planSplit'

/**
 * Unit tests for the pure sidebar-split math extracted out of `ChatView.tsx`.
 *
 * vitest runs these in the `node` environment (see `vite.config.ts`), so there
 * is no DOM: the storage tests inject a small `FakeStorage` double instead of
 * touching `localStorage`.
 */

/**
 * Same style as the `FakeStorage` in `src/api/connection.test.ts`: a Map-backed
 * localStorage stand-in with `getItem` / `setItem` / `removeItem`.
 */
class FakeStorage {
  private map = new Map<string, string>()
  getItem(key: string): string | null {
    return this.map.get(key) ?? null
  }
  setItem(key: string, value: string): void {
    this.map.set(key, value)
  }
  removeItem(key: string): void {
    this.map.delete(key)
  }
}

let storage: FakeStorage

beforeEach(() => {
  storage = new FakeStorage()
})

/** Convenience: the two halves of the injected storage API. */
function api() {
  return {
    get: (k: string) => storage.getItem(k),
    set: (k: string, v: string) => storage.setItem(k, v),
  }
}

// ---------------------------------------------------------------------------
// (a) REGRESSION: the divider only resizes when both panes have an explicit
//     `flex-basis: 0%`. With the initial `auto` (i.e. `undefined` / 'auto') the
//     panes start at their content heights, there is no free space left over
//     for `flexGrow` to distribute, and dragging does nothing.
// ---------------------------------------------------------------------------

describe('splitStyles: flexBasis regression (the divider must actually resize)', () => {
  const pcts = [SPLIT_DEFAULT_PCT, SPLIT_MIN_PCT, SPLIT_MAX_PCT, 33, 61.4, 5, 99, NaN]

  it.each(pcts)('gives the sessions pane an explicit flexBasis of "0%%" for pct=%s', (p) => {
    const { sessions } = splitStyles(p)
    expect(sessions.flexBasis).toBeDefined()
    expect(sessions.flexBasis).not.toBe('auto')
    expect(sessions.flexBasis).toBe('0%')
  })

  it.each(pcts)('gives the plan pane an explicit flexBasis of "0%%" for pct=%s', (p) => {
    const { plan } = splitStyles(p)
    expect(plan.flexBasis).toBeDefined()
    expect(plan.flexBasis).not.toBe('auto')
    expect(plan.flexBasis).toBe('0%')
  })

  it.each(pcts)('makes the two flexGrow values sum to exactly 100 for pct=%s', (p) => {
    const { sessions, plan } = splitStyles(p)
    expect(Number(sessions.flexGrow) + Number(plan.flexGrow)).toBe(100)
  })

  it('keeps the shrink/min-height companions that let a pane go below its content', () => {
    const { sessions, plan } = splitStyles(SPLIT_DEFAULT_PCT)
    for (const style of [sessions, plan]) {
      expect(style.flexShrink).toBe(1)
      expect(style.minHeight).toBe(0)
    }
  })

  it('maps the plan share onto flexGrow and the remainder onto sessions', () => {
    const mid = splitStyles(60)
    expect(Number(mid.plan.flexGrow)).toBe(60)
    expect(Number(mid.sessions.flexGrow)).toBe(40)

    // Out-of-range input is clamped first, so the pair stays inside the band.
    const clamped = splitStyles(95)
    expect(Number(clamped.plan.flexGrow)).toBe(SPLIT_MAX_PCT)
    expect(Number(clamped.sessions.flexGrow)).toBe(100 - SPLIT_MAX_PCT)

    const floored = splitStyles(3)
    expect(Number(floored.plan.flexGrow)).toBe(SPLIT_MIN_PCT)
    expect(Number(floored.sessions.flexGrow)).toBe(100 - SPLIT_MIN_PCT)
  })
})

// ---------------------------------------------------------------------------
// (b) clampPlanPct: keeps the share inside [SPLIT_MIN_PCT, SPLIT_MAX_PCT],
//     rounds to whole percents, and rescues non-finite input with the default.
// ---------------------------------------------------------------------------

describe('clampPlanPct', () => {
  it('passes an in-range value through unchanged', () => {
    expect(clampPlanPct(SPLIT_DEFAULT_PCT)).toBe(SPLIT_DEFAULT_PCT)
    expect(clampPlanPct(37)).toBe(37)
    expect(clampPlanPct(SPLIT_MIN_PCT)).toBe(SPLIT_MIN_PCT)
    expect(clampPlanPct(SPLIT_MAX_PCT)).toBe(SPLIT_MAX_PCT)
  })

  it('clamps below SPLIT_MIN_PCT up to the minimum', () => {
    expect(clampPlanPct(0)).toBe(SPLIT_MIN_PCT)
    expect(clampPlanPct(12)).toBe(SPLIT_MIN_PCT)
    expect(clampPlanPct(-500)).toBe(SPLIT_MIN_PCT)
  })

  it('clamps above SPLIT_MAX_PCT down to the maximum', () => {
    expect(clampPlanPct(81)).toBe(SPLIT_MAX_PCT)
    expect(clampPlanPct(100)).toBe(SPLIT_MAX_PCT)
    expect(clampPlanPct(10_000)).toBe(SPLIT_MAX_PCT)
  })

  it('never returns a value outside the band', () => {
    for (const raw of [-1e9, -1, 0, 7.2, 19.99, 45, 79.999, 80.1, 1e9]) {
      const out = clampPlanPct(raw)
      expect(out).toBeGreaterThanOrEqual(SPLIT_MIN_PCT)
      expect(out).toBeLessThanOrEqual(SPLIT_MAX_PCT)
    }
  })

  it('rounds to a whole percent so the flexGrow pair always sums to 100', () => {
    expect(clampPlanPct(44.4)).toBe(44)
    expect(clampPlanPct(44.5)).toBe(45)
    expect(clampPlanPct(44.6)).toBe(45)
    expect(clampPlanPct(62.49)).toBe(62)
    for (const raw of [20.5, 33.33, 45.9, 66.666, 79.4]) {
      expect(Number.isInteger(clampPlanPct(raw))).toBe(true)
    }
  })

  it('returns SPLIT_DEFAULT_PCT for NaN and Infinity', () => {
    expect(clampPlanPct(Number.NaN)).toBe(SPLIT_DEFAULT_PCT)
    expect(clampPlanPct(Number.POSITIVE_INFINITY)).toBe(SPLIT_DEFAULT_PCT)
    expect(clampPlanPct(Number.NEGATIVE_INFINITY)).toBe(SPLIT_DEFAULT_PCT)
    // The shapes that `Number(...)` turns into NaN must not leak through either.
    expect(clampPlanPct(Number('abc'))).toBe(SPLIT_DEFAULT_PCT)
    expect(clampPlanPct(Number(undefined))).toBe(SPLIT_DEFAULT_PCT)
    expect(clampPlanPct(Number({}))).toBe(SPLIT_DEFAULT_PCT)
  })
})

// ---------------------------------------------------------------------------
// (c) Persistence: readStoredPlanPct / storePlanPct round-trip through the
//     FakeStorage double, and unusable stored values fall back to the default.
// ---------------------------------------------------------------------------

describe('readStoredPlanPct / storePlanPct (FakeStorage round-trip)', () => {
  it('round-trips a share that was stored', () => {
    const { get, set } = api()
    for (const pct of [SPLIT_DEFAULT_PCT, 25, 50, 62, SPLIT_MIN_PCT, SPLIT_MAX_PCT]) {
      storePlanPct(set, pct)
      expect(readStoredPlanPct(get)).toBe(pct)
    }
  })

  it('writes the clamped value under PLAN_SPLIT_KEY', () => {
    const { set } = api()
    storePlanPct(set, 62)
    expect(storage.getItem(PLAN_SPLIT_KEY)).toBe('62')

    storePlanPct(set, 500)
    expect(storage.getItem(PLAN_SPLIT_KEY)).toBe(String(SPLIT_MAX_PCT))

    storePlanPct(set, 4)
    expect(storage.getItem(PLAN_SPLIT_KEY)).toBe(String(SPLIT_MIN_PCT))

    storePlanPct(set, 44.6)
    expect(storage.getItem(PLAN_SPLIT_KEY)).toBe('45')

    storePlanPct(set, Number.NaN)
    expect(storage.getItem(PLAN_SPLIT_KEY)).toBe(String(SPLIT_DEFAULT_PCT))
  })

  it('returns the default when nothing has been stored', () => {
    const { get } = api()
    expect(readStoredPlanPct(get)).toBe(SPLIT_DEFAULT_PCT)
  })

  it.each(['', 'abc', 'null', 'undefined', '{}', '45px', '1/2', 'Infinity'])(
    'rejects the garbage stored value %j and falls back to the default',
    (raw) => {
      storage.setItem(PLAN_SPLIT_KEY, raw)
      expect(readStoredPlanPct(api().get)).toBe(SPLIT_DEFAULT_PCT)
    },
  )

  it('rejects an out-of-range stored value instead of honouring it', () => {
    // A stored 0 would collapse the plan pane to nothing and a stored 100 would
    // swallow the session list, so neither is accepted verbatim: the value is
    // brought back inside the allowed band (and the band is what the divider
    // relies on for a usable flexGrow on both sides).
    storage.setItem(PLAN_SPLIT_KEY, '0')
    expect(readStoredPlanPct(api().get)).toBe(SPLIT_MIN_PCT)

    storage.setItem(PLAN_SPLIT_KEY, '5')
    expect(readStoredPlanPct(api().get)).toBe(SPLIT_MIN_PCT)

    storage.setItem(PLAN_SPLIT_KEY, '95')
    expect(readStoredPlanPct(api().get)).toBe(SPLIT_MAX_PCT)

    storage.setItem(PLAN_SPLIT_KEY, '100000')
    expect(readStoredPlanPct(api().get)).toBe(SPLIT_MAX_PCT)

    storage.setItem(PLAN_SPLIT_KEY, '-42')
    expect(readStoredPlanPct(api().get)).toBe(SPLIT_MIN_PCT)
  })

  it('always hands splitStyles a usable pair, whatever was stored', () => {
    for (const raw of ['', 'abc', '0', '95', '-42', '62.7', String(SPLIT_DEFAULT_PCT)]) {
      storage.setItem(PLAN_SPLIT_KEY, raw)
      const pct = readStoredPlanPct(api().get)
      const { sessions, plan } = splitStyles(pct)
      expect(pct).toBeGreaterThanOrEqual(SPLIT_MIN_PCT)
      expect(pct).toBeLessThanOrEqual(SPLIT_MAX_PCT)
      expect(plan.flexBasis).toBe('0%')
      expect(sessions.flexBasis).toBe('0%')
      expect(Number(sessions.flexGrow) + Number(plan.flexGrow)).toBe(100)
    }
  })

  it('survives a storage that throws (private mode / quota)', () => {
    const boom = () => {
      throw new Error('SecurityError')
    }
    expect(readStoredPlanPct(boom)).toBe(SPLIT_DEFAULT_PCT)
    expect(() => storePlanPct(boom, 55)).not.toThrow()
  })

  it('drops a stored value on removeItem and falls back to the default', () => {
    const { get, set } = api()
    storePlanPct(set, 70)
    expect(readStoredPlanPct(get)).toBe(70)
    storage.removeItem(PLAN_SPLIT_KEY)
    expect(readStoredPlanPct(get)).toBe(SPLIT_DEFAULT_PCT)
  })
})

// ---------------------------------------------------------------------------
// (c2) nudgePlanPct: keyboard resize step (ArrowUp / ArrowDown on the divider).
// ---------------------------------------------------------------------------

describe('nudgePlanPct', () => {
  it('adds the delta to the current share', () => {
    expect(nudgePlanPct(45, 5)).toBe(50)
    expect(nudgePlanPct(45, -5)).toBe(40)
  })

  it('is a no-op for a zero delta', () => {
    expect(nudgePlanPct(45, 0)).toBe(45)
  })

  it('clamps at the top of the band', () => {
    expect(nudgePlanPct(SPLIT_MAX_PCT, 5)).toBe(SPLIT_MAX_PCT)
    expect(nudgePlanPct(78, 5)).toBe(SPLIT_MAX_PCT)
  })

  it('clamps at the bottom of the band', () => {
    expect(nudgePlanPct(SPLIT_MIN_PCT, -5)).toBe(SPLIT_MIN_PCT)
    expect(nudgePlanPct(22, -5)).toBe(SPLIT_MIN_PCT)
  })

  it('rounds a fractional result to a whole percent', () => {
    expect(nudgePlanPct(45.4, 0)).toBe(45)
    expect(nudgePlanPct(45.6, 0)).toBe(46)
  })

  it('falls back to the default when the current share is not a number', () => {
    expect(nudgePlanPct(NaN, 5)).toBe(SPLIT_DEFAULT_PCT)
  })

  it('stays inside the band after repeated nudges in one direction', () => {
    let pct = SPLIT_DEFAULT_PCT
    for (let i = 0; i < 20; i += 1) pct = nudgePlanPct(pct, 5)
    expect(pct).toBe(SPLIT_MAX_PCT)
    pct = SPLIT_DEFAULT_PCT
    for (let i = 0; i < 20; i += 1) pct = nudgePlanPct(pct, -5)
    expect(pct).toBe(SPLIT_MIN_PCT)
  })
})

// ---------------------------------------------------------------------------
// (d) Drag geometry: a pointer at a higher position along the split axis yields
//     a larger plan share, i.e. a larger `splitStyles(p).plan.flexGrow`.
//
//     `planPctFromDrag` measures the pointer from the top edge of the split
//     container downwards (that is its documented contract), so "higher" below
//     means "further along that measured axis", and the plan share must grow
//     monotonically with it.
// ---------------------------------------------------------------------------

describe('drag geometry: a higher pointer position grows the plan share', () => {
  const top = 100
  const height = 500

  it('maps increasing pointer positions onto strictly increasing plan flexGrow', () => {
    const positions = [top + height * 0.2, top + height * 0.45, top + height * 0.6, top + height * 0.75]
    const grows = positions.map((y) => Number(splitStyles(planPctFromDrag(y, top, height)).plan.flexGrow))
    expect(grows).toEqual([20, 45, 60, 75])
    for (let i = 1; i < grows.length; i += 1) {
      expect(grows[i]).toBeGreaterThan(grows[i - 1])
    }
  })

  it('gives the plan pane more flexGrow at the higher position, and takes it from sessions', () => {
    const low = planPctFromDrag(top + height * 0.3, top, height)
    const high = planPctFromDrag(top + height * 0.62, top, height)
    expect(high).toBeGreaterThan(low)

    const lo = splitStyles(low)
    const hi = splitStyles(high)
    expect(Number(hi.plan.flexGrow)).toBeGreaterThan(Number(lo.plan.flexGrow))

    // The divider moves 1:1: whatever the plan pane gains, the session list loses.
    const planGain = Number(hi.plan.flexGrow) - Number(lo.plan.flexGrow)
    const sessionsLoss = Number(lo.sessions.flexGrow) - Number(hi.sessions.flexGrow)
    expect(sessionsLoss).toBe(planGain)
    expect(Number(hi.sessions.flexGrow) + Number(hi.plan.flexGrow)).toBe(100)
  })

  it('keeps flexBasis at 0% at every pointer position along the container', () => {
    for (let y = top; y <= top + height; y += 25) {
      const styles = splitStyles(planPctFromDrag(y, top, height))
      expect(styles.plan.flexBasis).toBe('0%')
      expect(styles.sessions.flexBasis).toBe('0%')
    }
  })

  it('falls back to the default on a degenerate container or a non-finite pointer', () => {
    expect(planPctFromDrag(0, 0, 0)).toBe(SPLIT_DEFAULT_PCT)
    expect(planPctFromDrag(10, 0, Number.NaN)).toBe(SPLIT_DEFAULT_PCT)
    expect(planPctFromDrag(Number.NaN, top, height)).toBe(SPLIT_DEFAULT_PCT)
    expect(planPctFromDrag(500, top, -10)).toBe(SPLIT_DEFAULT_PCT)
    // The extremes are clamped into the band rather than collapsing a pane.
    expect(planPctFromDrag(top, top, height)).toBe(SPLIT_MIN_PCT)
    expect(planPctFromDrag(top + height, top, height)).toBe(SPLIT_MAX_PCT)
  })
})

describe('split constants', () => {
  it('keeps the default inside the band and the band sane', () => {
    expect(SPLIT_MIN_PCT).toBe(20)
    expect(SPLIT_MAX_PCT).toBe(80)
    expect(SPLIT_DEFAULT_PCT).toBe(45)
    expect(SPLIT_MIN_PCT).toBeLessThan(SPLIT_DEFAULT_PCT)
    expect(SPLIT_DEFAULT_PCT).toBeLessThan(SPLIT_MAX_PCT)
    expect(PLAN_SPLIT_KEY).toBe('claudio.planSplitPct')
  })
})
