from contextlib import nullcontext
from decimal import Decimal, InvalidOperation
import hashlib
from datetime import timedelta
import time
from secrets import token_urlsafe
from threading import Lock
from uuid import UUID

from .schema import documented_api
from .caching import PublicCacheMixin
from django.conf import settings
from django.db.models import Avg, Count, Exists, F, Max, OuterRef, Prefetch, Q, Sum
from django.contrib.postgres.search import SearchQuery, SearchVector
from rest_framework import mixins, viewsets, permissions, status
from rest_framework.decorators import action, api_view, permission_classes, throttle_classes
from rest_framework.response import Response
from rest_framework.authtoken.models import Token
from django.contrib.auth import authenticate, login, logout
from django.contrib.auth.models import Group, Permission, User
from django.db import IntegrityError, connection, transaction
from django.http import HttpResponseRedirect
from django.middleware.csrf import get_token
from django.shortcuts import get_object_or_404
from django.utils import timezone
from django_filters.rest_framework import DjangoFilterBackend
from rest_framework.filters import SearchFilter, OrderingFilter
from rest_framework.exceptions import APIException, PermissionDenied, Throttled, ValidationError
from rest_framework.pagination import PageNumberPagination
from waffle import flag_is_active
from drf_spectacular.utils import extend_schema

from .pest_vision import analyze_crop_image
from .filters import ProductFilter
from .listing_filters import apply_listing_filters, category_facet_rows, csv_values, facet_rows
from .search import ResilientProductSearchFilter
# `max_order_quantity` lives with the ladder it derives from, not on the model
# namespace, mirroring how orders.py imports `tiered_price`.
from .models.catalog import max_order_quantity
from .models import (
    Category, Product, Comment, UserAccount, Cart, CartItem, Order, OrderItem, PriceTier,
    ProductPackage, ProductImage, Tag, CommentVote, ReturnPolicySettings,
    CapacitySettings, PresenceBeat,
    ServiceRequest, ProcurementRequest, Storefront, MarketplaceListing,
    PaymentAttempt, AffiliateProfile, AffiliateConversion, FinancialLedgerEntry,
    WithdrawalRequest,
    PlatformFeedback, StorefrontComplaint, VisualSearchRequest, Coupon, Wallet,
    WalletTransaction, StorefrontPost, AdminAuditLog, Location, AgriInput,
    AgriInputDose, StorefrontFollow, StorefrontHighlight, StorefrontHighlightItem,
    StorefrontPostComment, StorefrontPostLike, StorefrontStoryView,
    StorefrontPostSeen,
    UserAccount, Shipment, WebPushSubscription, account_level
)
from .serializers import (
    CategorySerializer, ProductSerializer, ProductListSerializer,
    CommentSerializer, UserAccountSerializer, CartSerializer,
    UserSerializer, RegisterSerializer, OtpRequestSerializer, OtpVerifySerializer,
    CheckoutSerializer, OrderSerializer,
    ServiceRequestSerializer, ProcurementRequestSerializer, StorefrontSerializer,
    MarketplaceListingSerializer, PaymentAttemptSerializer, AffiliateProfileSerializer,
    AffiliateConversionSerializer, FinancialLedgerEntrySerializer, WithdrawalRequestSerializer,
    PlatformFeedbackSerializer,
    StorefrontComplaintSerializer, VisualSearchRequestSerializer, CouponSerializer,
    WalletSerializer, StorefrontPostSerializer, AdminAuditLogSerializer,
    LocationSerializer, AgriInputSerializer, StorefrontHighlightSerializer,
    StorefrontPostCommentSerializer, WebPushSubscriptionSerializer,
    ShipmentTrackingEventSerializer, ShipmentTrackingEventCreateSerializer,
    rating_breakdown,
)
from .management_roles import ROLE_PERMISSIONS
from .payments import (
    PaymentError,
    PaymentProviderError,
    cancel_zarinpal_attempt,
    get_provider,
    provider_options,
    start_zarinpal_payment,
    verify_zarinpal_payment,
)
from .rewards import mark_order_paid_and_reward
from .settlements import (
    record_marketplace_sale, reverse_marketplace_sale, restore_listing_quantities,
    storefront_balances, request_withdrawal, WithdrawalError,
)
from .shipping import (
    ShippingServiceUnavailable, create_initial_shipment, record_tracking_event,
    select_shipping_quote, shipping_options,
)
from . import legal
from .notifications import notify_comment_reply
from .messaging.outbox import enqueue_order_event
from .messaging.otp import (
    OtpAccountError,
    OtpCooldown,
    OtpDeliveryUnavailable,
    OtpRequestLimit,
    OtpVerificationError,
    issue_login_otp,
    otp_public_payload,
    verify_login_otp,
)
from .levels import (
    CAPABILITIES,
    MAXIMUM_LEVEL,
    MINIMUM_LEVEL,
    capabilities_for,
    is_staff_level,
    level_for,
    matrix as level_matrix,
    next_step,
)
from .permissions import IsModerator, IsAdminLevel, IsOwnerLevel
from .phone_numbers import normalize_iranian_mobile
from .slugs import slugify_fa, unique_storefront_slug, unique_listing_slug
from .throttling import (
    LoginRateThrottle, RegisterRateThrottle, OtpRequestRateThrottle,
    OtpVerifyRateThrottle, SearchRateThrottle, CheckoutRateThrottle,
    UploadRateThrottle, FeedbackRateThrottle,
)


class DatabaseAwareSearchFilter(SearchFilter):
    """Use PostgreSQL full-text ranking for titles, SQLite icontains locally."""

    def filter_queryset(self, request, queryset, view):
        terms = self.get_search_terms(request)
        if not terms or connection.vendor != 'postgresql':
            return super().filter_queryset(request, queryset, view)

        query_text = ' '.join(terms).strip()
        search_query = SearchQuery(query_text, config='simple', search_type='plain')
        queryset = queryset.annotate(
            _title_search=SearchVector('title', config='simple')
        )
        condition = Q(_title_search=search_query)
        for field in self.get_search_fields(view, request):
            if field != 'title':
                condition |= Q(**{f'{field}__icontains': query_text})
        return queryset.filter(condition)


class ClientConfigurablePagination(PageNumberPagination):
    """Page size the client may choose, with a ceiling.

    The cap matters: without it a single request could ask for every row and
    turn a paginated endpoint into an accidental full-table export.
    """

    page_size_query_param = 'page_size'
    max_page_size = 48


# SQLite is used for local development only. It permits a single writer, so a
# process-local lock prevents its deferred transactions from upgrading into
# "database is locked" errors under a concurrent local smoke test. PostgreSQL
# relies on normal row locks and never takes this branch.
_SQLITE_CART_WRITE_LOCK = Lock()


def _set_auth_cookie(response, token):
    response.set_cookie(
        settings.AUTH_COOKIE_NAME,
        token.key,
        max_age=settings.AUTH_COOKIE_AGE,
        httponly=True,
        secure=settings.AUTH_COOKIE_SECURE,
        samesite=settings.AUTH_COOKIE_SAMESITE,
        path='/',
    )
    # A hardened preview can refuse to store any third-party cookie, and then no
    # SameSite value helps. Where the preview switch is on under DEBUG, the same
    # credential is also handed to the page, so it can be kept in that frame's own
    # storage and sent as an Authorization header. Production never takes this
    # branch: there the token exists only as an HttpOnly cookie.
    if getattr(settings, 'PREVIEW_IFRAME_COOKIES', False) and settings.DEBUG:
        if isinstance(response.data, dict):
            response.data['preview_token'] = token.key
    return response


def _clear_auth_cookie(response):
    response.delete_cookie(settings.AUTH_COOKIE_NAME, path='/', samesite=settings.AUTH_COOKIE_SAMESITE)
    return response


class MessagingUnavailable(APIException):
    status_code = status.HTTP_503_SERVICE_UNAVAILABLE
    default_detail = 'سرویس ارسال کد موقتاً در دسترس نیست؛ کمی بعد تلاش کنید.'
    default_code = 'messaging_unavailable'


def _generate_affiliate_code() -> str:
    """Generate a short code while respecting the database uniqueness rule."""
    while True:
        code = f"GKAF-{token_urlsafe(5).upper().replace('-', '')}"
        if not AffiliateProfile.objects.filter(code=code).exists():
            return code


# ========================================
# Auth Views
# ========================================

@documented_api
@api_view(['POST'])
@permission_classes([permissions.AllowAny])
@throttle_classes([LoginRateThrottle])
def login_view(request):
    """ورود کاربر"""
    username = request.data.get('username')
    password = request.data.get('password')

    if not username or not password:
        return Response(
            {'error': 'نام کاربری و رمز عبور الزامی است'},
            status=status.HTTP_400_BAD_REQUEST
        )

    user = authenticate(request=request, username=username, password=password)

    if user:
        login(request, user)
        token, created = Token.objects.get_or_create(user=user)

        account = getattr(user, 'account', None)
        response = Response({
            'user': UserSerializer(user).data,
            'account': UserAccountSerializer(account, context={'request': request}).data if account else None,
            'message': 'ورود با موفقیت انجام شد'
        })
        return _set_auth_cookie(response, token)

    return Response(
        {'error': 'نام کاربری یا رمز عبور اشتباه است'},
        status=status.HTTP_401_UNAUTHORIZED
    )


@documented_api
@api_view(['POST'])
@permission_classes([permissions.AllowAny])
@throttle_classes([RegisterRateThrottle])
def register(request):
    """ثبت‌نام کاربر"""
    serializer = RegisterSerializer(data=request.data)

    if serializer.is_valid():
        phone = str(request.data.get('phone', '')).strip()
        if phone:
            try:
                phone = normalize_iranian_mobile(phone)
            except ValueError as exc:
                return Response({'phone': [str(exc)]}, status=status.HTTP_400_BAD_REQUEST)
            if UserAccount.objects.filter(phone=phone).exists():
                return Response(
                    {'phone': ['این شماره موبایل قبلاً برای حساب دیگری ثبت شده است.']},
                    status=status.HTTP_400_BAD_REQUEST,
                )
        try:
            with transaction.atomic():
                user = serializer.save()

                # A level-1 account row already exists (created by the
                # post_save signal); fill optional profile details atomically.
                UserAccount.objects.update_or_create(
                    user=user,
                    defaults={
                        'phone': phone,
                        'gender': request.data.get('gender', 'male'),
                        'address': request.data.get('address', ''),
                    },
                )
                token, _created = Token.objects.get_or_create(user=user)
        except IntegrityError:
            return Response(
                {'phone': ['نام کاربری یا شماره موبایل هم‌زمان توسط حساب دیگری ثبت شد.']},
                status=status.HTTP_400_BAD_REQUEST,
            )

        account = user.account
        response = Response({
            'user': UserSerializer(user).data,
            'account': UserAccountSerializer(account, context={'request': request}).data,
            'message': 'ثبت‌نام با موفقیت انجام شد'
        }, status=status.HTTP_201_CREATED)
        return _set_auth_cookie(response, token)

    return Response(serializer.errors, status=status.HTTP_400_BAD_REQUEST)


@documented_api
@api_view(['POST'])
@permission_classes([permissions.AllowAny])
@throttle_classes([OtpRequestRateThrottle])
def request_login_otp(request):
    """Issue a short-lived OTP without revealing whether an account exists."""

    serializer = OtpRequestSerializer(data=request.data)
    serializer.is_valid(raise_exception=True)
    try:
        result = issue_login_otp(
            serializer.validated_data['phone'],
            requested_ip=request.META.get('REMOTE_ADDR'),
            requested_channel=serializer.validated_data.get('channel', 'auto'),
        )
    except OtpCooldown as exc:
        raise Throttled(wait=exc.wait, detail=str(exc)) from exc
    except OtpRequestLimit as exc:
        raise Throttled(wait=settings.OTP_PHONE_RATE_WINDOW_SECONDS, detail=str(exc)) from exc
    except OtpDeliveryUnavailable as exc:
        raise MessagingUnavailable() from exc
    return Response(otp_public_payload(result), status=status.HTTP_201_CREATED)


@documented_api
@api_view(['POST'])
@permission_classes([permissions.AllowAny])
@throttle_classes([OtpVerifyRateThrottle])
def verify_login_otp_view(request):
    """Consume an OTP and issue the same HttpOnly auth cookie as password login."""

    serializer = OtpVerifySerializer(data=request.data)
    serializer.is_valid(raise_exception=True)
    data = serializer.validated_data
    try:
        user, account, created = verify_login_otp(
            request_id=data['request_id'],
            phone_value=data['phone'],
            code=data['code'],
            first_name=data.get('first_name', ''),
            last_name=data.get('last_name', ''),
        )
    except (OtpVerificationError, OtpAccountError) as exc:
        raise ValidationError(str(exc)) from exc

    # OTP is already verified by the dedicated challenge flow. Explicitly use
    # Django's model backend so adding Axes for password login does not route an
    # OTP-created user through the password-failure backend.
    login(request, user, backend="django.contrib.auth.backends.ModelBackend")
    token, _created = Token.objects.get_or_create(user=user)
    response = Response(
        {
            'user': UserSerializer(user).data,
            'account': UserAccountSerializer(account, context={'request': request}).data,
            'created': created,
            'message': 'ورود با شماره موبایل با موفقیت انجام شد.',
        },
        status=status.HTTP_201_CREATED if created else status.HTTP_200_OK,
    )
    return _set_auth_cookie(response, token)


@documented_api
@api_view(['POST'])
@permission_classes([permissions.IsAuthenticated])
def logout_view(request):
    """خروج کاربر"""
    Token.objects.filter(user=request.user).delete()
    logout(request)
    return _clear_auth_cookie(Response({'message': 'خروج با موفقیت انجام شد'}))


@documented_api
@api_view(['GET'])
@permission_classes([permissions.AllowAny])
def csrf_token(request):
    """Hand the SPA the CSRF token explicitly, instead of on every GET.

    The catalogue is served ``public`` and must not carry ``Set-Cookie``, so the
    middleware no longer plants a token on anonymous safe requests. A browser
    that is about to write asks here once at boot; a browser that is already
    signed in keeps receiving the cookie on every response, because the auth
    cookie it presents is exactly the reason the token is needed.
    """
    return Response({'csrf_token': get_token(request)})


@documented_api
@api_view(['GET'])
@permission_classes([permissions.IsAuthenticated])
def auth_session(request):
    account = getattr(request.user, 'account', None)
    return Response({
        'user': UserSerializer(request.user).data,
        'account': UserAccountSerializer(account).data if account else None,
    })


# ========================================
# Category ViewSet
# ========================================
class CategoryViewSet(PublicCacheMixin, viewsets.ReadOnlyModelViewSet):
    """Departments, with the warehouse's own list and the marketplace's as two scopes.

    ``?scope=marketplace`` is what the storefront composer and the ad filter bar
    ask for: a farmer selling grapes needs a produce department, and the
    warehouse does not stock one. Without a scope the caller gets the warehouse
    list, which is what the home page grid and the catalogue chips want — they
    must not offer a tile that can never contain stock.
    """

    permission_classes = [permissions.AllowAny]
    serializer_class = CategorySerializer
    lookup_field = 'slug'

    def get_queryset(self):
        queryset = Category.objects.prefetch_related('subcategories')
        if self.request.query_params.get('scope', '') != 'marketplace':
            queryset = queryset.exclude(storefront_only=True)
        return queryset


# ========================================
# Product ViewSet
# ========================================
class ProductViewSet(PublicCacheMixin, viewsets.ReadOnlyModelViewSet):
    permission_classes = [permissions.AllowAny]
    queryset = Product.objects.filter(status='published').select_related('category', 'subcategory')
    filter_backends = [DjangoFilterBackend, ResilientProductSearchFilter, OrderingFilter]
    filterset_class = ProductFilter
    search_fields = ['title', 'brand', 'sku']
    ordering_fields = [
        'price', 'publish', 'created', 'sales_count', 'discount_percent',
        'avg_rating', 'reviews_count', 'views',
    ]
    ordering = ['-publish']
    lookup_field = 'slug'
    throttle_classes = [SearchRateThrottle]
    # The home page renders one section per category and asks for each
    # department's products in a single request; ``page_size`` (capped) lets
    # it do that without paging through the default twelve at a time.
    pagination_class = ClientConfigurablePagination

    def get_queryset(self):
        # Star ratings are the one piece of social proof a shopper sorts by, so
        # they are aggregated here rather than fetched per card. Only approved,
        # top-level reviews with a score count; a question is not a rating.
        review_rows = Q(comments__active=True, comments__parent__isnull=True, comments__rating__isnull=False)
        queryset = (
            super()
            .get_queryset()
            .annotate(
                avg_rating=Avg('comments__rating', filter=review_rows),
                reviews_count=Count('comments', filter=review_rows, distinct=True),
            )
        )
        # Ordered so the ladder reads top-to-bottom in one pass, and filtered to
        # the three columns the serializer actually emits. Shared by both
        # branches: a ladder that sorts differently on the detail page than on
        # the card is the kind of inconsistency nobody notices until a buyer
        # complains the two pages disagree.
        price_tier_prefetch = Prefetch(
            'price_tiers',
            queryset=PriceTier.objects.only(
                'id', 'product_id', 'listing_id', 'min_quantity', 'discount_percent',
            ).order_by('min_quantity'),
        )
        # Both list and retrieve render srcset for every image; ``image_variants``
        # is the JSON column those serializers read, and the prefetch machinery
        # itself groups rows by ``product_id``. Leaving either out of ``only()``
        # made it a deferred field, so every image cost one extra row fetch (the
        # tell-tale ``LIMIT 21`` pattern in the query log).
        image_columns = ('image', 'caption', 'order', 'image_variants', 'product_id')
        # TagSerializer renders a per-tag published count; a bare ``'tags'``
        # prefetch serves Tag rows without that attribute, so the serializer
        # fell back to one COUNT per (product, tag) pair on the page. Annotate
        # the prefetched rows once and the serializer reads the attribute.
        tags_prefetch = Prefetch(
            'tags',
            queryset=Tag.objects.annotate(
                published_product_count=Count(
                    'products', filter=Q(products__status='published')
                )
            ),
        )

        if self.action == 'retrieve':
            # The detail page renders the spec table, the gallery and the package
            # picker; prefetch all three instead of one query per row.
            queryset = queryset.prefetch_related(
                Prefetch('images', queryset=ProductImage.objects.only(*image_columns)),
                'packages', tags_prefetch, 'attributes', price_tier_prefetch,
            )
        else:
            # The LIST serializer embeds each card's tags
            # (ProductListSerializer.tags) — without this prefetch that is
            # one M2M query PER ROW on every catalogue page.
            #
            # `price_tiers` is here for exactly the same reason, and it is worth
            # naming the mistake: the ladder was added to ProductListSerializer
            # without a matching prefetch, which silently cost one extra query
            # per row on every catalogue page. A nested `many=True` relation is
            # the easiest way to add an N+1 in DRF, because nothing warns you.
            #
            # `images` and `packages` were the bigger half of the same problem
            # and had been there longer: `image_url`, `image_srcset` and
            # `image_alt_url` are SerializerMethodFields that reach into
            # `obj.images`, and the packaging badge reads `obj.packages`, so a
            # twelve-row page was firing 24 queries that one prefetch removes.
            # Measured by counting queries grouped by table, which is the only
            # way to see this — the total looks plausible either way.
            queryset = queryset.prefetch_related(
                tags_prefetch, 'packages',
                Prefetch('images', queryset=ProductImage.objects.only(*image_columns)),
                price_tier_prefetch,
            )
        return queryset

    def get_serializer_class(self):
        if self.action == 'list':
            return ProductListSerializer
        return ProductSerializer

    def get_object(self):
        """Count a product-page view on the way to serving it.

        One UPDATE instead of a read-modify-write: «پربازدیدترین» has to be a
        ranking that follows traffic, not an exact meter, so a lost update on a
        counter is not worth locking the catalogue row.
        """
        instance = super().get_object()
        if self.action == 'retrieve':
            Product.objects.filter(pk=instance.pk).update(views=F('views') + 1)
            instance.views += 1
        return instance

    @action(detail=False, methods=['get'], url_path='facets')
    def facets(self, request):
        """Facet values (departments, brands, packages, price ceiling) for the shop UI.

        Distinct values come from the published catalogue only, so a filter
        chip can never promise a result set that is empty because it is made of
        drafts.

        Every list is narrowed by the filters already applied *except* its own
        axis: pick a department and the brand dropdown keeps only the brands
        that exist in it, while the department list still shows what else could
        be added next. One rule, applied identically to the ad facets, is what
        lets a single filter bar drive both sources.
        """
        params = request.query_params
        selected_categories = csv_values(params.get('category'))
        selected_subcategories = csv_values(params.get('subcategory'))
        selected_brands = csv_values(params.get('brand'))

        def scoped(*skip):
            """Published products matching every facet except the ones named."""
            queryset = Product.objects.filter(status='published')
            kept = [key for key in ('category', 'subcategory', 'brand', 'package_weight') if key not in skip]
            if 'category' in kept and selected_categories:
                queryset = queryset.filter(
                    Q(category__slug__in=selected_categories)
                    | Q(subcategory__category__slug__in=selected_categories)
                )
            if 'subcategory' in kept and selected_subcategories:
                queryset = queryset.filter(subcategory__slug__in=selected_subcategories)
            if 'brand' in kept and selected_brands:
                from .slugs import slugify_fa

                query = Q()
                for brand in selected_brands:
                    query |= Q(brand__iexact=brand) | Q(brand_slug=slugify_fa(brand))
                queryset = queryset.filter(query)
            if 'package_weight' in kept:
                packages = csv_values(params.get('package_weight'))
                if packages:
                    query = Q()
                    for size in packages:
                        query |= Q(package_weight__iexact=size)
                    queryset = queryset.filter(query)
            return queryset.distinct()

        brands = [
            {'value': row['brand'], 'count': row['total']}
            for row in scoped('brand').exclude(brand='')
            .values('brand').annotate(total=Count('id')).order_by('-total', 'brand')[:60]
        ]
        packages = [
            {'value': row['package_weight'], 'count': row['total']}
            for row in scoped('package_weight').exclude(package_weight='')
            .values('package_weight').annotate(total=Count('id')).order_by('package_weight')[:40]
        ]
        categories = [
            {'value': row['category__slug'], 'label': row['category__name'], 'count': row['total']}
            for row in scoped('category', 'subcategory')
            .exclude(category__isnull=True)
            .values('category__slug', 'category__name')
            .annotate(total=Count('id'))
            .order_by('-total', 'category__name')[:30]
        ]
        subcategory_source = scoped('subcategory')
        if selected_categories:
            subcategory_source = subcategory_source.filter(
                Q(category__slug__in=selected_categories)
                | Q(subcategory__category__slug__in=selected_categories)
            )
        subcategories = [
            {
                'value': row['subcategory__slug'],
                'label': row['subcategory__name'],
                'count': row['total'],
                'category': row['subcategory__category__slug'],
            }
            for row in subcategory_source.exclude(subcategory__isnull=True)
            .values('subcategory__slug', 'subcategory__name', 'subcategory__category__slug')
            .annotate(total=Count('id'))
            .order_by('-total', 'subcategory__name')[:40]
        ]
        price_bound = scoped().aggregate(high=Max('price'))['high'] or 0
        return Response({
            'brands': brands,
            'package_weights': packages,
            'categories': categories,
            'subcategories': subcategories,
            'max_price': int(price_bound),
        })

    @action(detail=False, methods=['get'])
    def featured(self, request):
        featured_products = self.get_queryset().filter(is_featured=True)[:8]
        serializer = ProductListSerializer(featured_products, many=True)
        return Response(serializer.data)

    @action(detail=True, methods=['get'])
    def similar(self, request, slug=None):
        product = self.get_object()
        # Rating annotations come from get_queryset, so the "similar" cards can
        # be sorted by score and still show their stars.
        similar = self.get_queryset().exclude(id=product.id)
        if product.category_id:
            similar = similar.filter(category_id=product.category_id)
        serializer = ProductListSerializer(similar[:4], many=True)
        return Response(serializer.data)

    @action(detail=False, methods=['get'])
    def by_category(self, request):
        category_slug = request.query_params.get('category', None)
        if category_slug:
            products = self.get_queryset().filter(category__slug=category_slug)
            serializer = ProductListSerializer(products, many=True)
            return Response(serializer.data)
        return Response({'error': 'Category slug is required'}, status=400)


# ========================================
# Comment ViewSet
# ========================================
class CommentViewSet(viewsets.ModelViewSet):
    queryset = Comment.objects.filter(active=True, parent=None)
    serializer_class = CommentSerializer
    permission_classes = [permissions.IsAuthenticatedOrReadOnly]
    # A review is user-generated content and must be moderated like the rest.
    http_method_names = ['get', 'post', 'head', 'options']

    def get_queryset(self):
        # ``is_verified_purchase`` would otherwise cost one query per review;
        # Exists() resolves it inside the list query.
        bought = OrderItem.objects.filter(
            order__user=OuterRef('user'),
            product=OuterRef('product'),
            order__payment_status='paid',
        )
        return (
            super()
            .get_queryset()
            .annotate(verified_purchase=Exists(bought))
            .prefetch_related(
                Prefetch(
                    'replies',
                    queryset=(
                        Comment.objects.filter(active=True)
                        .select_related('user')
                        .annotate(verified_purchase=Exists(bought))
                    ),
                    to_attr='active_replies',
                )
            )
        )

    def perform_create(self, serializer):
        user = self.request.user if self.request.user.is_authenticated else None
        comment = serializer.save(user=user, active=True)
        # A reply to someone's review or question is sent to the unified inbox,
        # exactly as a reply under a storefront post is. Without this the answer
        # to a farmer's question sits on a product page they may never reopen.
        if comment.parent_id:
            notify_comment_reply(comment)

    @action(detail=False, methods=['get'])
    def by_product(self, request):
        product_slug = request.query_params.get('product', None)
        if product_slug:
            product = get_object_or_404(Product, slug=product_slug)
            comments = self.get_queryset().filter(product=product)
            serializer = self.get_serializer(comments, many=True)
            return Response(serializer.data)
        return Response({'error': 'Product slug is required'}, status=400)

    @staticmethod
    def _visitor_key(request) -> str:
        """A stable, non-reversible identity for a guest's vote.

        Anonymous reviews are read by far more people than write them, so voting
        has to work without an account — but it must not be free for a bot to
        refresh a page and inflate a review either.
        """
        if request.user.is_authenticated:
            return ''
        seed = f"{request.session.session_key or ''}|{request.META.get('REMOTE_ADDR', '')}"
        return hashlib.sha256(seed.encode('utf-8')).hexdigest()[:64]

    @action(detail=True, methods=['post'], permission_classes=[permissions.AllowAny],
            throttle_classes=[FeedbackRateThrottle])
    def helpful(self, request, pk=None):
        """Cast, flip or withdraw the visitor's vote on a review.

        ``value`` is ``+1`` (helpful) or ``-1`` (not helpful); omitting it
        toggles a ``+1`` vote, which keeps the original one-button client
        behaviour. Repeating the same direction withdraws the vote. The tallies
        are recomputed from the rows rather than trusted from the request, so a
        client cannot post a score of its own; ``helpful_count`` keeps the SUM
        so existing readers and the ordering column stay meaningful, and the
        response carries the up/down split the new UI renders.
        """
        comment = self.get_object()
        raw = request.data.get('value', 1)
        try:
            direction = 1 if int(raw) >= 0 else -1
        except (TypeError, ValueError):
            direction = 1
        user = request.user if request.user.is_authenticated else None
        votes = CommentVote.objects.filter(comment=comment)
        if user:
            votes = votes.filter(user=user)
        else:
            votes = votes.filter(user__isnull=True, visitor_key=self._visitor_key(request))
        existing = votes.first()
        if existing and existing.value == direction:
            existing.delete()  # same button twice = withdraw
        elif existing:
            existing.value = direction
            existing.save(update_fields=['value'])  # flip
        else:
            CommentVote.objects.create(
                comment=comment, user=user,
                visitor_key=self._visitor_key(request), value=direction,
            )
        mine = votes.first()
        my_value = mine.value if mine else (None if existing is None else direction)
        # Recompute both tallies from the rows.
        ups = CommentVote.objects.filter(comment=comment, value=1).count()
        downs = CommentVote.objects.filter(comment=comment, value=-1).count()
        Comment.objects.filter(pk=comment.pk).update(helpful_count=ups - downs)
        return Response({
            'voted': my_value is not None,
            'my_value': my_value,
            'helpful_count': ups - downs,
            'up_count': ups,
            'down_count': downs,
        })

    @action(detail=True, methods=['post'], permission_classes=[permissions.AllowAny],
            throttle_classes=[FeedbackRateThrottle])
    def report(self, request, pk=None):
        """Flag a review for a human to look at.

        Nothing is hidden on the spot: the flag marks it and a row lands in the
        feedback inbox staff already read, which is the difference between a
        report and a mute button.
        """
        comment = self.get_object()
        reason = str(request.data.get('reason', '')).strip()[:1000]
        comment.is_reported = True
        comment.save(update_fields=['is_reported', 'updated'])
        PlatformFeedback.objects.create(
            user=request.user if request.user.is_authenticated else None,
            name=getattr(request.user, 'get_full_name', lambda: '')() or '',
            kind='other',
            subject=f"گزارش دیدگاه روی «{comment.product.title}»",
            message=(
                f"دیدگاه شماره {comment.pk} از «{comment.name}» گزارش شده است.\n"
                f"نشانی دیدگاه: /products/{comment.product.slug}\n\n"
                f"متن دیدگاه:\n{comment.body[:1200]}\n\n"
                + (f"دلیل گزارش: {reason}" if reason else 'دلیلی ثبت نشده است.')
            ),
        )
        return Response({'reported': True})

    @action(detail=False, methods=['get'])
    def rating_summary(self, request):
        """Average score, review count and star histogram for one product."""
        product_slug = request.query_params.get('product', None)
        if not product_slug:
            return Response({'error': 'Product slug is required'}, status=400)
        product = get_object_or_404(Product, slug=product_slug)
        average, count, distribution = rating_breakdown(product)
        return Response({
            'average': round(float(average), 2) if average else 0,
            'reviews_count': count,
            'distribution': distribution,
        })


# ========================================
# Cart ViewSet - ✅ اصلاح شده با پشتیبانی از Guest Cart
# ========================================
class CartViewSet(viewsets.ViewSet):
    """
    سبد خرید با پشتیبانی از کاربران مهمان (Guest)
    """
    serializer_class = CartSerializer
    permission_classes = [permissions.AllowAny]  # ✅ AllowAny برای guest cart

    def _get_or_create_cart(self, request):
        """دریافت یا ساخت سبد خرید (با پشتیبانی از session برای مهمان)"""
        if request.user.is_authenticated:
            cart, created = Cart.objects.get_or_create(user=request.user)
            # Merge guest cart if exists
            session_id = request.session.session_key
            if session_id:
                guest_cart = Cart.objects.filter(
                    session_id=session_id
                ).exclude(user__isnull=False).first()
                if guest_cart and guest_cart.id != cart.id:
                    for guest_item in guest_cart.items.select_related('product', 'listing'):
                        # A row references either a product or a listing; merge
                        # on whichever it is and cap at what is still available.
                        lookup = (
                            {'listing': guest_item.listing}
                            if guest_item.listing_id
                            else {'product': guest_item.product}
                        )
                        cart_item, created = CartItem.objects.get_or_create(
                            cart=cart, **lookup, defaults={'quantity': guest_item.quantity}
                        )
                        if not created:
                            new_qty = cart_item.quantity + guest_item.quantity
                            cart_item.quantity = max(min(new_qty, guest_item.available_quantity), 1)
                            cart_item.save(update_fields=['quantity'])
                    guest_cart.delete()
            return cart
        else:
            if not request.session.session_key:
                request.session.create()
            session_id = request.session.session_key
            cart, created = Cart.objects.get_or_create(session_id=session_id)
            return cart

    def list(self, request):
        """دریافت سبد خرید"""
        sqlite_lock = _SQLITE_CART_WRITE_LOCK if connection.vendor == 'sqlite' else nullcontext()
        with sqlite_lock:
            cart = self._get_or_create_cart(request)
            serializer = CartSerializer(cart, context={'request': request})
            return Response(serializer.data)

    @action(detail=False, methods=['post'])
    def add(self, request):
        """افزودن محصول به سبد خرید"""
        product_id = request.data.get('product_id')
        if product_id in (None, ''):
            return Response({'error': 'product_id الزامی است'}, status=status.HTTP_400_BAD_REQUEST)

        try:
            product_id = int(product_id)
            quantity = int(request.data.get('quantity', 1))
        except (TypeError, ValueError):
            return Response(
                {'error': 'شناسه محصول و تعداد باید عدد صحیح باشند'},
                status=status.HTTP_400_BAD_REQUEST,
            )

        if quantity < 1:
            return Response({'error': 'تعداد باید حداقل ۱ باشد'}, status=status.HTTP_400_BAD_REQUEST)

        product = get_object_or_404(Product, id=product_id, status='published')
        if not product.is_in_stock:
            return Response({'error': 'این محصول موجود نیست'}, status=status.HTTP_400_BAD_REQUEST)

        # An optional packaging: the price, the stock and the minimum order all
        # follow the bag that was picked, not the product row.
        package = None
        package_id = request.data.get('package_id')
        if package_id not in (None, ''):
            try:
                package = ProductPackage.objects.filter(pk=int(package_id), product=product).first()
            except (TypeError, ValueError):
                return Response(
                    {'error': 'شناسه بسته‌بندی نامعتبر است.'}, status=status.HTTP_400_BAD_REQUEST
                )
            if package is None:
                return Response(
                    {'error': 'این بسته‌بندی به این کالا مرتبط نیست.'}, status=status.HTTP_400_BAD_REQUEST
                )
        else:
            package = product.default_package

        limit = package.effective_stock if package else product.stock
        minimum = package.min_order_quantity if package else product.min_order_quantity
        if minimum > 1 and quantity < minimum:
            return Response(
                {
                    'error': f'حداقل سفارش این کالا {minimum} عدد است.',
                    'fields': {'quantity': [f'حداقل سفارش {minimum} عدد است.']},
                },
                status=status.HTTP_400_BAD_REQUEST,
            )
        if limit < 1:
            return Response({'error': 'از این بسته‌بندی موجود نیست'}, status=status.HTTP_400_BAD_REQUEST)
        if product.price_on_request:
            # Quote-only lines (bulk/contract pricing) never enter a cart, so a
            # placeholder price can never be charged to a buyer.
            return Response(
                {
                    'error': 'قیمت این کالا فقط با تماس کارشناس اعلام می‌شود؛ برای ثبت سفارش تماس بگیرید.',
                    'price_on_request': True,
                },
                status=status.HTTP_409_CONFLICT,
            )

        max_qty = min(max_order_quantity(product), limit)
        quantity = min(quantity, max_qty)

        # Locking the cart item makes repeated clicks and concurrent requests
        # from one browser deterministic instead of losing an increment.
        sqlite_lock = _SQLITE_CART_WRITE_LOCK if connection.vendor == 'sqlite' else nullcontext()
        with sqlite_lock:
            with transaction.atomic():
                cart = self._get_or_create_cart(request)
                cart_item = CartItem.objects.select_for_update().filter(
                    cart=cart, product=product, product_package=package
                ).first()
                if cart_item:
                    cart_item.quantity = min(cart_item.quantity + quantity, max_qty)
                    cart_item.save(update_fields=['quantity'])
                else:
                    CartItem.objects.create(
                        cart=cart, product=product, product_package=package, quantity=quantity
                    )

        serializer = CartSerializer(cart, context={'request': request})
        return Response(serializer.data, status=status.HTTP_201_CREATED)

    @action(detail=False, methods=['post'], url_path='add-listing')
    def add_listing(self, request):
        """Add a storefront listing to the cart.

        Unlike catalogue products, a listing carries a seller-defined minimum
        order, so a quantity below it is rejected rather than silently raised,
        and the ceiling is whatever the seller still has available.
        """
        listing_id = request.data.get('listing_id')
        if listing_id in (None, ''):
            return Response({'error': 'listing_id الزامی است.'}, status=status.HTTP_400_BAD_REQUEST)
        try:
            listing_id = int(listing_id)
            quantity = int(request.data.get('quantity', 0) or 0)
        except (TypeError, ValueError):
            return Response(
                {'error': 'شناسه آگهی و تعداد باید عدد صحیح باشند.'},
                status=status.HTTP_400_BAD_REQUEST,
            )

        listing = get_object_or_404(
            MarketplaceListing.objects.select_related('storefront'), id=listing_id
        )
        if not listing.is_purchasable:
            return Response(
                {'error': 'این آگهی در حال حاضر قابل خرید نیست.'},
                status=status.HTTP_409_CONFLICT,
            )

        minimum = listing.minimum_order
        available = int(listing.quantity_available)
        if quantity <= 0:
            quantity = minimum
        if quantity < minimum:
            return Response(
                {
                    'error': f'حداقل سفارش این آگهی {minimum} {listing.unit} است.',
                    'fields': {'quantity': [f'حداقل سفارش {minimum} {listing.unit} است.']},
                    'min_order_quantity': minimum,
                },
                status=status.HTTP_400_BAD_REQUEST,
            )
        if quantity > available:
            return Response(
                {
                    'error': f'موجودی این آگهی {available} {listing.unit} است.',
                    'fields': {'quantity': [f'حداکثر {available} {listing.unit} قابل سفارش است.']},
                    'available_quantity': available,
                },
                status=status.HTTP_409_CONFLICT,
            )

        sqlite_lock = _SQLITE_CART_WRITE_LOCK if connection.vendor == 'sqlite' else nullcontext()
        with sqlite_lock:
            with transaction.atomic():
                cart = self._get_or_create_cart(request)
                cart_item = CartItem.objects.select_for_update().filter(
                    cart=cart, listing=listing
                ).first()
                if cart_item:
                    cart_item.quantity = min(cart_item.quantity + quantity, available)
                    cart_item.save(update_fields=['quantity'])
                else:
                    CartItem.objects.create(cart=cart, listing=listing, quantity=quantity)

        return Response(
            CartSerializer(cart, context={'request': request}).data,
            status=status.HTTP_201_CREATED,
        )

    @action(detail=False, methods=['post'])
    def remove(self, request):
        """حذف محصول از سبد خرید"""
        item_id = request.data.get('item_id')

        if not item_id:
            return Response(
                {'error': 'item_id الزامی است'},
                status=status.HTTP_400_BAD_REQUEST
            )

        cart = self._get_or_create_cart(request)
        cart_item = get_object_or_404(CartItem, id=item_id, cart=cart)
        cart_item.delete()

        serializer = CartSerializer(cart, context={'request': request})
        return Response(serializer.data)

    @action(detail=False, methods=['post'], url_path='update_quantity')
    def update_quantity(self, request):
        """به‌روزرسانی تعداد محصول در سبد خرید"""
        item_id = request.data.get('item_id')
        if item_id in (None, ''):
            return Response({'error': 'item_id الزامی است'}, status=status.HTTP_400_BAD_REQUEST)

        try:
            item_id = int(item_id)
            quantity = int(request.data.get('quantity', 1))
        except (TypeError, ValueError):
            return Response(
                {'error': 'شناسه آیتم و تعداد باید عدد صحیح باشند'},
                status=status.HTTP_400_BAD_REQUEST,
            )

        sqlite_lock = _SQLITE_CART_WRITE_LOCK if connection.vendor == 'sqlite' else nullcontext()
        with sqlite_lock:
            cart = self._get_or_create_cart(request)
            with transaction.atomic():
                cart_item = get_object_or_404(
                    CartItem.objects.select_for_update().select_related('product', 'listing'),
                    id=item_id,
                    cart=cart,
                )
                if quantity <= 0:
                    cart_item.delete()
                elif cart_item.listing_id:
                    # Listings honour the seller's minimum order and stock, not
                    # the catalogue's flat cap of ten.
                    listing = cart_item.listing
                    minimum = listing.minimum_order
                    available = int(listing.quantity_available)
                    if quantity < minimum:
                        return Response(
                            {
                                'error': f'حداقل سفارش این آگهی {minimum} {listing.unit} است.',
                                'fields': {'quantity': [f'حداقل سفارش {minimum} {listing.unit} است.']},
                            },
                            status=status.HTTP_400_BAD_REQUEST,
                        )
                    if quantity > available:
                        return Response(
                            {
                                'error': f'موجودی این آگهی {available} {listing.unit} است.',
                                'fields': {'quantity': [f'حداکثر {available} {listing.unit} قابل سفارش است.']},
                            },
                            status=status.HTTP_409_CONFLICT,
                        )
                    cart_item.quantity = quantity
                    cart_item.save(update_fields=['quantity'])
                else:
                    max_qty = min(max_order_quantity(cart_item.product), cart_item.product.stock)
                    # Refuse rather than clamp. This used to silently rewrite the
                    # requested quantity down to the cap, which is exactly how a
                    # buyer could be shown «برو به ۲۰ · هر واحد ۸۵۰ تومان», click
                    # it, and end up with 10 units at the undiscounted price and
                    # no message at all. A request the cart will not honour has to
                    # say so.
                    if quantity > max_qty:
                        return Response(
                            {
                                'error': f'حداکثر {max_qty} عدد از این کالا قابل سفارش است.',
                                'fields': {'quantity': [f'حداکثر {max_qty} عدد قابل سفارش است.']},
                            },
                            status=status.HTTP_409_CONFLICT,
                        )
                    cart_item.quantity = quantity
                    cart_item.save(update_fields=['quantity'])

        serializer = CartSerializer(cart, context={'request': request})
        return Response(serializer.data)


# ========================================
# Checkout and order tracking
# ========================================
def _checkout_cart(request):
    """Use the same guest/authenticated cart semantics as the cart API."""
    return CartViewSet()._get_or_create_cart(request)


@documented_api
@api_view(['POST'])
@permission_classes([permissions.AllowAny])
def shipping_quote_view(request):
    """Preview the safe fallback quote; checkout always recalculates it."""
    province = str(request.data.get('province', '')).strip()
    city = str(request.data.get('city', '')).strip()
    if not province or not city:
        return Response(
            {'error': 'استان و شهر را انتخاب کنید.'}, status=status.HTTP_400_BAD_REQUEST
        )
    cart = _checkout_cart(request)
    items = list(cart.items.select_related('product', 'listing'))
    subtotal = sum(item.total_price for item in items)
    weight_grams = sum(item.shipping_weight_grams * item.quantity for item in items)
    quotes = shipping_options(subtotal=subtotal, province=province, city=city, weight_grams=weight_grams)
    return Response({
        'quotes': [quote.as_dict() for quote in quotes],
        'authoritative_at_checkout': True,
        'note': 'مبلغ نهایی در لحظه ثبت سفارش دوباره محاسبه می‌شود.',
    })


@documented_api
@api_view(['POST'])
@permission_classes([permissions.AllowAny])
@throttle_classes([CheckoutRateThrottle])
def checkout(request):
    """Atomically reserve stock, then initialize online payment if requested.

    Gateway I/O starts only after the order transaction commits, so a provider
    outage cannot corrupt stock, coupons, marketplace ledgers, or the outbox.
    """
    serializer = CheckoutSerializer(data=request.data)
    serializer.is_valid(raise_exception=True)
    details = serializer.validated_data
    provider = get_provider(details['payment_method'])
    if not provider or not provider.enabled:
        return Response(
            {'error': 'روش پرداخت انتخاب‌شده هنوز برای دریافت وجه فعال نشده است.'},
            status=status.HTTP_409_CONFLICT,
        )
    sqlite_lock = _SQLITE_CART_WRITE_LOCK if connection.vendor == 'sqlite' else nullcontext()

    with sqlite_lock:
        with transaction.atomic():
            cart = _checkout_cart(request)
            cart_items = list(
                CartItem.objects
                .select_related('product', 'listing', 'listing__storefront', 'listing__storefront__user')
                .filter(cart=cart)
                .order_by('product_id', 'listing_id')
            )
            if not cart_items:
                return Response({'error': 'سبد خرید شما خالی است.'}, status=status.HTTP_400_BAD_REQUEST)

            product_items = [item for item in cart_items if item.product_id]
            listing_items = [item for item in cart_items if item.listing_id]

            # Rows are locked in a stable order (products, then listings, each
            # by ascending id) so two concurrent checkouts can never deadlock.
            # ``of=('self',)`` pins the FOR UPDATE clause to THIS model's rows
            # only (MySQL 8/PostgreSQL): a checkout never holds locks on
            # joined catalog rows it will not touch. No-op on SQLite dev.
            product_ids = [item.product_id for item in product_items]
            locked_products = {
                product.id: product
                for product in Product.objects.select_for_update(of=('self',)).filter(id__in=product_ids).order_by('id')
            }
            package_ids = [item.product_package_id for item in product_items if item.product_package_id]
            locked_packages = {
                package.id: package
                for package in ProductPackage.objects.select_for_update(of=('self',)).filter(
                    id__in=package_ids
                ).order_by('id')
            }
            listing_ids = [item.listing_id for item in listing_items]
            locked_listings = {
                listing.id: listing
                for listing in MarketplaceListing.objects
                .select_for_update()
                .select_related('storefront', 'storefront__user')
                .filter(id__in=listing_ids)
                .order_by('id')
            }

            missing_or_unavailable = []
            for item in product_items:
                product = locked_products.get(item.product_id)
                if product and product.price_on_request:
                    # A quote-only line can still be in a cart from before the
                    # catalogue change; it must never be charged at checkout.
                    return Response(
                        {
                            'error': (
                                f'قیمت «{product.title}» با تماس اعلام می‌شود و آنلاین قابل پرداخت نیست.'
                            )
                        },
                        status=status.HTTP_409_CONFLICT,
                    )
                package = locked_packages.get(item.product_package_id) if item.product_package_id else None
                if package is not None and (not package.is_in_stock or package.effective_stock < item.quantity):
                    missing_or_unavailable.append(f'{product.title} — {package.label}')
                if not product or product.status != 'published' or not product.available or product.stock < item.quantity:
                    missing_or_unavailable.append(item.product.title)
            for item in listing_items:
                listing = locked_listings.get(item.listing_id)
                if not listing or listing.status != 'published' or int(listing.quantity_available) < item.quantity:
                    missing_or_unavailable.append(item.listing.title)
                elif item.quantity < listing.minimum_order:
                    return Response(
                        {
                            'error': (
                                f'حداقل سفارش «{listing.title}» برابر '
                                f'{listing.minimum_order} {listing.unit} است.'
                            )
                        },
                        status=status.HTTP_400_BAD_REQUEST,
                    )

            if missing_or_unavailable:
                return Response(
                    {'error': f"موجودی این کالاها تغییر کرده است: {', '.join(missing_or_unavailable)}"},
                    status=status.HTTP_409_CONFLICT,
                )

            subtotal = (
                sum(locked_products[item.product_id].price * item.quantity for item in product_items)
                + sum(locked_listings[item.listing_id].price * item.quantity for item in listing_items)
            )
            coupon_code = details.get('coupon_code', '').strip().upper()
            coupon = None
            discount_amount = 0
            if coupon_code:
                coupon = Coupon.objects.select_for_update().filter(code=coupon_code).first()
                if not coupon:
                    return Response({'error': 'کد تخفیف پیدا نشد.'}, status=status.HTTP_400_BAD_REQUEST)
                try:
                    discount_amount = coupon.calculate_discount(
                        subtotal,
                        phone=details['phone'],
                        user=request.user if request.user.is_authenticated else None,
                    )
                except ValueError as error:
                    return Response({'error': str(error)}, status=status.HTTP_400_BAD_REQUEST)
            try:
                shipping_quote = select_shipping_quote(
                    subtotal=subtotal - discount_amount,
                    province=details['province'],
                    city=details['city'],
                    service=details.get('shipping_service') or 'standard',
                )
            except ShippingServiceUnavailable as error:
                return Response({'error': str(error)}, status=status.HTTP_400_BAD_REQUEST)
            shipping_price = shipping_quote.amount
            affiliate_code = details.get('affiliate_code', '').strip().upper()
            affiliate = None
            if affiliate_code:
                affiliate = AffiliateProfile.objects.filter(code=affiliate_code, status='active').first()
                if not affiliate:
                    return Response({'error': 'کد همکاری در فروش معتبر یا فعال نیست.'}, status=status.HTTP_400_BAD_REQUEST)

            # Loyalty redemption: the flag is only permission — every number is
            # recomputed here against the SAME locked rows as the stock check.
            # Guests may set the flag harmlessly; without a login there is no
            # wallet to redeem from.
            payable_before_loyalty = subtotal - discount_amount + shipping_price
            loyalty_discount = 0
            loyalty_points_used = 0
            if details.get('use_loyalty_points') and request.user.is_authenticated:
                wallet, _ = Wallet.objects.select_for_update().get_or_create(user=request.user)
                loyalty_discount = wallet.redeem_loyalty(
                    wallet.loyalty_discount_for(payable_before_loyalty)
                )
                loyalty_points_used = (
                    loyalty_discount // Wallet.LOYALTY_UNIT_VALUE
                ) * Wallet.LOYALTY_POINTS_UNIT

            order = Order.objects.create(
                user=request.user if request.user.is_authenticated else None,
                customer_name=details['customer_name'],
                phone=details['phone'],
                email=details.get('email', ''),
                province=details['province'],
                city=details['city'],
                address=details['address'],
                postal_code=details.get('postal_code', ''),
                latitude=details.get('latitude'),
                longitude=details.get('longitude'),
                notes=details.get('notes', ''),
                subtotal=subtotal,
                discount_amount=discount_amount,
                coupon_code=coupon_code,
                loyalty_discount=loyalty_discount,
                loyalty_points_used=loyalty_points_used,
                shipping_price=shipping_price,
                shipping_provider=shipping_quote.provider,
                shipping_service=shipping_quote.service,
                total_price=payable_before_loyalty - loyalty_discount,
                payment_method=details['payment_method'],
                affiliate_code=affiliate_code,
                payment_status='unpaid',
                status='awaiting_review',
                # The acceptance is recorded here rather than trusted from the
                # request: the version is computed from the text the server is
                # actually serving right now.
                terms_accepted_at=timezone.now(),
                legal_version=legal.legal_version(),
            )

            if coupon:
                coupon.usage_count += 1
                coupon.save(update_fields=['usage_count', 'updated_at'])

            order_items = []
            for item in product_items:
                product = locked_products[item.product_id]
                package = locked_packages.get(item.product_package_id) if item.product_package_id else None
                product.stock -= item.quantity
                if product.stock == 0:
                    product.available = False
                product.save(update_fields=['stock', 'available', 'updated'])
                if package is not None and package.stock is not None:
                    # Only a package with its own declared stock is decremented;
                    # one that inherits the product total must not double-count.
                    package.stock = max(package.stock - item.quantity, 0)
                    package.save(update_fields=['stock'])
                order_items.append(OrderItem(
                    order=order,
                    product=product,
                    kind='product',
                    product_title=product.title,
                    product_slug=product.slug,
                    package_label=item.package_label,
                    unit_price=item.unit_price,
                    quantity=item.quantity,
                ))

            for item in listing_items:
                listing = locked_listings[item.listing_id]
                storefront = listing.storefront
                listing.quantity_available = F('quantity_available') - item.quantity
                listing.save(update_fields=['quantity_available', 'updated_at'])
                listing.refresh_from_db(fields=['quantity_available'])
                if listing.quantity_available <= 0:
                    listing.status = 'sold_out'
                    listing.save(update_fields=['status', 'updated_at'])

                line_total = listing.price * item.quantity
                commission_rate = storefront.commission_rate or 0
                order_items.append(OrderItem(
                    order=order,
                    listing=listing,
                    storefront=storefront,
                    seller=storefront.user,
                    kind='listing',
                    product_title=listing.title,
                    product_slug=listing.slug,
                    storefront_name=storefront.name,
                    storefront_slug=storefront.slug,
                    unit=listing.unit,
                    # The advertised price, matching what the cart charged. This
                    # line is what the seller's payout and the commission are
                    # both computed from, so recording the raw price here would
                    # overstate the commission on every discounted listing.
                    unit_price=item.unit_price,
                    quantity=item.quantity,
                    commission_rate=commission_rate,
                    commission_amount=int(line_total * commission_rate / 100),
                ))

            OrderItem.objects.bulk_create(order_items)
            # Record the seller/platform split now; it stays pending until the
            # order is actually paid.
            if listing_items:
                record_marketplace_sale(order)
            if affiliate:
                commission_amount = int(subtotal * affiliate.commission_rate / 100)
                conversion = AffiliateConversion.objects.create(
                    affiliate=affiliate,
                    order=order,
                    commission_amount=commission_amount,
                    status='pending',
                )
                FinancialLedgerEntry.objects.create(
                    owner_type='affiliate',
                    user=affiliate.user,
                    order=order,
                    affiliate_conversion=conversion,
                    entry_type='affiliate_commission',
                    status='pending',
                    amount=commission_amount,
                    currency='IRT',
                    description=f'کمیسیون همکاری در فروش سفارش {order.code}',
                )
            CartItem.objects.filter(cart=cart).delete()
            create_initial_shipment(order)
            # The outbox rows are part of this transaction, but no provider is
            # called here. A rollback removes both order and alerts; a provider
            # outage can therefore never delay or invalidate checkout.
            enqueue_order_event(order, 'order_created')

    payment_data = None
    payment_error = ''
    if details['payment_method'] == 'zarinpal':
        try:
            payment_data = PaymentAttemptSerializer(start_zarinpal_payment(order)).data
        except PaymentError as exc:
            # The order is valid and remains retryable even when provider I/O is
            # down. Never roll stock/coupons back merely due to a gateway outage.
            payment_error = str(exc)

    if payment_data:
        message = 'سفارش ثبت شد. برای تکمیل پرداخت به درگاه امن زرین‌پال بروید.'
    elif payment_error:
        message = 'سفارش ثبت شد، اما ساخت لینک پرداخت انجام نشد. از بخش سفارش‌ها دوباره تلاش کنید.'
    else:
        message = 'سفارش ثبت شد. کارشناس برای تأیید موجودی و هماهنگی پرداخت با شما تماس می‌گیرد.'
    return Response(
        {
            'order': OrderSerializer(order).data,
            'payment': payment_data,
            'payment_error': payment_error,
            'message': message,
            # Flat math receipt mirroring the order fields — handy for the
            # client to confirm the loyalty path without re-parsing items.
            'original_total': payable_before_loyalty,
            'loyalty_discount': loyalty_discount,
            'final_total': order.total_price,
        },
        status=status.HTTP_201_CREATED,
    )


@documented_api
@api_view(['GET'])
@permission_classes([permissions.AllowAny])
def order_lookup(request):
    code = request.query_params.get('code', '').strip().upper()
    phone = request.query_params.get('phone', '').strip().replace(' ', '').replace('-', '')
    if not code or not phone:
        return Response({'error': 'کد سفارش و شماره تماس الزامی است.'}, status=status.HTTP_400_BAD_REQUEST)

    order = get_object_or_404(
        Order.objects.prefetch_related('items', 'shipments__events'), code=code, phone=phone
    )
    return Response(OrderSerializer(order).data)


@documented_api
@api_view(['POST'])
@permission_classes([permissions.AllowAny])
def cancel_order(request):
    code = str(request.data.get('code', '')).strip().upper()
    phone = str(request.data.get('phone', '')).strip().replace(' ', '').replace('-', '')
    if not code or not phone:
        return Response({'error': 'کد سفارش و شماره تماس الزامی است.'}, status=status.HTTP_400_BAD_REQUEST)
    order = get_object_or_404(Order, code=code, phone=phone)
    try:
        order = order.cancel_and_restore_stock()
    except ValueError as error:
        return Response({'error': str(error)}, status=status.HTTP_409_CONFLICT)
    return Response({'order': OrderSerializer(order).data, 'message': 'سفارش لغو شد و موجودی رزروشده آزاد شد.'})


@documented_api
@api_view(['GET'])
@permission_classes([permissions.IsAuthenticated])
def my_orders(request):
    orders = (
        Order.objects
        .filter(user=request.user)
        # items' nested serializer dereferences item.seller per row — without
        # items__seller that is one extra query per item on the account page.
        .prefetch_related('items', 'items__seller', 'shipments__events')
    )
    return Response(OrderSerializer(orders, many=True).data)


# ========================================
# Agricultural services and farmer procurement
# ========================================
@documented_api
@api_view(['POST'])
@permission_classes([permissions.AllowAny])
def create_service_request(request):
    """File a service request — and walk it into the messenger.

    The flow, for a signed-in caller:
    * name and phone prefill from the account; a phone the account does not
      have yet is *captured here* and written back (unverified), so the desk
      can always reach the person;
    * «پرونده زمین»: if the caller picked one of their registered lands it
      rides along; if they gave land facts but have none registered, one is
      created automatically — every land a consultant should know about ends
      up in مزرعه من, not only in a free-text field;
    * the request is mirrored into the consulting thread as a message, so the
      request and the chat are one conversation seen from two entrances — the
      same rule shop/consultations.py already enforces for مزرعه من requests.

    A guest skips the first two steps and files with whatever they typed.
    """
    serializer = ServiceRequestSerializer(data=request.data, context={'request': request})
    serializer.is_valid(raise_exception=True)
    data = dict(serializer.validated_data)

    user = request.user if request.user.is_authenticated else None
    created_land = None
    land_linked = False
    if user is not None:
        account = UserAccount.objects.filter(user=user).first()
        # Phone capture: the account is the durable contact record, so a number
        # typed into a request form should end up on it. It is stored unverified
        # (phone_verified_at stays put) — verification is OTP's job.
        if account is not None:
            phone = (data.get('phone') or '').strip()
            if phone and not (account.phone or '').strip():
                account.phone = phone[:11]
                account.save(update_fields=['phone', 'updated'])

        # Land dossier: link the chosen land, or auto-create one from the form's
        # land facts so the consultant gets a real case file either way.
        land = data.pop('land', None)
        if land is not None:
            land_linked = True
        else:
            name = (data.get('customer_name') or user.get_full_name() or user.username).strip()
            land = _autocreate_land_for(user, name, data)
            created_land = land
        if land is not None:
            data['land'] = land
            # Province/city on the request should agree with the land's — the
            # land is the more considered record (it was reviewed in مزرعه من).
            if land.province and not data.get('province'):
                data['province'] = land.province
            if land.city and not data.get('city'):
                data['city'] = land.city
            if not data.get('crop') and land.crop_type:
                data['crop'] = land.crop_type
            if data.get('farm_area_hectare') is None and land.area is not None:
                try:
                    if land.area_unit == 'hectare':
                        data['farm_area_hectare'] = land.area
                    elif land.area_unit == 'square_meter':
                        data['farm_area_hectare'] = (land.area / Decimal('10000')).quantize(Decimal('0.01'))
                    else:  # jarib
                        data['farm_area_hectare'] = (land.area / Decimal('10')).quantize(Decimal('0.01'))
                except Exception:
                    pass

    service_request = ServiceRequest(**{**data, 'user': user})
    service_request.save()

    conversation_id = None
    if user is not None:
        conversation_id = _mirror_service_request_in_thread(
            service_request, user=user, land_linked=land_linked, created_land=created_land,
        )

    response = Response({
        'request': ServiceRequestSerializer(service_request, context={'request': request}).data,
        'message': 'درخواست شما ثبت شد؛ کارشناس مناسب با شما تماس می‌گیرد.'
    }, status=status.HTTP_201_CREATED)
    if conversation_id:
        response.data['conversation_id'] = conversation_id
    return response


def _autocreate_land_for(user, name, data):
    """Create a FarmLand from the request form's land facts, unless one matches.

    «پرونده زمین» must not be a form the farmer fills twice: when the request
    describes a field (type, area, crop, location) and the caller has no
    registered land with that crop, the description is promoted to a real
    FarmLand — visible afterwards in مزرعه من and reusable for the next request.
    Only worth doing when there is something to record; a pure service question
    ("هزینه اجرا چقدر است؟") creates nothing.
    """
    from .models import FarmLand

    crop = (data.get('crop') or '').strip()
    area = data.get('farm_area_hectare')
    if not crop and area is None:
        return None

    existing = FarmLand.objects.filter(owner=user, is_active=True)
    if crop:
        existing = existing.filter(crop_type__icontains=crop)
    match = existing.order_by('-updated_at').first()
    if match is not None:
        return match

    area_decimal = None
    if area is not None:
        try:
            area_decimal = Decimal(str(area)).quantize(Decimal('0.01'))
        except (InvalidOperation, TypeError, ValueError):
            area_decimal = None

    label = (name or 'زمین من').strip() or 'زمین من'
    base_name = 'زمین از درخواست خدمت'
    if FarmLand.objects.filter(owner=user, name=base_name).exists():
        base_name = f'{base_name} {FarmLand.objects.filter(owner=user).count() + 1}'
    land = FarmLand.objects.create(
        owner=user,
        name=base_name,
        land_type='farmland',
        area=area_decimal or Decimal('1.00'),
        area_unit='hectare',
        crop_type=crop or 'نامشخص',
        province=(data.get('province') or '')[:80],
        city=(data.get('city') or '')[:80],
        notes=f'پرونده به‌طور خودکار از درخواست خدمت «{label}» ساخته شد.',
    )
    return land


def _mirror_service_request_in_thread(service_request, *, user, land_linked, created_land):
    """Post the request into the caller's consulting thread. Returns thread id.

    Best-effort like its sibling in shop/consultations.py: a broken inbox must
    never eat a filed request. The message is stamped with the request row so
    retries cannot duplicate it.
    """
    from .models import StorefrontConversation, StorefrontMessage, StorefrontPost
    from .notifications import get_or_create_service_thread

    try:
        conversation = get_or_create_service_thread(
            user, StorefrontConversation.CHANNEL_CONSULTING,
            subject=f"درخواست خدمت {service_request.get_service_type_display()} — {service_request.code}",
        )
        if StorefrontMessage.objects.filter(service_request=service_request).exists():
            return conversation.pk
        lines = [
            f"درخواست خدمت {service_request.code} — {service_request.get_service_type_display()}",
            service_request.description,
        ]
        extras = []
        if service_request.crop:
            extras.append(f'محصول: {service_request.crop}')
        if service_request.farm_area_hectare is not None:
            extras.append(f'مساحت: {service_request.farm_area_hectare} هکتار')
        if service_request.province or service_request.city:
            extras.append(f'موقعیت: {service_request.province} {service_request.city}'.strip())
        if service_request.land:
            extras.append(f'پرونده زمین: {service_request.land.name}')
        if created_land is not None:
            extras.append('پرونده زمین به‌طور خودکار در «مزرعه من» ساخته شد.')
        body = '\n'.join([line for line in lines if line] + (['\n' + ' · '.join(extras)] if extras else []))
        StorefrontMessage.objects.create(
            conversation=conversation,
            sender=user,
            body=body[:2000],
            land=service_request.land,
            service_request=service_request,
        )
        conversation.save(update_fields=['updated_at'])
        return conversation.pk
    except Exception:  # pragma: no cover - mirror must not eat the request
        return None


@documented_api
@api_view(['POST'])
@permission_classes([permissions.AllowAny])
def create_procurement_request(request):
    """File a «فروش محصول به تیم خرید» request — and mirror it into the messenger.

    The procurement offer gets its own desk channel (``procurement``) rather
    than riding along with consulting, so the buying team works a separate
    queue. For a signed-in farmer the request is posted into their procurement
    thread — one conversation, two entrances, the same rule the other desks
    follow. Guests still file; their offer is evaluated from the form data.
    """
    serializer = ProcurementRequestSerializer(data=request.data, context={'request': request})
    serializer.is_valid(raise_exception=True)
    procurement_request = serializer.save(user=request.user if request.user.is_authenticated else None)

    conversation_id = None
    user = request.user if request.user.is_authenticated else None
    if user is not None:
        conversation_id = _mirror_procurement_request_in_thread(procurement_request, user=user)

    response = Response({
        'request': ProcurementRequestSerializer(procurement_request).data,
        'message': 'درخواست فروش محصول ثبت شد و پس از ارزیابی با شما تماس می‌گیریم.'
    }, status=status.HTTP_201_CREATED)
    if conversation_id:
        response.data['conversation_id'] = conversation_id
    return response


def _mirror_procurement_request_in_thread(procurement_request, *, user):
    """Post the offer into the farmer's procurement thread. Best-effort."""
    from .models import StorefrontConversation, StorefrontMessage
    from .notifications import get_or_create_service_thread

    try:
        conversation = get_or_create_service_thread(
            user, StorefrontConversation.CHANNEL_PROCUREMENT,
            subject=f"عرضه {procurement_request.crop_name} — {procurement_request.code}",
        )
        if StorefrontMessage.objects.filter(service_request__isnull=True, land__isnull=True).filter(
            conversation=conversation, body__contains=procurement_request.code
        ).exists():
            return conversation.pk
        summary_parts = [
            f"{procurement_request.crop_name}"
            + (f" ({procurement_request.variety})" if procurement_request.variety else ""),
            f"مقدار: {procurement_request.quantity} {procurement_request.unit}",
        ]
        if procurement_request.requested_price:
            summary_parts.append(f"قیمت پیشنهادی: {procurement_request.requested_price} تومان")
        summary_parts.append(f"موقعیت: {procurement_request.province} {procurement_request.city}".strip())
        body = '\n'.join([
            f"درخواست فروش محصول {procurement_request.code}",
            ' · '.join(summary_parts),
            procurement_request.description or '',
        ])
        StorefrontMessage.objects.create(
            conversation=conversation,
            sender=user,
            body=body[:2000],
        )
        conversation.save(update_fields=['updated_at'])
        return conversation.pk
    except Exception:  # pragma: no cover - mirror must not eat the request
        return None


# ========================================
# Farmer marketplace foundation
# ========================================
class MarketplaceListingViewSet(viewsets.ModelViewSet):
    serializer_class = MarketplaceListingSerializer
    lookup_field = 'slug'
    filter_backends = [DatabaseAwareSearchFilter, OrderingFilter]
    search_fields = ['title', 'crop_name', 'storefront__name']
    # ``-publish``/``-sales_count``/``-views`` are the same sort keys the
    # catalogue tab offers, so one sort control drives both sources; DRF splits a
    # comma-separated ``ordering`` and applies the fields in order, which is what
    # lets «ارزان‌ترین + پرفروش‌ترین» be a real query rather than a wish.
    ordering_fields = [
        'price', 'created_at', 'harvest_date', 'quantity_available',
        'sales_count', 'discount_percent', 'views',
    ]
    ordering = ['-created_at']
    throttle_classes = [SearchRateThrottle]
    # Without this the ?page_size= parameter is silently ignored and every
    # caller is stuck with the global default.
    pagination_class = ClientConfigurablePagination

    def get_queryset(self):
        # The nested storefront serializer reports follower and listing counts.
        # Annotating them here turns two extra queries *per row* into one join,
        # which is the difference between 16 queries and 2 on a full page.
        # The nested storefront serializer reports follower and listing counts.
        # Those counts must be annotated on the *storefront* rows the
        # serializer actually reads, so the storefronts are prefetched from an
        # annotated queryset rather than joined onto the listing.
        annotated_storefronts = Storefront.objects.select_related('user', 'user__account').annotate(
            followers_total=Count('followers', distinct=True),
            listings_total=Count(
                'listings', filter=Q(listings__status='published'), distinct=True
            ),
        )
        base = MarketplaceListing.objects.select_related('category', 'subcategory').prefetch_related(
            Prefetch('storefront', queryset=annotated_storefronts),
            'attributes',
        )
        if self.action in {'list', 'retrieve'}:
            queryset = base.filter(status='published')
            return self._apply_marketplace_filters(queryset)
        if self.request.user.is_authenticated:
            return base.filter(storefront__user=self.request.user)
        return base.none()

    def _apply_marketplace_filters(self, queryset):
        """Server-side filters shared by the marketplace list view.

        Everything the buyer can narrow by lives in :mod:`shop.listing_filters`
        rather than in the client, so a filtered result set is paginated
        correctly instead of being trimmed after the fact — and so the shop's
        filter bar speaks one grammar for both the warehouse catalogue and the
        sellers' ads.
        """
        return apply_listing_filters(queryset, self.request.query_params)

    @action(detail=False, methods=['get'], url_path='facets')
    def facets(self, request):
        """Facet values for the ad filter bar: departments, brands, packages.

        Each list is narrowed by every filter *except* the axis it draws, which
        is the rule that keeps the dropdowns honest: once a department is
        picked, the brand list shows only the brands that actually appear in
        that department, so a buyer can never assemble an empty result set by
        ticking two chips that cannot coexist.
        """
        params = request.query_params
        published = MarketplaceListing.objects.filter(status='published')

        def narrowed(*skip_keys):
            local = {
                key: value
                for key, value in params.items()
                if key not in skip_keys and str(value).strip()
            }
            return apply_listing_filters(published, local)

        categories = [
            row for row in category_facet_rows(narrowed('category', 'subcategory'), limit=30)
        ]
        selected_categories = csv_values(params.get('category'))
        subcategory_source = narrowed('subcategory')
        if selected_categories:
            subcategory_source = subcategory_source.filter(
                Q(category__slug__in=selected_categories)
                | Q(subcategory__category__slug__in=selected_categories)
            )
        subcategories = [
            {
                'value': row['subcategory__slug'],
                'label': row['subcategory__name'],
                'count': row['total'],
                'category': row['subcategory__category__slug'],
            }
            for row in (
                subcategory_source.exclude(subcategory__isnull=True)
                .values('subcategory__slug', 'subcategory__name', 'subcategory__category__slug')
                .annotate(total=Count('id'))
                .order_by('-total', 'subcategory__name')[:40]
            )
        ]
        return Response({
            'categories': categories,
            'subcategories': subcategories,
            'brands': facet_rows(narrowed('brand'), 'brand', limit=40),
            'packages': facet_rows(narrowed('package_size'), 'package_size', limit=40, order_by_count=False),
            'crops': facet_rows(narrowed('crop'), 'crop_name', limit=40),
            'units': facet_rows(narrowed('unit'), 'unit', limit=20, order_by_count=False),
            'max_price': int(published.aggregate(high=Max('price'))['high'] or 0),
        })

    def get_permissions(self):
        # The filter bar is rendered before anybody signs in, so its facet list
        # has to be readable by an anonymous buyer too.
        if self.action in {'list', 'retrieve', 'facets'}:
            return [permissions.AllowAny()]
        return [permissions.IsAuthenticated()]

    def get_object(self):
        instance = super().get_object()
        # One UPDATE, not a read-modify-write: the counter only has to be
        # approximately right, and a stamped column is how «پربازدیدترین» sorts.
        if self.action == 'retrieve':
            MarketplaceListing.objects.filter(pk=instance.pk).update(views=F('views') + 1)
            instance.views += 1
        return instance

    def get_serializer_context(self):
        return {**super().get_serializer_context(), 'request': self.request}

    def perform_create(self, serializer):
        storefront = get_object_or_404(Storefront, user=self.request.user)
        # The seller never supplies an address; it is derived from the title and
        # de-duplicated with a numeric suffix.
        extra = {
            'storefront': storefront,
            'status': 'pending_review',
            'slug': unique_listing_slug(serializer.validated_data.get('title', '')),
        }
        if not serializer.validated_data.get('category'):
            # An ad nobody filed under a department is invisible to the category
            # chips, so the same keyword rules the migration used fill it in. A
            # seller's own choice always wins; this is only the fallback.
            from .catalog_classify import classify

            category, subcategory = classify(
                serializer.validated_data.get('title', ''),
                serializer.validated_data.get('crop_name', ''),
            )
            if category is not None:
                extra['category'] = category
                if subcategory is not None and not serializer.validated_data.get('subcategory'):
                    extra['subcategory'] = subcategory
        serializer.save(**extra)

    def perform_update(self, serializer):
        # Editing a rejected or published listing sends it back for review, and
        # clears the previous rejection note so stale feedback is not shown.
        serializer.save(status='pending_review', rejection_reason='')

    @action(detail=False, methods=['get'], permission_classes=[permissions.IsAuthenticated])
    def mine(self, request):
        listings = self.get_queryset()
        return Response(self.get_serializer(listings, many=True).data)


@documented_api
@api_view(['GET', 'POST', 'PATCH'])
@permission_classes([permissions.IsAuthenticated])
def my_storefront(request):
    storefront = Storefront.objects.filter(user=request.user).first()
    if request.method == 'GET':
        return Response(
            StorefrontSerializer(storefront, context={'request': request}).data if storefront else None
        )

    if request.method == 'POST':
        if storefront:
            return Response({'error': 'شما قبلاً غرفه ساخته‌اید.'}, status=status.HTTP_400_BAD_REQUEST)
        serializer = StorefrontSerializer(data=request.data, context={'request': request})
        serializer.is_valid(raise_exception=True)
        storefront = serializer.save(user=request.user)
        return Response(
            StorefrontSerializer(storefront, context={'request': request}).data,
            status=status.HTTP_201_CREATED,
        )

    if not storefront:
        return Response({'error': 'ابتدا غرفه خود را بسازید.'}, status=status.HTTP_404_NOT_FOUND)
    # PATCH accepts multipart so the seller can set the shop avatar and cover
    # in the same request as the textual details.
    serializer = StorefrontSerializer(
        storefront, data=request.data, partial=True, context={'request': request}
    )
    serializer.is_valid(raise_exception=True)
    serializer.save()
    return Response(serializer.data)


# ========================================
# User Profile View - ✅ اصلاح شده
# ========================================
@documented_api
@api_view(['GET', 'PUT', 'PATCH'])
@permission_classes([permissions.IsAuthenticated])
def user_profile(request):
    """
    دریافت و به‌روزرسانی پروفایل کاربر
    """
    user = request.user

    if request.method == 'GET':
        user_serializer = UserSerializer(user)
        try:
            account = user.account
            account_serializer = UserAccountSerializer(account, context={'request': request})
            return Response({
                'user': user_serializer.data,
                'account': account_serializer.data
            })
        except UserAccount.DoesNotExist:
            return Response({
                'user': user_serializer.data,
                'account': None
            })

    # PUT/PATCH: update the core account first, then the optional profile.
    # `account` must be initialised even when only a name/email is changed.
    user_serializer = UserSerializer(user, data=request.data, partial=True)
    if not user_serializer.is_valid():
        return Response(user_serializer.errors, status=status.HTTP_400_BAD_REQUEST)

    account_data = {
        key: request.data[key]
        for key in ('phone', 'gender', 'address', 'avatar')
        if key in request.data
    }

    account = getattr(user, 'account', None)
    account_serializer = None
    if account_data:
        # Validate before any database write so a bad profile payload cannot
        # partially save the user's name/email.
        account_serializer = UserAccountSerializer(
            account or UserAccount(user=user), data=account_data, partial=True,
            context={'request': request},
        )
        if not account_serializer.is_valid():
            return Response(account_serializer.errors, status=status.HTTP_400_BAD_REQUEST)

    try:
        with transaction.atomic():
            user_serializer.save()
            if account_serializer:
                account, _created = UserAccount.objects.get_or_create(user=user)
                account_serializer.instance = account
                account_serializer.save()
    except IntegrityError:
        return Response(
            {'phone': ['این شماره موبایل هم‌زمان برای حساب دیگری ثبت شد.']},
            status=status.HTTP_400_BAD_REQUEST,
        )

    return Response({
        'user': UserSerializer(user).data,
        'account': UserAccountSerializer(account, context={'request': request}).data if account else None,
        'message': 'پروفایل با موفقیت بروزرسانی شد'
    })

@documented_api
@api_view(['POST', 'DELETE'])
@permission_classes([permissions.IsAuthenticated])
@throttle_classes([UploadRateThrottle])
def user_avatar(request):
    """Upload (POST) or remove (DELETE) the caller's profile picture.

    Validation lives in the serializer so the same MIME/size/dimension rules
    apply whether the avatar arrives here or through the profile endpoint.
    """
    account, _ = UserAccount.objects.get_or_create(user=request.user, defaults={'phone': ''})

    if request.method == 'DELETE':
        if account.avatar:
            account.avatar.delete(save=False)
            account.avatar = None
            account.save(update_fields=['avatar', 'updated'])
        return Response(UserAccountSerializer(account, context={'request': request}).data)

    upload = request.FILES.get('avatar')
    if not upload:
        return Response(
            {'error': 'فایل تصویر ارسال نشده است.', 'fields': {'avatar': ['تصویری انتخاب کنید.']}},
            status=status.HTTP_400_BAD_REQUEST,
        )
    serializer = UserAccountSerializer(
        account, data={'avatar': upload}, partial=True, context={'request': request}
    )
    serializer.is_valid(raise_exception=True)
    # Replacing an avatar should not leave the previous file behind.
    old_file = account.avatar
    serializer.save()
    if old_file and old_file.name != account.avatar.name:
        old_file.delete(save=False)
    return Response(serializer.data)


# ========================================
# Payments, affiliate, finance and trust centre
# ========================================
PUBLIC_FEATURE_FLAGS = ('web_push', 'external_search', 'carrier_quotes', 'privacy_analytics')


@documented_api
@api_view(['GET'])
@permission_classes([permissions.AllowAny])
def feature_flags_view(request):
    """Return only explicitly allowlisted, request-aware rollout decisions."""
    return Response({
        'flags': {name: flag_is_active(request, name) for name in PUBLIC_FEATURE_FLAGS},
    })


@documented_api
@api_view(['GET'])
@permission_classes([permissions.AllowAny])
def payment_options_view(_request):
    """Expose only the payment availability declared by the server registry."""
    return Response({
        'providers': [
            {
                'code': provider.code,
                'label': provider.label,
                'currency': provider.currency,
                'enabled': provider.enabled,
                'configured': provider.configured,
                'reason': provider.reason,
            }
            for provider in provider_options()
        ]
    })


def _payment_frontend_redirect(result: str, order_code: str = ''):
    from urllib.parse import urlencode

    query = urlencode({'payment': result, 'order': order_code})
    return HttpResponseRedirect(f'{settings.FRONTEND_URL}/orders?{query}')


@documented_api
@api_view(['GET'])
@permission_classes([permissions.AllowAny])
def zarinpal_callback(request):
    """Consume Zarinpal's browser callback and independently verify server-side."""
    authority = request.query_params.get('Authority', '').strip()
    callback_status = request.query_params.get('Status', '').strip().upper()
    if not authority or len(authority) > 255:
        return _payment_frontend_redirect('invalid')

    if callback_status != 'OK':
        attempt = cancel_zarinpal_attempt(authority)
        return _payment_frontend_redirect('cancelled', attempt.order.code if attempt else '')

    try:
        attempt, newly_paid = verify_zarinpal_payment(authority)
    except PaymentProviderError:
        return _payment_frontend_redirect('verification_failed')
    except PaymentError:
        return _payment_frontend_redirect('invalid')
    return _payment_frontend_redirect('success' if newly_paid else 'already_paid', attempt.order.code)


@documented_api
@api_view(['POST'])
@permission_classes([permissions.AllowAny])
@throttle_classes([CheckoutRateThrottle])
def restart_zarinpal_payment(request):
    """Create another authority for an owned order or a guest code/phone pair."""
    code = str(request.data.get('code', '')).strip().upper()
    phone = str(request.data.get('phone', '')).strip().replace(' ', '').replace('-', '')
    order = Order.objects.filter(code=code, payment_method='zarinpal').first()
    allowed = bool(
        order
        and (
            (request.user.is_authenticated and (request.user.is_staff or order.user_id == request.user.id))
            or (not order.user_id and phone and phone == order.phone)
        )
    )
    if not allowed:
        return Response({'error': 'سفارش پیدا نشد.'}, status=status.HTTP_404_NOT_FOUND)
    if order.status == 'cancelled':
        return Response({'error': 'سفارش لغوشده قابل پرداخت نیست.'}, status=status.HTTP_409_CONFLICT)
    try:
        attempt = start_zarinpal_payment(order)
    except PaymentError as exc:
        return Response({'error': str(exc)}, status=status.HTTP_409_CONFLICT)
    return Response({'payment': PaymentAttemptSerializer(attempt).data})


@documented_api
@api_view(['GET', 'POST', 'DELETE'])
@permission_classes([permissions.IsAuthenticated])
def webpush_subscriptions(request):
    """Opt the current browser in or out; private VAPID material never leaves server."""
    rollout_active = flag_is_active(request, 'web_push')
    webpush_available = settings.WEBPUSH_ENABLED and rollout_active
    if request.method == 'GET':
        subscriptions = WebPushSubscription.objects.filter(user=request.user, is_active=True)
        return Response({
            'enabled': webpush_available,
            'public_key': settings.WEBPUSH_VAPID_PUBLIC_KEY if webpush_available else '',
            'subscriptions': WebPushSubscriptionSerializer(subscriptions, many=True).data,
        })
    if request.method == 'DELETE':
        subscription_id = str(request.data.get('id', '')).strip()
        try:
            subscription_id = UUID(subscription_id)
        except (ValueError, TypeError, AttributeError):
            return Response({'error': 'شناسه اشتراک معتبر نیست.'}, status=status.HTTP_400_BAD_REQUEST)
        deleted, _ = WebPushSubscription.objects.filter(
            id=subscription_id, user=request.user
        ).delete()
        if not deleted:
            return Response({'error': 'اشتراک پیدا نشد.'}, status=status.HTTP_404_NOT_FOUND)
        return Response(status=status.HTTP_204_NO_CONTENT)
    if not webpush_available:
        return Response({'error': 'اعلان مرورگر فعال نیست.'}, status=status.HTTP_409_CONFLICT)

    browser_subscription = request.data.get('subscription', request.data)
    keys = browser_subscription.get('keys', {}) if isinstance(browser_subscription, dict) else {}
    payload = {
        'endpoint': browser_subscription.get('endpoint', '') if isinstance(browser_subscription, dict) else '',
        'p256dh': keys.get('p256dh', ''),
        'auth': keys.get('auth', ''),
        'is_active': True,
    }
    existing = WebPushSubscription.objects.filter(endpoint=payload['endpoint']).first()
    serializer = WebPushSubscriptionSerializer(existing, data=payload)
    serializer.is_valid(raise_exception=True)
    subscription = serializer.save(
        user=request.user,
        user_agent=request.headers.get('User-Agent', '')[:500],
        failure_count=0,
        last_error='',
    )
    return Response(
        WebPushSubscriptionSerializer(subscription).data,
        status=status.HTTP_200_OK if existing else status.HTTP_201_CREATED,
    )


@documented_api
@api_view(['GET', 'POST'])
@permission_classes([permissions.IsAuthenticated])
def affiliate_me(request):
    profile = AffiliateProfile.objects.filter(user=request.user).first()
    if request.method == 'POST':
        if profile:
            return Response({'error': 'حساب همکاری در فروش قبلاً ایجاد شده است.'}, status=status.HTTP_400_BAD_REQUEST)
        profile = AffiliateProfile.objects.create(user=request.user, code=_generate_affiliate_code())
        return Response({
            'profile': AffiliateProfileSerializer(profile).data,
            'message': 'درخواست همکاری ثبت شد؛ پس از بررسی، کد برای ثبت تبدیل فعال می‌شود.'
        }, status=status.HTTP_201_CREATED)

    if not profile:
        return Response({'profile': None, 'conversions': [], 'ledger': []})

    conversions = AffiliateConversion.objects.filter(affiliate=profile).select_related('order')
    ledger = FinancialLedgerEntry.objects.filter(user=request.user, owner_type='affiliate')
    return Response({
        'profile': AffiliateProfileSerializer(profile).data,
        'conversions': AffiliateConversionSerializer(conversions, many=True).data,
        'ledger': FinancialLedgerEntrySerializer(ledger, many=True).data,
    })


@documented_api
@api_view(['GET'])
@permission_classes([permissions.IsAuthenticated])
def storefront_finance(request):
    """The seller's ledger, filterable by status, type and date range."""
    storefront = get_object_or_404(Storefront, user=request.user)
    entries = FinancialLedgerEntry.objects.filter(storefront=storefront).select_related('order')

    # Balances are always computed over the *unfiltered* ledger: a filtered
    # view must not make a seller think their available balance changed.
    # Only the seller's own rows count — platform commission rows carry the
    # storefront for auditing but are not the seller's money — and earlier
    # withdrawal requests are deducted so «قابل تسویه» never offers the same
    # toman twice.
    balances = storefront_balances(storefront)

    params = request.query_params
    status_filter = params.get('status', '').strip()
    if status_filter:
        entries = entries.filter(status=status_filter)
    entry_type = params.get('entry_type', '').strip()
    if entry_type:
        entries = entries.filter(entry_type=entry_type)
    date_from = params.get('date_from', '').strip()
    if date_from:
        entries = entries.filter(created_at__date__gte=date_from)
    date_to = params.get('date_to', '').strip()
    if date_to:
        entries = entries.filter(created_at__date__lte=date_to)
    search = params.get('search', '').strip()
    if search:
        entries = entries.filter(Q(description__icontains=search) | Q(order__code__icontains=search))

    try:
        page = max(int(params.get('page', 1)), 1)
        page_size = min(max(int(params.get('page_size', 25)), 1), 100)
    except (TypeError, ValueError):
        return Response({'error': 'پارامترهای صفحه‌بندی نامعتبر است.'}, status=status.HTTP_400_BAD_REQUEST)

    total_count = entries.count()
    start = (page - 1) * page_size
    return Response({
        'storefront': StorefrontSerializer(storefront, context={'request': request}).data,
        'balances': {
            'pending': balances.get('pending', 0),
            'available': balances.get('available', 0),
            'held': balances.get('held', 0),
            'paid': balances.get('paid', 0),
        },
        'count': total_count,
        'page': page,
        'page_size': page_size,
        'total_pages': (total_count + page_size - 1) // page_size or 1,
        'entry_types': [{'value': value, 'label': label} for value, label in FinancialLedgerEntry.ENTRY_TYPE_CHOICES],
        'statuses': [{'value': value, 'label': label} for value, label in FinancialLedgerEntry.STATUS_CHOICES],
        'entries': FinancialLedgerEntrySerializer(entries[start:start + page_size], many=True).data,
        'withdrawals': WithdrawalRequestSerializer(
            WithdrawalRequest.objects.filter(storefront=storefront)[:10], many=True
        ).data,
        'notice': 'مبالغ «قابل تسویه» پس از پایان دوره رسیدگی به شکایت قابل برداشت خواهند بود.'
    })


@documented_api
@api_view(['POST'])
@permission_classes([permissions.IsAuthenticated])
def storefront_finance_withdraw(request):
    """Register a withdrawal request against the seller's available balance.

    The platform commission is deducted at request time (rate snapshotted on
    the request) and the net is what the card on file receives; the paired
    ledger entries keep the trail through approval or refusal.
    """
    storefront = get_object_or_404(Storefront, user=request.user)
    try:
        amount = int(request.data.get('amount'))
    except (TypeError, ValueError):
        return Response({'error': 'مبلغ برداشت معتبر نیست.'}, status=status.HTTP_400_BAD_REQUEST)
    try:
        withdrawal = request_withdrawal(storefront=storefront, amount=amount)
    except WithdrawalError as error:
        return Response({'error': str(error)}, status=status.HTTP_400_BAD_REQUEST)
    return Response({
        'withdrawal': WithdrawalRequestSerializer(withdrawal).data,
        'balances': storefront_balances(storefront),
    }, status=status.HTTP_201_CREATED)


@documented_api
@api_view(['GET'])
@permission_classes([permissions.IsAuthenticated])
def storefront_finance_export(request):
    """Download the seller's ledger as CSV.

    A UTF-8 BOM is written before the rows: without it Excel on Windows opens
    Persian text as mojibake, which makes the export useless for the audience
    most likely to need it.
    """
    import csv
    from urllib.parse import quote

    from django.http import HttpResponse

    storefront = get_object_or_404(Storefront, user=request.user)
    entries = (
        FinancialLedgerEntry.objects
        .filter(storefront=storefront)
        .select_related('order')
        .order_by('-created_at')
    )
    params = request.query_params
    if params.get('status'):
        entries = entries.filter(status=params['status'].strip())
    if params.get('entry_type'):
        entries = entries.filter(entry_type=params['entry_type'].strip())
    if params.get('date_from'):
        entries = entries.filter(created_at__date__gte=params['date_from'].strip())
    if params.get('date_to'):
        entries = entries.filter(created_at__date__lte=params['date_to'].strip())

    response = HttpResponse(content_type='text/csv; charset=utf-8')
    # A Persian slug in the header would force base64 encoding, which some
    # browsers save literally. RFC 5987 gives an ASCII fallback plus a UTF-8
    # version, so every client gets a sensible filename.
    ascii_name = f'garinkood-ledger-{storefront.id}-{timezone.now():%Y%m%d}.csv'
    utf8_name = quote(f'گزارش-مالی-{storefront.name}-{timezone.now():%Y%m%d}.csv')
    response['Content-Disposition'] = (
        f'attachment; filename="{ascii_name}"; filename*=UTF-8\'\'{utf8_name}'
    )
    response.write('\ufeff')

    writer = csv.writer(response)
    writer.writerow([
        'شناسه تراکنش', 'تاریخ', 'نوع', 'وضعیت', 'مبلغ (تومان)',
        'ارز', 'کد سفارش', 'شرح', 'تاریخ قابل تسویه',
    ])
    for entry in entries:
        writer.writerow([
            f'GKF-{entry.id:08d}',
            timezone.localtime(entry.created_at).strftime('%Y-%m-%d %H:%M'),
            entry.get_entry_type_display(),
            entry.get_status_display(),
            entry.amount,
            entry.currency,
            entry.order.code if entry.order_id else '',
            entry.description,
            timezone.localtime(entry.available_at).strftime('%Y-%m-%d') if entry.available_at else '',
        ])

    _audit(request.user, 'finance_exported', storefront, f'گزارش مالی غرفه {storefront.name} دریافت شد.', {'rows': entries.count()})
    return response


@documented_api
@api_view(['POST'])
@permission_classes([permissions.AllowAny])
@throttle_classes([FeedbackRateThrottle])
def submit_feedback(request):
    serializer = PlatformFeedbackSerializer(data=request.data)
    serializer.is_valid(raise_exception=True)
    feedback = serializer.save(user=request.user if request.user.is_authenticated else None)
    return Response({
        'feedback': PlatformFeedbackSerializer(feedback).data,
        'message': 'بازخورد شما ثبت شد و برای بررسی به تیم مربوطه ارسال می‌شود.'
    }, status=status.HTTP_201_CREATED)


@documented_api
@api_view(['POST'])
@permission_classes([permissions.IsAuthenticated])
@throttle_classes([FeedbackRateThrottle])
def submit_storefront_complaint(request):
    serializer = StorefrontComplaintSerializer(data=request.data)
    serializer.is_valid(raise_exception=True)
    complaint = serializer.save(complainant=request.user)
    return Response({
        'complaint': StorefrontComplaintSerializer(complaint).data,
        'message': 'شکایت ثبت شد. تا زمان بررسی، وضعیت آن در پنل عملیات پیگیری می‌شود.'
    }, status=status.HTTP_201_CREATED)


@documented_api
@api_view(['POST'])
@permission_classes([permissions.AllowAny])
@throttle_classes([UploadRateThrottle])
def visual_search(request):
    upload = request.FILES.get('image')
    if not upload:
        return Response({'error': 'تصویر برای جستجو الزامی است.'}, status=status.HTTP_400_BAD_REQUEST)
    if upload.size > settings.VISUAL_SEARCH_MAX_UPLOAD_BYTES:
        return Response({'error': 'حجم تصویر از حد مجاز بیشتر است.'}, status=status.HTTP_400_BAD_REQUEST)
    if upload.content_type not in {'image/jpeg', 'image/png', 'image/webp'}:
        return Response({'error': 'فرمت تصویر باید JPG، PNG یا WebP باشد.'}, status=status.HTTP_400_BAD_REQUEST)

    serializer = VisualSearchRequestSerializer(data={'image': upload, 'target': request.data.get('target', 'product')})
    serializer.is_valid(raise_exception=True)
    search_request = serializer.save(user=request.user if request.user.is_authenticated else None)

    # Execute intelligent agricultural pest & disease analysis pipeline
    diagnosis = analyze_crop_image(upload)
    search_request.status = 'completed' if diagnosis.get('status') == 'completed' else 'rejected'
    search_request.result_payload = diagnosis
    search_request.save(update_fields=['status', 'result_payload', 'updated_at'])

    return Response({
        'request': VisualSearchRequestSerializer(search_request).data,
        'diagnosis': diagnosis,
        'message': f"تحلیل هوشمند تصویر انجام شد: {diagnosis.get('title', 'نتیجه بررسی')}",
    }, status=status.HTTP_201_CREATED)


# ========================================
# Loyalty rewards, wallet and seller publishing
# ========================================
@documented_api
@api_view(['GET'])
@permission_classes([permissions.IsAuthenticated])
def my_rewards(request):
    phone = getattr(getattr(request.user, 'account', None), 'phone', '')
    coupons = Coupon.objects.filter(is_active=True).filter(
        Q(issued_to_user=request.user) | Q(issued_to_phone=phone)
    )
    return Response(CouponSerializer(coupons, many=True).data)


@documented_api
@api_view(['GET'])
@permission_classes([permissions.IsAuthenticated])
def my_wallet(request):
    wallet, _ = Wallet.objects.get_or_create(user=request.user)
    wallet = Wallet.objects.prefetch_related('transactions').get(pk=wallet.pk)
    return Response(WalletSerializer(wallet).data)


class StorefrontPostViewSet(viewsets.ModelViewSet):
    """Storefront posts and stories, with Instagram-style social actions.

    Owners may edit and delete their own posts; everyone else gets the public,
    published feed. Likes, comments and story views live on nested routes so a
    single post payload can carry its own counters.
    """

    serializer_class = StorefrontPostSerializer
    # The storefronts page asks for the five most-liked posts and Explore asks for
    # its own strip per page; with the default paginator both were handed twelve
    # rows whatever they requested. Same ceiling as the catalogue rails.
    pagination_class = ClientConfigurablePagination
    filter_backends = [OrderingFilter]
    # The counters are annotated onto the queryset below, so they are orderable:
    # «پست‌های غرفه‌داران» on the storefronts page asks for ``-likes_total`` and
    # the Explore page asks for the same list without a limit. Sorting likes in
    # the client instead would only ever rank the first page.
    ordering_fields = ['created_at', 'likes_total', 'comments_total', '-likes_total']
    ordering = ['-created_at']

    def _annotate(self, queryset):
        """Attach the social counters in the same query as the rows.

        Without this each card in a feed would trigger its own COUNT for likes
        and comments plus two existence probes — the classic N+1 that makes a
        20-post page issue 80 queries.
        """
        user = self.request.user
        queryset = queryset.annotate(
            likes_total=Count('likes', distinct=True),
            comments_total=Count(
                'comments', filter=Q(comments__is_hidden=False), distinct=True
            ),
        )
        if user.is_authenticated:
            queryset = queryset.annotate(
                liked_by_me=Exists(
                    StorefrontPostLike.objects.filter(post=OuterRef('pk'), user=user)
                ),
                seen_by_me=Exists(
                    StorefrontStoryView.objects.filter(post=OuterRef('pk'), user=user)
                ),
            )
        return queryset

    def _apply_feed_filters(self, queryset):
        """Narrow the feed by the parameters the clients actually send.

        The stories strip and the posts feed are two separate sections of the
        same page, so both request the same endpoint with ?post_type=. Without
        this the strip and the feed were handed identical mixed payloads.
        """
        params = self.request.query_params
        post_type = params.get('post_type', '').strip()
        if post_type in {'post', 'story'}:
            queryset = queryset.filter(post_type=post_type)
        storefront = params.get('storefront', '').strip()
        if storefront:
            # Accept either the numeric id or the slug: the profile page has
            # the slug in the URL, list callers usually have the id.
            if storefront.isdigit():
                queryset = queryset.filter(storefront_id=int(storefront))
            else:
                queryset = queryset.filter(storefront__slug=storefront)
        return queryset

    def get_queryset(self):
        base = StorefrontPost.objects.select_related('storefront', 'storefront__user', 'listing')
        if self.action in {'list', 'retrieve', 'comments', 'like', 'seen'}:
            now = timezone.now()
            # Expired stories are gone for everyone, owner included: a story is
            # ephemeral by definition and resurfacing it would be a bug, not a
            # privilege.
            live = base.filter(Q(post_type='post') | Q(post_type='story', expires_at__gt=now))
            public = live.filter(status='published')
            # The owner also sees their own pending/rejected items in place,
            # so a post under review does not silently vanish from their page.
            if self.request.user.is_authenticated:
                public = live.filter(
                    Q(pk__in=public.values('pk')) | Q(storefront__user=self.request.user)
                )
            feed = self._apply_feed_filters(public)
            # «هر بار صفحه رفرش شد مجموعه جدیدی نمایش بده»: with ?shuffle=1 the
            # feed is sampled with a per-request random seed, and a signed-in
            # reader is additionally shielded from the posts already served to
            # them (StorefrontPostSeen marks) — until the pool runs dry, then
            # the seen marks are ignored so the section never goes empty.
            params = self.request.query_params
            wants_shuffle = params.get('shuffle') in {'1', 'true'}
            # کاوش (ranked feed) also skips what this reader has already been
            # served — a repeat there is just as stale as one on the home feed —
            # so the seen-exclusion is its own flag, independent of shuffling.
            wants_fresh = wants_shuffle or params.get('exclude_seen') in {'1', 'true'}
            if wants_fresh and self.request.user.is_authenticated:
                seen = StorefrontPostSeen.objects.filter(user=self.request.user).values('post_id')
                fresh = feed.exclude(pk__in=seen)
                if fresh.exists() or feed.count() == 0:
                    feed = fresh
            if wants_shuffle:
                seed = int(params.get('seed') or (time.time() * 1000) % 1_000_000)
                from .models.social import _seeded_random_order

                feed = _seeded_random_order(feed, seed)
                # OrderingFilter would otherwise re-apply the model default
                # (-created_at) over the shuffle and silently undo it — DRF
                # appends the view's fallback ordering to whatever the
                # queryset already carries.
                self.ordering = None
            return self._annotate(feed)
        if self.request.user.is_authenticated:
            return self._annotate(base.filter(storefront__user=self.request.user))
        return base.none()

    def get_permissions(self):
        # Actions declare their own permissions (``comments`` is readable by
        # anyone). Overriding them here unconditionally made an anonymous
        # visitor's attempt to read a comment thread return 401, which the
        # frontend interceptor turns into a redirect to the login page.
        if getattr(self, 'action', None) and hasattr(self, self.action):
            handler = getattr(self, self.action)
            declared = getattr(handler, 'kwargs', {}).get('permission_classes')
            if declared:
                return [permission() for permission in declared]
        if self.action in {'list', 'retrieve'}:
            return [permissions.AllowAny()]
        return [permissions.IsAuthenticated()]

    def _assert_owner(self, post):
        if post.storefront.user_id != self.request.user.id:
            raise PermissionDenied('این پست متعلق به غرفه شما نیست.')

    def perform_create(self, serializer):
        storefront = get_object_or_404(Storefront, user=self.request.user)
        post_type = serializer.validated_data.get('post_type', 'post')
        expires_at = serializer.validated_data.get('expires_at')
        if post_type == 'story' and not expires_at:
            expires_at = timezone.now() + timedelta(hours=24)
        serializer.save(storefront=storefront, status='pending_review', expires_at=expires_at)

    def perform_update(self, serializer):
        """An owner may revise a post; the revision goes back for review.

        Re-queuing matters: without it an approved post could be edited into
        content that was never moderated.
        """
        self._assert_owner(serializer.instance)
        serializer.save(status='pending_review')

    def perform_destroy(self, instance):
        self._assert_owner(instance)
        if instance.post_type == 'story':
            # استوری حذف‌شده سخت پاک نمی‌شود؛ به آرشیو غرفه می‌رود تا صاحبش
            # بتواند بعداً آن را در یک هایلایت نگه دارد. پست‌ها همچنان
            # سخت حذف می‌شوند چون نسخه‌ی ماندگار محتوا هستند.
            instance.status = 'archived'
            instance.save(update_fields=['status', 'updated_at'])
        else:
            instance.delete()

    @action(detail=False, methods=['get'], permission_classes=[permissions.IsAuthenticated])
    def mine(self, request):
        return Response(self.get_serializer(self.get_queryset(), many=True).data)

    @action(detail=False, methods=['get'], permission_classes=[permissions.IsAuthenticated])
    def story_archive(self, request):
        """آرشیو استوری‌های غرفه‌دار — منقضی‌شده‌ها و حذف‌شده‌های نرم.

        The archive is what keeps highlights everlasting: a story that left the
        24-hour stage — by the clock or by the seller's own delete — still lives
        here so it can join a highlight later. Each row carries the highlight ids
        it already belongs to, so the UI can badge «در هایلایت» without guessing.
        """
        storefront = get_object_or_404(Storefront, user=request.user)
        now = timezone.now()
        stories = (
            StorefrontPost.objects
            .filter(storefront=storefront, post_type='story')
            .filter(Q(status='archived') | Q(expires_at__lte=now))
            .order_by('-updated_at')
        )
        membership: dict[int, list[int]] = {}
        for item in StorefrontHighlightItem.objects.filter(post__in=stories):
            membership.setdefault(item.post_id, []).append(item.highlight_id)
        data = self.get_serializer(stories, many=True).data
        for row in data:
            row['highlight_ids'] = membership.get(row['id'], [])
        return Response(data)

    @action(detail=True, methods=['post', 'delete'], permission_classes=[permissions.IsAuthenticated])
    def like(self, request, pk=None):
        """Like (POST) or unlike (DELETE) a post — both are idempotent."""
        post = self.get_object()
        if request.method == 'POST':
            StorefrontPostLike.objects.get_or_create(post=post, user=request.user)
        else:
            StorefrontPostLike.objects.filter(post=post, user=request.user).delete()
        return Response({
            'is_liked': request.method == 'POST',
            'like_count': post.likes.count(),
        })

    @action(detail=True, methods=['post'], permission_classes=[permissions.IsAuthenticated])
    def seen(self, request, pk=None):
        """Mark a story as viewed, which greys out its ring for this user.

        For a plain post this instead records a feed mark (StorefrontPostSeen),
        which the shuffled feed uses to serve the reader fresh posts on every
        page load; same endpoint, so the client has one call to make.
        """
        post = self.get_object()
        if post.post_type == 'story':
            StorefrontStoryView.objects.get_or_create(post=post, user=request.user)
        else:
            StorefrontPostSeen.objects.get_or_create(post=post, user=request.user)
        return Response({'is_seen': True})

    @action(detail=False, methods=['post'], permission_classes=[permissions.IsAuthenticated])
    def mark_seen(self, request):
        """Mark many posts seen in one round trip.

        The storefronts page serves a feed and then records everything it just
        showed; a POST per card fired eight requests in the same instant the
        page was still loading, competing with the very calls that paint it.
        One bulk call does the same bookkeeping with a single bulk_create.
        """
        raw = request.data.get('ids') or request.data.get('post_ids')
        if not isinstance(raw, (list, tuple)):
            return Response(
                {'error': 'آرایه‌ی شناسه پست‌ها الزامی است.'},
                status=status.HTTP_400_BAD_REQUEST,
            )
        try:
            ids = [int(value) for value in raw][:200]
        except (TypeError, ValueError):
            return Response(
                {'error': 'شناسه‌ها باید عدد باشند.'},
                status=status.HTTP_400_BAD_REQUEST,
            )
        if not ids:
            return Response({'marked': 0})
        rows = [
            StorefrontPostSeen(post_id=post_id, user=request.user)
            for post_id in set(ids)
        ]
        StorefrontPostSeen.objects.bulk_create(rows, ignore_conflicts=True)
        return Response({'marked': len(rows)})

    @action(
        detail=True, methods=['get', 'post'],
        permission_classes=[permissions.IsAuthenticatedOrReadOnly],
    )
    def comments(self, request, pk=None):
        """List a post's comment thread, or add a comment / reply to it."""
        post = self.get_object()

        if request.method == 'GET':
            roots = (
                post.comments.filter(parent__isnull=True, is_hidden=False)
                .select_related('user', 'user__account', 'post__storefront')
                .prefetch_related(
                    Prefetch(
                        'replies',
                        queryset=StorefrontPostComment.objects.filter(is_hidden=False)
                        .select_related('user', 'user__account', 'post__storefront')
                        .order_by('created_at'),
                    )
                )
                .order_by('created_at')
            )
            return Response({
                'count': post.comments.filter(is_hidden=False).count(),
                'results': StorefrontPostCommentSerializer(
                    roots, many=True, context={'request': request}
                ).data,
            })

        serializer = StorefrontPostCommentSerializer(
            data=request.data, context={'request': request}
        )
        serializer.is_valid(raise_exception=True)

        parent = None
        parent_id = request.data.get('parent')
        if parent_id:
            parent = get_object_or_404(StorefrontPostComment, pk=parent_id, post=post)

        comment = serializer.save(post=post, user=request.user, parent=parent)

        # Replying to someone notifies them in the unified inbox, so a reply is
        # never something the author has to come back and hunt for.
        if parent is not None and parent.user_id != request.user.id:
            notify_comment_reply(comment)

        return Response(
            StorefrontPostCommentSerializer(comment, context={'request': request}).data,
            status=status.HTTP_201_CREATED,
        )


class StorefrontPostCommentViewSet(
    mixins.UpdateModelMixin, mixins.DestroyModelMixin, viewsets.GenericViewSet
):
    """Editing and removing a single comment.

    The author may edit or delete their own comment; the owner of the post may
    remove (but not rewrite) anything on their page — moderation without
    putting words in someone else's mouth.
    """

    serializer_class = StorefrontPostCommentSerializer
    permission_classes = [permissions.IsAuthenticated]

    def get_queryset(self):
        return StorefrontPostComment.objects.select_related(
            'user', 'user__account', 'post', 'post__storefront'
        )

    def perform_update(self, serializer):
        if serializer.instance.user_id != self.request.user.id:
            raise PermissionDenied('فقط نویسنده می‌تواند دیدگاه را ویرایش کند.')
        serializer.save()

    def perform_destroy(self, instance):
        is_author = instance.user_id == self.request.user.id
        is_post_owner = instance.post.storefront.user_id == self.request.user.id
        if not (is_author or is_post_owner):
            raise PermissionDenied('اجازه حذف این دیدگاه را ندارید.')
        instance.delete()


# ========================================
# Management command centre (staff only)
# ========================================
def _can_manage(user, permission_codename: str) -> bool:
    return bool(user.is_superuser or user.has_perm(f'shop.{permission_codename}'))


def _audit(actor, action: str, target, summary: str, metadata: dict | None = None):
    return AdminAuditLog.objects.create(
        actor=actor,
        action=action,
        target_type=target.__class__.__name__,
        target_id=str(target.pk),
        summary=summary,
        metadata=metadata or {},
    )


@extend_schema(
    request=ShipmentTrackingEventCreateSerializer,
    responses={200: ShipmentTrackingEventSerializer, 201: ShipmentTrackingEventSerializer},
)
@api_view(['POST'])
@permission_classes([permissions.IsAuthenticated])
def management_record_tracking_event(request, shipment_id):
    """Append a normalized shipment event; customers have no write endpoint."""
    if not (
        _can_manage(request.user, 'add_shipmenttrackingevent')
        or _can_manage(request.user, 'change_shipment')
    ):
        raise PermissionDenied('اجازه ثبت رویداد رهگیری را ندارید.')

    shipment = get_object_or_404(Shipment.objects.select_related('order'), pk=shipment_id)
    serializer = ShipmentTrackingEventCreateSerializer(data=request.data)
    serializer.is_valid(raise_exception=True)
    payload = serializer.validated_data
    provider_event_id = payload.get('provider_event_id', '')
    already_exists = bool(
        provider_event_id
        and shipment.events.filter(provider_event_id=provider_event_id).exists()
    )
    event = record_tracking_event(
        shipment,
        status=payload['status'],
        description=payload['description'],
        occurred_at=payload['occurred_at'],
        location=payload.get('location', ''),
        provider_event_id=provider_event_id,
    )
    _audit(
        request.user,
        'shipment_tracking_recorded',
        shipment,
        f'رویداد رهگیری سفارش {shipment.order.code} ثبت شد.',
        {'event_id': event.pk, 'status': event.status, 'idempotent_replay': already_exists},
    )
    return Response(
        ShipmentTrackingEventSerializer(event).data,
        status=status.HTTP_200_OK if already_exists else status.HTTP_201_CREATED,
    )


@documented_api
@api_view(['GET'])
@permission_classes([IsModerator])
def management_dashboard(request):
    can_view_orders = _can_manage(request.user, 'view_order')
    can_view_finance = _can_manage(request.user, 'view_financialledgerentry')
    paid_revenue = Order.objects.filter(payment_status='paid').aggregate(total=Sum('total_price'))['total'] or 0 if can_view_finance else None
    pending_orders = Order.objects.filter(status='awaiting_review').count() if can_view_orders else None
    open_complaints = StorefrontComplaint.objects.exclude(status__in=['resolved', 'rejected']).count() if _can_manage(request.user, 'view_storefrontcomplaint') else None
    pending_posts = StorefrontPost.objects.filter(status='pending_review').count() if _can_manage(request.user, 'view_storefrontpost') else None
    pending_listings = MarketplaceListing.objects.filter(status='pending_review').count() if _can_manage(request.user, 'view_marketplacelisting') else None
    low_stock = Product.objects.filter(status='published', stock__lt=10).count() if _can_manage(request.user, 'view_product') else None
    recent_orders = Order.objects.prefetch_related('items').all()[:8] if can_view_orders else []
    return Response({
        'viewer': {
            'username': request.user.username,
            'is_superuser': request.user.is_superuser,
            'groups': list(request.user.groups.values_list('name', flat=True)),
        },
        'metrics': {
            'paid_revenue': paid_revenue,
            'pending_orders': pending_orders,
            'open_complaints': open_complaints,
            'pending_posts': pending_posts,
            'pending_listings': pending_listings,
            'low_stock_products': low_stock,
            'active_storefronts': Storefront.objects.filter(is_verified=True).count() if _can_manage(request.user, 'view_storefront') else None,
            'active_affiliates': AffiliateProfile.objects.filter(status='active').count() if _can_manage(request.user, 'view_affiliateprofile') else None,
        },
        'recent_orders': OrderSerializer(recent_orders, many=True).data,
        # The review queue is surfaced on the dashboard itself so a moderator
        # sees pending work without first opening a separate tab.
        'pending_review': {
            'listings': MarketplaceListingSerializer(
                MarketplaceListing.objects.select_related('storefront')
                .filter(status='pending_review').order_by('-created_at')[:8],
                many=True, context={'request': request},
            ).data if _can_manage(request.user, 'view_marketplacelisting') else [],
            'posts': StorefrontPostSerializer(
                StorefrontPost.objects.select_related('storefront')
                .filter(status='pending_review').order_by('-created_at')[:8],
                many=True, context={'request': request},
            ).data if _can_manage(request.user, 'view_storefrontpost') else [],
        },
        'viewer_level': account_level(request.user),
        'viewer_capabilities': capabilities_for(request.user),
        'alerts': [
            {'type': 'complaint', 'count': open_complaints, 'label': 'شکایت باز'},
            {'type': 'posts', 'count': pending_posts, 'label': 'پست/استوری در انتظار بررسی'},
            {'type': 'listings', 'count': pending_listings, 'label': 'آگهی در انتظار بررسی'},
            {'type': 'stock', 'count': low_stock, 'label': 'محصول با موجودی کم'},
        ],
    })


@documented_api
@api_view(['GET'])
@permission_classes([permissions.AllowAny])
def access_levels(request):
    """The access ladder, what each step unlocks, and where the viewer stands.

    One endpoint so the profile chip, the support page's refusal and the
    management console all read the same numbers instead of each keeping a copy
    that can go stale. Public by design: the ladder itself is not a secret, and
    a person deciding whether to verify their phone should be able to read what
    it buys them.
    """
    viewer = request.user if getattr(request.user, 'is_authenticated', False) else None
    rank = None
    level = level_for(viewer) if viewer is not None else 0
    if viewer is not None:
        from .levels import rank_for

        row = rank_for(level)
        if row is not None:
            rank = {'value': row.value, 'label': row.label, 'short_label': row.short, 'promise': row.promise}
    return Response({
        'ladder': level_matrix(),
        'capabilities': {
            key: {'label': label, 'minimum_level': floor}
            for key, (label, floor) in CAPABILITIES.items()
        },
        'level_range': {'min': MINIMUM_LEVEL, 'max': MAXIMUM_LEVEL},
        'viewer_level': level,
        'viewer_rank': rank,
        'viewer_is_staff': bool(viewer is not None and (is_staff_level(level) or viewer.is_superuser)),
        'viewer_capabilities': capabilities_for(viewer) if viewer is not None else {},
        'next_step': next_step(viewer) if viewer is not None else None,
    })


#: The two permissions the service queues are gated on. Granting the desk-agent
#: rank means granting exactly these — not a group, which would also decide
#: *what else* this person may change. The scope stays the operator's own call
#: in the staff screen; the rank only opens the queue it promises.
DESK_QUEUE_PERMISSIONS = (
    'view_platformfeedback',
    'view_farmconsultationrequest',
)


def _sync_desk_permissions(member, level: int) -> None:
    """Give a desk agent their queue, and take it back when they leave the post."""
    from .models import UserAccount

    should_have = level >= UserAccount.LEVEL_DESK_AGENT
    permissions = Permission.objects.filter(
        codename__in=DESK_QUEUE_PERMISSIONS, content_type__app_label='shop',
    )
    held = set(member.user_permissions.values_list('codename', flat=True))
    for permission in permissions:
        if should_have and permission.codename not in held:
            member.user_permissions.add(permission)
        elif not should_have and permission.codename in held:
            member.user_permissions.remove(permission)


def _level_range_message() -> str:
    """«بین ۱ تا ۸» derived from the ladder, so it cannot go stale on a new step."""
    from .persian import fa_digits

    return f'سطح باید عددی بین {fa_digits(str(MINIMUM_LEVEL))} تا {fa_digits(str(MAXIMUM_LEVEL))} باشد.'


@documented_api
@api_view(['GET', 'PATCH'])
@permission_classes([IsAdminLevel])
def management_staff(request):
    if account_level(request.user) < UserAccount.LEVEL_OWNER:
        return Response({'error': 'تنها مالک/سوپریوزر می‌تواند دسترسی کارمندان را تغییر دهد.'}, status=status.HTTP_403_FORBIDDEN)

    if request.method == 'GET':
        staff = User.objects.filter(is_staff=True).prefetch_related('groups').order_by('username')
        return Response({
            'roles': list(ROLE_PERMISSIONS.keys()),
            'staff': [
                {
                    'id': member.id,
                    'username': member.username,
                    'email': member.email,
                    'is_superuser': member.is_superuser,
                    'is_active': member.is_active,
                    'groups': list(member.groups.values_list('name', flat=True)),
                }
                for member in staff
            ],
        })

    username = str(request.data.get('username', '')).strip()
    groups = request.data.get('groups', [])
    is_active = request.data.get('is_active', True)
    if not username or not isinstance(groups, list):
        return Response({'error': 'نام کاربری و فهرست نقش‌ها الزامی است.'}, status=status.HTTP_400_BAD_REQUEST)
    invalid = set(groups) - set(ROLE_PERMISSIONS)
    if invalid:
        return Response({'error': f"نقش نامعتبر: {', '.join(sorted(invalid))}"}, status=status.HTTP_400_BAD_REQUEST)
    member = get_object_or_404(User, username=username)
    if member.is_superuser and member != request.user:
        return Response({'error': 'تغییر نقش سوپریوزر دیگر از این مسیر مجاز نیست.'}, status=status.HTTP_403_FORBIDDEN)
    member.is_staff = True
    member.is_active = bool(is_active)
    member.save(update_fields=['is_staff', 'is_active'])
    member.groups.set(Group.objects.filter(name__in=groups))
    _audit(request.user, 'staff_roles_updated', member, f'نقش‌های {member.username} به‌روزرسانی شد.', {'groups': groups, 'is_active': bool(is_active)})
    return Response({'username': member.username, 'groups': list(member.groups.values_list('name', flat=True)), 'is_active': member.is_active})


@documented_api
@api_view(['GET'])
@permission_classes([IsModerator])
def management_audit(request):
    if not request.user.is_superuser and not _can_manage(request.user, 'view_adminauditlog'):
        return Response({'error': 'دسترسی مشاهده لاگ مدیریتی ندارید.'}, status=status.HTTP_403_FORBIDDEN)
    return Response(AdminAuditLogSerializer(AdminAuditLog.objects.select_related('actor')[:100], many=True).data)


@documented_api
@api_view(['POST'])
@permission_classes([IsModerator])
def management_mark_order_paid(request, code):
    if not _can_manage(request.user, 'change_order'):
        return Response({'error': 'مجوز مدیریت سفارش ندارید.'}, status=status.HTTP_403_FORBIDDEN)
    order = get_object_or_404(Order, code=code)
    try:
        order, coupon = mark_order_paid_and_reward(order)
    except ValueError as error:
        return Response({'error': str(error)}, status=status.HTTP_409_CONFLICT)
    _audit(request.user, 'order_paid', order, f'پرداخت سفارش {order.code} تأیید شد.', {'coupon': coupon.code if coupon else None})
    return Response({'order': OrderSerializer(order).data, 'coupon': CouponSerializer(coupon).data if coupon else None})


@documented_api
@api_view(['POST'])
@permission_classes([IsModerator])
def management_moderate_content(request, content_type, object_id):
    """Approve or reject one piece of content.

    Rejecting requires a reason: it is stored on the listing so the seller can
    read *why* it was rejected, and mirrored into the audit log so the decision
    is attributable.
    """
    status_value = request.data.get('status')
    reason = str(request.data.get('reason', '')).strip()
    rejecting = status_value == 'rejected'
    if rejecting and len(reason) < 5:
        return Response(
            {
                'error': 'برای رد محتوا باید دلیل بنویسید.',
                'fields': {'reason': ['دلیل رد باید حداقل ۵ کاراکتر باشد.']},
            },
            status=status.HTTP_400_BAD_REQUEST,
        )

    if content_type == 'comment':
        if not _can_manage(request.user, 'change_comment'):
            return Response({'error': 'مجوز مدیریت کامنت ندارید.'}, status=status.HTTP_403_FORBIDDEN)
        obj = get_object_or_404(Comment, id=object_id)
        obj.active = status_value == 'published'
        obj.save(update_fields=['active', 'updated'])
    elif content_type == 'post':
        if not _can_manage(request.user, 'change_storefrontpost'):
            return Response({'error': 'مجوز مدیریت محتوا ندارید.'}, status=status.HTTP_403_FORBIDDEN)
        if status_value not in dict(StorefrontPost.STATUS_CHOICES):
            return Response({'error': 'وضعیت محتوا نامعتبر است.'}, status=status.HTTP_400_BAD_REQUEST)
        obj = get_object_or_404(StorefrontPost, id=object_id)
        obj.status = status_value
        obj.save(update_fields=['status', 'updated_at'])
    elif content_type == 'listing':
        if not _can_manage(request.user, 'change_marketplacelisting'):
            return Response({'error': 'مجوز مدیریت آگهی ندارید.'}, status=status.HTTP_403_FORBIDDEN)
        if status_value not in dict(MarketplaceListing.STATUS_CHOICES):
            return Response({'error': 'وضعیت آگهی نامعتبر است.'}, status=status.HTTP_400_BAD_REQUEST)
        obj = get_object_or_404(MarketplaceListing, id=object_id)
        obj.status = status_value
        obj.rejection_reason = reason if rejecting else ''
        obj.reviewed_at = timezone.now()
        obj.reviewed_by = request.user
        obj.save(update_fields=[
            'status', 'rejection_reason', 'reviewed_at', 'reviewed_by', 'updated_at',
        ])
    else:
        return Response({'error': 'نوع محتوا نامعتبر است.'}, status=status.HTTP_400_BAD_REQUEST)

    _audit(
        request.user,
        'content_rejected' if rejecting else 'content_moderated',
        obj,
        f'{content_type} {object_id} به {status_value} تغییر کرد.',
        {'status': status_value, 'reason': reason},
    )
    return Response({'id': obj.id, 'status': status_value, 'reason': reason})


@documented_api
@api_view(['POST'])
@permission_classes([IsModerator])
def management_bulk_moderate(request):
    """Approve or reject many items of one type in a single transaction.

    Either the whole batch applies or none of it does, so a partially-moderated
    queue cannot result from one failing row.
    """
    content_type = str(request.data.get('content_type', '')).strip()
    ids = request.data.get('ids') or []
    status_value = request.data.get('status')
    reason = str(request.data.get('reason', '')).strip()

    if content_type not in {'listing', 'post', 'comment'}:
        return Response({'error': 'نوع محتوا نامعتبر است.'}, status=status.HTTP_400_BAD_REQUEST)
    if not isinstance(ids, list) or not ids:
        return Response(
            {'error': 'حداقل یک مورد را انتخاب کنید.', 'fields': {'ids': ['فهرست شناسه‌ها خالی است.']}},
            status=status.HTTP_400_BAD_REQUEST,
        )
    if len(ids) > 100:
        return Response({'error': 'در هر درخواست حداکثر ۱۰۰ مورد قابل بررسی است.'}, status=status.HTTP_400_BAD_REQUEST)
    rejecting = status_value == 'rejected'
    if rejecting and len(reason) < 5:
        return Response(
            {'error': 'برای رد گروهی باید دلیل بنویسید.', 'fields': {'reason': ['دلیل رد الزامی است.']}},
            status=status.HTTP_400_BAD_REQUEST,
        )

    permission_map = {
        'listing': 'change_marketplacelisting',
        'post': 'change_storefrontpost',
        'comment': 'change_comment',
    }
    if not _can_manage(request.user, permission_map[content_type]):
        return Response({'error': 'مجوز لازم برای این عملیات را ندارید.'}, status=status.HTTP_403_FORBIDDEN)

    with transaction.atomic():
        if content_type == 'listing':
            if status_value not in dict(MarketplaceListing.STATUS_CHOICES):
                return Response({'error': 'وضعیت آگهی نامعتبر است.'}, status=status.HTTP_400_BAD_REQUEST)
            updated = MarketplaceListing.objects.filter(id__in=ids).update(
                status=status_value,
                rejection_reason=reason if rejecting else '',
                reviewed_at=timezone.now(),
                reviewed_by=request.user,
                updated_at=timezone.now(),
            )
        elif content_type == 'post':
            if status_value not in dict(StorefrontPost.STATUS_CHOICES):
                return Response({'error': 'وضعیت محتوا نامعتبر است.'}, status=status.HTTP_400_BAD_REQUEST)
            updated = StorefrontPost.objects.filter(id__in=ids).update(
                status=status_value, updated_at=timezone.now()
            )
        else:
            updated = Comment.objects.filter(id__in=ids).update(
                active=status_value == 'published', updated=timezone.now()
            )

        AdminAuditLog.objects.create(
            actor=request.user,
            action='content_bulk_rejected' if rejecting else 'content_bulk_moderated',
            target_type=content_type,
            target_id=','.join(str(i) for i in ids[:20]),
            summary=f'{updated} مورد {content_type} به {status_value} تغییر کرد.',
            metadata={'ids': ids, 'status': status_value, 'reason': reason},
        )

    return Response({'updated': updated, 'status': status_value})


@documented_api
@api_view(['GET'])
@permission_classes([IsModerator])
def management_moderation_queue(request):
    """A single paginated queue across listings, posts, comments and reports.

    ``?type=`` narrows to one content type and ``?status=`` to one state;
    without them the caller gets everything currently awaiting review.
    """
    content_type = request.query_params.get('type', 'all')
    status_filter = request.query_params.get('status', 'pending')
    search = request.query_params.get('search', '').strip()
    try:
        page = max(int(request.query_params.get('page', 1)), 1)
        page_size = min(max(int(request.query_params.get('page_size', 20)), 1), 100)
    except (TypeError, ValueError):
        return Response({'error': 'پارامترهای صفحه‌بندی نامعتبر است.'}, status=status.HTTP_400_BAD_REQUEST)

    rows = []

    if content_type in {'all', 'listing'} and _can_manage(request.user, 'view_marketplacelisting'):
        listings = MarketplaceListing.objects.select_related('storefront')
        if status_filter == 'pending':
            listings = listings.filter(status='pending_review')
        elif status_filter != 'all':
            listings = listings.filter(status=status_filter)
        if search:
            listings = listings.filter(Q(title__icontains=search) | Q(storefront__name__icontains=search))
        for listing in listings.order_by('-created_at')[:500]:
            rows.append({
                'type': 'listing',
                'id': listing.id,
                'title': listing.title,
                'excerpt': listing.description[:160],
                'status': listing.status,
                'status_label': listing.get_status_display(),
                'storefront': listing.storefront.name,
                'storefront_slug': listing.storefront.slug,
                'image_url': listing.image_url,
                'rejection_reason': listing.rejection_reason,
                'created_at': listing.created_at,
            })

    if content_type in {'all', 'post'} and _can_manage(request.user, 'view_storefrontpost'):
        posts = StorefrontPost.objects.select_related('storefront')
        if status_filter == 'pending':
            posts = posts.filter(status='pending_review')
        elif status_filter != 'all':
            posts = posts.filter(status=status_filter)
        if search:
            posts = posts.filter(Q(caption__icontains=search) | Q(storefront__name__icontains=search))
        for post in posts.order_by('-created_at')[:500]:
            rows.append({
                'type': 'post',
                'id': post.id,
                'title': post.get_post_type_display(),
                'excerpt': post.caption[:160],
                'status': post.status,
                'status_label': post.get_status_display(),
                'storefront': post.storefront.name,
                'storefront_slug': post.storefront.slug,
                'image_url': post.image_url,
                'rejection_reason': '',
                'created_at': post.created_at,
            })

    if content_type in {'all', 'comment'} and _can_manage(request.user, 'view_comment'):
        comments = Comment.objects.select_related('product')
        if status_filter == 'pending':
            comments = comments.filter(active=False)
        elif status_filter == 'published':
            comments = comments.filter(active=True)
        if search:
            comments = comments.filter(Q(body__icontains=search) | Q(name__icontains=search))
        for comment in comments.order_by('-created')[:500]:
            rows.append({
                'type': 'comment',
                'id': comment.id,
                'title': f'نظر {comment.name}',
                'excerpt': comment.body[:160],
                'status': 'published' if comment.active else 'pending_review',
                'status_label': 'منتشر شده' if comment.active else 'در انتظار بررسی',
                'storefront': '',
                'storefront_slug': '',
                'image_url': comment.image.url if comment.image else '',
                'rejection_reason': '',
                'created_at': comment.created,
            })

    if content_type in {'all', 'feedback'} and _can_manage(request.user, 'view_platformfeedback'):
        feedback = PlatformFeedback.objects.all()
        if status_filter == 'pending':
            feedback = feedback.filter(status='new')
        elif status_filter != 'all':
            feedback = feedback.filter(status=status_filter)
        if search:
            feedback = feedback.filter(Q(subject__icontains=search) | Q(message__icontains=search))
        for entry in feedback.order_by('-created_at')[:500]:
            rows.append({
                'type': 'feedback',
                'id': entry.id,
                'title': entry.subject,
                'excerpt': entry.message[:160],
                'status': entry.status,
                'status_label': entry.get_status_display(),
                'storefront': '',
                'storefront_slug': '',
                'image_url': '',
                'rejection_reason': '',
                'created_at': entry.created_at,
            })

    if content_type in {'all', 'complaint'} and _can_manage(request.user, 'view_storefrontcomplaint'):
        complaints = StorefrontComplaint.objects.select_related('storefront')
        if status_filter == 'pending':
            complaints = complaints.exclude(status__in=['resolved', 'rejected'])
        elif status_filter != 'all':
            complaints = complaints.filter(status=status_filter)
        if search:
            complaints = complaints.filter(Q(subject__icontains=search) | Q(description__icontains=search))
        for complaint in complaints.order_by('-created_at')[:500]:
            rows.append({
                'type': 'complaint',
                'id': complaint.id,
                'title': complaint.subject,
                'excerpt': complaint.description[:160],
                'status': complaint.status,
                'status_label': complaint.get_status_display(),
                'storefront': complaint.storefront.name,
                'storefront_slug': complaint.storefront.slug,
                'image_url': '',
                'rejection_reason': complaint.resolution_note,
                'created_at': complaint.created_at,
            })

    rows.sort(key=lambda row: row['created_at'], reverse=True)
    total = len(rows)
    start = (page - 1) * page_size
    return Response({
        'count': total,
        'page': page,
        'page_size': page_size,
        'total_pages': (total + page_size - 1) // page_size or 1,
        'results': rows[start:start + page_size],
    })


@documented_api
@api_view(['GET', 'PATCH'])
@permission_classes([IsAdminLevel])
def management_users(request):
    """List platform users and change their access level.

    Guardrails encoded here rather than left to the UI:
    * only a level-5 owner may create or modify another owner;
    * an owner can never be demoted or deactivated through this endpoint —
      including by themselves, which would otherwise lock the platform out.
    """
    actor_level = account_level(request.user)

    if request.method == 'GET':
        search = request.query_params.get('search', '').strip()
        level_filter = request.query_params.get('level', '').strip()
        try:
            page = max(int(request.query_params.get('page', 1)), 1)
            page_size = min(max(int(request.query_params.get('page_size', 20)), 1), 100)
        except (TypeError, ValueError):
            return Response({'error': 'پارامترهای صفحه‌بندی نامعتبر است.'}, status=status.HTTP_400_BAD_REQUEST)

        queryset = User.objects.select_related('account').prefetch_related('groups').order_by('-date_joined')
        if search:
            queryset = queryset.filter(
                Q(username__icontains=search) | Q(email__icontains=search) |
                Q(first_name__icontains=search) | Q(last_name__icontains=search)
            )
        if level_filter.isdigit():
            queryset = queryset.filter(account__level=int(level_filter))

        # «کی همین حالا داخل سایت است» از همان جدول حضور خوانده می‌شود که میانه‌ی
        # درخواست‌های واقعی نوشته‌اش می‌کند؛ نه از یک دکمه‌ی «online» در مرورگر.
        capacity = CapacitySettings.load()
        since = timezone.now() - timedelta(minutes=max(1, capacity.activity_window_minutes))
        present = PresenceBeat.objects.filter(last_seen_at__gte=since, kind=PresenceBeat.KIND_USER)
        if request.query_params.get('online') in ('1', 'true'):
            queryset = queryset.filter(pk__in=present.values_list('user_id', flat=True))
        if request.query_params.get('inactive') in ('1', 'true'):
            queryset = queryset.filter(is_active=False)

        total = queryset.count()
        start = (page - 1) * page_size
        members = queryset[start:start + page_size]
        ids = [member.pk for member in members]
        beats = {beat.user_id: beat for beat in present.filter(user_id__in=ids)}
        orders = dict(
            Order.objects.filter(user_id__in=ids).values('user').annotate(total=Count('id'))
            .values_list('user', 'total')
        )
        reviews = dict(
            Comment.objects.filter(user_id__in=ids, parent__isnull=True).values('user').annotate(total=Count('id'))
            .values_list('user', 'total')
        )
        return Response({
            'count': total,
            'page': page,
            'page_size': page_size,
            'total_pages': (total + page_size - 1) // page_size or 1,
            'presence_window_minutes': capacity.activity_window_minutes,
            'levels': [{'value': value, 'label': label} for value, label in UserAccount.LEVEL_CHOICES],
            'ladder': level_matrix(),
            'results': [
                {
                    'id': member.id,
                    'username': member.username,
                    'email': member.email,
                    'full_name': member.get_full_name(),
                    'level': account_level(member),
                    'level_label': dict(UserAccount.LEVEL_CHOICES).get(account_level(member), ''),
                    'is_active': member.is_active,
                    'is_staff': member.is_staff,
                    'is_superuser': member.is_superuser,
                    'groups': list(member.groups.values_list('name', flat=True)),
                    'date_joined': member.date_joined,
                    'orders': orders.get(member.pk, 0),
                    'reviews': reviews.get(member.pk, 0),
                    'online': member.pk in beats,
                    'last_seen_at': beats[member.pk].last_seen_at if member.pk in beats else None,
                    'requests_in_window': beats[member.pk].requests if member.pk in beats else 0,
                    'current_path': beats[member.pk].path if member.pk in beats else '',
                }
                for member in members
            ],
        })

    username = str(request.data.get('username', '')).strip()
    if not username:
        return Response(
            {'error': 'نام کاربری الزامی است.', 'fields': {'username': ['نام کاربری را وارد کنید.']}},
            status=status.HTTP_400_BAD_REQUEST,
        )
    member = get_object_or_404(User.objects.select_related('account'), username=username)
    member_level = account_level(member)

    if member_level >= UserAccount.LEVEL_OWNER:
        return Response(
            {'error': 'حساب مالک سیستم قابل تغییر یا حذف نیست.'},
            status=status.HTTP_403_FORBIDDEN,
        )

    new_level = request.data.get('level')
    if new_level is not None:
        try:
            new_level = int(new_level)
        except (TypeError, ValueError):
            return Response(
                {'error': 'سطح دسترسی نامعتبر است.', 'fields': {'level': [_level_range_message()]}},
                status=status.HTTP_400_BAD_REQUEST,
            )
        if new_level not in dict(UserAccount.LEVEL_CHOICES):
            return Response(
                {'error': 'سطح دسترسی نامعتبر است.', 'fields': {'level': [_level_range_message()]}},
                status=status.HTTP_400_BAD_REQUEST,
            )
        if new_level >= UserAccount.LEVEL_OWNER and actor_level < UserAccount.LEVEL_OWNER:
            return Response(
                {'error': 'تنها مالک سیستم می‌تواند مالک جدید تعیین کند.'},
                status=status.HTTP_403_FORBIDDEN,
            )
        if new_level >= actor_level and actor_level < UserAccount.LEVEL_OWNER:
            return Response(
                {'error': 'نمی‌توانید سطحی برابر یا بالاتر از سطح خودتان اعطا کنید.'},
                status=status.HTTP_403_FORBIDDEN,
            )

        with transaction.atomic():
            account, _ = UserAccount.objects.get_or_create(user=member, defaults={'phone': ''})
            account.level = new_level
            account.save(update_fields=['level', 'updated'])
            # Staff levels need the Django flag too so the admin site and any
            # IsAdminUser-protected endpoint stay consistent with the level.
            member.is_staff = new_level in UserAccount.STAFF_LEVELS
            if new_level >= UserAccount.LEVEL_OWNER:
                member.is_superuser = True
            member.save(update_fields=['is_staff', 'is_superuser'])
            _sync_desk_permissions(member, new_level)
        _audit(request.user, 'user_level_changed', member, f'سطح {member.username} به {new_level} تغییر کرد.', {'level': new_level})

    if 'is_active' in request.data:
        member.is_active = bool(request.data.get('is_active'))
        member.save(update_fields=['is_active'])
        _audit(request.user, 'user_activation_changed', member, f'وضعیت فعال بودن {member.username} تغییر کرد.', {'is_active': member.is_active})

    member.refresh_from_db()
    return Response({
        'username': member.username,
        'level': account_level(member),
        'is_active': member.is_active,
        'is_staff': member.is_staff,
    })
