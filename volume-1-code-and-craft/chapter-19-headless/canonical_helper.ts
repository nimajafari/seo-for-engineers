/**
 * canonical_helper.ts
 *
 * Productized version of the computeCanonical helper from
 * Chapter 19 section 19.4. In a headless system the canonical URL
 * must be computed in one place, deterministically, from the five
 * inputs the chapter names: CMS override, path, locale, request
 * search params, and origin (read from the environment so preview
 * deploys do not emit production canonicals).
 *
 * The companion test file canonical_helper.test.ts exercises the
 * failure modes the chapter warns about.
 */

/**
 * Search params in any of the shapes a framework hands you:
 * a URLSearchParams, a query string, or a record such as Next.js's
 * `searchParams` (values may be a string, an array of strings for
 * repeated keys, or undefined).
 */
export type SearchParamsInput =
  | URLSearchParams
  | string
  | Record<string, string | readonly string[] | undefined>;

/**
 * Parameters the canonical helper accepts.
 *
 * - `override`: the CMS-supplied canonical URL, if any. Honored
 *   only when it parses as an absolute http/https URL. Empty
 *   strings, null, relative paths, and malformed values fall back
 *   to the derived form.
 * - `path`: the page's path on the site, starting with "/". Required.
 *   A query string or fragment on it (as in Next.js's `asPath`) is
 *   split off; the query is filtered like `params`.
 * - `locale`: optional locale segment to prepend (e.g., "en-GB").
 * - `params`: the request's search params. Only members of
 *   `indexableParams` are retained on the canonical; everything
 *   else is dropped.
 * - `indexableParams`: the set of param names that are part of the
 *   canonical identity. Defaults to `DEFAULT_INDEXABLE_PARAMS`.
 */
export interface CanonicalInputs {
  override?: string | null;
  path: string;
  locale?: string | null;
  params?: SearchParamsInput;
  indexableParams?: ReadonlySet<string>;
}

/**
 * Default set of query parameters that should be preserved on a
 * canonical URL. Pagination is the canonical example; sort, view,
 * and tracking parameters belong to the "dropped" set, per
 * Chapter 17's facet-tier classification.
 */
export const DEFAULT_INDEXABLE_PARAMS: ReadonlySet<string> = new Set([
  'page',
]);

function parseHttpUrl(value: unknown): URL | null {
  if (typeof value !== 'string' || value.trim().length === 0) {
    return null;
  }
  try {
    const parsed = new URL(value.trim());
    const httpLike = parsed.protocol === 'http:' || parsed.protocol === 'https:';
    return httpLike && parsed.hostname !== '' ? parsed : null;
  } catch {
    return null;
  }
}

/**
 * Strict URL validator. Accepts only absolute http/https URLs with a
 * host. Rejects relative paths, javascript:, mailto:, ftp:, empty
 * strings, and null. Exposed because validating CMS-supplied URLs is
 * useful outside the canonical helper (sitemap generation, redirect
 * handling).
 */
export function isValidUrl(value: unknown): boolean {
  return parseHttpUrl(value) !== null;
}

/**
 * Convert any SearchParamsInput into URLSearchParams. Arrays become
 * repeated keys and undefined values are dropped, which is what
 * `new URLSearchParams(record)` gets wrong: it joins an array into
 * one comma-separated value.
 */
export function toSearchParams(input: SearchParamsInput | undefined): URLSearchParams {
  if (input === undefined) {
    return new URLSearchParams();
  }
  if (input instanceof URLSearchParams || typeof input === 'string') {
    return new URLSearchParams(input);
  }
  const params = new URLSearchParams();
  for (const [name, value] of Object.entries(input)) {
    if (value === undefined) continue;
    for (const item of typeof value === 'string' ? [value] : value) {
      params.append(name, item);
    }
  }
  return params;
}

function readOrigin(): string {
  const raw = process.env.SITE_ORIGIN || process.env.NEXT_PUBLIC_SITE_ORIGIN;
  if (!raw) {
    throw new Error(
      'SITE_ORIGIN (or NEXT_PUBLIC_SITE_ORIGIN) must be set so the '
      + 'canonical helper can build absolute URLs.',
    );
  }
  const parsed = parseHttpUrl(raw);
  if (!parsed) {
    throw new Error(
      `SITE_ORIGIN must be an absolute http(s) URL such as https://www.example.com, got: ${raw}`,
    );
  }
  // Keep a base path (sites served under /docs), drop trailing slashes.
  return parsed.origin + parsed.pathname.replace(/\/+$/, '');
}

/**
 * Compute the canonical URL for a page.
 *
 * Resolution order:
 *   1. If `override` is a valid absolute http/https URL, use it
 *      (normalized, so stray whitespace never reaches the tag).
 *   2. Otherwise, build from origin + optional locale + path,
 *      retaining only `indexableParams` (last value wins for
 *      repeated keys), sorted alphabetically by key.
 *
 * Throws when `path` does not start with "/", or when the origin
 * environment variable is missing or not an absolute http(s) URL.
 */
export function computeCanonical(input: CanonicalInputs): string {
  if (!input.path.startsWith('/')) {
    throw new Error('path must start with "/", got: ' + input.path);
  }

  const override = parseHttpUrl(input.override);
  if (override) {
    return override.href;
  }

  const origin = readOrigin();
  const locale = input.locale ? `/${input.locale.replace(/^\/+|\/+$/g, '')}` : '';
  const indexable = input.indexableParams ?? DEFAULT_INDEXABLE_PARAMS;

  // Split a query string or fragment off the path; the fragment is
  // never part of a canonical, and the query is filtered below.
  const [pathAndQuery] = input.path.split('#', 1);
  const queryStart = pathAndQuery.indexOf('?');
  const pathOnly = queryStart === -1 ? pathAndQuery : pathAndQuery.slice(0, queryStart);
  const params = toSearchParams(queryStart === -1 ? '' : pathAndQuery.slice(queryStart));
  for (const [name, value] of toSearchParams(input.params)) {
    params.append(name, value);
  }

  const retained = new Map<string, string>();
  for (const name of new Set(params.keys())) {
    if (!indexable.has(name)) continue;
    const last = params.getAll(name).at(-1);
    if (last !== undefined && last.length > 0) {
      retained.set(name, last);
    }
  }

  const url = new URL(`${origin}${locale}${pathOnly}`);
  url.search = [...retained]
    .sort(([a], [b]) => (a < b ? -1 : a > b ? 1 : 0))
    .map(([k, v]) => `${encodeURIComponent(k)}=${encodeURIComponent(v)}`)
    .join('&');
  return url.href;
}
