// generate-hreflang-variants.example.ts
//
// Framework-agnostic TypeScript helper that derives the hreflang
// variant URLs for the current page from its path and locale,
// described in Chapter 11 of SEO for Engineers, Volume 1.
//
// Use this when locale URLs follow a consistent pattern, where the
// slug is the same across locales and only the leading locale
// segment changes:
//
//   /en/product/widget    /de/product/widget    /fr/product/widget
//
// If your site translates slugs per locale (/de/produkt/widget
// rather than /de/product/widget), this pattern-based helper does
// not work. The variant mapping must come from the CMS or database
// in that case. The chapter discusses this trade-off explicitly.
//
// Usage with the Next.js App Router Metadata API:
//
//   import type { Metadata } from "next";
//   import { generateHreflangVariants } from "./generate-hreflang-variants.example";
//
//   export async function generateMetadata({ params }): Promise<Metadata> {
//     const { locale, slug } = await params;
//     const variants = generateHreflangVariants(
//       `/${locale}/product/${slug}`, locale,
//     );
//     return {
//       alternates: {
//         languages: {
//           ...Object.fromEntries(variants.map((v) => [v.locale, v.url])),
//           "x-default": `https://example.com/product/${slug}`,
//         },
//       },
//     };
//   }
//
// Reference: SEO for Engineers, Volume 1, Chapter 11.

export const SUPPORTED_LOCALES = [
  "en",
  "de",
  "fr",
  "es",
  "ja",
  "en-gb",
  "en-us",
] as const;

export const DEFAULT_LOCALE = "en";
export const BASE_URL = "https://example.com";

export interface LocaleVariant {
  locale: string;
  url: string;
}

export type SupportedLocale = (typeof SUPPORTED_LOCALES)[number];

/** Type guard for a [locale] route segment. */
export function isSupportedLocale(value: string): value is SupportedLocale {
  return (SUPPORTED_LOCALES as readonly string[]).includes(value);
}

/**
 * Derive the full set of hreflang variant URLs for the current page.
 *
 * The rest of the path is kept exactly as given, trailing slash
 * included, so the variant for currentLocale is the page's own URL and
 * matches its canonical. Pass the path without a query string.
 *
 * @param currentPath    The full request path including the leading
 *                       locale segment, e.g. "/de/product/widget".
 * @param currentLocale  The locale segment of currentPath, e.g. "de".
 *                       Throws if currentPath does not start with it,
 *                       rather than emitting /en/de/... URLs.
 * @param availableLocales  Locales to emit variants for. Defaults to
 *                          SUPPORTED_LOCALES. Pass a subset when a
 *                          page is only published in some locales.
 */
export function generateHreflangVariants(
  currentPath: string,
  currentLocale: string,
  availableLocales: readonly string[] = SUPPORTED_LOCALES,
): LocaleVariant[] {
  const prefix = `/${currentLocale}`;
  const rest = currentPath.slice(prefix.length);
  if (!currentPath.startsWith(prefix) || (rest !== "" && !rest.startsWith("/"))) {
    throw new Error(
      `generateHreflangVariants: "${currentPath}" does not start with the locale segment "${prefix}"`,
    );
  }

  return availableLocales.map((locale) => ({
    locale,
    url: `${BASE_URL}/${locale}${rest}`,
  }));
}
