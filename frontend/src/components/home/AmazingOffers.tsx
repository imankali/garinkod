// frontend/src/components/home/AmazingOffers.tsx

import { useEffect, useMemo, useState } from 'react';
import { Link } from 'react-router';
import { useQuery } from '@tanstack/react-query';
import { ChevronLeft, Timer, Zap } from 'lucide-react';

import { productsApi } from '../../api/services';
import { toPersianDigits } from '../../utils/normalizeDigits';
import type { ProductList } from '@/types/shop';
import OfferRail from './OfferRail';
import { useHomeData } from './HomeData';

/**
 * «پیشنهادهای شگفت‌انگیز» — the Digikala flash-deal panel, rebuilt for farm
 * supplies: a dark emerald slab, a countdown to midnight, and a horizontally
 * scrollable rail of the deepest live discounts (`has_discount=true`, ordered
 * by discount depth on the server).
 *
 * The countdown is the only timer on the page; it recomputes each second from
 * the local clock (no server round-trips) and is disabled under reduced
 * motion preferences — the deals themselves stay, only the ticking stops.
 */

function secondsUntilMidnight(now: Date): number {
  const midnight = new Date(now);
  midnight.setHours(24, 0, 0, 0);
  return Math.max(0, Math.floor((midnight.getTime() - now.getTime()) / 1000));
}

export default function AmazingOffers() {
  const [remaining, setRemaining] = useState(() => secondsUntilMidnight(new Date()));

  useEffect(() => {
    const reduceMotion = window.matchMedia('(prefers-reduced-motion: reduce)').matches;
    if (reduceMotion) return;
    const timer = window.setInterval(
      () => setRemaining(secondsUntilMidnight(new Date())),
      1000,
    );
    return () => window.clearInterval(timer);
  }, []);

  const hours = Math.floor(remaining / 3600);
  const minutes = Math.floor((remaining % 3600) / 60);
  const seconds = remaining % 60;

  // On the home page the flash deals arrive with the rest of the shop window;
  // elsewhere (and in tests) this component still fetches them itself.
  const home = useHomeData();
  const fromPayload = home?.fromPayload ?? false;
  const shared = home?.payload?.products.amazing_offers.results;

  const { data, isLoading } = useQuery({
    queryKey: ['home-amazing-offers'],
    queryFn: () =>
      productsApi.getAll({ has_discount: true, ordering: '-discount_percent', page_size: 10 }),
    staleTime: 5 * 60 * 1000,
    enabled: !fromPayload,
  });

  const products = useMemo(
    () => (shared ?? data?.data.results ?? []).filter((item: ProductList) => item.discount_percent > 0),
    [shared, data],
  );

  if (fromPayload ? !shared : isLoading) {
    return (
      <div
        className="page-shell py-6 sm:py-8"
        role="status"
        aria-busy="true"
        aria-label="در حال بارگذاری پیشنهادهای شگفت‌انگیز"
      />
    );
  }
  if (!products.length) return null;

  return (
    <section aria-labelledby="amazing-offers-title">
      <div className="page-shell py-6 sm:py-8">
        <div className="flex flex-wrap items-center gap-3">
          <Zap size={22} className="text-rose-600 dark:text-rose-400" aria-hidden="true" />
          <h2 id="amazing-offers-title" className="text-fluid-xl font-extrabold text-slate-900 dark:text-white">
            پیشنهادهای شگفت‌انگیز
          </h2>
          <span className="inline-flex items-center gap-1.5 rounded-full bg-rose-500/90 px-3 py-1 text-fluid-xs font-bold tabular-nums">
            <Timer size={14} aria-hidden="true" />
            <span aria-label="زمان باقی‌مانده تا پایان تخفیف‌ها">
              {toPersianDigits(String(hours).padStart(2, '0'))}:{toPersianDigits(String(minutes).padStart(2, '0'))}:
              {toPersianDigits(String(seconds).padStart(2, '0'))}
            </span>
          </span>
          <Link
            to="/products?collection=discounted"
            className="ms-auto inline-flex min-h-11 items-center gap-1 py-1 text-fluid-sm font-bold text-emerald-700 transition hover:text-emerald-900 dark:text-lime-300 dark:hover:text-white"
          >
            همه تخفیف‌ها
            <ChevronLeft size={16} aria-hidden="true" />
          </Link>
        </div>

        <OfferRail products={products} label="کارت‌های پیشنهادهای شگفت‌انگیز" inset={false} />
      </div>
    </section>
  );
}
