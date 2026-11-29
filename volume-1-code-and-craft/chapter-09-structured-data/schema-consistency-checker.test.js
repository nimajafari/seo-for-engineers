// Tests for schema-consistency-checker.js. Run with: node --test
// The checks are pure functions over what the browser read from the
// page, so no browser (and no npm install) is needed.

import assert from 'node:assert/strict';
import { test } from 'node:test';

import {
  UsageError,
  containsPhrase,
  evaluate,
  exitCode,
  parseArgs,
  priceAppears,
  priceVariants,
  statusLabel,
} from './schema-consistency-checker.js';

function product({ price = 149.99, currency = 'USD', availability = 'https://schema.org/InStock', ...rest } = {}) {
  return {
    '@context': 'https://schema.org',
    '@type': 'Product',
    name: 'Trail Boot',
    offers: { '@type': 'Offer', price, priceCurrency: currency, availability },
    ...rest,
  };
}

function rules(blocks, page = {}, checks) {
  const full = { h1Text: 'Trail Boot', navText: '', bodyText: '', ...page, blocks };
  return evaluate(full, checks).findings.map((f) => `${f.severity}:${f.rule}`);
}

test('a consistent product page has no findings', () => {
  assert.deepEqual(rules([product()], { bodyText: 'Trail Boot\n$149.99\nIn stock' }), []);
});

// Price ------------------------------------------------------------------

test('a declared price does not match a longer visible price', () => {
  assert.equal(priceAppears(49.99, '$149.99'), false);
  assert.equal(priceAppears(49.99, '$1,049.99'), false);
  assert.equal(priceAppears(149.99, 'Price: $149.99.'), true);
  assert.deepEqual(rules([product({ price: 49.99 })], { bodyText: '$149.99 In stock' }), [
    'high:price_mismatch',
  ]);
});

test('a price is not matched by the start of a longer number', () => {
  assert.equal(priceAppears(149, '1490 reviews'), false);
  assert.equal(priceAppears(149, '149.50'), false);
  assert.equal(priceAppears(149, '149.00'), true);
});

test('a rounded price does not stand in for the declared one', () => {
  assert.equal(priceAppears(149.99, '$150'), false);
});

test('whole prices match with thousands separators', () => {
  for (const text of ['¥1,500', '1.500 ¥', '1 500 ¥', '1\u202f500 ¥', 'JPY 1500']) {
    assert.equal(priceAppears(1500, text), true, text);
  }
});

test('decimal and thousands separators in European formats', () => {
  assert.equal(priceAppears('1234.56', '1.234,56 €'), true);
  assert.equal(priceAppears('1234.56', '1\u00a0234,56 €'), true);
  assert.equal(priceAppears(9.5, '9,50 €'), true);
});

test('a non-numeric price is not checked', () => {
  assert.deepEqual(priceVariants('call us'), []);
  assert.deepEqual(rules([product({ price: 'call us' })], { bodyText: 'In stock' }, ['price']), []);
});

test('a price on priceSpecification is checked', () => {
  const p = product();
  p.offers = { '@type': 'Offer', priceSpecification: { price: 20, priceCurrency: 'USD' } };
  assert.deepEqual(rules([p], { bodyText: '$25.00' }, ['price']), ['high:price_mismatch']);
  assert.deepEqual(rules([p], { bodyText: '$20.00' }, ['price']), []);
});

// Stock ------------------------------------------------------------------

test('phrases match whole words only', () => {
  assert.equal(containsPhrase('currently unavailable', 'available'), false);
  assert.equal(containsPhrase('Add to\ncart', 'add to cart'), true);
});

test('"unavailable" on an out-of-stock page is not in-stock text', () => {
  const found = rules([product({ availability: 'https://schema.org/OutOfStock' })], {
    bodyText: '$149.99 Out of stock, currently unavailable',
  });
  assert.deepEqual(found, []);
});

test('out-of-stock markup on a page selling the product conflicts', () => {
  const found = rules([product({ availability: 'https://schema.org/SoldOut' })], {
    bodyText: '$149.99 Sold out Add to cart',
  });
  assert.deepEqual(found, ['high:stock_conflict']);
});

test('in-stock markup on a sold-out page is reported', () => {
  const found = rules([product()], { bodyText: '$149.99 Sold out' });
  assert.deepEqual(found, ['high:stock_mismatch', 'medium:stock_conflict']);
});

test('availability is read in its http:// and bare forms', () => {
  for (const availability of ['http://schema.org/OutOfStock', 'OutOfStock']) {
    const found = rules([product({ availability })], { bodyText: '$149.99 In stock' }, ['stock']);
    assert.deepEqual(found, ['high:stock_mismatch', 'high:stock_conflict'], availability);
  }
});

// Name and breadcrumbs ------------------------------------------------------

test('product name must appear in the h1', () => {
  assert.deepEqual(rules([product()], { h1Text: 'Rain Jacket' }, ['name']), ['high:name_mismatch']);
  assert.deepEqual(rules([product()], { h1Text: 'Trail Boot GTX' }, ['name']), []);
  assert.deepEqual(rules([product()], { h1Text: '' }, ['name']), ['medium:name_no_h1']);
});

test('nodes in a nested @graph and with array @type are found', () => {
  const block = { '@graph': [[{ ...product(), '@type': ['Thing', 'https://schema.org/Product'] }]] };
  assert.deepEqual(rules([block], { h1Text: 'Rain Jacket' }, ['name']), ['high:name_mismatch']);
});

test('breadcrumb names must appear in a nav', () => {
  const crumbs = {
    '@type': 'BreadcrumbList',
    itemListElement: [
      { position: 1, name: 'Home' },
      { position: 2, item: { '@id': 'https://e.com/boots', name: 'Boots' } },
    ],
  };
  assert.deepEqual(rules([crumbs], { navText: 'Home > Boots' }, ['breadcrumb']), []);
  assert.deepEqual(rules([crumbs], { navText: 'Home' }, ['breadcrumb']), [
    'medium:breadcrumb_item_not_visible',
  ]);
  assert.deepEqual(rules([crumbs], { navText: '' }, ['breadcrumb']), ['medium:breadcrumb_no_nav']);
});

// CLI ----------------------------------------------------------------------

test('parseArgs accepts positional URLs, --urls, and --checks', () => {
  const args = parseArgs(['https://e.com/a', '--urls', 'https://e.com/b', 'https://e.com/c', '--checks', 'name, price']);
  assert.deepEqual(args.urls, ['https://e.com/a', 'https://e.com/b', 'https://e.com/c']);
  assert.deepEqual(args.checks, ['name', 'price']);
});

test('parseArgs rejects mistakes instead of running no checks', () => {
  for (const argv of [
    [],
    ['https://e.com/', '--checks'],
    ['https://e.com/', '--checks', 'nmae'],
    ['https://e.com/', '--check', 'name'],
    ['e.com/'],
  ]) {
    assert.throws(() => parseArgs(argv), UsageError, argv.join(' '));
  }
});

test('exit codes: high findings win, then errors', () => {
  const ok = { counts: { high: 0 }, error: null };
  const fail = { counts: { high: 1 }, error: null };
  const error = { counts: { high: 0 }, error: 'HTTP 404' };
  assert.deepEqual([ok, fail, error].map(statusLabel), ['OK', 'FAIL', 'ERROR']);
  assert.equal(exitCode([ok]), 0);
  assert.equal(exitCode([ok, error]), 2);
  assert.equal(exitCode([error, fail]), 1);
});
