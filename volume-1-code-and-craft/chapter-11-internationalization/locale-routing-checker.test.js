// Tests for locale-routing-checker.js. Run with: node --test
// The rules are pure functions over what the browser read from each
// probe, so no browser (and no npm install) is needed.

import assert from 'node:assert/strict';
import { test } from 'node:test';

import {
  UsageError,
  evaluate,
  exitCode,
  langMatches,
  localeFromUrl,
  parseArgs,
  readTargets,
  statusLabel,
  urlsEquivalent,
} from './locale-routing-checker.js';

const URL_DE = 'https://shop.example/de/produkt';
const LABELS = ['en_visitor', 'de_visitor', 'ja_visitor'];

const probe = (label, extra = {}) => ({
  label,
  acceptLanguage: label.slice(0, 2),
  status: 200,
  requestUrl: URL_DE,
  finalUrl: URL_DE,
  redirectChain: [],
  htmlLang: 'de',
  canonicals: [URL_DE],
  hreflangs: [{ hreflang: 'de', href: URL_DE }, { hreflang: 'en', href: 'https://shop.example/en/product' }],
  title: 'Produkt',
  h1Text: 'Produkt',
  ...extra,
});
const probes = (overrides = {}) => LABELS.map((l) => probe(l, overrides[l]));
const rules = (findings) => findings.map((f) => `${f.severity}:${f.rule}`);
const target = { url: URL_DE, locale: 'de' };

test('a clean locale page has no findings', () => {
  assert.deepEqual(evaluate(target, probes()), []);
});

// Redirects -----------------------------------------------------------------

test('a server-side redirect for one visitor is reported for that visitor', () => {
  const found = evaluate(target, probes({
    en_visitor: { redirectChain: [{ from: URL_DE, status: 302, to: '/en/product' }], finalUrl: 'https://shop.example/en/product' },
  }));
  const redirects = found.filter((f) => f.rule === 'locale_url_redirects');
  assert.equal(redirects.length, 1);
  assert.match(redirects[0].message, /en_visitor.*302 -> \/en\/product/);
});

test('a client-side navigation away from the URL is a redirect', () => {
  const found = evaluate(target, probes({ ja_visitor: { finalUrl: 'https://shop.example/ja/' } }));
  assert.ok(rules(found).includes('high:locale_url_redirects'));
  assert.match(found[0].message, /client-side for the ja_visitor/);
});

test('a fragment added by the page is not a redirect', () => {
  assert.deepEqual(evaluate(target, probes({ de_visitor: { finalUrl: `${URL_DE}#reviews` } })), []);
});

test('non-200 status', () => {
  assert.deepEqual(rules(evaluate(target, probes({ en_visitor: { status: 500 } }))), ['high:non_200_status']);
});

// Locale-adaptive content ------------------------------------------------------

test('lang, title, and h1 that vary by visitor', () => {
  const found = evaluate(target, probes({ ja_visitor: { htmlLang: 'ja', title: '製品', h1Text: '製品' } }));
  assert.deepEqual(rules(found), ['high:locale_adaptive_content', 'high:title_varies_by_locale', 'medium:h1_varies_by_locale']);
});

test('a page that loses its lang for one visitor is adaptive', () => {
  assert.ok(rules(evaluate(target, probes({ ja_visitor: { htmlLang: '' } }))).includes('high:locale_adaptive_content'));
});

// <html lang> -----------------------------------------------------------------

test('missing <html lang> is reported', () => {
  const found = evaluate(target, probes(Object.fromEntries(LABELS.map((l) => [l, { htmlLang: '' }]))));
  assert.deepEqual(rules(found), ['medium:missing_html_lang']);
});

test('the declared locale falls back to the first path segment', () => {
  const found = evaluate({ url: URL_DE, locale: null }, probes(Object.fromEntries(LABELS.map((l) => [l, { htmlLang: 'fr' }]))));
  assert.deepEqual(rules(found), ['medium:html_lang_mismatch']);
});

test('langMatches and localeFromUrl', () => {
  assert.ok(langMatches('de', 'de-DE'));
  assert.ok(langMatches('en-gb', 'en'));
  assert.ok(langMatches('pt_BR', 'pt-br'));
  assert.ok(!langMatches('en', 'eng'));
  assert.equal(localeFromUrl('https://e.com/en-gb/x'), 'en-gb');
  assert.equal(localeFromUrl('https://e.com/es-419/'), 'es-419');
  assert.equal(localeFromUrl('https://e.com/products/x'), null);
  assert.equal(localeFromUrl('https://e.com/'), null);
});

// Canonical and hreflang ---------------------------------------------------------

test('canonical missing, elsewhere, or conflicting', () => {
  const all = (extra) => Object.fromEntries(LABELS.map((l) => [l, extra]));
  assert.deepEqual(rules(evaluate(target, probes(all({ canonicals: [] })))), ['medium:no_canonical']);
  assert.deepEqual(rules(evaluate(target, probes(all({ canonicals: ['https://shop.example/en/product'] })))), ['high:canonical_not_self']);
  assert.deepEqual(rules(evaluate(target, probes(all({ canonicals: [URL_DE, `${URL_DE}?x=1`] })))), ['high:conflicting_canonicals']);
  assert.deepEqual(evaluate(target, probes(all({ canonicals: [URL_DE, `${URL_DE}#a`] }))), []);
});

test('hreflang missing or without a self-reference', () => {
  const all = (extra) => Object.fromEntries(LABELS.map((l) => [l, extra]));
  assert.deepEqual(rules(evaluate(target, probes(all({ hreflangs: [] })))), ['medium:no_hreflang_annotations']);
  const others = [{ hreflang: 'en', href: 'https://shop.example/en/product' }];
  assert.deepEqual(rules(evaluate(target, probes(all({ hreflangs: others })))), ['high:no_self_hreflang']);
});

test('no probes loaded means no findings (the caller records the error)', () => {
  assert.deepEqual(evaluate(target, []), []);
});

test('urlsEquivalent ignores the fragment only', () => {
  assert.ok(urlsEquivalent('https://e.com/a#x', 'https://e.com/a'));
  assert.ok(!urlsEquivalent('https://e.com/a/', 'https://e.com/a'));
  assert.ok(!urlsEquivalent(null, 'https://e.com/a'));
});

// CLI ------------------------------------------------------------------------------

test('parseArgs', () => {
  assert.deepEqual(parseArgs(['--url', URL_DE, '--locale', 'de']), { url: URL_DE, locale: 'de', urlsFile: null });
  assert.deepEqual(parseArgs(['--urls', 'u.json']), { url: null, locale: null, urlsFile: 'u.json' });
  for (const argv of [
    [],
    ['--url'],
    ['--url', '--locale', 'de'],
    ['--url', 'e.com/de'],
    ['--url', URL_DE, '--urls', 'u.json'],
    ['--urls', 'u.json', '--locale', 'de'],
    ['--url', URL_DE, '--bogus'],
  ]) {
    assert.throws(() => parseArgs(argv), UsageError, argv.join(' '));
  }
});

test('readTargets validates every entry', () => {
  assert.deepEqual(readTargets(`[{"url":"${URL_DE}","locale":"de"},{"url":"${URL_DE}"}]`), [
    { url: URL_DE, locale: 'de' },
    { url: URL_DE, locale: null },
  ]);
  for (const text of ['not json', '{}', '[]', '[{"locale":"de"}]', '[{"url":"ftp://x"}]', `[{"url":"${URL_DE}","locale":5}]`]) {
    assert.throws(() => readTargets(text), UsageError, text);
  }
});

test('exit codes: high findings win, then probe errors', () => {
  const ok = { findings: [{ severity: 'medium' }], error: null };
  const fail = { findings: [{ severity: 'high' }], error: null };
  const error = { findings: [], error: 'probe failed (en_visitor: timeout)' };
  assert.deepEqual([ok, fail, error].map(statusLabel), ['OK', 'FAIL', 'ERROR']);
  assert.equal(exitCode([ok]), 0);
  assert.equal(exitCode([ok, error]), 2);
  assert.equal(exitCode([error, fail]), 1);
});
