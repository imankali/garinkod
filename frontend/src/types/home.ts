import type { Category, ProductList } from './shop';
import type { MarketplaceListing, Storefront, StorefrontPost } from './storefront';
import type { SiteArticleCard } from './content';

/** One paginated slice, shaped like the DRF list endpoints the rails used. */
export interface HomePage<T> {
  count: number;
  results: T[];
}

/** Everything the home page's shelves render, in one response from /api/home/. */
export interface HomePayload {
  categories: Category[];
  products: {
    amazing_offers: HomePage<ProductList>;
    best_sellers: HomePage<ProductList>;
    newest: HomePage<ProductList>;
    best_rated: HomePage<ProductList>;
    by_category: Record<string, HomePage<ProductList>>;
  };
  storefronts: Storefront[];
  listings: {
    bestsellers: MarketplaceListing[];
    discounted: MarketplaceListing[];
    newest: MarketplaceListing[];
  };
  articles: SiteArticleCard[];
  stories: StorefrontPost[];
}
