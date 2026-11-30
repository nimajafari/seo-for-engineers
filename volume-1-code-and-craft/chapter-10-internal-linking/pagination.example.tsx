// pagination.example.tsx
//
// Reference numbered-pagination React component for the pattern
// described in Chapter 10 of SEO for Engineers, Volume 1. Renders
// crawlable <a href> links for first, last, current ± 2, with
// ellipses in between. The first page renders without a `?page=`
// query parameter so the canonical landing form is /category, not
// /category?page=1.
//
// Why numbered (not just prev/next). Googlebot following only
// prev/next must walk every page in the sequence to reach deep
// content, so page n sits n - 1 clicks from page 1. Numbered links
// give the crawler direct paths to first, last, and a window around
// the current page: with a window of 2, each click can move two pages
// from either end, which cuts the deepest page to roughly a quarter of
// the series length. For long series, link to a few more pages (every
// 10th, say) to cut it further.
//
// A one-page gap is rendered as the page link itself rather than an
// ellipsis, since an ellipsis standing in for a single page hides a
// link for no space saved. A baseUrl that already has a query string
// (/search?q=boots) gets &page=N, not a second "?".
//
// Usage:
//
//   import { Pagination } from './pagination.example';
//
//   <Pagination
//     currentPage={3}
//     totalPages={42}
//     baseUrl="/products/category"
//   />
//
// Reference: SEO for Engineers, Volume 1, Chapter 10.

export interface PaginationProps {
  currentPage: number;
  totalPages: number;
  /** e.g. "/products/category"; gets `?page=N` (or `&page=N`) for N > 1 */
  baseUrl: string;
}

export function Pagination({
  currentPage,
  totalPages,
  baseUrl,
}: PaginationProps) {
  if (totalPages < 1) return null;

  const getPageUrl = (page: number): string => {
    if (page === 1) return baseUrl;
    return `${baseUrl}${baseUrl.includes('?') ? '&' : '?'}page=${page}`;
  };

  /**
   * Generate the window of page numbers to render: always first and
   * last, plus current ± windowSize, with `ellipsis` between the
   * windows when there is a gap.
   */
  const getPageNumbers = (): (number | 'ellipsis')[] => {
    const pages: (number | 'ellipsis')[] = [];
    const windowSize = 2;

    pages.push(1);

    const rangeStart = Math.max(2, currentPage - windowSize);
    const rangeEnd = Math.min(totalPages - 1, currentPage + windowSize);

    // A gap of exactly one page shows that page, not an ellipsis.
    if (rangeStart === 3) pages.push(2);
    else if (rangeStart > 3) pages.push('ellipsis');
    for (let i = rangeStart; i <= rangeEnd; i++) {
      pages.push(i);
    }
    if (rangeEnd === totalPages - 2) pages.push(totalPages - 1);
    else if (rangeEnd < totalPages - 2) pages.push('ellipsis');

    if (totalPages > 1) pages.push(totalPages);

    return pages;
  };

  return (
    <nav aria-label="Pagination">
      {currentPage > 1 && (
        <a href={getPageUrl(currentPage - 1)} rel="prev">
          Previous
        </a>
      )}
      {getPageNumbers().map((page, index) =>
        page === 'ellipsis' ? (
          <span key={`ellipsis-${index}`} aria-hidden="true">
            …
          </span>
        ) : (
          <a
            key={page}
            href={getPageUrl(page)}
            aria-current={page === currentPage ? 'page' : undefined}
          >
            {page}
          </a>
        ),
      )}
      {currentPage < totalPages && (
        <a href={getPageUrl(currentPage + 1)} rel="next">
          Next
        </a>
      )}
    </nav>
  );
}
