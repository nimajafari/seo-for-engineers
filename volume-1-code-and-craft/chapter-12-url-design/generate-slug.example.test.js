// Tests for generate-slug.example.ts. Run with: node --test
// Node strips the TypeScript types itself (Node 22.18+), so no
// compiler or npm install is needed.

import assert from 'node:assert/strict';
import { test } from 'node:test';

import { FALLBACK_SLUG, generateSlug, isSlugReserved } from './generate-slug.example.ts';

test('basic slugs', async () => {
  assert.equal(await generateSlug('Hello, World!'), 'hello-world');
  assert.equal(await generateSlug('  --Zürich café--  '), 'zurich-cafe');
  assert.equal(await generateSlug('Ångström Ñandú'), 'angstrom-nandu');
});

test('Latin letters that NFKD does not decompose are folded, not dropped', async () => {
  const titles = ['Straße', 'Łódź', 'Ærø', 'Đà Nẵng', 'Þingvellir', 'Œuvre'];
  const got = await Promise.all(titles.map((t) => generateSlug(t)));
  assert.deepEqual(got, ['strasse', 'lodz', 'aero', 'da-nang', 'thingvellir', 'oeuvre']);
});

test('empty and non-Latin input falls back', async () => {
  for (const title of ['', '   ', '!!!', '東京']) {
    assert.equal(await generateSlug(title), FALLBACK_SLUG, JSON.stringify(title));
  }
});

test('truncation stops at a word boundary', async () => {
  assert.equal(await generateSlug('introduction to python programming', { maxLength: 24 }), 'introduction-to-python');
  assert.equal(await generateSlug('abcdefghij', { maxLength: 4 }), 'abcd');
});

test('reserved words and collisions share one counter', async () => {
  assert.equal(await generateSlug('Admin'), 'admin-2');
  const taken = new Set(['api-2', 'api-3']);
  assert.equal(await generateSlug('API', { existsFn: async (s) => taken.has(s) }), 'api-4');
  assert.ok(isSlugReserved('login'));
});

test('a collision suffix never doubles the hyphen', async () => {
  const taken = new Set(['abcde-fg']);
  assert.equal(await generateSlug('abcde fg', { maxLength: 8, existsFn: async (s) => taken.has(s) }), 'abcde-2');
});

test('matches the Python reference for shared cases', async () => {
  // Same expectations as tests/test_slugs.py (unidecode-free cases).
  const cases = { 'Hello World': 'hello-world', 'Zürich': 'zurich', admin: 'admin-2', '': 'untitled' };
  for (const [title, slug] of Object.entries(cases)) {
    assert.equal(await generateSlug(title), slug, title);
  }
});
