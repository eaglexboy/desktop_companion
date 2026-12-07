// @ts-check
// Storage sizes in bytes (binary, 1024-based).
export const KILOBYTE = 1024;
export const MEGABYTE = 1024 * KILOBYTE;
export const GIGABYTE = 1024 * MEGABYTE;

// A percentage for display: whole numbers, with one decimal under 5% so a nearly idle value
// does not read as a flat 0.
const FINE_BELOW_PCT = 5;
export const percent = (/** @type {number} */ v) =>
  `${v < FINE_BELOW_PCT ? v.toFixed(1) : Math.round(v)}%`;
