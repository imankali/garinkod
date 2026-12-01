// frontend/src/components/home/HomeMagazine.tsx

import { Link } from 'react-router';
import { useQuery } from '@tanstack/react-query';
import { ArrowLeft, Newspaper } from 'lucide-react';

import ArticleCard from '../article/ArticleCard';
import { articlesApi } from '../../api/services';
import { useHomeData } from './HomeData';

/**
 * «مجله کشاورزی گرین کود» — the magazine block that used to live inside
 * ContentRails, extracted as its own component so the home page's rails and
 * its editorial block evolve independently.
 *
 * The block removes itself when nothing is published; an empty magazine on a
 * home page reads as a broken page.
 */
export default function HomeMagazine() {
  const home = useHomeData();
  const fromPayload = home?.fromPayload ?? false;
  const sharedArticles = home?.payload?.articles;
  const { data: fetchedArticles = [] } = useQuery({
    queryKey: ['home-magazine'],
    queryFn: async () => (await articlesApi.getAll({ limit: 4 })).data,
    staleTime: 10 * 60 * 1000,
    enabled: !fromPayload,
  });
  const articles = sharedArticles ?? fetchedArticles;

  if (!articles.length) return null;

  return (
    // Unframed, like every other home panel — the magazine used to sit in its
    // own heavy bordered box, which on the page read as a different component
    // family from the unframed rails above and below it. The featured article
    // anchors the block; the rest are compact rows that run two-up on wide
    // phones so the block stays one screen tall instead of four stacked rows.
    <section aria-labelledby="home-magazine-title" className="py-6 sm:py-8">
      <div className="mb-4 flex flex-wrap items-center justify-between gap-2">
        <h2
          id="home-magazine-title"
          className="flex items-center gap-2 text-fluid-xl font-extrabold text-slate-900 dark:text-white"
        >
          <Newspaper size={20} className="text-emerald-700 dark:text-lime-300" aria-hidden="true" />
          مجله کشاورزی گرین کود
        </h2>
        <Link
          to="/blog"
          className="inline-flex min-h-11 items-center gap-1 text-fluid-sm font-bold text-emerald-700 transition hover:text-emerald-900 dark:text-lime-300"
        >
          همه مقاله‌ها
          <ArrowLeft size={16} aria-hidden="true" />
        </Link>
      </div>

      <div className="grid gap-4 lg:grid-cols-2">
        <ArticleCard article={articles[0]!} />
        <div className="grid content-start gap-3 sm:grid-cols-2 lg:grid-cols-1">
          {articles.slice(1).map((article) => (
            <ArticleCard key={article.id} article={article} variant="row" />
          ))}
        </div>
      </div>
    </section>
  );
}
