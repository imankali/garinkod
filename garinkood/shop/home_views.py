"""One round trip for the home page.

The shop window used to be assembled by the browser: four product rails, one
request per catalogue department, the featured storefronts, three marketplace
ad rows, the magazine and the stories strip — eighteen separate calls on every
cold load, each paying its own connection and middleware cost before the page
could paint.

This endpoint answers all of them together. It deliberately reuses the same
viewsets and serializers the individual endpoints use instead of hand-writing
new queries: a rail that serialises its rows here the way the catalogue would
have is the only way the two can never disagree, and it keeps the prefetch/N+1
work already done on those querysets.

Sizes are fixed and small — this is a shop window, not an export.
"""

from django.utils import timezone
from rest_framework import permissions
from rest_framework.decorators import api_view, permission_classes
from rest_framework.response import Response

from . import api_views, content_views, marketplace_views
from .filters import ProductFilter
from .listing_filters import apply_listing_filters
from .schema import documented_api

# Matches the rails' `page_size` and the marketplace rows on the home page.
RAIL_SIZE = 10
SECTION_SIZE = 8  # the home rail shows eight cards per department
LISTING_SIZE = 5
STORY_SIZE = 20
MAGAZINE_SIZE = 4
STOREFRONT_SIZE = 12


def _view(cls, request, action='list'):
    """A viewsets instance wired to ``request`` just enough to reuse its work.

    The alternative — copying the queryset, prefetches and serializer choices
    into this module — is exactly how two endpoints drift apart.
    """
    view = cls()
    view.request = request
    view.action = action
    view.format_kwarg = None
    view.kwargs = {}
    return view


def _product_rail(view, ordering, filters=None):
    queryset = view.get_queryset()
    if filters:
        queryset = queryset.filter(**filters)
    ordered = queryset.order_by(ordering)
    rows = list(ordered[:RAIL_SIZE])
    return {'count': ordered.count(), 'results': view.get_serializer(rows, many=True).data}


@documented_api
@api_view(['GET'])
@permission_classes([permissions.AllowAny])
def home_payload(request):
    product_view = _view(api_views.ProductViewSet, request)

    categories_view = _view(api_views.CategoryViewSet, request)
    categories = categories_view.get_serializer(
        categories_view.get_queryset(), many=True
    ).data

    products = {
        'amazing_offers': _product_rail(
            product_view, '-discount_percent', {'discount_percent__gt': 0}
        ),
        'best_sellers': _product_rail(product_view, '-sales_count'),
        'newest': _product_rail(product_view, '-publish'),
        'best_rated': _product_rail(product_view, '-avg_rating'),
        'by_category': {},
    }

    # Only departments that actually stock something; an empty section is
    # removed by the client anyway, and this keeps the payload from carrying
    # seven empty page objects.
    default_products = product_view.get_queryset()
    for category in categories:
        if not category.get('product_count'):
            continue
        faceted = ProductFilter(
            data={'category': category['slug']}, queryset=default_products
        )
        section = faceted.qs
        rows = list(section.order_by('-publish')[:SECTION_SIZE])
        products['by_category'][category['slug']] = {
            'count': section.count(),
            'results': product_view.get_serializer(rows, many=True).data,
        }

    storefront_view = _view(marketplace_views.StorefrontDirectoryViewSet, request)
    storefronts = storefront_view.get_serializer(
        storefront_view.get_queryset()[:STOREFRONT_SIZE], many=True
    ).data

    listing_view = _view(api_views.MarketplaceListingViewSet, request)
    listing_base = listing_view.get_queryset()

    def listing_rail(ordering, extra=None):
        params = {'in_stock': '1', **(extra or {})}
        rows = apply_listing_filters(listing_base, params).order_by(ordering)
        return listing_view.get_serializer(list(rows[:LISTING_SIZE]), many=True).data

    listings = {
        'bestsellers': listing_rail('-sales_count'),
        'discounted': listing_rail('-discount_percent', {'has_discount': '1'}),
        'newest': listing_rail('-created_at'),
    }

    article_view = _view(content_views.SiteArticleViewSet, request)
    articles = article_view.get_serializer(
        list(article_view.get_queryset()[:MAGAZINE_SIZE]), many=True
    ).data

    post_view = _view(api_views.StorefrontPostViewSet, request)
    stories = post_view.get_serializer(
        list(
            post_view.get_queryset()
            .filter(post_type='story', expires_at__gt=timezone.now())
            .order_by('-created_at')[:STORY_SIZE]
        ),
        many=True,
    ).data

    return Response({
        'categories': categories,
        'products': products,
        'storefronts': storefronts,
        'listings': listings,
        'articles': articles,
        'stories': stories,
    })
