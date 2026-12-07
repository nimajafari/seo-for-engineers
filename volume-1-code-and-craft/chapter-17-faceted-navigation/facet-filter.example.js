/**
 * facet-filter.example.js
 *
 * Reference implementation of Strategy 3 from Chapter 17 of
 * SEO for Engineers, Volume 1: the "JavaScript-rendered filters /
 * History API middle ground" pattern.
 *
 * The point of this pattern is a deliberate asymmetry. Filter
 * controls are <button> elements carrying data-facet / data-value
 * attributes, NOT <a href> links. Googlebot follows <a href> links
 * and reads XHR responses it observes during rendering, but it does
 * not click buttons or type into inputs, so it never discovers the
 * filtered URL as a crawlable link. Meanwhile real users still get a
 * shareable, bookmarkable URL (via history.pushState) and a working
 * back button (via the popstate handler). The filtered URL space is
 * therefore invisible to the crawler by construction, not by a
 * fragile robots.txt or noindex rule.
 *
 * The crucial discipline (see the chapter's "Asymmetry Risk"
 * section): the set of crawlable URLs is a product-level constraint.
 * If any later feature renders the filter state into an <a href>, a
 * sitemap entry, or an ItemList, the URLs become crawlable again and
 * this strategy silently fails. Keep facet controls link-free.
 *
 * Expected markup (controls are buttons, never <a href>):
 *
 *   <div id="facets">
 *     <button type="button" data-facet="color" data-value="black">
 *       Black (127)
 *     </button>
 *     <button type="button" data-facet="size" data-value="10">
 *       Size 10 (54)
 *     </button>
 *   </div>
 *   <div id="results"><!-- rendered result list --></div>
 *
 * Reference: SEO for Engineers, Volume 1, Chapter 17, Strategy 3.
 */

// Query parameters reset whenever the filter set changes: page 5 of
// the old result set is not page 5 of the new one, and may not exist.
export const RESET_ON_FILTER_CHANGE = ["page"];

let inFlight = null;

/**
 * Apply a single facet to the current URL and re-render the results.
 *
 * Updates the address bar via history.pushState (so the view is
 * shareable and bookmarkable) without triggering a full navigation,
 * then asks the data layer to fetch and render the filtered set.
 * Selecting the value that is already active does nothing, so it does
 * not add a duplicate history entry.
 *
 * @param {string} facet  The facet name, e.g. "color".
 * @param {string} value  The facet value, e.g. "black".
 * @param {object} [options]  Passed to fetchAndRenderFilteredResults.
 * @returns {Promise<void>}  Settles when the results are rendered.
 */
export function applyFilter(facet, value, options = {}) {
  const url = new URL(window.location.href);
  if (url.searchParams.get(facet) === value) {
    return Promise.resolve();
  }
  url.searchParams.set(facet, value);
  for (const name of RESET_ON_FILTER_CHANGE) {
    url.searchParams.delete(name);
  }

  // pushState records a history entry so the back button works and
  // the URL is shareable; it does not issue an HTTP request and does
  // not create a crawlable link.
  history.pushState({ facet, value }, "", url);

  return fetchAndRenderFilteredResults(url.searchParams, options);
}

function reportFilterError(error) {
  console.error("facet filter failed", error);
}

/**
 * Wire up event delegation and back/forward handling. Call once on
 * page load. A single listener on the container handles every facet
 * button, including buttons added to the DOM later.
 *
 * @param {object} [options]
 * @param {string} [options.controlsSelector="#facets"]  Container
 *   whose [data-facet][data-value] buttons drive filtering.
 * @param {(error: Error) => void} [options.onError]  Called when a
 *   filter fetch fails; defaults to console.error.
 * @param {(data: unknown) => void} [options.render]  Renders a result
 *   set; defaults to renderResults.
 */
export function initFacetFilters({
  controlsSelector = "#facets",
  onError = reportFilterError,
  render = renderResults,
} = {}) {
  const controls = document.querySelector(controlsSelector);
  if (controls) {
    controls.addEventListener("click", (event) => {
      const button = event.target.closest("[data-facet][data-value]");
      if (button && controls.contains(button)) {
        applyFilter(button.dataset.facet, button.dataset.value, { render }).catch(onError);
      }
    });
  }

  // Re-render when the user navigates back/forward through the
  // filter history. Without this, the back button changes the URL
  // but leaves the stale result set on screen.
  window.addEventListener("popstate", () => {
    fetchAndRenderFilteredResults(new URL(window.location.href).searchParams, { render })
      .catch(onError);
  });
}

/**
 * Fetch the filtered result set and render it into the page.
 *
 * A newer call aborts the request of an older one, so a slow response
 * for a filter the user has already moved on from can never overwrite
 * the current results. An aborted call resolves without rendering.
 *
 * This is the application-specific boundary: pass your own render
 * function (or replace renderResults). It must NOT emit <a href> links to filtered URLs, or
 * the crawler-invisibility property of this whole strategy is lost.
 *
 * @param {URLSearchParams} searchParams  Active facet selection.
 * @param {object} [options]
 * @param {(data: unknown) => void} [options.render]  Defaults to renderResults.
 * @returns {Promise<void>}
 */
export async function fetchAndRenderFilteredResults(searchParams, { render = renderResults } = {}) {
  inFlight?.abort();
  const controller = new AbortController();
  inFlight = controller;

  let data;
  try {
    const response = await fetch(`/api/products?${searchParams.toString()}`, {
      headers: { Accept: "application/json" },
      signal: controller.signal,
    });
    if (!response.ok) {
      throw new Error(`filter fetch failed: ${response.status}`);
    }
    data = await response.json();
  } catch (error) {
    if (controller.signal.aborted) return;
    throw error;
  } finally {
    if (inFlight === controller) inFlight = null;
  }
  if (controller.signal.aborted) return;

  render(data);
}

/**
 * Application-specific rendering. Render data.items into #results
 * using buttons/text, never <a href> to filtered URLs.
 *
 * @param {unknown} data  The parsed JSON response.
 */
export function renderResults(data) {
  void data;
}
