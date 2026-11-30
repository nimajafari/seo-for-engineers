// Tests for pagination-crawlability-checker.js. Run with: node --test
// The rules are pure functions over what the browser read from each
// page, so no browser (and no npm install) is needed.

import assert from 'node:assert/strict';
import { test } from 'node:test';

import {
  UsageError,
  classifyAnchors,
  currentPageNumber,
  evaluatePage,
  exitCode,
  isPaginationLike,
  parseArgs,
  statusLabel,
  walk,
} from './pagination-crawlability-checker.js';

const BASE = 'https://shop.example/category';
const a = (href, text, extra = {}) => ({ href, text, label: '', rel: '', current: null, inContainer: false, ...extra });
const page = (url, anchors, extra = {}) => ({ url, finalUrl: url, status: 200, canonical: url, anchors, jsOnlyContainer: false, ...extra });
const rules = (result) => result.findings.map((f) => `${f.severity}:${f.rule}`);

// What counts as a pagination link -------------------------------------------

test('"Go to homepage" is not a pagination link', () => {
  assert.equal(isPaginationLike(a('/', 'Logo', { label: 'Go to homepage' })), false);
  assert.deepEqual(rules(evaluatePage(page(BASE, [a('/', 'Logo', { label: 'Go to homepage' })]), BASE)), [
    'high:no_pagination_links',
  ]);
});

test('pagination links by container, rel, label, and text', () => {
  for (const anchor of [
    a('?page=2', 'Page 2'),
    a('?page=2', 'Next »'),
    a('?page=2', '›'),
    a('?page=2', 'Weiter', { rel: 'nofollow next' }),
    a('?page=2', 'Two', { label: 'Go to page 2' }),
    a('?page=2', 'Second', { inContainer: true }),
    a('?page=2', '2'),
  ]) {
    assert.equal(isPaginationLike(anchor), true, JSON.stringify(anchor));
  }
  assert.equal(isPaginationLike(a('/about', 'About us')), false);
});

// Next-page detection ---------------------------------------------------------

test('next link: rel=next first, then a "next" label, then the next number', () => {
  const anchors = [a('?page=5', 'Next »'), a('?page=3', 'Weiter', { rel: 'next' })];
  assert.equal(classifyAnchors(anchors, BASE).nextUrl, `${BASE}?page=3`);
  assert.equal(classifyAnchors([a('?page=1', '« Previous'), a('?page=3', 'Next page')], BASE).nextUrl, `${BASE}?page=3`);
  assert.equal(classifyAnchors([a('?page=2', 'Older posts'), a('?page=0', 'Newer posts')], BASE).nextUrl, `${BASE}?page=2`);
});

test('numbered-only pagination is walked from the current page', () => {
  const numbers = (current) =>
    [1, 2, 3].map((n) => a(n === 1 ? BASE : `${BASE}?page=${n}`, String(n), { current: n === current ? 'page' : null, inContainer: true }));
  assert.equal(classifyAnchors(numbers(1), BASE).nextUrl, `${BASE}?page=2`);
  assert.equal(classifyAnchors(numbers(2), `${BASE}?page=2`).nextUrl, `${BASE}?page=3`);
  assert.equal(classifyAnchors(numbers(3), `${BASE}?page=3`).nextUrl, null);
});

test('"Page N" links with no aria-current use the page parameter', () => {
  const anchors = [a(BASE, 'Page 1', { inContainer: true }), a(`${BASE}?page=3`, 'Page 3', { inContainer: true })];
  assert.equal(currentPageNumber(anchors, `${BASE}?page=2`), 2);
  assert.equal(classifyAnchors(anchors, `${BASE}?page=2`).nextUrl, `${BASE}?page=3`);
  assert.equal(currentPageNumber([], 'https://blog.example/page/4/'), 4);
});

test('a next link to the page itself is not a next page', () => {
  assert.equal(classifyAnchors([a('', 'x'), a(BASE + '#top', 'Next')], BASE).nextUrl, null);
});

// Uncrawlable pagination ----------------------------------------------------

test('fragment pagination links are reported, not followed', () => {
  const result = evaluatePage(page(BASE, [a('#page=2', 'Next', { rel: 'next' })]), BASE);
  assert.deepEqual(rules(result), ['high:fragment_pagination']);
  assert.equal(result.nextUrl, null);
});

test('a fragment in the page URL itself is reported', () => {
  const url = `${BASE}#page=2`;
  assert.ok(rules(evaluatePage(page(url, [a('?page=3', 'Next')]), BASE)).includes('high:fragment_in_url'));
});

test('javascript: links are not crawlable pagination', () => {
  const result = evaluatePage(page(BASE, [a('javascript:void(0)', '2', { inContainer: true }), a('javascript:go(2)', 'Next')]), BASE);
  assert.deepEqual(rules(result), ['high:js_only_pagination']);
  assert.equal(result.nextUrl, null);
});

test('a pagination container with only buttons is JS-only', () => {
  assert.deepEqual(rules(evaluatePage(page(BASE, [], { jsOnlyContainer: true }), BASE)), ['high:js_only_pagination']);
});

// Status, redirects, canonicals ------------------------------------------------

test('error statuses stop the evaluation', () => {
  assert.deepEqual(rules(evaluatePage(page(BASE, [], { status: 404 }), BASE)), ['high:non_200_status']);
});

test('a redirect is reported and the canonical is compared with the final URL', () => {
  const final = `${BASE}/p2`;
  const result = evaluatePage(page(`${BASE}?page=2`, [a(BASE, '1')], { finalUrl: final, canonical: final }), BASE);
  assert.deepEqual(rules(result), ['medium:redirected']);
});

test('canonical to page 1, elsewhere, or missing', () => {
  const p2 = `${BASE}?page=2`;
  const links = [a(BASE, '1')];
  assert.deepEqual(rules(evaluatePage(page(p2, links, { canonical: '/category' }), BASE)), ['high:canonical_points_to_page_one']);
  assert.deepEqual(rules(evaluatePage(page(p2, links, { canonical: '/other' }), BASE)), ['medium:canonical_not_self']);
  assert.deepEqual(rules(evaluatePage(page(p2, links, { canonical: null }), BASE)), ['medium:no_canonical']);
  assert.equal(evaluatePage(page(p2, links), BASE).pageOneLinked, true);
});

// The walk ----------------------------------------------------------------------

function site(map) {
  return async (url) => {
    const next = map[url];
    return { url, status: 200, error: null, findings: [], nextLink: next ?? null, pageOneLinked: false };
  };
}

test('the walk follows next links and stops at the end', async () => {
  const { pages, truncated } = await walk('u1', { maxPages: 10 }, site({ u1: 'u2', u2: 'u3' }));
  assert.deepEqual(pages.map((p) => p.url), ['u1', 'u2', 'u3']);
  assert.equal(truncated, false);
});

test('a next link back to an earlier page is a loop finding', async () => {
  const { pages } = await walk('https://e.com/1', { maxPages: 10 }, site({ 'https://e.com/1': 'https://e.com/2', 'https://e.com/2': 'https://e.com/1' }));
  assert.equal(pages.length, 2);
  assert.deepEqual(rules(pages[1]), ['high:pagination_loop']);
});

test('--max-pages truncates the walk', async () => {
  const { pages, truncated } = await walk('u1', { maxPages: 2 }, site({ u1: 'u2', u2: 'u3' }));
  assert.equal(pages.length, 2);
  assert.equal(truncated, true);
});

test('--require-page-one-link applies to every page after the first', async () => {
  const { pages } = await walk('u1', { maxPages: 5, requirePageOneLink: true }, site({ u1: 'u2' }));
  assert.deepEqual(pages.map(rules), [[], ['medium:no_page_one_backlink']]);
});

// CLI ----------------------------------------------------------------------------

test('parseArgs', () => {
  assert.deepEqual(parseArgs(['https://e.com/c', '--max-pages', '25', '--require-page-one-link']), {
    startUrl: 'https://e.com/c',
    maxPages: 25,
    requirePageOneLink: true,
  });
  for (const argv of [[], ['https://e.com/c', '--max-pages', '-5'], ['https://e.com/c', '--max-pages'], ['https://e.com/c', '--max-page', '5'], ['e.com/c'], ['https://a.com', 'https://b.com']]) {
    assert.throws(() => parseArgs(argv), UsageError, argv.join(' '));
  }
});

test('exit codes: high findings win, then load errors', () => {
  const ok = { findings: [], error: null };
  const fail = { findings: [{ severity: 'high' }], error: null };
  const error = { findings: [], error: 'page load failed: timeout' };
  assert.deepEqual([ok, fail, error].map(statusLabel), ['OK', 'FAIL', 'ERROR']);
  assert.equal(exitCode([ok]), 0);
  assert.equal(exitCode([ok, error]), 2);
  assert.equal(exitCode([error, fail]), 1);
});
