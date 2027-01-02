import { readFileSync } from 'node:fs';
import { describe, expect, it } from 'vitest';

// Read relative to cwd (vitest runs with cwd `portal/`), as the CSP fence in
// sync-csp-hashes.test.ts does.
const template = readFileSync('nginx.conf.template', 'utf8');

describe('nginx.conf.template log noise fences', () => {
  it('serves a missing favicon as a quiet 404, not an [error] line per page load', () => {
    const block = template.match(/location = \/favicon\.ico \{[^}]*\}/)?.[0];
    expect(block).toBeDefined();
    expect(block).toContain('log_not_found off;');
    // Only the not-found error line is silenced; the response stays a 404, so a
    // client still learns there is no icon.
    expect(block).not.toMatch(/return\s+2\d\d/);
  });

  it('keeps successful kube-probe requests out of the access log but logs failing ones', () => {
    // `$loggable` is 0 only for a kube-probe request whose status is 2xx/3xx.
    const map = template.match(/map "\$http_user_agent \$status" \$loggable \{[^}]*\}/)?.[0];
    expect(map).toBeDefined();
    expect(map).toContain('~^kube-probe/');
    expect(map).toMatch(/default\s+1;/);
    expect(template).toMatch(/access_log\s+\S+\s+combined_no_query\s+if=\$loggable;/);
  });
});

// The OIDC callback (`/callback/?code=…&state=…`) and `/v1/oauth/authorize`
// carry credentials in their query strings, and every asset the callback page
// loads repeats that URL as its Referer. Pod logs go to `kubectl logs`, node
// files and log shippers, so the access log keeps only the path of each.
describe('nginx.conf.template access log keeps query strings out', () => {
  const logFormat = template.match(/log_format combined_no_query[^;]*;/)?.[0];

  // Applies the regex of the `map <source> <target> { "~…" $cap; }` block to
  // `value` the way nginx would: the named capture is the mapped value.
  function applyStripMap(source: string, target: string, value: string): string {
    const block = template.match(new RegExp(`map \\$${source} \\$${target} \\{[^}]*\\}`))?.[0];
    expect(block).toBeDefined();
    const [, pattern, capture] = block!.match(/"~([^"]+)"\s+\$(\w+);/)!;
    return new RegExp(pattern).exec(value)?.groups?.[capture] ?? '';
  }

  it('defines a combined-layout format without $request or the raw Referer', () => {
    expect(logFormat).toBeDefined();
    // Every variable that can carry the query string stays out.
    for (const variable of [
      '$request ',
      '$request"',
      '$request_uri',
      '$args',
      '$query_string',
      '$http_referer',
    ]) {
      expect(logFormat).not.toContain(variable);
    }
    // Same field order as nginx's `combined`, so combined parsers still work.
    expect(logFormat).toContain(
      `'$remote_addr - $remote_user [$time_local] '\n` +
        `    '"$request_method $request_path $server_protocol" $status $body_bytes_sent '\n` +
        `    '"$referer_no_query" "$http_user_agent"'`,
    );
  });

  it('logs the callback path without its code and state', () => {
    const path = applyStripMap(
      'request_uri',
      'request_path',
      '/callback/?state=s3cr3t-state&session_state=abc&iss=https%3A%2F%2Fkc&code=s3cr3t-code',
    );
    expect(path).toBe('/callback/');
  });

  it('logs the callback Referer without its code and state', () => {
    const referer = applyStripMap(
      'http_referer',
      'referer_no_query',
      'https://mcp-portal.example.org/callback/?state=s3cr3t-state&code=s3cr3t-code',
    );
    expect(referer).toBe('https://mcp-portal.example.org/callback/');
  });

  it('logs a missing Referer as "-", as combined does', () => {
    // An exact-match entry wins over the regex, which would map "" to "".
    const block = template.match(/map \$http_referer \$referer_no_query \{[^}]*\}/)?.[0];
    expect(block).toMatch(/^\s*""\s+"-";$/m);
  });

  it('keeps a path or Referer with no query string whole', () => {
    expect(applyStripMap('request_uri', 'request_path', '/catalog/')).toBe('/catalog/');
    expect(
      applyStripMap('http_referer', 'referer_no_query', 'https://mcp-portal.example.org/'),
    ).toBe('https://mcp-portal.example.org/');
  });
});
