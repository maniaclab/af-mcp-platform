import { readFileSync } from 'node:fs';
import { describe, expect, it } from 'vitest';

// Read relative to cwd (vitest runs with cwd `portal/`), as the CSP fence in
// sync-csp-hashes.test.ts does.
const template = readFileSync('nginx.conf.template', 'utf8');

/**
 * The `location <match> { ... }` blocks, keyed by their match text. A block
 * ends at the first `}` outside a double-quoted string: none of them nests
 * braces, but the CSP value carries `${BROKER_ORIGIN}`.
 */
function locationBlocks(): Map<string, string> {
  const blocks = new Map<string, string>();
  for (const m of template.matchAll(/location\s+([^{]+?)\s*\{((?:"[^"]*"|[^}"])*)\}/g)) {
    blocks.set(m[1], m[2]);
  }
  return blocks;
}

// The /authorize consent page must never render inside another site's frame,
// or a hostile page could overlay it and steer the user's Approve click.
describe('nginx.conf.template frame-ancestors fence', () => {
  it("sets frame-ancestors 'none' in the server-level Content-Security-Policy", () => {
    const serverLevel = template.split(/\n\s*location\s/)[0];
    const csp = serverLevel.match(/add_header Content-Security-Policy "([^"]*)" always;/)?.[1];
    expect(csp).toBeDefined();
    expect(csp).toContain("frame-ancestors 'none'");
  });

  it('serves page routes such as /authorize/ from `location /`, which inherits that header', () => {
    const root = locationBlocks().get('/');
    expect(root).toBeDefined();
    // nginx drops every server-level add_header from a location that declares
    // one of its own, so this block must declare none.
    expect(root).not.toContain('add_header');
    expect(root).toMatch(/try_files \$uri \$uri\/ \/index\.html;/);
    expect([...locationBlocks().keys()].some((match) => match.includes('authorize'))).toBe(false);
  });

  it("repeats frame-ancestors 'none' in every location that serves HTML with headers of its own", () => {
    for (const [match, body] of locationBlocks()) {
      if (!body.includes('add_header') || !match.includes('html')) continue;
      expect(body, match).toMatch(/Content-Security-Policy "[^"]*frame-ancestors 'none'/);
    }
  });
});
