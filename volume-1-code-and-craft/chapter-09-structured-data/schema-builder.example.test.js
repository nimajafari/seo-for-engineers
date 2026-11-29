// Tests for schema-builder.example.ts. Run with: node --test
// Node 22.18 and later strip the TypeScript types on import, so no
// compiler or npm install is needed.

import assert from 'node:assert/strict';
import { test } from 'node:test';

import {
  BreadcrumbSchemaBuilder,
  ProductSchemaBuilder,
  escapeJsonLd,
  serializeJsonLd,
} from './schema-builder.example.ts';

const PRODUCT = {
  name: 'Tom & Jerry <Deluxe> Boot',
  sku: 'TB-1',
  description: 'Waterproof </script><script>alert(1)</script>',
  images: [{ url: 'https://e.com/a.png' }, {}],
  canonicalUrl: 'https://e.com/p/tb-1',
  currency: 'USD',
  price: 149.99,
  availability: 'in_stock',
  reviewCount: 3,
  averageRating: 4.66,
};

function quietly(fn) {
  const warn = console.warn;
  const warnings = [];
  console.warn = (msg) => warnings.push(msg);
  try {
    return { value: fn(), warnings };
  } finally {
    console.warn = warn;
  }
}

test('serialized output round-trips to the original text', () => {
  const schema = new ProductSchemaBuilder().build(PRODUCT);
  const parsed = JSON.parse(serializeJsonLd(schema));
  assert.equal(parsed.name, PRODUCT.name);
  assert.equal(parsed.description, PRODUCT.description);
});

test('serialized output cannot close the script tag', () => {
  const text = serializeJsonLd(new ProductSchemaBuilder().build(PRODUCT));
  assert.doesNotMatch(text, /[<>&]/);
  assert.match(text, /\\u003c\/script\\u003e/);
});

test('escapeJsonLd also escapes line and paragraph separators', () => {
  assert.equal(escapeJsonLd('"a\u2028b\u2029"'), '"a\\u2028b\\u2029"');
  assert.equal(JSON.parse(escapeJsonLd(JSON.stringify('a\u2028b'))), 'a\u2028b');
});

test('builder maps fields and filters empty images', () => {
  const schema = new ProductSchemaBuilder().build(PRODUCT);
  assert.deepEqual(schema.image, ['https://e.com/a.png']);
  assert.equal(schema.offers.availability, 'https://schema.org/InStock');
  assert.deepEqual(schema.aggregateRating, { '@type': 'AggregateRating', ratingValue: 4.7, reviewCount: 3 });
});

test('description is optional', () => {
  const { description, ...rest } = PRODUCT;
  assert.equal('description' in new ProductSchemaBuilder().build(rest), false);
});

test('discontinued maps to Discontinued', () => {
  const schema = new ProductSchemaBuilder().build({ ...PRODUCT, availability: 'discontinued' });
  assert.equal(schema.offers.availability, 'https://schema.org/Discontinued');
});

test('incomplete products produce no schema', () => {
  const builder = new ProductSchemaBuilder();
  for (const change of [
    { name: '' },
    { price: Number.NaN },
    { price: undefined },
    { images: [{}] },
    { availability: 'in-stock' },
    { availability: 'toString' },
  ]) {
    const { value, warnings } = quietly(() => builder.build({ ...PRODUCT, ...change }));
    assert.equal(value, null, JSON.stringify(change));
    assert.equal(warnings.length, 1);
  }
});

test('breadcrumb labels round-trip through serialization', () => {
  const schema = new BreadcrumbSchemaBuilder().build([
    { label: 'Home', url: 'https://e.com/' },
    { label: 'Boots & <Shoes>', url: 'https://e.com/boots' },
  ]);
  const parsed = JSON.parse(serializeJsonLd(schema));
  assert.deepEqual(
    parsed.itemListElement.map((i) => [i.position, i.name]),
    [[1, 'Home'], [2, 'Boots & <Shoes>']],
  );
  assert.equal(new BreadcrumbSchemaBuilder().build([]), null);
});
