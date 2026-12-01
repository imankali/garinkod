// Pages Function: proxy /api/* to the Django API origin.
//
// The SPA talks to a same-origin /api (src/api/client.ts). On Cloudflare
// Pages there is no Django process, so this catch-all forwards every
// /api request to the backend origin configured in the API_ORIGIN Pages
// secret (set via `wrangler pages secret put API_ORIGIN` or the dashboard).
//
// The proxy is deliberately transparent: same method, headers and body,
// no caching (commerce data must never be cached at the edge), and
// Set-Cookie passes through so sessions work across the domain.
export async function onRequest(context: {
  request: Request;
  env: { API_ORIGIN?: string };
}) {
  const origin = context.env.API_ORIGIN;
  if (!origin) {
    return new Response(
      JSON.stringify({ detail: 'API_ORIGIN is not configured on this Pages project.' }),
      { status: 502, headers: { 'content-type': 'application/json' } },
    );
  }

  const url = new URL(context.request.url);
  const target = `${origin.replace(/\/+$/, '')}${url.pathname}${url.search}`;

  const headers = new Headers(context.request.headers);
  headers.delete('host');
  headers.set('x-forwarded-host', url.host);
  headers.set('x-forwarded-proto', 'https');

  try {
    const upstream = await fetch(target, {
      method: context.request.method,
      headers,
      body: context.request.body,
      redirect: 'manual',
      // @ts-expect-error - duplex is required when streaming a body
      duplex: 'half',
    });

    const response = new Response(upstream.body, {
      status: upstream.status,
      statusText: upstream.statusText,
    });
    // Pass every upstream header through, then pin the cache policy.
    upstream.headers.forEach((value, key) => {
      if (key.toLowerCase() === 'content-encoding') return; // let fetch decode
      response.headers.set(key, value);
    });
    response.headers.set('cache-control', 'no-store');
    return response;
  } catch {
    return new Response(
      JSON.stringify({ detail: 'API upstream unreachable.' }),
      { status: 502, headers: { 'content-type': 'application/json' } },
    );
  }
}
