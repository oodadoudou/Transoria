import type { ComicBox } from "@/bridge";

export interface Size {
  width: number;
  height: number;
}

/** Which sides a grip pulls: -1 the left or upper one, 1 the right or lower one. */
export type Grip = readonly [x: -1 | 0 | 1, y: -1 | 0 | 1];

export const GRIPS: readonly Grip[] = [
  [0, -1],
  [1, 0],
  [0, 1],
  [-1, 0],
  [-1, -1],
  [1, -1],
  [1, 1],
  [-1, 1],
];
/** The smallest side of a box, in pixels of the page. */
export const MIN_SIDE = 12;

const within = (value: number, low: number, high: number): number => Math.min(Math.max(value, low), Math.max(low, high));

/** Its middle stays on the page; a text may cross the edge into the next slice of a strip. */
export function moved(box: ComicBox, dx: number, dy: number, page: Size): ComicBox {
  const [left, top, right, bottom] = box;
  const x = Math.round(within(dx, -(left + right) / 2, page.width - (left + right) / 2));
  const y = Math.round(within(dy, -(top + bottom) / 2, page.height - (top + bottom) / 2));
  return [left + x, top + y, right + x, bottom + y];
}

export function resized(box: ComicBox, [x, y]: Grip, dx: number, dy: number): ComicBox {
  const [left, top, right, bottom] = box;
  return [
    x < 0 ? Math.round(Math.min(left + dx, right - MIN_SIDE)) : left,
    y < 0 ? Math.round(Math.min(top + dy, bottom - MIN_SIDE)) : top,
    x > 0 ? Math.round(Math.max(right + dx, left + MIN_SIDE)) : right,
    y > 0 ? Math.round(Math.max(bottom + dy, top + MIN_SIDE)) : bottom,
  ];
}

/** The box between two points, or null when it is too small to be meant. */
export function drawn(from: readonly [number, number], to: readonly [number, number], page: Size): ComicBox | null {
  const xs = [from[0], to[0]].map((x) => Math.round(within(x, 0, page.width))).sort((a, b) => a - b);
  const ys = [from[1], to[1]].map((y) => Math.round(within(y, 0, page.height))).sort((a, b) => a - b);
  return xs[1] - xs[0] < MIN_SIDE || ys[1] - ys[0] < MIN_SIDE ? null : [xs[0], ys[0], xs[1], ys[1]];
}

export function centred({ width, height }: Size): ComicBox {
  const [w, h] = [Math.max(MIN_SIDE, width * 0.3), Math.max(MIN_SIDE, Math.min(width * 0.15, height))];
  return [(width - w) / 2, (height - h) / 2, (width + w) / 2, (height + h) / 2].map(Math.round) as unknown as ComicBox;
}
