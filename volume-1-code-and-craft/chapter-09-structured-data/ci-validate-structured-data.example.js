// ci-validate-structured-data.example.js
//
// Reference CI integration for the structured-data validation flow
// described in Chapter 9 of SEO for Engineers, Volume 1. Fetches a
// list of URLs, extracts every <script type="application/ld+json">
// block, parses each one, and validates against per-type Ajv
// schemas plus a regression baseline that asserts which schema
// types each URL template is expected to emit.
//
// Designed to run in CI as a blocking gate. Fails the build on:
//   - Invalid JSON syntax in any JSON-LD block.
//   - A block without a Schema.org @context.
//   - Missing required Google fields per schema type.
//   - A URL template losing a structured-data type it previously had.
//
// Differences from the chapter snippet:
//   - The availability pattern includes all ten Google-supported enum
//     values (the chapter snippet only listed five, which would
//     fail-close on perfectly valid SoldOut, OnlineOnly,
//     LimitedAvailability, and similar values), in the https://,
//     http://, and bare-name forms.
//   - @context is checked once per block, not per node. Nodes inside
//     an @graph (the shape Yoast, Rank Math, and most CMS plugins
//     emit) inherit the block's @context and do not repeat it.
//   - offers may be an array, an AggregateOffer (lowPrice instead of
//     price), or carry its price on a priceSpecification;
//     aggregateRating may use ratingCount instead of reviewCount, and
//     numbers may be written as strings, as Google accepts.
//   - Every problem on a URL is reported, not only the first.
//   - URL fetching is wired in so the script is runnable end to end,
//     not just a function reference.
//
// Setup (both are in this directory's package.json):
//   npm install
//   (fetch is the global from Node 18+; no node-fetch needed)
//
// Usage:
//   node ci-validate-structured-data.example.js \
//     --base-url http://localhost:3000 \
//     --url /products/sample-product \
//     --url /blog/sample-article \
//     --url /
//
// Exit codes:
//   0 - every URL passed schema validation and regression checks.
//   1 - at least one URL failed validation or a regression check.
//   2 - usage error, missing dependencies, or a URL that could not be
//       fetched (network error or HTTP status >= 400) and no
//       validation failures elsewhere.
//
// Reference: SEO for Engineers, Volume 1, Chapter 9.

import { realpathSync } from 'node:fs';
import process from 'node:process';
import { pathToFileURL } from 'node:url';

// -----------------------------------------------------------------------------
// Per-type validation schemas (subset; extend as you add types).
// -----------------------------------------------------------------------------

const NUMBER = {
  oneOf: [{ type: 'number' }, { type: 'string', pattern: '^\\s*-?\\d+(\\.\\d+)?\\s*$' }],
};
const COUNT = {
  oneOf: [{ type: 'integer', minimum: 1 }, { type: 'string', pattern: '^\\s*[1-9]\\d*\\s*$' }],
};
const CURRENCY = { type: 'string', pattern: '^[A-Z]{3}$' };
const URI_OR_NODE = {
  oneOf: [
    { type: 'string', format: 'uri' },
    { type: 'object', required: ['@id'], properties: { '@id': { type: 'string', format: 'uri' } } },
  ],
};
const IMAGE = {
  oneOf: [
    { type: 'string', format: 'uri' },
    { type: 'object', required: ['url'], properties: { url: { type: 'string', format: 'uri' } } },
  ],
};

const offerSchema = {
  type: 'object',
  required: ['@type'],
  properties: {
    '@type': { enum: ['Offer', 'AggregateOffer'] },
    price: NUMBER,
    lowPrice: NUMBER,
    highPrice: NUMBER,
    priceCurrency: CURRENCY,
    // Full Google-supported availability enum. The chapter snippet
    // shipped with only the first five values, which would fail-close
    // on real-world SoldOut, OnlineOnly, LimitedAvailability, etc.
    availability: {
      type: 'string',
      pattern:
        '^(https?://schema\\.org/)?' +
        '(InStock|OutOfStock|OnlineOnly|InStoreOnly|PreOrder|' +
        'PreSale|BackOrder|SoldOut|Discontinued|LimitedAvailability)$',
    },
  },
  if: { properties: { '@type': { const: 'AggregateOffer' } } },
  // An AggregateOffer is a price range across sellers.
  then: { required: ['lowPrice', 'priceCurrency'] },
  else: {
    required: ['availability'],
    anyOf: [
      { required: ['price', 'priceCurrency'] },
      {
        required: ['priceSpecification'],
        properties: {
          priceSpecification: {
            type: 'object',
            required: ['price', 'priceCurrency'],
            properties: { price: NUMBER, priceCurrency: CURRENCY },
          },
        },
      },
    ],
  },
};

export const productSchema = {
  type: 'object',
  required: ['name', 'offers'],
  properties: {
    name: { type: 'string', minLength: 1 },
    image: {
      oneOf: [IMAGE, { type: 'array', items: IMAGE, minItems: 1 }],
    },
    offers: {
      oneOf: [offerSchema, { type: 'array', items: offerSchema, minItems: 1 }],
    },
    aggregateRating: {
      type: 'object',
      required: ['ratingValue'],
      anyOf: [{ required: ['reviewCount'] }, { required: ['ratingCount'] }],
      properties: {
        '@type': { const: 'AggregateRating' },
        // No 1-5 bound: bestRating and worstRating set the scale.
        ratingValue: NUMBER,
        reviewCount: COUNT,
        ratingCount: COUNT,
      },
    },
  },
};

export const breadcrumbSchema = {
  type: 'object',
  required: ['itemListElement'],
  properties: {
    itemListElement: {
      type: 'array',
      minItems: 1,
      items: {
        type: 'object',
        required: ['@type', 'position'],
        // The crumb's name may sit on the ListItem or on its item object.
        anyOf: [
          { required: ['name'] },
          { required: ['item'], properties: { item: { type: 'object', required: ['name'] } } },
        ],
        properties: {
          '@type': { const: 'ListItem' },
          position: { type: 'integer', minimum: 1 },
          name: { type: 'string', minLength: 1 },
          item: URI_OR_NODE,
        },
      },
    },
  },
};

export const VALIDATORS_BY_TYPE = {
  Product: productSchema,
  BreadcrumbList: breadcrumbSchema,
  // Extend with Article, Recipe, Event, LocalBusiness, etc.
};

// -----------------------------------------------------------------------------
// Regression baselines. Maps URL template -> expected @type values.
// -----------------------------------------------------------------------------

export const REGRESSION_BASELINES = {
  '/products/:slug': ['Product', 'BreadcrumbList'],
  '/blog/:slug': ['Article', 'BreadcrumbList'],
  '/': ['Organization', 'WebSite'],
};

// Matches the path part of a --url argument (query and fragment
// dropped, a trailing slash ignored) against the baseline templates.
export function matchTemplate(path) {
  let pathname = new URL(path, 'http://template.invalid').pathname;
  if (pathname.length > 1) pathname = pathname.replace(/\/+$/, '');
  if (pathname === '/') return '/';
  if (/^\/products\/[^/]+$/.test(pathname)) return '/products/:slug';
  if (/^\/blog\/[^/]+$/.test(pathname)) return '/blog/:slug';
  return null;
}

// -----------------------------------------------------------------------------
// Extraction
// -----------------------------------------------------------------------------

// A Schema.org type with any "https://schema.org/" or "schema:" prefix
// removed. @type may be a string or an array.
export function getTypes(node) {
  if (!node || typeof node !== 'object' || Array.isArray(node)) return [];
  const t = node['@type'];
  return (Array.isArray(t) ? t : [t])
    .filter((v) => typeof v === 'string' && v.trim())
    .map((v) => v.trim().replace(/^(?:https?:\/\/schema\.org\/|schema:)/i, ''));
}

// Flatten a parsed JSON-LD value into a list of individual typed nodes.
// A block is commonly a single object with an "@graph" array (the shape
// Yoast, Rank Math, and most CMS plugins emit), or a top-level array.
// Without flattening, the @graph wrapper has no "@type", so every node
// inside it is skipped by validation and counted as missing by the
// regression check.
export function flattenSchemas(node) {
  if (Array.isArray(node)) {
    return node.flatMap(flattenSchemas);
  }
  if (node && typeof node === 'object') {
    if (Array.isArray(node['@graph'])) {
      return node['@graph'].flatMap(flattenSchemas);
    }
    return [node];
  }
  return [];
}

const SCHEMA_ORG_CONTEXT = /^https?:\/\/schema\.org\/?$/i;

// True when a JSON-LD @context maps terms to Schema.org: the string form,
// an array containing it, or an object whose @vocab is Schema.org.
export function isSchemaOrgContext(context) {
  if (typeof context === 'string') return SCHEMA_ORG_CONTEXT.test(context.trim());
  if (Array.isArray(context)) return context.some(isSchemaOrgContext);
  if (context && typeof context === 'object') {
    return typeof context['@vocab'] === 'string' && SCHEMA_ORG_CONTEXT.test(context['@vocab'].trim());
  }
  return false;
}

// Problems with a block's @context. A top-level array is a list of
// independent nodes, so each one needs its own @context.
export function contextProblems(parsed, index) {
  const roots = Array.isArray(parsed) ? parsed : [parsed];
  return roots
    .filter((root) => root && typeof root === 'object' && !isSchemaOrgContext(root['@context']))
    .map(() => `block #${index}: missing or non-Schema.org @context`);
}

// Accepts the application/ld+json type in any case, as browsers do.
export function extractJsonLd(html, JSDOM) {
  const dom = new JSDOM(html);
  const scripts = dom.window.document.querySelectorAll('script[type="application/ld+json" i]');

  const schemas = [];
  const parseErrors = [];
  const contextErrors = [];

  scripts.forEach((script, i) => {
    let parsed;
    try {
      parsed = JSON.parse(script.textContent || '');
    } catch (e) {
      parseErrors.push(`block #${i}: ${e.message}`);
      return;
    }
    contextErrors.push(...contextProblems(parsed, i));
    schemas.push(...flattenSchemas(parsed));
  });

  return { schemas, parseErrors, contextErrors };
}

// -----------------------------------------------------------------------------
// Validation
// -----------------------------------------------------------------------------

// `compile` is ajv.compile; passed in so the rules above stay importable
// without Ajv installed.
export function makeValidators(compile) {
  return Object.fromEntries(
    Object.entries(VALIDATORS_BY_TYPE).map(([type, schema]) => [type, compile(schema)])
  );
}

export function validateSchemas(schemas, validators) {
  const errors = [];
  for (const schema of schemas) {
    for (const type of getTypes(schema)) {
      const validate = validators[type];
      // Not a fatal CI error; just not a type we've registered a
      // strict validator for.
      if (!validate) continue;
      if (!validate(schema)) {
        errors.push({
          type,
          errors: (validate.errors || []).map((e) => `${e.instancePath || '<root>'} ${e.message}`),
        });
      }
    }
  }
  return errors;
}

export function checkForRegressions(path, schemas) {
  const template = matchTemplate(path);
  if (!template) return null;
  const expectedTypes = REGRESSION_BASELINES[template];
  if (!expectedTypes) return null;
  const actualTypes = new Set(schemas.flatMap(getTypes));
  const missing = expectedTypes.filter((t) => !actualTypes.has(t));
  return missing.length ? { template, missing } : null;
}

// Every problem found on one page, as printable lines. Empty means pass.
export function pageProblems(path, extracted, validators) {
  const problems = [];
  for (const e of extracted.parseErrors) problems.push(`JSON parse error, ${e}`);
  for (const e of extracted.contextErrors) problems.push(e);
  for (const { type, errors } of validateSchemas(extracted.schemas, validators)) {
    for (const e of errors) problems.push(`${type}: ${e}`);
  }
  const regression = checkForRegressions(path, extracted.schemas);
  if (regression) {
    problems.push(`regression on template ${regression.template}: missing ${regression.missing.join(', ')}`);
  }
  return problems;
}

// -----------------------------------------------------------------------------
// CLI
// -----------------------------------------------------------------------------

export class UsageError extends Error {}

export function parseArgs(tokens) {
  const args = { baseUrl: 'http://localhost:3000', urls: [] };
  for (let i = 0; i < tokens.length; i++) {
    const t = tokens[i];
    if (t !== '--base-url' && t !== '--url') throw new UsageError(`unknown argument ${t}`);
    const value = tokens[++i];
    if (value === undefined || value.startsWith('--')) throw new UsageError(`${t} needs a value`);
    if (t === '--base-url') args.baseUrl = value;
    else args.urls.push(value);
  }
  if (!/^https?:\/\//i.test(args.baseUrl)) {
    throw new UsageError(`--base-url must be an absolute http(s) URL: ${args.baseUrl}`);
  }
  if (!args.urls.length) throw new UsageError('no --url given');
  return args;
}

// Joins without dropping a path prefix on the base (http://host/app).
export function resolveUrl(baseUrl, path) {
  if (/^https?:\/\//i.test(path)) return path;
  return `${baseUrl.replace(/\/+$/, '')}/${path.replace(/^\/+/, '')}`;
}

async function loadDependencies() {
  try {
    const [{ JSDOM }, { default: Ajv }, { default: addFormats }] = await Promise.all([
      import('jsdom'),
      import('ajv'),
      import('ajv-formats'),
    ]);
    return { JSDOM, Ajv, addFormats };
  } catch (err) {
    console.error(`ci-validate-structured-data: ${err.message.split('\n')[0]}`);
    console.error('Run `npm install` in this directory first.');
    return null;
  }
}

async function main() {
  let args;
  try {
    args = parseArgs(process.argv.slice(2));
  } catch (err) {
    if (!(err instanceof UsageError)) throw err;
    console.error(`ci-validate-structured-data: ${err.message}`);
    console.error(
      'Usage: node ci-validate-structured-data.example.js ' +
        '--base-url http://localhost:3000 --url /products/sample [--url /...]'
    );
    return 2;
  }

  const deps = await loadDependencies();
  if (!deps) return 2;
  const ajv = new deps.Ajv({ allErrors: true, strict: false });
  deps.addFormats(ajv);
  const validators = makeValidators((schema) => ajv.compile(schema));

  let failures = 0;
  let errors = 0;

  for (const path of args.urls) {
    const fullUrl = resolveUrl(args.baseUrl, path);
    let html;
    try {
      const response = await fetch(fullUrl);
      if (!response.ok) {
        console.error(`ERROR ${fullUrl} -> HTTP ${response.status}`);
        errors++;
        continue;
      }
      html = await response.text();
    } catch (err) {
      console.error(`ERROR ${fullUrl} -> ${err.message}`);
      errors++;
      continue;
    }

    const extracted = extractJsonLd(html, deps.JSDOM);
    const problems = pageProblems(path, extracted, validators);
    if (problems.length) {
      console.error(`FAIL ${fullUrl}`);
      problems.forEach((p) => console.error(`  ${p}`));
      failures++;
      continue;
    }

    const types = extracted.schemas.flatMap(getTypes).join(', ') || '<none>';
    console.log(`OK   ${fullUrl} -> [${types}]`);
  }

  if (failures > 0 || errors > 0) {
    console.error(
      `\n${failures} URL(s) failed structured-data validation, ${errors} could not be fetched.`
    );
    return failures > 0 ? 1 : 2;
  }
  console.log(`\nAll ${args.urls.length} URL(s) passed.`);
  return 0;
}

const invokedDirectly =
  process.argv[1] && import.meta.url === pathToFileURL(realpathSync(process.argv[1])).href;
if (invokedDirectly) {
  process.exitCode = await main();
}
