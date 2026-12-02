// Tests for trailing-slash-middleware.example.js. Run with: node --test
// Express is not needed: the middleware only reads req.method and
// req.originalUrl and calls res.redirect or next, so plain objects
// stand in for them.

import assert from 'node:assert/strict';
import { createRequire } from 'node:module';
import { test } from 'node:test';

const { stripTrailingSlash } = createRequire(import.meta.url)('./trailing-slash-middleware.example.js');

// What Express would pass for a request to `target`, optionally inside
// a router mounted at `mount`.
function run(target, { method = 'GET', mount = '' } = {}) {
  const url = target.slice(mount.length) || '/';
  const req = { method, originalUrl: target, url, path: url.split('?')[0] };
  let outcome = 'next';
  stripTrailingSlash(req, { redirect: (status, location) => { outcome = [status, location]; } }, () => {});
  return outcome;
}

test('a trailing slash is removed with a 301, query kept', () => {
  assert.deepEqual(run('/products/'), [301, '/products']);
  assert.deepEqual(run('/search/?q=a/b/'), [301, '/search?q=a/b/']);
});

test('the root and slash-less paths pass through', () => {
  assert.equal(run('/'), 'next');
  assert.equal(run('/products'), 'next');
  assert.equal(run('/products?next=/a/'), 'next');
});

test('several trailing slashes are removed in one hop', () => {
  assert.deepEqual(run('/a///'), [301, '/a']);
  assert.deepEqual(run('///'), [301, '/']);
});

test('a protocol-relative path cannot redirect to another host', () => {
  assert.deepEqual(run('//evil.example/'), [301, '/evil.example']);
});

test('inside a mounted router the mount path is kept', () => {
  assert.deepEqual(run('/blog/post/?x=1', { mount: '/blog' }), [301, '/blog/post?x=1']);
});

test('only GET and HEAD are redirected', () => {
  assert.deepEqual(run('/form/', { method: 'HEAD' }), [301, '/form']);
  for (const method of ['POST', 'PUT', 'DELETE', 'PATCH']) {
    assert.equal(run('/form/', { method }), 'next', method);
  }
});
