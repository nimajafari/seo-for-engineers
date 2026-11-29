// Tests for ci-validate-structured-data.example.js. Run with: node --test
// The extraction, context, regression, and CLI rules need no install.
// The Ajv schema tests and the jsdom extraction test run once
// `npm install` has added those packages, and are skipped otherwise.

import assert from 'node:assert/strict';
import { readFileSync } from 'node:fs';
import { test } from 'node:test';

import {
  UsageError,
  checkForRegressions,
  contextProblems,
  extractJsonLd,
  flattenSchemas,
  getTypes,
  isSchemaOrgContext,
  makeValidators,
  matchTemplate,
  pageProblems,
  parseArgs,
  resolveUrl,
} from './ci-validate-structured-data.example.js';

async function optional(name) {
  try {
    return await import(name);
  } catch {
    return null;
  }
}

const ajvModule = await optional('ajv');
const formatsModule = await optional('ajv-formats');
const jsdomModule = await optional('jsdom');
const needsAjv = { skip: !(ajvModule && formatsModule) && 'ajv and ajv-formats not installed' };
const needsJsdom = { skip: !jsdomModule && 'jsdom not installed' };

function validators() {
  const ajv = new ajvModule.default({ allErrors: true, strict: false });
  formatsModule.default(ajv);
  return makeValidators((schema) => ajv.compile(schema));
}

const example = (name) =>
  JSON.parse(readFileSync(new URL(`./examples/${name}.example.json`, import.meta.url), 'utf8'));

const OFFER = {
  '@type': 'Offer',
  price: 10,
  priceCurrency: 'USD',
  availability: 'https://schema.org/InStock',
};
const BREADCRUMBS = {
  '@type': 'BreadcrumbList',
  itemListElement: [{ '@type': 'ListItem', position: 1, name: 'Home', item: 'https://e.com/' }],
};

function problems(nodes, path = '/other') {
  return pageProblems(path, { schemas: nodes, parseErrors: [], contextErrors: [] }, validators());
}

// Context ------------------------------------------------------------------

test('Schema.org @context forms', () => {
  for (const ctx of ['https://schema.org', 'http://schema.org/', ['https://schema.org', { x: 1 }], { '@vocab': 'https://schema.org/' }]) {
    assert.equal(isSchemaOrgContext(ctx), true, JSON.stringify(ctx));
  }
  for (const ctx of [undefined, 'https://example.com', { '@vocab': 'https://example.com/' }]) {
    assert.equal(isSchemaOrgContext(ctx), false, JSON.stringify(ctx));
  }
});

test('@context is checked per block, not per @graph node', () => {
  const graph = { '@context': 'https://schema.org', '@graph': [{ '@type': 'Product' }, BREADCRUMBS] };
  assert.deepEqual(contextProblems(graph, 0), []);
  assert.equal(contextProblems({ '@type': 'Product' }, 1).length, 1);
  assert.equal(contextProblems([{ '@context': 'https://schema.org' }, { '@type': 'Product' }], 2).length, 1);
});

// Types, flattening, regressions --------------------------------------------

test('types are normalized and nested graphs flattened', () => {
  assert.deepEqual(getTypes({ '@type': ['https://schema.org/Product', 'schema:Thing'] }), ['Product', 'Thing']);
  assert.deepEqual(flattenSchemas([{ '@graph': [{ '@graph': [BREADCRUMBS] }] }]), [BREADCRUMBS]);
});

test('templates match the path, ignoring query and trailing slash', () => {
  assert.equal(matchTemplate('/products/boot?ref=home'), '/products/:slug');
  assert.equal(matchTemplate('/products/boot/'), '/products/:slug');
  assert.equal(matchTemplate('/blog/post#top'), '/blog/:slug');
  assert.equal(matchTemplate('/?utm=x'), '/');
  assert.equal(matchTemplate('/products/boot/reviews'), null);
});

test('regression baseline sees types given as arrays', () => {
  const nodes = [{ '@type': ['Product', 'Thing'] }, BREADCRUMBS];
  assert.equal(checkForRegressions('/products/boot', nodes), null);
  assert.deepEqual(checkForRegressions('/products/boot', [BREADCRUMBS]), {
    template: '/products/:slug',
    missing: ['Product'],
  });
});

// CLI ----------------------------------------------------------------------

test('parseArgs', () => {
  assert.deepEqual(parseArgs(['--base-url', 'https://staging.e.com', '--url', '/', '--url', '/p']), {
    baseUrl: 'https://staging.e.com',
    urls: ['/', '/p'],
  });
  for (const argv of [[], ['--url'], ['--url', '--base-url'], ['--base-url', 'staging', '--url', '/'], ['/p']]) {
    assert.throws(() => parseArgs(argv), UsageError, argv.join(' '));
  }
});

test('resolveUrl keeps a path prefix on the base URL', () => {
  assert.equal(resolveUrl('http://localhost:3000/', '/p'), 'http://localhost:3000/p');
  assert.equal(resolveUrl('https://e.com/shop', 'products/a'), 'https://e.com/shop/products/a');
  assert.equal(resolveUrl('https://e.com', 'https://other.com/x'), 'https://other.com/x');
});

// Ajv schemas ----------------------------------------------------------------

test('reference examples validate', needsAjv, () => {
  assert.deepEqual(problems([example('product'), example('breadcrumb-list')]), []);
});

test('offers may be an array, an AggregateOffer, or use priceSpecification', needsAjv, () => {
  const shapes = [
    [OFFER, { ...OFFER, price: '12.50' }],
    { '@type': 'AggregateOffer', lowPrice: 5, highPrice: 9, priceCurrency: 'USD' },
    { '@type': 'Offer', availability: 'InStock', priceSpecification: { price: 10, priceCurrency: 'EUR' } },
  ];
  for (const offers of shapes) {
    assert.deepEqual(problems([{ '@type': 'Product', name: 'Boot', offers }]), [], JSON.stringify(offers));
  }
});

test('offer requirements still fail closed', needsAjv, () => {
  const bad = [
    { ...OFFER, price: undefined },
    { ...OFFER, priceCurrency: 'usd' },
    { ...OFFER, availability: 'https://schema.org/Available' },
    { '@type': 'AggregateOffer', highPrice: 9, priceCurrency: 'USD' },
    [],
  ];
  for (const offers of bad) {
    assert.notDeepEqual(problems([{ '@type': 'Product', name: 'Boot', offers }]), [], JSON.stringify(offers));
  }
});

test('aggregateRating accepts ratingCount and string numbers', needsAjv, () => {
  const product = (aggregateRating) => ({ '@type': 'Product', name: 'Boot', offers: OFFER, aggregateRating });
  assert.deepEqual(problems([product({ '@type': 'AggregateRating', ratingValue: '4.6', ratingCount: 12 })]), []);
  assert.deepEqual(problems([product({ ratingValue: 8.5, reviewCount: '3', bestRating: 10 })]), []);
  assert.notDeepEqual(problems([product({ ratingValue: 4.5 })]), []);
});

test('breadcrumb items may carry the name on an item object', needsAjv, () => {
  const list = (item) => ({ '@type': 'BreadcrumbList', itemListElement: [{ '@type': 'ListItem', position: 1, ...item }] });
  assert.deepEqual(problems([list({ item: { '@id': 'https://e.com/', name: 'Home' } })]), []);
  assert.notDeepEqual(problems([list({ item: 'https://e.com/' })]), []);
  assert.notDeepEqual(problems([list({ name: 'Home', position: '1' })]), []);
});

test('a type-array node is validated', needsAjv, () => {
  const [line] = problems([{ '@type': ['Product', 'Thing'], name: 'Boot' }]);
  assert.match(line, /^Product: .*offers/);
});

test('every problem on a page is reported', needsAjv, () => {
  const lines = problems([{ '@type': 'Product', name: 'Boot', offers: { ...OFFER, priceCurrency: 'usd' } }], '/products/boot');
  assert.ok(lines.some((l) => l.startsWith('Product:')));
  assert.ok(lines.some((l) => l.startsWith('regression')));
});

// Extraction -----------------------------------------------------------------

test('extractJsonLd reads every block and reports each kind of problem', needsJsdom, () => {
  const graph = JSON.stringify({ '@context': 'https://schema.org', '@graph': [{ '@type': 'Product' }, BREADCRUMBS] });
  const html = `<html><head>
    <script type="application/LD+JSON">${graph}</script>
    <script type="application/ld+json">{"@type": "WebSite"}</script>
    <script type="application/ld+json">{oops</script>
    <script type="application/json">{"@type": "Ignored"}</script>
  </head></html>`;
  const out = extractJsonLd(html, jsdomModule.JSDOM);
  assert.deepEqual(out.schemas.flatMap(getTypes), ['Product', 'BreadcrumbList', 'WebSite']);
  assert.equal(out.parseErrors.length, 1);
  assert.deepEqual(out.contextErrors, ['block #1: missing or non-Schema.org @context']);
});
