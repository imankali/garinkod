// frontend/src/components/home/RankedRail.tsx

import { useQuery } from '@tanstack/react-query';
import { ChevronLeft, type LucideIcon } from 'lucide-react';
import { Link } from 'react-router';

import { productsApi } from '../../api/services';
import type { ProductList, ProductQueryParams } from '@/types/shop';
import OfferRail from './OfferRail';
import { useHomeData } from './HomeData';

/**
 * The one horizontal product rail of the home page, reused by every ranked
 * list («پرفروش‌ترین کالاها», «تازه‌های انبار», «بیشترین امتیاز خریداران»).
 *
 * One component, three rankings: each instance passes its own `ordering`
 * (a real ordering field on /api/products/), so the ranking is always
 * computed by the API and can never drift from what farmers actually buy.
 * All three look and scroll identically — the round arrows come from
 * OfferRail, the same rail the flash-deal panel uses.
 *
 * The section removes itself when the API returns nothing: an empty rail on
 * a home page reads as a broken page.
 */
export default function RankedRail({
  railId,
  title,
  hint,
  icon: Icon,
  params,
  moreTo,
  moreLabel = 'دیدن همه',
}: {
  railId: string;
  title: string;
  hint: string;
  icon: LucideIcon;
  params: ProductQueryParams;
  moreTo: string;
  moreLabel?: string;
}) {
  // The three home rankings are part of the shared payload; anywhere else this
  // rail still owns its query.
  const home = useHomeData();
  const fromPayload = home?.fromPayload ?? false;
  const shared = home?.payload && railId in home.payload.products
    ? home.payload.products[railId as 'best_sellers' | 'newest' | 'best_rated']
    : undefined;

  const { data, isLoading } = useQuery({
    queryKey: ['home-ranked-rail', railId],
    queryFn: () => productsApi.getAll({ ...params, page_size: 10 }),
    staleTime: 5 * 60 * 1000,
    enabled: !fromPayload,
  });

  const products = shared?.results ?? data?.data.results ?? [];

  if (fromPayload ? !shared : isLoading) {
    return (
      <div className="page-shell py-6 sm:py-8">
        <div role="status" aria-busy="true" aria-label={`در حال بارگذاری ${title}`}>
          <div className="h-6 w-40 animate-pulse rounded bg-slate-100 dark:bg-emerald-900/50" />
          <div className="mt-3 flex gap-3 overflow-hidden" aria-hidden="true">
            {[0, 1, 2, 3].map((item) => (
              <div
                key={item}
                className="rail-card h-52 animate-pulse rounded-xl bg-slate-100 dark:bg-emerald-900/50"
              />
            ))}
          </div>
        </div>
      </div>
    );
  }
  if (!products.length) return null;

  return (
    <section
      aria-labelledby={`ranked-rail-${railId}`}
      className="scroll-mt-[calc(var(--header-height,72px)+1rem)]"
    >
      <div className="page-shell py-6 sm:py-8">
        <div className="flex flex-wrap items-center gap-3">
          <Icon size={22} className="shrink-0 text-emerald-700 dark:text-lime-300" aria-hidden="true" />
          <h2
            id={`ranked-rail-${railId}`}
            className="text-fluid-xl font-extrabold text-slate-900 dark:text-white"
          >
            {title}
          </h2>
          <span className="text-fluid-xs text-slate-500 dark:text-emerald-200">{hint}</span>
          <Link
            to={moreTo}
            className="ms-auto inline-flex min-h-11 items-center gap-1 py-1 text-fluid-sm font-bold text-emerald-700 transition hover:text-emerald-900 dark:text-lime-300"
          >
            {moreLabel}
            <ChevronLeft size={16} aria-hidden="true" />
          </Link>
        </div>
        <OfferRail products={products as ProductList[]} inset={false} />
      </div>
    </section>
  );
}
