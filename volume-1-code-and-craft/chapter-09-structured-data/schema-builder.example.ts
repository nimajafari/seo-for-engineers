// schema-builder.example.ts
//
// Reference TypeScript builder for the structured-data pattern
// described in Chapter 9 of SEO for Engineers, Volume 1.
//
// The builder pattern centralizes the mapping between application
// data models and Schema.org types. Each builder owns its required-
// field validation and its enumeration mapping, and serializeJsonLd()
// owns sanitization, so the rest of the application never assembles
// raw JSON-LD by hand. Builders return `null` (not an incomplete
// object) when required fields are missing, on the principle that it
// is always better to emit no structured data than invalid structured
// data.
//
// Usage:
//
//   import { ProductSchemaBuilder, BreadcrumbSchemaBuilder, serializeJsonLd }
//     from './schema-builder.example.ts';
//
//   const productSchema = new ProductSchemaBuilder().build(product);
//   if (productSchema) {
//     html += `<script type="application/ld+json">${serializeJsonLd(productSchema)}</script>`;
//   }
//
// Differences from the chapter version:
//   - Escaping happens once, on the serialized JSON, in
//     serializeJsonLd(). Escaping each field before JSON.stringify
//     doubles the backslash, so a product named "Tom & Jerry" reaches
//     Google as the literal text "Tom & Jerry".
//   - description is included only when present (the chapter version
//     crashes if description is undefined).
//   - mapAvailability includes Discontinued, matching the chapter's
//     Django _availability_url helper and the structured-data-
//     extractor.py validator in this directory. An unknown status
//     skips the schema instead of declaring OutOfStock, which would
//     contradict a page that shows the product in stock.
//   - A product with no image URL, or a non-numeric price, is skipped:
//     Google requires both, and structured-data-extractor.py reports
//     either as high severity.
//
// Reference: SEO for Engineers, Volume 1, Chapter 9.

/**
 * Escapes serialized JSON so it cannot break out of the surrounding
 * <script> tag. `<`, `>`, and `&` become <, >, and &,
 * which JSON parsers decode back to the original characters, so the
 * value Google reads is unchanged. U+2028 and U+2029 are escaped too, for
 * consumers that evaluate the block as JavaScript. This is the Failure
 * Mode 8 defense from Chapter 9.
 *
 * Apply it to the output of JSON.stringify, never to individual string
 * values before serializing.
 */
export function escapeJsonLd(json: string): string {
  return json
    .replace(/</g, '\\u003c')
    .replace(/>/g, '\\u003e')
    .replace(/&/g, '\\u0026')
    .replace(/\u2028/g, '\\u2028')
    .replace(/\u2029/g, '\\u2029');
}

/** JSON.stringify plus escapeJsonLd: the text to put inside the <script> tag. */
export function serializeJsonLd(schema: Record<string, unknown>): string {
  return escapeJsonLd(JSON.stringify(schema));
}

export interface ProductImage {
  url?: string;
}

export interface ProductPageData {
  name: string;
  sku: string;
  description?: string;
  brand?: string;
  gtin?: string;
  images: ProductImage[];
  canonicalUrl: string;
  currency: string;
  price: number;
  availability: string;
  reviewCount: number;
  averageRating?: number;
}

export interface BreadcrumbData {
  label: string;
  url: string;
}

export interface SchemaBuilder<T> {
  build(data: T): Record<string, unknown> | null;
}

const AVAILABILITY: Record<string, string> = {
  in_stock: 'https://schema.org/InStock',
  out_of_stock: 'https://schema.org/OutOfStock',
  preorder: 'https://schema.org/PreOrder',
  backorder: 'https://schema.org/BackOrder',
  discontinued: 'https://schema.org/Discontinued',
};

export class ProductSchemaBuilder implements SchemaBuilder<ProductPageData> {
  build(data: ProductPageData): Record<string, unknown> | null {
    // Refuse to generate incomplete structured data. The chapter's
    // strict rule: every required Google field must be present, or
    // we emit nothing.
    const images = (data.images ?? []).map((img) => img.url).filter((url): url is string => !!url);
    const availability = this.mapAvailability(data.availability);
    const missing = [
      !data.name && 'name',
      !Number.isFinite(data.price) && 'price',
      images.length === 0 && 'image',
      !availability && `a known availability (got "${data.availability}")`,
    ].filter(Boolean);
    if (missing.length) {
      // eslint-disable-next-line no-console
      console.warn(
        `Structured data skipped for product ${data.sku}: missing ${missing.join(', ')}`,
      );
      return null;
    }

    const schema: Record<string, unknown> = {
      '@context': 'https://schema.org',
      '@type': 'Product',
      name: data.name,
      sku: data.sku,
      image: images,
    };

    if (data.description) {
      schema.description = data.description;
    }
    if (data.brand) {
      schema.brand = { '@type': 'Brand', name: data.brand };
    }
    if (data.gtin) {
      schema.gtin13 = data.gtin;
    }

    schema.offers = {
      '@type': 'Offer',
      url: data.canonicalUrl,
      priceCurrency: data.currency,
      price: data.price,
      availability,
      itemCondition: 'https://schema.org/NewCondition',
    };

    if (data.reviewCount > 0 && data.averageRating) {
      schema.aggregateRating = {
        '@type': 'AggregateRating',
        ratingValue: Math.round(data.averageRating * 10) / 10,
        reviewCount: data.reviewCount,
      };
    }

    return schema;
  }

  // The Schema.org URL for an application stock status, or null when
  // the status has no mapping.
  mapAvailability(status: string): string | null {
    return Object.hasOwn(AVAILABILITY, status) ? AVAILABILITY[status] : null;
  }
}

export class BreadcrumbSchemaBuilder
  implements SchemaBuilder<BreadcrumbData[]>
{
  build(data: BreadcrumbData[]): Record<string, unknown> | null {
    if (!data.length) {
      return null;
    }
    return {
      '@context': 'https://schema.org',
      '@type': 'BreadcrumbList',
      // Labels are page-derived (category names, titles); serializeJsonLd()
      // escapes them along with everything else.
      itemListElement: data.map((item, index) => ({
        '@type': 'ListItem',
        position: index + 1,
        name: item.label,
        item: item.url,
      })),
    };
  }
}
