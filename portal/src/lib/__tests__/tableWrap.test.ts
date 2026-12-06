/**
 * Basecoat sets `white-space: nowrap` on every table cell, so a long free-text
 * cell (a report summary) widens the table past its box. `af-wrap` lets that
 * one cell wrap, with a floor so it stays readable when a narrow window makes
 * the table scroll sideways instead.
 */
import { readFileSync } from 'node:fs';
import { resolve } from 'node:path';
import { describe, expect, it } from 'vitest';

const css = readFileSync(resolve(process.cwd(), 'src/styles/components.css'), 'utf8');

describe('af-wrap table cell', () => {
  it('wraps its text and keeps a minimum width', () => {
    const rule = css.match(/\.af-box \.table \.af-wrap\s*\{([^}]*)\}/);
    expect(rule, 'rule for .af-box .table .af-wrap').not.toBeNull();
    expect(rule![1]).toMatch(/white-space:\s*normal/);
    expect(rule![1]).toMatch(/min-width:/);
  });
});
