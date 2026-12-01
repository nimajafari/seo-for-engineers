// Tests for locale-redirect-worker.example.js. Run with: node --test
// The Worker runs on Node's built-in Request/Response; the origin
// fetch is stubbed, so nothing touches the network.

import assert from 'node:assert/strict';
import { afterEach, beforeEach, test } from 'node:test';

import worker from './locale-redirect-worker.example.js';

const realFetch = globalThis.fetch;
beforeEach(() => {
  globalThis.fetch = async (request) => new Response(`origin ${request.method} ${new URL(request.url).pathname}`);
});
afterEach(() => {
  globalThis.fetch = realFetch;
});

async function visit(path, { acceptLanguage, method = 'GET' } = {}) {
  const headers = acceptLanguage ? { 'Accept-Language': acceptLanguage } : {};
  const body = method === 'POST' ? 'a=1' : undefined;
  const res = await worker.fetch(new Request(`https://e.com${path}`, { method, headers, body }));
  return { status: res.status, location: res.headers.get('location'), vary: res.headers.get('vary'), text: await res.text() };
}

test('a locale-neutral page is 302-redirected by Accept-Language, with Vary', async () => {
  const res = await visit('/product/widget?color=red', { acceptLanguage: 'fr-CA,fr;q=0.9,en;q=0.7' });
  assert.deepEqual([res.status, res.location, res.vary], [302, 'https://e.com/fr/product/widget?color=red', 'Accept-Language']);
});

test('no Accept-Language (crawlers) goes to the default locale', async () => {
  assert.equal((await visit('/')).location, 'https://e.com/en/');
});

test('locale-prefixed URLs pass through whatever the visitor prefers', async () => {
  assert.deepEqual(await visit('/de/x', { acceptLanguage: 'ja' }), { status: 200, location: null, vary: null, text: 'origin GET /de/x' });
  assert.equal((await visit('/de', { acceptLanguage: 'ja' })).status, 200);
});

test('a path that only starts with a locale code is still redirected', async () => {
  assert.equal((await visit('/denmark', { acceptLanguage: 'de' })).location, 'https://e.com/de/denmark');
});

for (const path of ['/robots.txt', '/sitemap.xml', '/sitemap_index.xml', '/sitemap-products.xml.gz', '/favicon.ico',
  '/.well-known/security.txt', '/images/logo.png', '/api/cart', '/_next/static/chunk.js']) {
  test(`${path} is never redirected`, async () => {
    assert.equal((await visit(path, { acceptLanguage: 'de' })).status, 200);
  });
}

test('POST requests pass through instead of losing their body to a 302', async () => {
  assert.deepEqual(await visit('/contact', { acceptLanguage: 'de', method: 'POST' }), {
    status: 200, location: null, vary: null, text: 'origin POST /contact',
  });
});

test('q=0 means not acceptable', async () => {
  assert.equal((await visit('/', { acceptLanguage: 'xx, de;q=0' })).location, 'https://e.com/en/');
});

test('a malformed weight is ignored, not treated as the best match', async () => {
  assert.equal((await visit('/', { acceptLanguage: 'fr;q=abc, de;q=0.5' })).location, 'https://e.com/de/');
});

test('the highest weight wins, ties keep header order', async () => {
  assert.equal((await visit('/', { acceptLanguage: 'ja;q=0.5, es;q=0.8, fr;q=0.8' })).location, 'https://e.com/es/');
  assert.equal((await visit('/', { acceptLanguage: 'de-AT;Q=0.9, *;q=0.1' })).location, 'https://e.com/de/');
});
