// Tests for generate-hreflang-variants.example.ts. Run with: node --test
// Node strips the TypeScript types itself (Node 22.18+), so no
// compiler or npm install is needed.

import assert from 'node:assert/strict';
import { test } from 'node:test';

import {
  BASE_URL,
  SUPPORTED_LOCALES,
  generateHreflangVariants,
  isSupportedLocale,
} from './generate-hreflang-variants.example.ts';

const urls = (variants) => Object.fromEntries(variants.map((v) => [v.locale, v.url]));

test('one variant per supported locale, same slug', () => {
  const variants = urls(generateHreflangVariants('/de/product/widget', 'de'));
  assert.deepEqual(Object.keys(variants), [...SUPPORTED_LOCALES]);
  assert.equal(variants.en, `${BASE_URL}/en/product/widget`);
  assert.equal(variants['en-gb'], `${BASE_URL}/en-gb/product/widget`);
});

test("the current locale's variant is the page's own URL, trailing slash included", () => {
  assert.equal(urls(generateHreflangVariants('/de/product/widget/', 'de')).de, `${BASE_URL}/de/product/widget/`);
  assert.equal(urls(generateHreflangVariants('/de/product/widget', 'de')).de, `${BASE_URL}/de/product/widget`);
});

test('locale home pages', () => {
  assert.equal(urls(generateHreflangVariants('/de', 'de')).fr, `${BASE_URL}/fr`);
  assert.equal(urls(generateHreflangVariants('/de/', 'de')).fr, `${BASE_URL}/fr/`);
});

test('en does not strip the prefix of en-gb', () => {
  assert.equal(urls(generateHreflangVariants('/en-gb/a', 'en-gb')).en, `${BASE_URL}/en/a`);
  assert.throws(() => generateHreflangVariants('/en-gb/a', 'en'), /does not start with the locale segment "\/en"/);
});

test('a path that does not start with the locale throws instead of nesting locales', () => {
  assert.throws(() => generateHreflangVariants('/fr/a', 'de'));
  assert.throws(() => generateHreflangVariants('/denmark', 'de'));
});

test('availableLocales limits the set', () => {
  assert.deepEqual(Object.keys(urls(generateHreflangVariants('/de/a', 'de', ['de', 'fr']))), ['de', 'fr']);
});

test('isSupportedLocale', () => {
  assert.ok(isSupportedLocale('en-gb'));
  assert.ok(!isSupportedLocale('xx'));
  assert.ok(!isSupportedLocale('EN'));
});
