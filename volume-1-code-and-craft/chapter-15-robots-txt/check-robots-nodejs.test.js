// Tests for check-robots-nodejs.mjs. Most use a stand-in for
// robots-parser, so they run with no npm install; the ones that need
// the real parser are skipped until `npm install` has been run.
import assert from 'node:assert/strict';
import { test } from 'node:test';

let robotsParser;
try {
  ({ default: robotsParser } = await import('robots-parser'));
} catch {
  robotsParser = undefined;
}
const needsParser = { skip: robotsParser ? false : 'robots-parser is not installed; run `npm install`' };

import {
  MUST_BE_BLOCKED,
  MUST_BE_CRAWLABLE,
  ORIGIN,
  runChecks,
} from './check-robots-nodejs.mjs';

// isAllowed like robots-parser's: undefined for another origin.
function fakeRobots(blockedPaths) {
  return {
    isAllowed(url) {
      const parsed = new URL(url);
      if (parsed.origin !== ORIGIN) return undefined;
      const path = parsed.pathname + parsed.search;
      return !blockedPaths.some((prefix) => path.startsWith(prefix));
    },
  };
}

const SHIPPING = ['/admin/', '/cart', '/account/', '/search'];

test('the shipping rules pass', () => {
  assert.deepEqual(runChecks(fakeRobots(SHIPPING)), []);
});

test('a staging file fails every crawlable URL', () => {
  const failures = runChecks(fakeRobots(['/']));
  assert.equal(failures.length, MUST_BE_CRAWLABLE.length);
  assert.match(failures[0], /should be crawlable/);
});

// readFileSync(file, 'utf8') keeps a leading BOM. If the parser did
// not skip it, the first User-agent line would be lost, the group
// would vanish and this staging file would pass as crawlable.
test('a BOM does not hide a staging Disallow: /', needsParser, () => {
  const robots = robotsParser(`${ORIGIN}/robots.txt`, '﻿User-agent: *\nDisallow: /\n');
  const failures = runChecks(robots);
  assert.equal(failures.length, MUST_BE_CRAWLABLE.length);
  for (const message of failures) assert.match(message, /should be crawlable/);
});

test('a missing rule fails the blocked URL', () => {
  const failures = runChecks(fakeRobots(['/admin/', '/account/', '/search']));
  assert.deepEqual(failures, [`${ORIGIN}/cart should be blocked for Googlebot`]);
});

test('a URL on another origin fails instead of passing as blocked', () => {
  const failures = runChecks(fakeRobots(SHIPPING), {
    crawlable: [],
    blocked: ['https://example.com/admin/'],
  });
  assert.equal(failures.length, 1);
  assert.match(failures[0], /not on https:\/\/www\.example\.com/);
});

test('every URL is on the configured origin', () => {
  for (const url of [...MUST_BE_CRAWLABLE, ...MUST_BE_BLOCKED]) {
    assert.equal(new URL(url).origin, ORIGIN, url);
  }
});
