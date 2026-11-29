// schema-consistency-checker.js
//
// Playwright-based consistency checker for JSON-LD structured data.
// Addresses Failure Mode 4 in Chapter 9 of SEO for Engineers,
// Volume 1, the content-markup mismatch. Loads a URL, extracts the
// JSON-LD, and runs a configurable set of consistency checks
// comparing values declared in the JSON-LD against values visible in
// the rendered DOM.
//
// Default checks:
//
//   name      Product.name in JSON-LD appears in the page <h1>.
//   price     Offer.price appears in the visible page text as a whole
//             number, in any common format (1234.56, 1,234.56,
//             1.234,56, 1 234,56; 1,500 for a whole price). 49.99 does
//             not match $149.99. The currency symbol is not compared.
//   stock     Offer.availability is consistent with stock-status text
//             visible on the page, and no visible text contradicts it.
//   breadcrumb
//             Each BreadcrumbList name appears in a visible <nav>
//             landmark.
//
// "Visible" means document.body.innerText after the page settles:
// hidden elements, <template>, and <script> contents do not count.
//
// Usage:
//   node schema-consistency-checker.js https://example.com/products/widget
//   node schema-consistency-checker.js --urls <url> <url>
//   node schema-consistency-checker.js <url> --checks name,price
//
// Exit codes: 0 no high-severity findings, 1 at least one high-severity
// finding, 2 usage error or a URL that could not be checked (page load
// failed or HTTP status >= 400) and no high-severity findings elsewhere.
//
// Reference: SEO for Engineers, Volume 1, Chapter 9.

import { realpathSync } from 'node:fs';
import process from 'node:process';
import { pathToFileURL } from 'node:url';

export const DEFAULT_CHECKS = ['name', 'price', 'stock', 'breadcrumb'];

const NAVIGATION_TIMEOUT_MS = 30_000;
// networkidle never arrives on pages with analytics beacons or
// long-polling, so the wait for it is capped, then a short settle delay
// covers scripts that change the page after the last response.
const NETWORK_IDLE_CAP_MS = 5_000;
const SETTLE_MS = 500;

const IN_STOCK_TEXT = ['in stock', 'available now', 'add to cart', 'add to bag', 'add to basket', 'buy now'];
const OUT_OF_STOCK_TEXT = ['out of stock', 'sold out', 'unavailable', 'no longer available'];

// Schema.org availability name to phrases that, if present in the
// visible page text, imply consistency. Matched case-insensitively as
// whole words, so "available" never matches "unavailable".
export const AVAILABILITY_TEXT_SIGNALS = {
  InStock: IN_STOCK_TEXT,
  OutOfStock: OUT_OF_STOCK_TEXT,
  PreOrder: ['pre-order', 'preorder', 'pre order'],
  BackOrder: ['back order', 'backorder', 'backordered'],
  SoldOut: ['sold out', 'out of stock'],
  Discontinued: ['discontinued', 'no longer available'],
  LimitedAvailability: ['limited stock', 'limited availability', 'few left'],
};

// Declared states whose visible opposite is reported as a conflict.
// Out-of-stock markup on a page that offers the product for sale is the
// Failure Mode 4 pattern; in-stock markup on a page that says "sold
// out" is too, but a "sold out" badge on a related product is common,
// so that direction is medium severity.
const CONFLICTS = {
  OutOfStock: { text: IN_STOCK_TEXT, severity: 'high' },
  SoldOut: { text: IN_STOCK_TEXT, severity: 'high' },
  Discontinued: { text: IN_STOCK_TEXT, severity: 'high' },
  InStock: { text: ['out of stock', 'sold out'], severity: 'medium' },
};

export class UsageError extends Error {}

export function parseArgs(tokens) {
  const args = { urls: [], checks: DEFAULT_CHECKS };
  for (let i = 0; i < tokens.length; i++) {
    const t = tokens[i];
    if (t === '--urls') {
      while (i + 1 < tokens.length && !tokens[i + 1].startsWith('--')) {
        args.urls.push(tokens[++i]);
      }
    } else if (t === '--checks') {
      const value = tokens[++i];
      if (value === undefined || value.startsWith('--')) {
        throw new UsageError('--checks needs a comma-separated list');
      }
      args.checks = value.split(',').map((s) => s.trim()).filter(Boolean);
      const unknown = args.checks.filter((c) => !DEFAULT_CHECKS.includes(c));
      if (unknown.length || args.checks.length === 0) {
        throw new UsageError(
          `unknown check ${unknown.join(', ') || '(none)'}; choose from ${DEFAULT_CHECKS.join(', ')}`
        );
      }
    } else if (t.startsWith('--')) {
      throw new UsageError(`unknown option ${t}`);
    } else {
      args.urls.push(t);
    }
  }
  for (const url of args.urls) {
    if (!/^https?:\/\//i.test(url)) throw new UsageError(`not an absolute http(s) URL: ${url}`);
  }
  if (args.urls.length === 0) throw new UsageError('no URLs given');
  return args;
}

// A Schema.org name with any "https://schema.org/" or "schema:" prefix
// removed, so the three forms Google accepts compare equal.
export function schemaName(value) {
  return String(value ?? '').trim().replace(/^(?:https?:\/\/schema\.org\/|schema:)/i, '');
}

export function getTypes(obj) {
  if (!obj || typeof obj !== 'object' || Array.isArray(obj)) return [];
  const t = obj['@type'];
  return (Array.isArray(t) ? t : [t])
    .filter((v) => typeof v === 'string' && v.trim())
    .map(schemaName);
}

export function flatten(parsed) {
  if (Array.isArray(parsed)) return parsed.flatMap(flatten);
  if (parsed && typeof parsed === 'object') {
    if (Array.isArray(parsed['@graph'])) return parsed['@graph'].flatMap(flatten);
    return [parsed];
  }
  return [];
}

export function findByType(blocks, type) {
  return blocks.find((b) => getTypes(b).includes(type)) || null;
}

export function normalize(s) {
  return String(s ?? '').replace(/\s+/g, ' ').trim().toLowerCase();
}

function escapeRegExp(s) {
  return s.replace(/[.*+?^${}()|[\]\\]/g, '\\$&');
}

// True when `phrase` occurs in `text` as whole words.
export function containsPhrase(text, phrase) {
  const pattern = escapeRegExp(normalize(phrase)).replace(/ /g, '\\s+');
  return new RegExp(`(?<![\\p{L}\\p{N}])${pattern}(?![\\p{L}\\p{N}])`, 'iu').test(text);
}

// The ways a price is commonly printed: every pairing of a thousands
// separator (none, comma, dot, space, no-break space, narrow no-break
// space) with a decimal separator (dot, comma), plus the bare whole
// number when the price has no cents (1500, 1,500).
export function priceVariants(price) {
  const num = Number(price);
  if (price === '' || price === null || !Number.isFinite(num)) return [];
  const [whole, cents] = Math.abs(num).toFixed(2).split('.');
  const variants = new Set();
  for (const sep of ['', ',', '.', ' ', '\u00a0', '\u202f']) {
    const grouped = whole.replace(/\B(?=(\d{3})+(?!\d))/g, sep);
    for (const dec of ['.', ',']) {
      if (dec !== sep) variants.add(`${grouped}${dec}${cents}`);
    }
    if (cents === '00') variants.add(grouped);
  }
  return Array.from(variants);
}

// True when one of the variants appears as a whole number: not preceded
// by a digit or separator, and not followed by more digits.
export function priceAppears(price, text) {
  return priceVariants(price).some((v) =>
    new RegExp(`(?<![\\d.,])${escapeRegExp(v)}(?![\\d]|[.,]\\d)`).test(text)
  );
}

function productOffer(blocks) {
  const product = findByType(blocks, 'Product');
  if (!product) return { product: null, offer: null };
  let offer = product.offers;
  if (Array.isArray(offer)) offer = offer[0];
  if (!offer || typeof offer !== 'object') offer = findByType(blocks, 'Offer');
  return { product, offer };
}

// Offer.price, or the price on its priceSpecification.
function offerField(offer, name) {
  if (offer[name] !== undefined && offer[name] !== '') return offer[name];
  const specs = [].concat(offer.priceSpecification ?? []);
  return specs.find((s) => s && s[name] !== undefined)?.[name];
}

export function checkName(blocks, page, findings) {
  const product = findByType(blocks, 'Product');
  if (!product || !product.name) return;
  const declared = normalize(product.name);
  const h1Text = normalize(page.h1Text);
  if (!h1Text) {
    findings.push({
      severity: 'medium',
      rule: 'name_no_h1',
      message: `Product.name "${product.name}" declared, but the page has no <h1>.`,
    });
    return;
  }
  // The H1 might extend the declared name (e.g. with a model number),
  // so we allow partial match in either direction.
  if (!h1Text.includes(declared) && !declared.includes(h1Text)) {
    findings.push({
      severity: 'high',
      rule: 'name_mismatch',
      message: `Product.name "${product.name}" does not match the page <h1> "${page.h1Text}".`,
    });
  }
}

export function checkPrice(blocks, page, findings) {
  const { offer } = productOffer(blocks);
  if (!offer) return;
  const price = offerField(offer, 'price');
  const currency = offerField(offer, 'priceCurrency');
  if (price === undefined || priceVariants(price).length === 0) return;

  if (!priceAppears(price, page.bodyText ?? '')) {
    findings.push({
      severity: 'high',
      rule: 'price_mismatch',
      message:
        `Offer.price ${price}${currency ? ` ${currency}` : ''} is declared in JSON-LD ` +
        `but does not appear in the visible page text in any common ` +
        `format (tried: ${priceVariants(price).slice(0, 4).join(', ')}, ...).`,
    });
  }
}

export function checkStock(blocks, page, findings) {
  const { offer } = productOffer(blocks);
  if (!offer || !offer.availability) return;

  const declared = schemaName(offer.availability);
  const signals = AVAILABILITY_TEXT_SIGNALS[declared];
  if (!signals) return; // No text signals for this value; the Python script validates the enum.

  const text = page.bodyText ?? '';
  if (!signals.some((s) => containsPhrase(text, s))) {
    findings.push({
      severity: 'high',
      rule: 'stock_mismatch',
      message:
        `Offer.availability "${offer.availability}" is declared in JSON-LD ` +
        `but no consistent stock-status text appears in the visible page. ` +
        `Expected one of: ${signals.join(', ')}.`,
    });
  }

  const conflict = CONFLICTS[declared];
  const shown = conflict?.text.filter((s) => containsPhrase(text, s)) ?? [];
  if (shown.length) {
    findings.push({
      severity: conflict.severity,
      rule: 'stock_conflict',
      message:
        `Offer.availability is "${declared}" but the page shows ` +
        `${shown.map((s) => `"${s}"`).join(', ')}. This is the Failure Mode 4 pattern.`,
    });
  }
}

export function checkBreadcrumb(blocks, page, findings) {
  const bl = findByType(blocks, 'BreadcrumbList');
  if (!bl || !Array.isArray(bl.itemListElement)) return;
  const navText = normalize(page.navText);
  if (!navText) {
    findings.push({
      severity: 'medium',
      rule: 'breadcrumb_no_nav',
      message:
        `BreadcrumbList declared in JSON-LD but no <nav> landmark text ` +
        `is visible on the page.`,
    });
    return;
  }
  for (const item of bl.itemListElement) {
    const name = item?.name ?? item?.item?.name;
    if (!name) continue;
    if (!navText.includes(normalize(name))) {
      findings.push({
        severity: 'medium',
        rule: 'breadcrumb_item_not_visible',
        message:
          `BreadcrumbList item "${name}" (position ${item.position}) ` +
          `does not appear in any <nav> on the page.`,
      });
    }
  }
}

const CHECKS = { name: checkName, price: checkPrice, stock: checkStock, breadcrumb: checkBreadcrumb };

// Runs the selected checks over what was read from one page. Pure, so
// the rules are testable without a browser.
//   page: { blocks: [parsed JSON-LD], h1Text, navText, bodyText }
export function evaluate(page, checks = DEFAULT_CHECKS) {
  const flat = page.blocks.flatMap(flatten);
  const findings = [];
  for (const name of checks) CHECKS[name](flat, page, findings);
  return { blocksFound: flat.length, findings };
}

export function counts(findings) {
  return {
    high: findings.filter((f) => f.severity === 'high').length,
    medium: findings.filter((f) => f.severity === 'medium').length,
    low: findings.filter((f) => f.severity === 'low').length,
  };
}

export function statusLabel(result) {
  if (result.error) return 'ERROR';
  return result.counts.high > 0 ? 'FAIL' : 'OK';
}

export function exitCode(results) {
  const labels = results.map(statusLabel);
  if (labels.includes('FAIL')) return 1;
  if (labels.includes('ERROR')) return 2;
  return 0;
}

// Runs in the page.
function readPage() {
  const blocks = [];
  let parseErrors = 0;
  for (const s of document.querySelectorAll('script[type="application/ld+json" i]')) {
    try {
      blocks.push(JSON.parse(s.textContent || ''));
    } catch {
      parseErrors++; // structured-data-extractor.py reports the details.
    }
  }
  const h1 = document.querySelector('h1');
  return {
    blocks,
    parseErrors,
    h1Text: h1 ? (h1.innerText || h1.textContent || '').trim() : '',
    navText: Array.from(document.querySelectorAll('nav'))
      .map((n) => n.innerText || '')
      .join(' '),
    // innerText of the live body is the rendered text: display:none
    // elements, <template>, and <script> contents are left out. (On a
    // detached clone innerText falls back to textContent, which
    // includes them.)
    bodyText: document.body ? document.body.innerText || '' : '',
  };
}

async function checkOne(url, checks, browser) {
  const result = { url, status: null, blocks_found: 0, parse_errors: 0, findings: [], error: null };
  const context = await browser.newContext();
  const page = await context.newPage();
  try {
    const response = await page.goto(url, { waitUntil: 'load', timeout: NAVIGATION_TIMEOUT_MS });
    result.status = response?.status() ?? null;
    if (result.status !== null && result.status >= 400) {
      result.error = `HTTP ${result.status}`;
    } else {
      await page.waitForLoadState('networkidle', { timeout: NETWORK_IDLE_CAP_MS }).catch(() => {});
      await page.waitForTimeout(SETTLE_MS);
      const data = await page.evaluate(readPage);
      const { blocksFound, findings } = evaluate(data, checks);
      result.blocks_found = blocksFound;
      result.parse_errors = data.parseErrors;
      result.findings = findings;
    }
  } catch (err) {
    result.error = `page load failed: ${err.message.split('\n')[0]}`;
  } finally {
    await context.close();
  }
  result.counts = counts(result.findings);
  return result;
}

async function main() {
  let args;
  try {
    args = parseArgs(process.argv.slice(2));
  } catch (err) {
    if (!(err instanceof UsageError)) throw err;
    console.error(`schema-consistency-checker: ${err.message}`);
    console.error(
      'Usage: node schema-consistency-checker.js <url> [<url> ...] [--checks name,price,stock,breadcrumb]'
    );
    return 2;
  }

  const { chromium } = await import('playwright');
  let browser;
  try {
    browser = await chromium.launch();
  } catch (err) {
    console.error(`schema-consistency-checker: cannot launch Chromium: ${err.message.split('\n')[0]}`);
    console.error('Run `npx playwright install chromium` first.');
    return 2;
  }

  const results = [];
  try {
    for (const url of args.urls) {
      const result = await checkOne(url, args.checks, browser);
      results.push(result);
      const detail = result.error
        ? `error=${result.error}`
        : `blocks=${result.blocks_found} h=${result.counts.high} m=${result.counts.medium} l=${result.counts.low}`;
      console.error(`${statusLabel(result)}\t${result.url}\t${detail}`);
    }
  } finally {
    await browser.close();
  }

  const out = {
    results,
    summary: {
      urls_checked: results.length,
      urls_with_errors: results.filter((r) => r.error).length,
      high_severity_total: results.reduce((s, r) => s + r.counts.high, 0),
      medium_severity_total: results.reduce((s, r) => s + r.counts.medium, 0),
      low_severity_total: results.reduce((s, r) => s + r.counts.low, 0),
    },
  };
  console.log(JSON.stringify(out, null, 2));
  return exitCode(results);
}

const invokedDirectly =
  process.argv[1] && import.meta.url === pathToFileURL(realpathSync(process.argv[1])).href;
if (invokedDirectly) {
  // exitCode, not process.exit(), so piped stdout is flushed first.
  process.exitCode = await main();
}
