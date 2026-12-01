"""Project-wide middleware: CSRF issuance, API cache policy and compression.

Three things live here, each because a failure mode is invisible to a view test.

1. ``IssueCsrfCookieMiddleware`` — the SPA authenticates with a cookie and
   echoes a CSRF token, so the server must hand that token out. It used to ask
   for one on *every* request, which planted ``Set-Cookie`` on every response
   and made the catalogue impossible for a shared cache to store. The token is
   now issued where it is actually needed: to a caller who presents the auth
   cookie, and on any unsafe method. ``/api/auth/csrf/`` is the explicit way to
   ask for one at boot.

2. ``ApiCachePolicyMiddleware`` — a public read-only catalogue response may be
   kept briefly by a shared cache; everything else under ``/api/`` is
   ``private, no-store``. The default is the safe one, so a new endpoint cannot
   leak a cart into a CDN by forgetting to do anything.

3. ``BrotliGZipMiddleware`` — ``Content-Encoding: br`` (gzip fallback) for
   dynamic responses. WhiteNoise already serves precompressed static files; a
   reverse proxy usually compresses too. This is the fallback that keeps the win
   when the proxy does not, and the only layer that can serve brotli for API
   JSON.
"""

import gzip

from django.conf import settings
from django.middleware.csrf import get_token
from django.utils.cache import patch_vary_headers

try:  # whitenoise[brotli] installs this; gzip still works without it.
    import brotli
except ImportError:  # pragma: no cover - the runtime requirement installs it
    brotli = None

SAFE_METHODS = frozenset({"GET", "HEAD", "OPTIONS", "TRACE"})
API_PREFIX = "/api/"


class IssueCsrfCookieMiddleware:
    """Hand out the CSRF cookie the SPA must echo, but only when it is needed.

    Ordering: this runs *after* `django.middleware.csrf.CsrfViewMiddleware` in
    `MIDDLEWARE`, and it asks for the token on the way *out*. Response hooks
    unwind in reverse, so `CsrfViewMiddleware.process_response` — which is what
    actually writes the cookie — runs after this one and sees the request flag
    `get_token()` just set. (Calling it on the way in, as this middleware used
    to, also works; doing it here keeps the request phase free of a write the
    request may not need.)

    Who gets the cookie — and only when the browser does not already hold a
    usable one, because re-sending it unconditionally would put ``Set-Cookie``
    back on every response and undo the public cache:

    * any unsafe method — the response is the browser's cue that a token
      exists, and a login/registration POST is how a new session gets one;
    * any request carrying the auth cookie — that browser will have to echo
      the token on its next write, whether or not its current request is safe.

    Who does not: an anonymous safe GET. That is the whole catalogue's traffic,
    and a cookie on those responses is what prevented a shared cache from
    storing them at all. A guest adding to a cart is unaffected: the guest-cart
    path is unauthenticated, so nothing enforces CSRF on it.
    """

    def __init__(self, get_response):
        self.get_response = get_response

    def __call__(self, request):
        response = self.get_response(request)
        if self._needs_token(request):
            get_token(request)
        return response

    @staticmethod
    def _needs_token(request) -> bool:
        # ``process_request`` sets CSRF_COOKIE only when the browser already
        # presented a token it could unmask. Calling ``get_token()`` on top of
        # that would force ``CSRF_COOKIE_NEEDS_UPDATE`` and re-send the cookie
        # on every response — which is how a signed-in visitor ended up with an
        # uncacheable catalogue as well.
        if request.META.get("CSRF_COOKIE"):
            return False
        if request.method not in SAFE_METHODS:
            return True
        return bool(request.COOKIES.get(settings.AUTH_COOKIE_NAME))


class ApiCachePolicyMiddleware:
    """Write one explicit cache policy onto every ``/api/`` response.

    Public responses are the ones a view marked with
    ``shop.caching.public_cached``; they are advertised as cacheable for a
    short, configurable window and lose ``Vary: Cookie``, because the session is
    only *read* by DRF's authenticators and never changes the body (a test
    asserts anonymous and authenticated payloads are identical).

    Two guards make the opt-in safe:

    * a response that sets any cookie is downgraded to ``private, no-store`` —
      it is per-visitor no matter what the view said;
    * anything not marked is ``private, no-store``, so cart, session, profile
      and every future endpoint are uncacheable by default.

    Ordering: this sits at the top of ``MIDDLEWARE``, so its response hook runs
    after SessionMiddleware has added ``Vary: Cookie``, after CSRF has decided
    whether to set a cookie, and after compression has set
    ``Vary: Accept-Encoding``. That is the only position where it can see the
    final response.
    """

    def __init__(self, get_response):
        self.get_response = get_response
        self.public_cache_control = (
            f"public, max-age={settings.API_PUBLIC_CACHE_MAX_AGE}, "
            f"s-maxage={settings.API_PUBLIC_CACHE_S_MAX_AGE}, "
            f"stale-while-revalidate={settings.API_PUBLIC_CACHE_STALE_WHILE_REVALIDATE}"
        )

    def __call__(self, request):
        response = self.get_response(request)
        if not request.path.startswith(API_PREFIX):
            return response

        if getattr(response, "_public_cache", False):
            if response.status_code == 200 and not response.cookies:
                response["Cache-Control"] = self.public_cache_control
                _drop_vary_cookie(response)
            else:
                # A cookie or a non-200 answer: keep the response, refuse the
                # shared cache. Silently dropping Set-Cookie would break the
                # caller to win a cache hit.
                response["Cache-Control"] = "private, no-store"
        elif not response.has_header("Cache-Control"):
            # A view that already stated a stricter policy keeps it.
            response["Cache-Control"] = "private, no-store"

        return response


def _drop_vary_cookie(response):
    """Remove ``Cookie`` from ``Vary``, leaving the other axes intact."""
    vary = response.get("Vary", "")
    parts = [part.strip() for part in vary.split(",") if part.strip()]
    kept = [part for part in parts if part.lower() != "cookie"]
    if len(kept) == len(parts):
        return
    if kept:
        response["Vary"] = ", ".join(kept)
    else:
        del response["Vary"]


class BrotliGZipMiddleware:
    """Compress dynamic responses with brotli, falling back to gzip.

    Static files are handled by WhiteNoise, which serves them already
    precompressed and with their own ``Content-Encoding``; this middleware is
    placed below it, so it never sees them. Responses that are already encoded,
    streamed, too small to be worth it, or of a type that is compressed by
    definition (images, fonts, archives) are passed through untouched.
    """

    COMPRESSIBLE_TYPES = (
        "text/",
        "application/json",
        "application/javascript",
        "application/xml",
        "application/rss+xml",
        "application/atom+xml",
        "image/svg+xml",
    )

    def __init__(self, get_response):
        self.get_response = get_response
        self.min_length = settings.COMPRESSION_MIN_LENGTH
        self.brotli_quality = settings.COMPRESSION_BROTLI_QUALITY

    def __call__(self, request):
        response = self.get_response(request)
        if not settings.COMPRESSION_ENABLED:
            return response
        return self._compress(request, response)

    def _compress(self, request, response):
        # Not worth compressing: errors with no body, redirects, streams.
        if response.streaming or not (200 <= response.status_code < 300):
            return response
        if response.status_code in (204, 206):
            return response
        if response.has_header("Content-Encoding"):
            patch_vary_headers(response, ("Accept-Encoding",))
            return response
        if "no-transform" in response.get("Cache-Control", "").lower():
            return response

        content_type = response.get("Content-Type", "").split(";", 1)[0].strip().lower()
        if not content_type.startswith(self.COMPRESSIBLE_TYPES):
            return response

        content = response.content
        if len(content) < self.min_length:
            return response

        encoding = _negotiate_encoding(request.META.get("HTTP_ACCEPT_ENCODING", ""))
        if encoding is None:
            return response

        if encoding == "br":
            payload = brotli.compress(content, quality=self.brotli_quality)
        else:
            payload = gzip.compress(content, compresslevel=6)

        response.content = payload
        response["Content-Encoding"] = encoding
        response["Content-Length"] = len(payload)
        patch_vary_headers(response, ("Accept-Encoding",))
        # A compressed body is a different entity for the same URL, so the
        # strong validator can no longer be strong (RFC 9110 §8.8.1).
        etag = response.get("ETag")
        if etag and not etag.startswith("W/"):
            response["ETag"] = f"W/{etag}"
        return response


def _negotiate_encoding(header: str):
    """Pick brotli or gzip from ``Accept-Encoding``, honouring q=0."""
    if not header:
        return None
    accepted = {}
    for part in header.split(","):
        token, _, params = part.strip().partition(";")
        token = token.strip().lower()
        if not token:
            continue
        quality = 1.0
        params = params.strip()
        if params.startswith("q="):
            try:
                quality = float(params[2:])
            except ValueError:
                quality = 0.0
        accepted[token] = quality

    if brotli is not None and accepted.get("br", 0) > 0:
        return "br"
    if accepted.get("gzip", 0) > 0:
        return "gzip"
    return None
