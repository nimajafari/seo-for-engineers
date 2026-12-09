/**
 * canonical_helper.test.ts
 *
 * Tests for canonical_helper.ts. Exercises the failure modes
 * Chapter 19 warns about: empty CMS overrides, malformed
 * overrides, non-indexable parameters, parameter order
 * normalization, environment-specific origin handling.
 *
 * Run with:
 *   SITE_ORIGIN=https://example.com npx tsx --test canonical_helper.test.ts
 */

import { test } from 'node:test';
import assert from 'node:assert/strict';
import {
  computeCanonical,
  DEFAULT_INDEXABLE_PARAMS,
  isValidUrl,
  toSearchParams,
} from './canonical_helper';

// Ensure tests have a deterministic origin.
process.env.SITE_ORIGIN = 'https://example.com';

test('uses CMS override when valid', () => {
  const result = computeCanonical({
    override: 'https://other.example.com/canonical-target',
    path: '/blog/some-post',
  });
  assert.equal(result, 'https://other.example.com/canonical-target');
});

test('ignores empty CMS override and falls back to derivation', () => {
  const result = computeCanonical({
    override: '',
    path: '/blog/some-post',
  });
  assert.equal(result, 'https://example.com/blog/some-post');
});

test('ignores null CMS override', () => {
  const result = computeCanonical({
    override: null,
    path: '/blog/some-post',
  });
  assert.equal(result, 'https://example.com/blog/some-post');
});

test('ignores malformed CMS override', () => {
  const result = computeCanonical({
    override: 'not-a-valid-url',
    path: '/blog/some-post',
  });
  assert.equal(result, 'https://example.com/blog/some-post');
});

test('ignores relative path as override', () => {
  // A relative path stored in the CMS would otherwise produce
  // a broken canonical. The validator rejects it.
  const result = computeCanonical({
    override: '/canonical-target',
    path: '/blog/some-post',
  });
  assert.equal(result, 'https://example.com/blog/some-post');
});

test('adds locale segment when provided', () => {
  const result = computeCanonical({
    path: '/blog/some-post',
    locale: 'en-GB',
  });
  assert.equal(result, 'https://example.com/en-GB/blog/some-post');
});

test('drops non-indexable parameters', () => {
  const params = new URLSearchParams('utm_source=twitter&page=2&sort=newest');
  const result = computeCanonical({
    path: '/blog',
    params,
  });
  // Only "page" is in the default indexable set.
  assert.equal(result, 'https://example.com/blog?page=2');
});

test('keeps the last value of a repeated parameter', () => {
  const params = new URLSearchParams('page=3&page=2');
  const result = computeCanonical({
    path: '/blog',
    params,
  });
  assert.equal(result, 'https://example.com/blog?page=2');
});

test('sorts retained parameters alphabetically', () => {
  const result = computeCanonical({
    path: '/search',
    params: new URLSearchParams('q=shoes&utm_source=x&page=2&category=men'),
    indexableParams: new Set([...DEFAULT_INDEXABLE_PARAMS, 'q', 'category']),
  });
  assert.equal(result, 'https://example.com/search?category=men&page=2&q=shoes');
});

test('filters a query string carried on the path', () => {
  // Next.js asPath and similar include the query and fragment.
  const result = computeCanonical({ path: '/blog?utm_source=x&page=4#top' });
  assert.equal(result, 'https://example.com/blog?page=4');
});

test('accepts a Next.js searchParams record with repeated keys', () => {
  // new URLSearchParams(record) would join the array into "2,3".
  const result = computeCanonical({
    path: '/blog',
    params: { page: ['2', '3'], utm_source: 'x', empty: undefined },
  });
  assert.equal(result, 'https://example.com/blog?page=3');
  assert.equal(toSearchParams({ a: ['1', '2'], b: undefined }).toString(), 'a=1&a=2');
});

test('normalizes a valid override', () => {
  assert.equal(
    computeCanonical({ override: '  https://Other.Example.com/x?y=1\n', path: '/b' }),
    'https://other.example.com/x?y=1',
  );
  assert.equal(
    computeCanonical({ override: 'http:other.example.com/x', path: '/b' }),
    'http://other.example.com/x',
  );
});

test('percent-encodes non-ASCII paths', () => {
  assert.equal(
    computeCanonical({ path: '/café/menü' }),
    'https://example.com/caf%C3%A9/men%C3%BC',
  );
});

test('origin: trailing slashes trimmed, base path kept', () => {
  const saved = process.env.SITE_ORIGIN;
  try {
    process.env.SITE_ORIGIN = 'https://example.com//';
    assert.equal(computeCanonical({ path: '/blog' }), 'https://example.com/blog');
    process.env.SITE_ORIGIN = 'https://example.com/docs/';
    assert.equal(computeCanonical({ path: '/intro', locale: 'de' }),
      'https://example.com/docs/de/intro');
  } finally {
    process.env.SITE_ORIGIN = saved;
  }
});

test('throws when the origin is not an absolute URL', () => {
  const saved = process.env.SITE_ORIGIN;
  try {
    process.env.SITE_ORIGIN = 'example.com';
    assert.throws(() => computeCanonical({ path: '/blog' }), /absolute http\(s\) URL/);
  } finally {
    process.env.SITE_ORIGIN = saved;
  }
});

test('falls back to NEXT_PUBLIC_SITE_ORIGIN when SITE_ORIGIN is empty', () => {
  const saved = process.env.SITE_ORIGIN;
  try {
    process.env.SITE_ORIGIN = '';
    process.env.NEXT_PUBLIC_SITE_ORIGIN = 'https://public.example.com';
    assert.equal(computeCanonical({ path: '/a' }), 'https://public.example.com/a');
  } finally {
    process.env.SITE_ORIGIN = saved;
    delete process.env.NEXT_PUBLIC_SITE_ORIGIN;
  }
});

test('omits search string when no indexable params present', () => {
  const params = new URLSearchParams('utm_source=email&fbclid=abc');
  const result = computeCanonical({
    path: '/blog',
    params,
  });
  assert.equal(result, 'https://example.com/blog');
});

test('throws when path missing leading slash', () => {
  assert.throws(
    () => computeCanonical({ path: 'blog/some-post' }),
    /path must start with "\/"/
  );
});

test('throws when origin env is missing', () => {
  const saved = process.env.SITE_ORIGIN;
  const savedPublic = process.env.NEXT_PUBLIC_SITE_ORIGIN;
  delete process.env.SITE_ORIGIN;
  delete process.env.NEXT_PUBLIC_SITE_ORIGIN;
  try {
    assert.throws(
      () => computeCanonical({ path: '/blog' }),
      /must be set/
    );
  } finally {
    if (saved !== undefined) process.env.SITE_ORIGIN = saved;
    if (savedPublic !== undefined) process.env.NEXT_PUBLIC_SITE_ORIGIN = savedPublic;
  }
});

test('isValidUrl accepts valid absolute http and https URLs', () => {
  assert.equal(isValidUrl('https://example.com'), true);
  assert.equal(isValidUrl('http://example.com/path'), true);
});

test('isValidUrl rejects relative URLs', () => {
  assert.equal(isValidUrl('/path'), false);
  assert.equal(isValidUrl('path'), false);
});

test('isValidUrl rejects non-http(s) protocols', () => {
  assert.equal(isValidUrl('ftp://example.com'), false);
  assert.equal(isValidUrl('javascript:alert(1)'), false);
  assert.equal(isValidUrl('mailto:a@example.com'), false);
});

test('isValidUrl rejects empty and null', () => {
  assert.equal(isValidUrl(''), false);
  assert.equal(isValidUrl(null), false);
});