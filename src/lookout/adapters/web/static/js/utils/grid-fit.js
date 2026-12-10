/**
 * Pure container-fit policy for the multi-camera Live Grid.
 *
 * No DOM, no timers, no network: the module turns a measured grid-section box
 * and a visible camera count into a column/row plan so the controller can size
 * every tile from the section, never from a media element's intrinsic ratio.
 */

export const GRID_MIN_STAGE_WIDTH = 280; // CSS px; documented floor
export const GRID_MIN_STAGE_HEIGHT = 158; // CSS px; documented floor
export const GRID_PREFERRED_STAGE_ASPECT = 16 / 9;
export const GRID_MIN_STAGE_ASPECT = 1.0; // preference window, not a hard constraint
export const GRID_MAX_STAGE_ASPECT = 2.4; // rejects the 2.86-2.94:1 stages from the defect
export const GRID_TILE_CHROME_HEIGHT = 78; // header 38 + menu row 28 + management 8 + 2 border, rounded up
export const GRID_GAP = 16; // var(--space-md)
export const GRID_MOBILE_BREAKPOINT = 960; // compared with window.innerWidth, mirrors the CSS
export const GRID_MAX_COLUMNS = 6;

export const GRID_DENSITY_COLUMNS = Object.freeze({
  "1-col": 1,
  "2-col": 2,
  "3-col": 3,
  "4-col": 4,
});

const EMPTY = Object.freeze({
  columns: 0,
  rows: 0,
  stageWidth: 0,
  stageHeight: 0,
  fitted: false,
  scrolls: false,
});

/**
 * @returns {{columns:number, rows:number, stageWidth:number, stageHeight:number,
 *            fitted:boolean, scrolls:boolean}}
 */
export function computeGridFit({
  width,
  height,
  count,
  gap = GRID_GAP,
  chromeHeight = GRID_TILE_CHROME_HEIGHT,
  minStageWidth = GRID_MIN_STAGE_WIDTH,
  minStageHeight = GRID_MIN_STAGE_HEIGHT,
  maxColumns = GRID_MAX_COLUMNS,
  minStageAspect = GRID_MIN_STAGE_ASPECT,
  maxStageAspect = GRID_MAX_STAGE_ASPECT,
  lockedColumns = null,
  forceScroll = false,
} = {}) {
  if (!(count > 0)) return { ...EMPTY };

  // No layout yet: the observer's first callback can precede a real box.
  if (!(width > 0) || !(height > 0)) {
    return {
      columns: 1,
      rows: count,
      stageWidth: 0,
      stageHeight: minStageHeight,
      fitted: false,
      scrolls: true,
    };
  }

  const columnsFor = (columns) => {
    const rows = Math.ceil(count / columns);
    const stageWidth = Math.floor((width - gap * (columns - 1)) / columns);
    const stageHeight = Math.floor((height - gap * (rows - 1)) / rows - chromeHeight);
    return { columns, rows, stageWidth, stageHeight };
  };

  const kept = [];
  if (!forceScroll) {
    const first = lockedColumns ? Math.min(count, lockedColumns) : 1;
    const last = Math.min(count, lockedColumns ?? maxColumns);
    for (let columns = first; columns <= last; columns += 1) {
      const candidate = columnsFor(columns);
      if (candidate.stageWidth >= minStageWidth && candidate.stageHeight >= minStageHeight) {
        kept.push(candidate);
      }
    }
  }

  if (kept.length > 0) {
    const preferred = kept.filter((candidate) => {
      const aspect = candidate.stageWidth / candidate.stageHeight;
      return aspect >= minStageAspect && aspect <= maxStageAspect;
    });
    const pool = preferred.length > 0 ? preferred : kept;
    let best = pool[0];
    for (const candidate of pool.slice(1)) {
      const area = candidate.stageWidth * candidate.stageHeight;
      const bestArea = best.stageWidth * best.stageHeight;
      if (
        area > bestArea ||
        (area === bestArea &&
          (candidate.columns > best.columns ||
            (candidate.columns === best.columns && candidate.rows < best.rows)))
      ) {
        best = candidate;
      }
    }
    return { ...best, fitted: true, scrolls: false };
  }

  // No candidate clears the floor: keep the widest column count that still
  // clears the width floor and let the grid section scroll.
  let columns;
  if (lockedColumns) {
    columns = Math.min(count, lockedColumns);
  } else {
    columns = 1;
    for (let candidate = 1; candidate <= Math.min(count, maxColumns); candidate += 1) {
      if (columnsFor(candidate).stageWidth >= minStageWidth) columns = candidate;
    }
  }
  const rows = Math.ceil(count / columns);
  return {
    columns,
    rows,
    stageWidth: columnsFor(columns).stageWidth,
    stageHeight: minStageHeight,
    fitted: false,
    scrolls: true,
  };
}
