// frontend/src/components/home/HomeData.tsx
//
// The home page's shelves share one request instead of one per shelf.
//
// Every component below still knows how to fetch its own slice — that is what
// its unit tests exercise and what keeps the components usable elsewhere — but
// on the home route the provider supplies all of them from `/api/home/`, so
// opening the shop window costs one round trip rather than eighteen.
//
// The context is deliberately optional: a component rendered outside the home
// page (or in a test) gets `null` and falls back to its own query.

import { createContext, useContext, type ReactNode } from 'react';
import { useQuery } from '@tanstack/react-query';

import { homeApi } from '../../api/services';
import type { HomePayload } from '@/types/home';

interface HomeDataValue {
  payload: HomePayload | null;
  isLoading: boolean;
  /** The provider owns this data: either loaded, or on its way. Shelves must
   *  not fire their own fallback request while this is true. */
  fromPayload: boolean;
}

const HomeDataContext = createContext<HomeDataValue | null>(null);

export function HomeDataProvider({ children }: { children: ReactNode }) {
  const { data, isLoading } = useQuery({
    queryKey: ['home-payload'],
    queryFn: async () => (await homeApi.get()).data,
    staleTime: 5 * 60 * 1000,
    gcTime: 10 * 60 * 1000,
  });

  return (
    <HomeDataContext.Provider
      value={{ payload: data ?? null, isLoading, fromPayload: Boolean(data) || isLoading }}
    >
      {children}
    </HomeDataContext.Provider>
  );
}

/** `null` outside the home page, where each component falls back to its own query. */
export function useHomeData(): HomeDataValue | null {
  return useContext(HomeDataContext);
}
