"""HTTP cache policy, CSRF issuance and compression, asserted at the boundary.

These are header-level guarantees, so they are checked on the response the
server actually returns rather than on serializer data. A view that emits the
right JSON with the wrong ``Cache-Control`` is either a stale shop (a public
catalogue held too long) or a data leak (one visitor's cart served to another),
and neither shows up in a payload assertion.

The one non-header test here is the pair that pins *why* the public policy is
allowed: the payload must be identical for an anonymous visitor and a signed-in
one, because the cache key deliberately has no ``Cookie`` in it.
"""

import gzip
import json

import brotli
from django.conf import settings
from django.contrib.auth import get_user_model
from django.middleware.csrf import _get_new_csrf_string
from django.test import TestCase, override_settings
from rest_framework.authtoken.models import Token
from rest_framework.test import APIClient

from .models import Category
from .tests_content import make_product

User = get_user_model()


def signed_in_client(user) -> APIClient:
    client = APIClient()
    client.cookies[settings.AUTH_COOKIE_NAME] = Token.objects.create(user=user).key
    return client


@override_settings(SECURE_SSL_REDIRECT=False)
class PublicCatalogueCacheTests(TestCase):
    def setUp(self):
        seller = User.objects.create_user(username="cache-seller")
        self.category = Category.objects.create(name="کود", slug="cache-fertilizer")
        self.product = make_product(
            self.category, seller, slug="cached-product", price=250_000, stock=10
        )

    def test_the_catalogue_list_is_publicly_cacheable(self):
        response = APIClient().get("/api/products/")
        self.assertEqual(response.status_code, 200)

        cache_control = response["Cache-Control"]
        self.assertTrue(cache_control.startswith("public"), cache_control)
        self.assertIn(f"max-age={settings.API_PUBLIC_CACHE_MAX_AGE}", cache_control)
        self.assertIn(f"s-maxage={settings.API_PUBLIC_CACHE_S_MAX_AGE}", cache_control)
        self.assertIn("stale-while-revalidate=", cache_control)

    def test_the_cache_key_does_not_include_cookies(self):
        response = APIClient().get("/api/products/")
        vary = {part.strip().lower() for part in response.get("Vary", "").split(",")}
        self.assertNotIn("cookie", vary)

    def test_every_read_only_catalogue_surface_opts_in(self):
        client = APIClient()
        paths = (
            f"/api/products/{self.product.slug}/",
            "/api/categories/",
            "/api/catalog/index/",
            f"/api/catalog/landing/category/{self.category.slug}/",
            "/api/testimonials/",
            "/api/site/policies/",
        )
        for path in paths:
            with self.subTest(path=path):
                response = client.get(path)
                self.assertEqual(response.status_code, 200, path)
                self.assertTrue(
                    response["Cache-Control"].startswith("public"), response["Cache-Control"]
                )

    def test_an_anonymous_catalogue_get_sets_no_cookie(self):
        # A Set-Cookie makes the response per-visitor and, in practice, keeps
        # every shared cache from storing it.
        response = APIClient(enforce_csrf_checks=True).get("/api/products/")
        self.assertEqual(response.status_code, 200)
        self.assertFalse(response.cookies)

    def test_the_payload_does_not_depend_on_the_caller(self):
        anonymous = APIClient().get("/api/products/?page_size=12")
        authenticated = signed_in_client(User.objects.create_user("cache-buyer")).get(
            "/api/products/?page_size=12"
        )
        self.assertEqual(anonymous.json(), authenticated.json())

    def test_a_signed_in_caller_with_no_csrf_cookie_gets_private(self):
        # The token that browser will have to echo is issued here, at the price
        # of this one response: correctness of writes beats the cache hit.
        response = signed_in_client(User.objects.create_user("cache-writer")).get(
            "/api/products/"
        )
        self.assertIn(settings.CSRF_COOKIE_NAME, response.cookies)
        self.assertEqual(response["Cache-Control"], "private, no-store")

    def test_a_signed_in_caller_who_already_has_the_token_stays_public(self):
        # The fix that keeps a returning buyer on the cached path: once the
        # browser holds a usable token, no Set-Cookie is written and the
        # response is public again.
        client = signed_in_client(User.objects.create_user("cache-warm"))
        client.cookies[settings.CSRF_COOKIE_NAME] = _get_new_csrf_string()
        response = client.get("/api/products/")
        self.assertNotIn(settings.CSRF_COOKIE_NAME, response.cookies)
        self.assertTrue(response["Cache-Control"].startswith("public"))


@override_settings(SECURE_SSL_REDIRECT=False)
class PrivateApiIsNeverCachedTests(TestCase):
    """The three surfaces named in the requirement, plus the default itself."""

    def test_cart_is_private(self):
        response = APIClient().get("/api/cart/")
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response["Cache-Control"], "private, no-store")

    def test_session_probe_is_private(self):
        response = APIClient().get("/api/auth/session/")
        self.assertEqual(response.status_code, 401)
        self.assertEqual(response["Cache-Control"], "private, no-store")

    def test_profile_is_private_even_for_its_owner(self):
        response = signed_in_client(User.objects.create_user("cache-owner")).get("/api/profile/")
        self.assertEqual(response.status_code, 200, response.content)
        self.assertEqual(response["Cache-Control"], "private, no-store")

    def test_a_write_response_is_private(self):
        response = APIClient().post("/api/cart/add/", {}, format="json")
        self.assertEqual(response.status_code, 400)
        self.assertEqual(response["Cache-Control"], "private, no-store")

    def test_an_unmarked_endpoint_is_private_by_default(self):
        # Feature flags are request-aware (waffle can roll out per user), so an
        # unmarked response is exactly the one a shared cache must not keep.
        response = APIClient().get("/api/features/")
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response["Cache-Control"], "private, no-store")


@override_settings(SECURE_SSL_REDIRECT=False)
class CsrfIssuanceIsExplicitTests(TestCase):
    def test_the_dedicated_endpoint_issues_the_cookie(self):
        response = APIClient(enforce_csrf_checks=True).get("/api/auth/csrf/")
        self.assertEqual(response.status_code, 200)
        self.assertIn(settings.CSRF_COOKIE_NAME, response.cookies)
        self.assertTrue(response.json()["csrf_token"])

    def test_an_anonymous_safe_request_does_not_issue_it(self):
        for path in ("/api/products/", "/api/auth/session/"):
            with self.subTest(path=path):
                response = APIClient(enforce_csrf_checks=True).get(path)
                self.assertNotIn(settings.CSRF_COOKIE_NAME, response.cookies)

    def test_a_signed_in_browser_receives_it_on_a_safe_request(self):
        response = signed_in_client(User.objects.create_user("cache-csrf")).get("/api/features/")
        self.assertEqual(response.status_code, 200)
        self.assertIn(settings.CSRF_COOKIE_NAME, response.cookies)

    def test_an_unsafe_request_issues_it_even_when_it_is_refused(self):
        response = APIClient(enforce_csrf_checks=True).post("/api/cart/add/", {}, format="json")
        self.assertEqual(response.status_code, 400)
        self.assertIn(settings.CSRF_COOKIE_NAME, response.cookies)


@override_settings(SECURE_SSL_REDIRECT=False)
class ResponseCompressionTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        seller = User.objects.create_user(username="zip-seller")
        category = Category.objects.create(name="کود", slug="zip-fertilizer")
        for index in range(3):
            make_product(
                category, seller, slug=f"zip-product-{index}", price=100_000 + index, stock=5
            )

    def get(self, accept_encoding: str):
        return APIClient().get(
            "/api/products/?page_size=12", HTTP_ACCEPT_ENCODING=accept_encoding
        )

    def test_brotli_is_preferred_when_the_client_accepts_it(self):
        response = self.get("gzip, br")
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response["Content-Encoding"], "br")
        self.assertIn("accept-encoding", response["Vary"].lower())
        self.assertEqual(int(response["Content-Length"]), len(response.content))

        payload = json.loads(brotli.decompress(response.content))
        self.assertEqual(payload["count"], 3)

    def test_gzip_is_the_fallback(self):
        response = self.get("gzip")
        self.assertEqual(response["Content-Encoding"], "gzip")
        payload = json.loads(gzip.decompress(response.content))
        self.assertEqual(payload["count"], 3)

    def test_nothing_is_encoded_when_the_client_does_not_ask(self):
        response = self.get("identity")
        self.assertFalse(response.has_header("Content-Encoding"))
        self.assertEqual(response.json()["count"], 3)

    def test_a_response_smaller_than_the_threshold_is_left_alone(self):
        response = APIClient().get("/api/site/policies/", HTTP_ACCEPT_ENCODING="br, gzip")
        self.assertEqual(response.status_code, 200)
        self.assertFalse(response.has_header("Content-Encoding"))
