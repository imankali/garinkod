"""The one place that decides whether an API response may be cached.

Two policies, and the second is the one that keeps a shop out of trouble:

* The public read-only catalogue is byte-identical for every caller, so a shared
  cache (a CDN or a reverse proxy) may hold it briefly. A view opts in
  explicitly — with :func:`public_cached` for a function view or
  :class:`PublicCacheMixin` for a viewset — so the claim sits next to the query
  that produces the payload.
* Everything else under ``/api/`` is per-visitor (a cart, a session, a profile,
  an order list) and is marked ``private, no-store`` by
  ``garinkood.middleware.ApiCachePolicyMiddleware``. Default-deny: a new
  endpoint is uncacheable until someone proves otherwise.

Opting in is a claim about the payload, not about the URL: it must not embed
anything that depends on the caller. ``StorefrontSerializer`` carries
``is_following`` / ``is_owner`` / ``has_unseen_stories``, which is why
``/api/home/`` is deliberately *not* marked — it embeds storefronts.

The headers themselves are written once, at the end of the response chain, by
the middleware. That is what lets the same layer that grants public caching
also revoke it when a response plants a cookie (a ``Set-Cookie`` makes the
response per-visitor and, in practice, skips every shared cache).
"""


def public_cached(response):
    """Mark one response as identical for every caller."""
    response._public_cache = True
    return response


class PublicCacheMixin:
    """Opt a DRF viewset into the public catalogue cache policy.

    Only successful safe-method responses are marked. A POST to the same route
    keeps the private default, and an error is never advertised as cacheable.
    """

    def finalize_response(self, request, response, *args, **kwargs):
        response = super().finalize_response(request, response, *args, **kwargs)
        if request.method in ("GET", "HEAD") and response.status_code == 200:
            public_cached(response)
        return response
