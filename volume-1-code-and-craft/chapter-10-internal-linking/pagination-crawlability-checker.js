// pagination-crawlability-checker.js
//
// Walk a paginated URL series and verify the conditions Chapter 10
// of SEO for Engineers, Volume 1, establishes as required for
// Google-friendly pagination.
//
// For each page in the series the script verifies:
//
//   - The page returns HTTP 200 without redirecting.
//   - The page has a self-referencing canonical, not a canonical
//     pointing to page 1.
//   - At least one crawlable <a href> pagination link exists.
//   - The pagination links use real anchor elements with href, not
//     buttons, javascript: URLs, or other JavaScript-driven navigation.
//   - Neither the URL nor the pagination links rely on a fragment
//     identifier (#page=2) for the page parameter.
//   - Optionally, that the page links back to page 1.
//
// What counts as a pagination link: an anchor inside a pagination
// container (class or aria-label containing "pagination" or "pager",
// or a <nav> whose aria-label mentions pages), an anchor with rel
// next or prev, an anchor whose aria-label or text names a page
// ("Next", "Next »", "Previous", "Page 2", "›"), or a short numeric
// link ("2"). "Go to homepage" is not one.
//
// The next page is the rel="next" link, else a link labelled "next",
// else the numbered link one past the current page (the
// aria-current="page" link, or the page=N query parameter), so a
// series with only numbered links is still walked. A next link that
// leads back to an earlier page is reported as a loop.
//
// Usage:
//   node pagination-crawlability-checker.js https://example.com/category/keyboards
//   node pagination-crawlability-checker.js <url> --max-pages 25
//   node pagination-crawlability-checker.js <url> --require-page-one-link
//
// Exit codes: 0 no high-severity findings, 1 at least one
// high-severity finding, 2 usage error or a page that could not be
// loaded (navigation error or timeout) and no high-severity findings
// elsewhere.
//
// Reference: SEO for Engineers, Volume 1, Chapter 10.

import { realpathSync } from 'node:fs';
import process from 'node:process';
import { pathToFileURL } from 'node:url';

export const DEFAULT_MAX_PAGES = 50;
const NAVIGATION_TIMEOUT_MS = 30_000;
// networkidle never arrives on pages with analytics beacons, so the
// wait for it is capped, then a short settle covers late rendering.
const NETWORK_IDLE_CAP_MS = 5_000;
const SETTLE_MS = 500;

// Containers whose links are pagination links.
export const PAGINATION_CONTAINER_SELECTOR = [
  '[class*="pagination" i]',
  '[class*="pager" i]',
  '[aria-label*="pagination" i]',
  'nav[aria-label*="page" i]',
].join(', ');

export class UsageError extends Error {}

export function parseArgs(tokens) {
  const args = { startUrl: null, maxPages: DEFAULT_MAX_PAGES, requirePageOneLink: false };
  for (let i = 0; i < tokens.length; i++) {
    const t = tokens[i];
    if (t === '--max-pages') {
      const value = tokens[++i];
      if (value === undefined || !/^[1-9]\d*$/.test(value)) {
        throw new UsageError('--max-pages needs a whole number of 1 or more');
      }
      args.maxPages = Number(value);
    } else if (t === '--require-page-one-link') {
      args.requirePageOneLink = true;
    } else if (t.startsWith('--')) {
      throw new UsageError(`unknown option ${t}`);
    } else if (args.startUrl) {
      throw new UsageError(`more than one start URL (${args.startUrl}, ${t})`);
    } else {
      args.startUrl = t;
    }
  }
  if (!args.startUrl) throw new UsageError('no start URL given');
  if (!/^https?:\/\//i.test(args.startUrl)) {
    throw new UsageError(`not an absolute http(s) URL: ${args.startUrl}`);
  }
  return args;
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
  return normalizeUrl(a) === normalizeUrl(b);
}

function resolve(href, base) {
  try {
    return new URL(href, base).toString();
  } catch {
    return null;
  }
}

function relTokens(rel) {
  return String(rel ?? '').toLowerCase().split(/\s+/).filter(Boolean);
}

// "Older posts" moves forward through a blog's pages; "Newer" moves back.
const NEXT_WORDS = /^(?:next(?:\s+page)?|older)\b|\bnext(?:\s+page)?$/i;
const PAGE_WORDS = /^(?:next|prev|previous|first|last|newer|older)\b|\b(?:next|previous)(?:\s+page)?$|^page\s+\d+$/i;
const NEXT_ARROWS = /^[›»→]+$/;
const ARROWS = /^[‹«←›»→]+$/;

// The page number an anchor names: "2" or "Page 2".
export function linkPageNumber(anchor) {
  const m = String(anchor.text ?? '').trim().match(/^(?:page\s*)?(\d{1,5})$/i);
  return m ? Number(m[1]) : null;
}

// The current page number: the aria-current link, else ?page=N or
// /page/N in the URL, else 1.
export function currentPageNumber(anchors, url) {
  const current = anchors.find((a) => a.current && a.current !== 'false' && linkPageNumber(a));
  if (current) return linkPageNumber(current);
  try {
    const u = new URL(url);
    const param = u.searchParams.get('page') ?? u.searchParams.get('p');
    if (param && /^\d+$/.test(param)) return Number(param);
    const m = u.pathname.match(/\/page\/(\d+)\/?$/);
    if (m) return Number(m[1]);
  } catch {
    // fall through
  }
  return 1;
}

export function isPaginationLike(anchor) {
  const text = String(anchor.text ?? '').trim();
  const label = String(anchor.label ?? '').trim();
  if (anchor.inContainer) return true;
  if (relTokens(anchor.rel).some((r) => r === 'next' || r === 'prev')) return true;
  if (PAGE_WORDS.test(label) || /\bpage\s+\d+\b|\bgo to page\b/i.test(label)) return true;
  if (PAGE_WORDS.test(text) || ARROWS.test(text)) return true;
  return /^\d{1,4}$/.test(text);
}

function isNextLike(anchor) {
  const text = String(anchor.text ?? '').trim();
  const label = String(anchor.label ?? '').trim();
  return NEXT_WORDS.test(label) || NEXT_WORDS.test(text) || NEXT_ARROWS.test(text);
}

// Sorts one raw href into crawlable, fragment-only, or script links.
export function hrefKind(href) {
  const h = String(href ?? '').trim();
  if (!h) return 'none';
  if (/^javascript:/i.test(h)) return 'script';
  if (h.startsWith('#')) return 'fragment';
  return 'crawlable';
}

// Turns the anchors read from one page into its pagination links and
// next page. Pure, so the rules are testable without a browser.
//   anchors: [{ href, text, label, rel, inContainer, current }]
export function classifyAnchors(anchors, pageUrl) {
  const pagination = anchors.filter(isPaginationLike);
  const crawlable = [];
  const fragment = [];
  const script = [];
  for (const a of pagination) {
    const kind = hrefKind(a.href);
    if (kind === 'crawlable') {
      const url = resolve(a.href, pageUrl);
      if (url && /^https?:/i.test(url)) crawlable.push({ ...a, url });
    } else if (kind === 'fragment') {
      fragment.push(a);
    } else if (kind === 'script') {
      script.push(a);
    }
  }

  let next =
    crawlable.find((a) => relTokens(a.rel).includes('next')) ??
    crawlable.find(isNextLike) ??
    null;
  if (!next) {
    const wanted = currentPageNumber(anchors, pageUrl) + 1;
    next = crawlable.find((a) => linkPageNumber(a) === wanted) ?? null;
  }
  return {
    links: crawlable.map((a) => a.url),
    fragmentLinks: fragment.map((a) => a.href),
    scriptLinks: script.map((a) => a.href),
    nextUrl: next && !urlsEquivalent(next.url, pageUrl) ? normalizeUrl(next.url) : null,
  };
}

// Findings for one page. Pure.
//   page: { url, finalUrl, status, canonical, anchors, jsOnlyContainer }
export function evaluatePage(page, pageOneUrl) {
  const findings = [];
  const add = (severity, rule, message) => findings.push({ severity, rule, message });
  const result = { findings, links: [], nextUrl: null, pageOneLinked: false };

  if (page.url.includes('#')) {
    add('high', 'fragment_in_url',
      'URL uses a fragment identifier (#). Google ignores everything after # in URLs, so this page parameter is not crawlable.');
  }
  if (!page.status || page.status >= 400) {
    add('high', 'non_200_status', `Page returned HTTP ${page.status}.`);
    return result;
  }

  const finalUrl = page.finalUrl ?? page.url;
  if (!urlsEquivalent(finalUrl, page.url)) {
    add('medium', 'redirected',
      `Page redirects to ${finalUrl}. Pagination links should point at the final URL.`);
  }

  // Canonical check, against the URL the page was served from.
  if (!page.canonical) {
    add('medium', 'no_canonical', 'Page has no <link rel="canonical">.');
  } else {
    const canonicalAbs = resolve(page.canonical, finalUrl) ?? page.canonical;
    if (urlsEquivalent(canonicalAbs, pageOneUrl) && !urlsEquivalent(finalUrl, pageOneUrl)) {
      add('high', 'canonical_points_to_page_one',
        'Canonical points to page 1. This is the most common pagination error, it prevents ' +
          'Google from crawling the links on deeper paginated pages and effectively orphans ' +
          'the content they link to.');
    } else if (!urlsEquivalent(canonicalAbs, finalUrl)) {
      add('medium', 'canonical_not_self',
        `Canonical points to a URL other than this page (${canonicalAbs}). Paginated pages should be self-canonical.`);
    }
  }

  const classified = classifyAnchors(page.anchors, finalUrl);
  result.links = classified.links;
  result.nextUrl = classified.nextUrl;
  result.pageOneLinked = classified.links.some((u) => urlsEquivalent(u, pageOneUrl));

  if (classified.fragmentLinks.length) {
    add('high', 'fragment_pagination',
      `Pagination links use fragment identifiers (${classified.fragmentLinks.slice(0, 3).join(', ')}). ` +
        'Google ignores everything after #, so these pages cannot be crawled.');
  }
  if (classified.links.length === 0) {
    if (classified.scriptLinks.length || page.jsOnlyContainer) {
      add('high', 'js_only_pagination',
        'Pagination uses buttons, javascript: links, or other JavaScript-driven elements with no ' +
          'crawlable <a href> links. Google cannot follow these.');
    } else if (!classified.fragmentLinks.length) {
      add('high', 'no_pagination_links', 'No crawlable pagination <a href> links found on this page.');
    }
  }
  return result;
}

export function highCount(page) {
  return page.findings.filter((f) => f.severity === 'high').length;
}

export function statusLabel(page) {
  if (page.error) return 'ERROR';
  return highCount(page) ? 'FAIL' : 'OK';
}

export function exitCode(pages) {
  const labels = pages.map(statusLabel);
  if (labels.includes('FAIL')) return 1;
  if (labels.includes('ERROR')) return 2;
  return 0;
}

// Runs in the page.
function readPage(containerSelector) {
  const text = (el) => (el.innerText || el.textContent || '').replace(/\s+/g, ' ').trim();
  const canonical = document.querySelector('head link[rel~="canonical" i]');
  const anchors = Array.from(document.querySelectorAll('a')).map((a) => ({
    href: a.getAttribute('href'),
    text: text(a),
    label: a.getAttribute('aria-label') || '',
    rel: a.getAttribute('rel') || '',
    current: a.getAttribute('aria-current'),
    inContainer: !!a.closest(containerSelector),
  }));
  let jsOnlyContainer = false;
  for (const box of document.querySelectorAll(containerSelector)) {
    const controls = box.querySelectorAll('button, [role="link"], [onclick]');
    if (controls.length && !box.querySelector('a[href]')) jsOnlyContainer = true;
  }
  return { canonical: canonical ? canonical.getAttribute('href') : null, anchors, jsOnlyContainer };
}

async function inspectPage(url, browser, pageOneUrl) {
  const context = await browser.newContext();
  const tab = await context.newPage();
  let observed = { url, status: null, finalUrl: url, canonical: null, anchors: [], jsOnlyContainer: false };
  let error = null;
  try {
    const response = await tab.goto(url, { waitUntil: 'load', timeout: NAVIGATION_TIMEOUT_MS });
    observed.status = response ? response.status() : null;
    observed.finalUrl = tab.url();
    if (observed.status && observed.status < 400) {
      await tab.waitForLoadState('networkidle', { timeout: NETWORK_IDLE_CAP_MS }).catch(() => {});
      await tab.waitForTimeout(SETTLE_MS);
      observed = { ...observed, ...(await tab.evaluate(readPage, PAGINATION_CONTAINER_SELECTOR)) };
    }
  } catch (err) {
    error = `page load failed: ${err.message.split('\n')[0]}`;
  } finally {
    await context.close();
  }

  if (error) {
    return { url, status: null, error, findings: [], canonical: null, paginationLinkCount: 0, nextLink: null, pageOneLinked: false };
  }
  const evaluated = evaluatePage(observed, pageOneUrl);
  return {
    url,
    final_url: observed.finalUrl,
    status: observed.status,
    error: null,
    findings: evaluated.findings,
    canonical: observed.canonical,
    paginationLinkCount: evaluated.links.length,
    nextLink: evaluated.nextUrl,
    pageOneLinked: evaluated.pageOneLinked,
  };
}

// Walks the series. `inspect(url)` returns one page's result; it is a
// parameter so the walk is testable without a browser.
export async function walk(startUrl, { maxPages, requirePageOneLink }, inspect, log = () => {}) {
  const pages = [];
  const seen = new Set();
  let truncated = false;
  let currentUrl = startUrl;
  while (currentUrl) {
    if (pages.length >= maxPages) {
      truncated = true;
      break;
    }
    seen.add(normalizeUrl(currentUrl));
    const result = await inspect(currentUrl);
    pages.push(result);

    if (requirePageOneLink && !result.error && !urlsEquivalent(currentUrl, startUrl) && !result.pageOneLinked) {
      result.findings.push({
        severity: 'medium',
        rule: 'no_page_one_backlink',
        message:
          "Page does not link back to page 1. Google's documentation suggests this as a hint " +
          'that page 1 is the canonical landing page.',
      });
    }

    const next = result.nextLink;
    if (next && seen.has(normalizeUrl(next))) {
      result.findings.push({
        severity: 'high',
        rule: 'pagination_loop',
        message: `The next-page link points back to ${next}, an earlier page, so the rest of the series is never reached.`,
      });
      log(result);
      break;
    }
    log(result);
    currentUrl = next;
  }
  return { pages, truncated };
}

async function main() {
  let args;
  try {
    args = parseArgs(process.argv.slice(2));
  } catch (err) {
    if (!(err instanceof UsageError)) throw err;
    console.error(`pagination-crawlability-checker: ${err.message}`);
    console.error(
      'Usage: node pagination-crawlability-checker.js <start-url> [--max-pages 25] [--require-page-one-link]'
    );
    return 2;
  }

  // The start URL is inspected as given, so a #page=2 in it is reported.
  const startUrl = args.startUrl;
  const { chromium } = await import('playwright');
  let browser;
  try {
    browser = await chromium.launch();
  } catch (err) {
    console.error(`pagination-crawlability-checker: cannot launch Chromium: ${err.message.split('\n')[0]}`);
    console.error('Run `npx playwright install chromium` first.');
    return 2;
  }

  let outcome;
  try {
    outcome = await walk(startUrl, args, (url) => inspectPage(url, browser, normalizeUrl(startUrl)), (r) =>
      console.error(
        `${statusLabel(r)}\t${r.url}\t` +
          (r.error ? `error=${r.error}` : `status=${r.status} links=${r.paginationLinkCount} next=${r.nextLink ? 'yes' : 'no'}`)
      )
    );
  } finally {
    await browser.close();
  }
  const { pages, truncated } = outcome;
  if (truncated) console.error(`Stopped after --max-pages ${args.maxPages} pages.`);

  const count = (sev) => pages.reduce((s, r) => s + r.findings.filter((f) => f.severity === sev).length, 0);
  const out = {
    start_url: startUrl,
    pages_walked: pages.length,
    truncated,
    pages,
    summary: {
      high_severity_total: count('high'),
      medium_severity_total: count('medium'),
      pages_with_errors: pages.filter((p) => p.error).length,
    },
  };
  console.log(JSON.stringify(out, null, 2));
  return exitCode(pages);
}

const invokedDirectly =
  process.argv[1] && import.meta.url === pathToFileURL(realpathSync(process.argv[1])).href;
if (invokedDirectly) {
  // exitCode, not process.exit(), so piped stdout is flushed first.
  process.exitCode = await main();
}
