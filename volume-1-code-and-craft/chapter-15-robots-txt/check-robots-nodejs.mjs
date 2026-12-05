#!/usr/bin/env node
// check-robots-nodejs.mjs
//
// Validate that critical URLs remain crawlable by Googlebot, using
// the robots-parser npm package.
//
// Usage:
//   node check-robots-nodejs.mjs [path/to/robots.txt]
//
// If no path is given, defaults to public/robots.txt. Exits 0 when
// every check passes, 1 when any fails, and 2 when the file or the
// robots-parser package is missing.
//
// Install dependency first:
//   npm install
//
// Keep the URL lists in sync with the Googlebot entries in
// tests/robots-tests.yaml (the pytest suite checks that they match).

import { existsSync, readFileSync } from 'node:fs';
import { argv, exit } from 'node:process';
import { fileURLToPath } from 'node:url';

// Every URL below must be on this origin: robots-parser answers
// `undefined` for URLs on any other origin.
export const ORIGIN = 'https://www.example.com';
export const USER_AGENT = 'Googlebot';

export const MUST_BE_CRAWLABLE = [
  '/',
  '/products/',
  '/products/category/shoes',
  '/blog/',
  '/sitemap.xml',
  '/static/app.css',
  '/static/app.js',
].map((path) => ORIGIN + path);

export const MUST_BE_BLOCKED = [
  '/admin/',
  '/admin/users',
  '/cart',
  '/account/settings',
  '/search?q=anything',
].map((path) => ORIGIN + path);

// Run every check against a parsed robots.txt (anything with
// robots-parser's isAllowed(url, ua)). Returns failure messages.
export function runChecks(robots, {
  crawlable = MUST_BE_CRAWLABLE,
  blocked = MUST_BE_BLOCKED,
  userAgent = USER_AGENT,
} = {}) {
  const failures = [];
  const verdict = (url) => {
    const allowed = robots.isAllowed(url, userAgent);
    if (allowed === undefined) {
      failures.push(`${url} is not on ${ORIGIN}, so robots-parser cannot check it`);
    }
    return allowed;
  };
  for (const url of crawlable) {
    if (verdict(url) === false) failures.push(`${url} should be crawlable by ${userAgent}`);
  }
  for (const url of blocked) {
    if (verdict(url) === true) failures.push(`${url} should be blocked for ${userAgent}`);
  }
  return failures;
}

async function main(robotsFile) {
  if (!existsSync(robotsFile)) {
    console.error(`FAIL: robots.txt not found at ${robotsFile}`);
    return 2;
  }
  let robotsParser;
  try {
    ({ default: robotsParser } = await import('robots-parser'));
  } catch {
    console.error('FAIL: the robots-parser package is not installed; run `npm install`.');
    return 2;
  }
  const robots = robotsParser(`${ORIGIN}/robots.txt`, readFileSync(robotsFile, 'utf8'));
  const failures = runChecks(robots);
  for (const message of failures) console.error(`FAIL: ${message}`);
  if (failures.length > 0) {
    console.error(`\n${failures.length} robots.txt check(s) failed`);
    return 1;
  }
  console.log('OK: all robots.txt checks passed');
  return 0;
}

if (argv[1] && fileURLToPath(import.meta.url) === argv[1]) {
  exit(await main(argv[2] || 'public/robots.txt'));
}
