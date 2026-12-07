// node:test suite for facet-filter.example.js. No install step: the
// browser globals it uses (window, history, document, fetch) are
// replaced with small stand-ins.
import assert from "node:assert/strict";
import { beforeEach, test } from "node:test";

import {
  applyFilter,
  fetchAndRenderFilteredResults,
  initFacetFilters,
} from "./facet-filter.example.js";

let pushes;
let requests;
let listeners;

const settle = () => new Promise((resolve) => setImmediate(resolve));

function deferredResponse(request, body, ok = true) {
  request.resolve({ ok, status: ok ? 200 : 500, json: async () => body });
}

beforeEach(() => {
  pushes = [];
  requests = [];
  listeners = {};
  const location = { href: "https://shop.test/category/shoes?color=red&page=5" };
  globalThis.window = {
    location,
    addEventListener(type, fn) { listeners[`window:${type}`] = fn; },
  };
  globalThis.history = {
    pushState(_state, _title, url) {
      pushes.push(String(url));
      location.href = String(url);
    },
  };
  globalThis.fetch = (url, { signal } = {}) => new Promise((resolve, reject) => {
    const request = { url, signal, resolve };
    requests.push(request);
    signal?.addEventListener("abort", () => {
      reject(Object.assign(new Error("aborted"), { name: "AbortError" }));
    });
  });
});

test("changing a filter updates the URL once and resets the page", async () => {
  const rendered = [];
  const done = applyFilter("color", "black", { render: (d) => rendered.push(d) });
  assert.deepEqual(pushes, ["https://shop.test/category/shoes?color=black"]);
  assert.equal(requests[0].url, "/api/products?color=black");
  deferredResponse(requests[0], { items: ["a"] });
  await done;
  assert.deepEqual(rendered, [{ items: ["a"] }]);
});

test("selecting the active value adds no history entry and no request", async () => {
  await applyFilter("color", "red");
  assert.deepEqual(pushes, []);
  assert.deepEqual(requests, []);
});

test("a slow older response never overwrites newer results", async () => {
  const rendered = [];
  const render = (d) => rendered.push(d);
  const older = fetchAndRenderFilteredResults(new URLSearchParams("color=black"), { render });
  const newer = fetchAndRenderFilteredResults(new URLSearchParams("color=white"), { render });
  assert.equal(requests[0].signal.aborted, true);
  deferredResponse(requests[1], "white");
  deferredResponse(requests[0], "black");
  await Promise.all([older, newer]);
  assert.deepEqual(rendered, ["white"]);
});

test("a failed fetch rejects with the status", async () => {
  const done = fetchAndRenderFilteredResults(new URLSearchParams("color=black"));
  deferredResponse(requests[0], null, false);
  await assert.rejects(done, /filter fetch failed: 500/);
});

test("clicks and back/forward are wired up, and errors go to onError", async () => {
  let clickHandler;
  const controls = {
    addEventListener(type, fn) { clickHandler = fn; },
    contains: () => true,
  };
  globalThis.document = { querySelector: (sel) => (sel === "#facets" ? controls : null) };
  const errors = [];
  const rendered = [];
  initFacetFilters({ onError: (e) => errors.push(e.message), render: (d) => rendered.push(d) });

  const button = { dataset: { facet: "size", value: "10" } };
  clickHandler({ target: { closest: () => button } });
  assert.deepEqual(pushes, ["https://shop.test/category/shoes?color=red&size=10"]);
  deferredResponse(requests[0], null, false);
  await settle();
  assert.deepEqual(errors, ["filter fetch failed: 500"]);

  listeners["window:popstate"]();
  assert.equal(requests[1].url, "/api/products?color=red&size=10");
  deferredResponse(requests[1], "ok");
  await settle();
  assert.deepEqual(rendered, ["ok"]);
});
