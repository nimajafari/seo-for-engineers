const TRACKING_PARAMS = [
  'utm_source', 'utm_medium', 'utm_campaign', 'utm_term', 'utm_content',
  'utm_id', 'utm_source_platform', 'utm_creative_format', 'utm_marketing_tactic',
  'gclid', 'gclsrc', 'dclid', 'wbraid', 'gbraid',
  'fbclid', 'fb_ref', 'fb_source',
  'msclkid',
  'mc_cid', 'mc_eid',
  'twclid', 'li_fat_id', 'igshid',
  'yclid', '_openstat',
  'ref', 'source', '_ga', '_gl', 'mkt_tok', 'oly_anon_id',
  'hsCtaTracking', '_hsenc', '_hsmi',
  'ck_subscriber_id', 'vero_id', 'sb_referer_host',
];

const TRACKING_PARAM_SET = new Set(TRACKING_PARAMS);

// The name of one raw `name=value` query pair, percent-decoded the way
// URLSearchParams would decode it, so `utm%5Fsource` still matches.
function paramName(pair) {
  const raw = pair.split('=', 1)[0].replaceAll('+', ' ');
  try {
    return decodeURIComponent(raw);
  } catch {
    return raw;
  }
}

// Return the URL with tracking parameters removed, or null when there
// are none. The pairs that stay are kept byte for byte: rebuilding the
// query through URLSearchParams would re-encode them (`/` to `%2F`,
// `%20` to `+`, `?flag` to `?flag=`) and redirect to yet another
// variant of the URL instead of the canonical one.
function stripTrackingParams(href) {
  const url = new URL(href);
  if (!url.search) return null;
  const pairs = url.search.slice(1).split('&');
  const kept = pairs.filter((pair) => !TRACKING_PARAM_SET.has(paramName(pair)));
  if (kept.length === pairs.length) return null;
  url.search = kept.some((pair) => pair !== '') ? `?${kept.join('&')}` : '';
  return url.toString();
}

export default {
  async fetch(request) {
    // Only GET/HEAD are safe to 301-redirect. Other methods (POST,
    // PUT, PATCH, DELETE) would have their body silently dropped by
    // most clients on a 301, so we pass them through unchanged.
    if (request.method !== 'GET' && request.method !== 'HEAD') {
      return fetch(request);
    }

    const cleanUrl = stripTrackingParams(request.url);
    if (cleanUrl === null) {
      return fetch(request);
    }

    // Short max-age so a TRACKING_PARAMS update propagates within an
    // hour. A 301 is already cached aggressively by browsers; pinning
    // it for a full day compounds that and slows rollback.
    return new Response(null, {
      status: 301,
      headers: {
        'Location': cleanUrl,
        'Cache-Control': 'public, max-age=3600',
      },
    });
  },
};