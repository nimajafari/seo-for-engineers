// locale-routing-checker.js
//
// Verify that locale URLs serve their content directly with a 200
// status and are not locale-adaptive, the foundational rule Chapter
// 11 of SEO for Engineers, Volume 1, establishes for multilingual
// SEO.
//
// Each URL is loaded three times, as an English, a German, and a
// Japanese visitor. Each probe sets both the Accept-Language header
// and the browser locale (navigator.language), so server-side and
// client-side locale detection are both exercised. For each URL the
// script verifies:
//
//   - Every probe gets HTTP 200 with no redirect, server-side or
//     client-side (a redirect of an image or script on the page does
//     not count).
//   - <html lang>, <title>, and <h1> are the same for every probe,
//     so the response is not locale-adaptive.
//   - <html lang> is present and matches the declared locale (from
//     --locale, the "locale" field, or the first path segment).
//   - The page has one rel="canonical", and it points to itself.
//   - The page has a self-referencing hreflang annotation.
//
// Usage:
//   node locale-routing-checker.js --url <url> [--locale <locale>]
//   node locale-routing-checker.js --urls urls.json
//
// Exit codes: 0 no high-severity findings, 1 at least one, 2 usage
// error, or a page that could not be checked and no high findings.
//
// Reference: SEO for Engineers, Volume 1, Chapter 11.

import { readFileSync, realpathSync } from 'node:fs';
import process from 'node:process';
import { pathToFileURL } from 'node:url';

// The three probes: a control, and two visitors from other locales.
export const PROBES = [
  { label: 'en_visitor', locale: 'en-US', acceptLanguage: 'en-US,en;q=0.9' },
  { label: 'de_visitor', locale: 'de-DE', acceptLanguage: 'de-DE,de;q=0.9' },
  { label: 'ja_visitor', locale: 'ja-JP', acceptLanguage: 'ja-JP,ja;q=0.9' },
];

const NAV_TIMEOUT_MS = 30_000;
const NETWORK_IDLE_CAP_MS = 5_000;
const SETTLE_MS = 500;

export class UsageError extends Error {}

export const USAGE =
  'Usage: node locale-routing-checker.js --url <url> [--locale <locale>]\n' +
  '       node locale-routing-checker.js --urls urls.json';

function isHttpUrl(value) {
  try {
    return ['http:', 'https:'].includes(new URL(value).protocol);
  } catch {
    return false;
  }
}

export function parseArgs(tokens) {
  const args = { url: null, locale: null, urlsFile: null };
  const flags = { '--url': 'url', '--locale': 'locale', '--urls': 'urlsFile' };
  for (let i = 0; i < tokens.length; i++) {
    const key = flags[tokens[i]];
    if (!key) throw new UsageError(`unknown argument '${tokens[i]}'`);
    const value = tokens[++i];
    if (value === undefined || value.startsWith('--')) {
      throw new UsageError(`${tokens[i - 1]} needs a value`);
    }
    args[key] = value;
  }
  if (!args.url === !args.urlsFile) throw new UsageError('pass exactly one of --url or --urls');
  if (args.urlsFile && args.locale) throw new UsageError('--locale goes with --url; put "locale" in the --urls file');
  if (args.url && !isHttpUrl(args.url)) throw new UsageError(`--url must be an http(s) URL, got '${args.url}'`);
  return args;
}

// Parse a --urls file: a JSON array of { "url": ..., "locale": ... }.
export function readTargets(text, source = '--urls file') {
  let data;
  try {
    data = JSON.parse(text);
  } catch (err) {
    throw new UsageError(`${source} is not valid JSON: ${err.message}`);
  }
  if (!Array.isArray(data) || data.length === 0) {
    throw new UsageError(`${source} must be a non-empty JSON array of { "url": ..., "locale": ... } objects`);
  }
  return data.map((entry, i) => {
    if (!entry || !isHttpUrl(entry.url)) {
      throw new UsageError(`${source} entry ${i} has no http(s) "url"`);
    }
    if (entry.locale != null && typeof entry.locale !== 'string') {
      throw new UsageError(`${source} entry ${i} has a non-string "locale"`);
    }
    return { url: entry.url, locale: entry.locale || null };
  });
}

export function normalizeUrl(url) {
  try {
    const u = new URL(url);
    u.hash = '';
    return u.toString();
  } catch {
    return url;
  }
}

export function urlsEquivalent(a, b) {
  if (!a || !b) return false;
  return normalizeUrl(a) === normalizeUrl(b);
}

// The locale in the first path segment (/de/..., /en-gb/..., /es-419/...).
export function localeFromUrl(url) {
  try {
    const first = new URL(url).pathname.split('/')[1] || '';
    return /^[a-z]{2}(?:[-_](?:[a-z]{2}|[a-z]{4}|[0-9]{3}))?$/i.test(first) ? first : null;
  } catch {
    return null;
  }
}

// 'de' matches 'de-DE' and the other way round; '_' counts as '-'.
export function langMatches(declared, pageLang) {
  const a = declared.toLowerCase().replace(/_/g, '-');
  const b = pageLang.toLowerCase().replace(/_/g, '-');
  return a === b || a.startsWith(b + '-') || b.startsWith(a + '-');
}

// Turn what the browser saw into findings. `probes` holds one entry per
// probe that loaded: { label, acceptLanguage, status, requestUrl,
// finalUrl, redirectChain, htmlLang, canonicals, hreflangs, title, h1Text }.
// hrefs in canonicals and hreflangs are already absolute.
export function evaluate(target, probes) {
  const findings = [];
  const add = (severity, rule, message) => findings.push({ severity, rule, message });
  if (probes.length === 0) return findings;

  // Check 1, no redirects and HTTP 200 on every probe.
  for (const p of probes) {
    if (p.redirectChain.length > 0) {
      const hops = p.redirectChain.map((h) => `${h.status} -> ${h.to}`).join(', ');
      add('high', 'locale_url_redirects',
        `Locale URL redirected for the ${p.label} (Accept-Language=${p.acceptLanguage}): ` +
        `${p.requestUrl} ${hops}. Locale URLs must serve content directly with 200.`);
    } else if (!urlsEquivalent(p.finalUrl, p.requestUrl)) {
      add('high', 'locale_url_redirects',
        `Locale URL navigated client-side for the ${p.label} (Accept-Language=${p.acceptLanguage}): ` +
        `${p.requestUrl} -> ${p.finalUrl}. Locale URLs must not redirect by visitor locale.`);
    }
    if (p.status !== 200) {
      add('high', 'non_200_status', `Locale URL returned HTTP ${p.status} for the ${p.label}.`);
    }
  }

  // Check 2, the response does not vary by visitor locale.
  const [ref, ...others] = probes;
  for (const p of others) {
    if (p.htmlLang !== ref.htmlLang) {
      add('high', 'locale_adaptive_content',
        `<html lang> was '${ref.htmlLang}' for the ${ref.label} but '${p.htmlLang}' for the ` +
        `${p.label}. The same URL serves different locales by visitor, which breaks crawlability.`);
    }
    if (p.title !== ref.title) {
      add('high', 'title_varies_by_locale',
        `<title> was '${ref.title}' for the ${ref.label} but '${p.title}' for the ${p.label}.`);
    }
    if (p.h1Text !== ref.h1Text) {
      add('medium', 'h1_varies_by_locale', `<h1> differs between the ${ref.label} and the ${p.label}.`);
    }
  }

  // Check 3, <html lang> is present and matches the declared locale.
  const declared = target.locale || localeFromUrl(target.url);
  if (!ref.htmlLang) {
    add('medium', 'missing_html_lang', 'Page has no <html lang> attribute.');
  } else if (declared && !langMatches(declared, ref.htmlLang)) {
    add('medium', 'html_lang_mismatch',
      `URL declares locale '${declared}' but <html lang> is '${ref.htmlLang}'.`);
  }

  // Check 4, one self-referencing canonical.
  const canonicals = [...new Set(ref.canonicals.map(normalizeUrl))];
  if (canonicals.length === 0) {
    add('medium', 'no_canonical', 'Page has no <link rel="canonical">.');
  } else if (canonicals.length > 1) {
    add('high', 'conflicting_canonicals',
      `Page declares ${canonicals.length} different canonicals (${canonicals.join(', ')}); search engines may ignore all of them.`);
  } else if (!urlsEquivalent(canonicals[0], target.url)) {
    add('high', 'canonical_not_self',
      `Canonical does not self-reference. URL is ${target.url}, canonical points to ` +
      `${canonicals[0]}. Locale pages must be self-canonical.`);
  }

  // Check 5, a self-referencing hreflang.
  if (ref.hreflangs.length === 0) {
    add('medium', 'no_hreflang_annotations', 'Page has no hreflang annotations.');
  } else if (!ref.hreflangs.some((h) => urlsEquivalent(h.href, target.url))) {
    add('high', 'no_self_hreflang',
      'Page has hreflang annotations but none point to itself. Self-reference is required.');
  }

  return findings;
}

export function statusLabel(result) {
  if (result.findings.some((f) => f.severity === 'high')) return 'FAIL';
  if (result.error) return 'ERROR';
  return 'OK';
}

export function exitCode(results) {
  const labels = results.map(statusLabel);
  if (labels.includes('FAIL')) return 1;
  if (labels.includes('ERROR')) return 2;
  return 0;
}

function readDom() {
  const h1 = document.querySelector('h1');
  return {
    htmlLang: document.documentElement.getAttribute('lang') || '',
    // .href resolves against <base> and the document URL.
    canonicals: [...document.querySelectorAll('link[rel~="canonical" i][href]')].map((el) => el.href),
    hreflangs: [...document.querySelectorAll('link[rel~="alternate" i][hreflang][href]')].map((el) => ({
      hreflang: el.getAttribute('hreflang') || '',
      href: el.href,
    })),
    title: document.title || '',
    h1Text: h1 ? (h1.textContent || '').trim().slice(0, 200) : '',
  };
}

async function probeOnce(browser, url, probe) {
  const context = await browser.newContext({
    locale: probe.locale,
    extraHTTPHeaders: { 'Accept-Language': probe.acceptLanguage },
  });
  try {
    const page = await context.newPage();
    const response = await page.goto(url, { waitUntil: 'load', timeout: NAV_TIMEOUT_MS });
    await page.waitForLoadState('networkidle', { timeout: NETWORK_IDLE_CAP_MS }).catch(() => {});
    await page.waitForTimeout(SETTLE_MS);

    // Server-side redirects of the document itself, oldest first.
    const redirectChain = [];
    for (let req = response?.request().redirectedFrom(); req; req = req.redirectedFrom()) {
      const res = await req.response();
      redirectChain.unshift({ from: req.url(), status: res?.status() ?? null, to: res?.headers().location ?? null });
    }

    let dom;
    try {
      dom = await page.evaluate(readDom);
    } catch {
      // A client-side redirect can replace the document mid-evaluate.
      await page.waitForLoadState('load').catch(() => {});
      dom = await page.evaluate(readDom);
    }
    return {
      label: probe.label,
      acceptLanguage: probe.acceptLanguage,
      status: response ? response.status() : null,
      requestUrl: url,
      finalUrl: page.url(),
      redirectChain,
      ...dom,
    };
  } finally {
    await context.close();
  }
}

export async function inspectUrl(browser, target, probes = PROBES) {
  const result = { url: target.url, locale: target.locale, error: null, findings: [], probes: [] };
  const failures = [];
  for (const probe of probes) {
    try {
      result.probes.push(await probeOnce(browser, target.url, probe));
    } catch (err) {
      failures.push(`${probe.label}: ${err.message.split('\n')[0]}`);
    }
  }
  if (failures.length) result.error = `probe failed (${failures.join('; ')})`;
  result.findings = evaluate(target, result.probes);
  return result;
}

export async function main(argv = process.argv.slice(2)) {
  let targets;
  try {
    const args = parseArgs(argv);
    if (args.urlsFile) {
      let text;
      try {
        text = readFileSync(args.urlsFile, 'utf-8');
      } catch (err) {
        throw new UsageError(`cannot read --urls file '${args.urlsFile}': ${err.message}`);
      }
      targets = readTargets(text, `--urls file '${args.urlsFile}'`);
    } else {
      targets = [{ url: args.url, locale: args.locale }];
    }
  } catch (err) {
    if (!(err instanceof UsageError)) throw err;
    console.error(`${err.message}\n${USAGE}`);
    return 2;
  }
  targets = targets.map((t) => ({ ...t, url: normalizeUrl(t.url) }));

  const { chromium } = await import('playwright');
  const browser = await chromium.launch();
  const results = [];
  try {
    for (const target of targets) {
      console.error(`Probing ${target.url} (locale=${target.locale || localeFromUrl(target.url) || '?'})...`);
      const result = await inspectUrl(browser, target);
      results.push(result);
      const count = (s) => result.findings.filter((f) => f.severity === s).length;
      console.error(`${statusLabel(result).padEnd(5)} ${target.url}  high=${count('high')} med=${count('medium')}` +
        (result.error ? `  ${result.error}` : ''));
    }
  } finally {
    await browser.close();
  }

  const total = (s) => results.reduce((n, r) => n + r.findings.filter((f) => f.severity === s).length, 0);
  console.log(JSON.stringify({
    urls_checked: results.length,
    results,
    summary: {
      high_severity_total: total('high'),
      medium_severity_total: total('medium'),
      errors: results.filter((r) => r.error).length,
    },
  }, null, 2));
  return exitCode(results);
}

const invokedDirectly =
  process.argv[1] && import.meta.url === pathToFileURL(realpathSync(process.argv[1])).href;
if (invokedDirectly) {
  process.exitCode = await main();
}
