// node:test suite for strip-tracking-params-worker.js. No install step:
// Node 20+ provides Request, Response and URL, and the origin fetch()
// is replaced with a stub.
import assert from 'node:assert/strict';
import { afterEach, beforeEach, test } from 'node:test';

import worker from './strip-tracking-params-worker.js';

const realFetch = globalThis.fetch;
let originRequests;

beforeEach(() => {
  originRequests = [];
  globalThis.fetch = async (request) => {
    originRequests.push(request.url);
    return new Response('origin', { status: 200 });
  };
});

afterEach(() => {
  globalThis.fetch = realFetch;
});

async function run(url, init) {
  return worker.fetch(new Request(url, init));
}

async function redirectTarget(url) {
  const response = await run(url);
  assert.equal(response.status, 301, `${url} should redirect`);
  return response.headers.get('Location');
}

test('removes tracking parameters and keeps the rest byte for byte', async () => {
  assert.equal(
    await redirectTarget('https://e.com/s?q=a/b%20c&sort=price,asc&utm_medium=y'),
    'https://e.com/s?q=a/b%20c&sort=price,asc',
  );
  assert.equal(await redirectTarget('https://e.com/p?flag&utm_source=x'), 'https://e.com/p?flag');
  assert.equal(
    await redirectTarget('https://e.com/p?q=caf%C3%A9~x&gclid=1&page=2'),
    'https://e.com/p?q=caf%C3%A9~x&page=2',
  );
});

test('drops the query entirely when only tracking parameters were present', async () => {
  assert.equal(await redirectTarget('https://e.com/p?utm_source=x&fbclid=y'), 'https://e.com/p');
  assert.equal(await redirectTarget('https://e.com/p?&utm_source=x'), 'https://e.com/p');
});

test('matches percent-encoded parameter names', async () => {
  assert.equal(await redirectTarget('https://e.com/p?utm%5Fsource=x&a=1'), 'https://e.com/p?a=1');
});

test('the redirect is cacheable for an hour and HEAD is redirected too', async () => {
  const response = await run('https://e.com/p?a=1&gclid=z', { method: 'HEAD' });
  assert.equal(response.status, 301);
  assert.equal(response.headers.get('Location'), 'https://e.com/p?a=1');
  assert.equal(response.headers.get('Cache-Control'), 'public, max-age=3600');
  assert.deepEqual(originRequests, []);
});

test('passes clean URLs and other methods through to the origin', async () => {
  for (const url of ['https://e.com/p', 'https://e.com/p?page=2', 'https://e.com/p?UTM_SOURCE=x']) {
    const response = await run(url);
    assert.equal(response.status, 200);
  }
  const post = await run('https://e.com/form?utm_source=x', { method: 'POST', body: 'a=1' });
  assert.equal(post.status, 200);
  assert.deepEqual(originRequests, [
    'https://e.com/p',
    'https://e.com/p?page=2',
    'https://e.com/p?UTM_SOURCE=x',
    'https://e.com/form?utm_source=x',
  ]);
});
