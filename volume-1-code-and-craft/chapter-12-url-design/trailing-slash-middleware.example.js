// trailing-slash-middleware.example.js
//
// Express middleware that enforces the no-trailing-slash convention
// described in Chapter 12 of SEO for Engineers, Volume 1. Any GET or
// HEAD request whose path ends with `/` (other than the root `/`
// itself) is 301-redirected, in one hop, to the same URL with the
// trailing slashes removed. The query string is preserved.
//
// The 301 (permanent) is intentional. A 302 (temporary) would tell
// search engines to keep both URL variants in the index, which is
// the opposite of what trailing-slash normalization is meant to
// accomplish. Other methods are passed through untouched: browsers
// turn a redirected POST into a GET and drop the form body.
//
// Leading slashes are collapsed too. Without that, a request for
// `//evil.example/` would redirect to `//evil.example`, which
// browsers treat as a link to another site (an open redirect).
//
// Apply this middleware as early as possible in the request
// pipeline, before routing and before any handlers that might
// match either form of the URL:
//
//   const express = require("express");
//   const { stripTrailingSlash } = require("./trailing-slash-middleware.example");
//
//   const app = express();
//   app.use(stripTrailingSlash);
//   // ... routes
//
// It also works inside a router mounted at a sub-path, because the
// redirect is built from req.originalUrl.
//
// If your site uses the opposite convention (trailing slashes
// required), this middleware should not be used. Instead, redirect
// the no-slash form to the slash form, and make sure your server
// is configured to do that ONCE, at a single layer (either app
// middleware OR CDN, not both — which is the source of failure
// mode 3 in the chapter).
//
// Reference: SEO for Engineers, Volume 1, Chapter 12.

/**
 * Strip trailing slashes from non-root paths via 301 redirect.
 *
 * @param {import("express").Request} req
 * @param {import("express").Response} res
 * @param {import("express").NextFunction} next
 */
function stripTrailingSlash(req, res, next) {
  if (req.method !== "GET" && req.method !== "HEAD") {
    return next();
  }

  // originalUrl is the full request target, even inside a mounted
  // router, where req.url and req.path are relative to the mount.
  const url = req.originalUrl || req.url;
  const queryStart = url.indexOf("?");
  const path = queryStart === -1 ? url : url.slice(0, queryStart);
  const query = queryStart === -1 ? "" : url.slice(queryStart);

  if (path === "/" || !path.endsWith("/")) {
    return next();
  }

  const newPath = "/" + path.replace(/^\/+/, "").replace(/\/+$/, "");
  res.redirect(301, newPath + query);
}

module.exports = { stripTrailingSlash };
