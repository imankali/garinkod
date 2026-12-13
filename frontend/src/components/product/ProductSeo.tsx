/**
 * SEO chrome for the product page: <title>/meta/canonical/OpenGraph/Twitter
 * plus the JSON-LD graph (Product offer, quantity ladder, aggregate rating,
 * breadcrumbs).
 *
 * Extracted from ProductPage so the rendering of the page and the machine-
 * readable contract it publishes are readable in one place each. The numbers
 * published here must stay identical to what the human reads on the page:
 * the payable amount is `discounted_price`, converted to IRR by ×10 because
 * schema.org wants ISO 4217 minor units.
 */
import { Helmet } from "react-helmet-async";

import type { Product } from "@/types/shop";
import type { Comment } from "@/types/content";

interface ProductSeoProps {
  product: Product;
  /** Canonical site origin, `VITE_SITE_URL` or the current origin. */
  siteUrl: string;
  /** Absolute canonical URL of the product page. */
  productUrl: string;
  /** Absolute URL of the cover image. */
  imageUrl: string;
  seoTitle: string;
  seoDescription: string;
  /** Approved reviews, used for the aggregateRating/review graph nodes. */
  visibleReviews: Array<
    Pick<Comment, "rating" | "name" | "body" | "created">
  >;
}

export default function ProductSeo({
  product,
  siteUrl,
  productUrl,
  imageUrl,
  seoTitle,
  seoDescription,
  visibleReviews,
}: ProductSeoProps) {
  const category =
    typeof product.category === "string" ? product.category : product.category?.name;

  const gtinProperty =
    product.gtin && [8, 12, 13, 14].includes(product.gtin.length)
      ? { [`gtin${product.gtin.length}`]: product.gtin }
      : {};
  const priceOnRequest = Boolean(product.price_on_request);

  // Which quantity ladder is published as data. Sorted here rather than
  // trusted from the API: "lowest threshold" is a property the caller should
  // not have to assume about someone else's query order.
  const priceTiers = [...(product.price_tiers ?? [])].sort(
    (a, b) => a.min_quantity - b.min_quantity,
  );
  const cheapestRung = priceTiers[0];

  const structuredData = {
    "@context": "https://schema.org",
    "@graph": [
      {
        "@type": "Product",
        "@id": `${productUrl}#product`,
        name: product.title,
        url: productUrl,
        image: [imageUrl],
        description: seoDescription,
        category,
        ...(product.sku ? { sku: product.sku } : {}),
        ...gtinProperty,
        ...(product.brand
          ? { brand: { "@type": "Brand", name: product.brand } }
          : {}),
        offers: {
          "@type": "Offer",
          url: productUrl,
          // Schema.org expects ISO 4217. Stored/displayed values are تومان,
          // therefore the structured IRR amount is explicitly multiplied by 10.
          priceCurrency: "IRR",
          ...(priceOnRequest
            ? {
                priceSpecification: {
                  "@type": "PriceSpecification",
                  price: undefined,
                  priceCurrency: "IRR",
                },
                availability: "https://schema.org/InStock",
              }
            : {
                // The *discounted* price. This used to publish `product.price`,
                // which is the same mistake the cart was making: every screen a
                // human reads showed `discounted_price` while this — the one
                // thing a machine reads — declared the full amount. One number,
                // published everywhere.
                price: (product.discounted_price ?? product.price) * 10,
                availability: product.is_in_stock
                  ? "https://schema.org/InStock"
                  : "https://schema.org/OutOfStock",
                itemCondition: "https://schema.org/NewCondition",
              }),
          ...(cheapestRung
            ? {
                priceSpecification: {
                  "@type": "UnitPriceSpecification",
                  priceCurrency: "IRR",
                  price: (product.discounted_price ?? product.price) * 10,
                  eligibleQuantity: {
                    "@type": "QuantitativeValue",
                    minValue: cheapestRung.min_quantity,
                    unitCode: "C62",
                  },
                },
              }
            : {}),
        },
        // Only publish an aggregate the platform actually has: a product with
        // no scored review must not advertise empty stars to Google.
        ...(product.rating_summary && product.rating_summary.reviews_count > 0
          ? {
              aggregateRating: {
                "@type": "AggregateRating",
                ratingValue: product.rating_summary.average,
                reviewCount: product.rating_summary.reviews_count,
                bestRating: 5,
                worstRating: 1,
              },
              review: visibleReviews.slice(0, 3).map((review) => ({
                "@type": "Review",
                reviewRating: {
                  "@type": "Rating",
                  ratingValue: review.rating,
                  bestRating: 5,
                  worstRating: 1,
                },
                author: { "@type": "Person", name: review.name },
                reviewBody: review.body.slice(0, 500),
                datePublished: review.created.slice(0, 10),
              })),
            }
          : {}),
      },
      {
        "@type": "BreadcrumbList",
        itemListElement: [
          {
            "@type": "ListItem",
            position: 1,
            name: "گرین کود",
            item: `${siteUrl}/`,
          },
          {
            "@type": "ListItem",
            position: 2,
            name: category || "محصولات",
            item: `${siteUrl}/products`,
          },
          {
            "@type": "ListItem",
            position: 3,
            name: product.title,
            item: productUrl,
          },
        ],
      },
    ],
  };

  return (
    <Helmet>
      <title>{seoTitle}</title>
      <meta name="description" content={seoDescription} />
      <link rel="canonical" href={productUrl} />
      <meta property="og:type" content="product" />
      <meta property="og:title" content={seoTitle} />
      <meta property="og:description" content={seoDescription} />
      <meta property="og:url" content={productUrl} />
      <meta property="og:image" content={imageUrl} />
      {!priceOnRequest && (
        <meta property="product:price:amount" content={String(product.price * 10)} />
      )}
      <meta property="product:price:currency" content="IRR" />
      <meta name="twitter:card" content="summary_large_image" />
      <meta name="twitter:title" content={seoTitle} />
      <meta name="twitter:description" content={seoDescription} />
      <meta name="twitter:image" content={imageUrl} />
      <script type="application/ld+json">{JSON.stringify(structuredData)}</script>
    </Helmet>
  );
}
