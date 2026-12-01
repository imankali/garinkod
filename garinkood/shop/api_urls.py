from django.urls import path, include
from rest_framework.routers import DefaultRouter
from . import (
    api_views, catalog_views, content_views, desk_views, farm_views, home_views, marketplace_views,
    ops_views, reference_views, studio_content_views,
)
from .messaging.webhooks import whatsapp_webhook

# ساخت Router
router = DefaultRouter()
router.register(r'categories', api_views.CategoryViewSet, basename='category')
router.register(r'products', api_views.ProductViewSet, basename='product')
router.register(r'comments', api_views.CommentViewSet, basename='comment')
router.register(r'cart', api_views.CartViewSet, basename='cart')
router.register(r'marketplace/listings', api_views.MarketplaceListingViewSet, basename='marketplace-listing')
router.register(r'marketplace/posts', api_views.StorefrontPostViewSet, basename='marketplace-post')
router.register(r'marketplace/post-comments', api_views.StorefrontPostCommentViewSet, basename='marketplace-post-comment')
router.register(r'marketplace/storefronts', marketplace_views.StorefrontDirectoryViewSet, basename='storefront-directory')
router.register(r'marketplace/highlights', marketplace_views.StorefrontHighlightViewSet, basename='storefront-highlight')
# Site content: the blog/growing guides, admin pages and the service catalogue.
# Services live under ``services/catalog`` so the existing POST
# ``services/requests`` route keeps resolving to the request form.
router.register(r'articles', content_views.SiteArticleViewSet, basename='article')
router.register(r'hero-slides', content_views.HeroSlideViewSet, basename='hero-slide')
router.register(r'pages', content_views.SitePageViewSet, basename='site-page')
router.register(r'services/catalog', content_views.ServiceViewSet, basename='service')

# Content production for the management console (سطح ۶ به بالا). The public
# read-only endpoints above stay untouched: a buyer's shop page and a manager's
# product form have different permissions and different fields, and gluing them
# together is how "the API lets the client set stock" bugs start.
router.register(r'management/content/products', studio_content_views.ProductWorkViewSet, basename='content-product')
router.register(r'management/content/articles', studio_content_views.ArticleWorkViewSet, basename='content-article')
router.register(r'management/content/categories', studio_content_views.CategoryWorkViewSet, basename='content-category')
router.register(r'management/content/subcategories', studio_content_views.SubCategoryWorkViewSet, basename='content-subcategory')
router.register(r'management/content/tags', studio_content_views.TagWorkViewSet, basename='content-tag')
router.register(r'management/content/hero-slides', studio_content_views.HeroSlideWorkViewSet, basename='content-hero-slide')

urlpatterns = [
    # API Routes (از Router)
    path('', include(router.urls)),
    # The home shop window in one response: rails, departments, storefronts,
    # marketplace rows, magazine and stories. One request instead of eighteen.
    path('home/', home_views.home_payload, name='api_home'),
    path(
        'management/content/options/',
        studio_content_views.StudioOptionsView.as_view({'get': 'list'}),
        name='content_options',
    ),

    # Auth Routes
    path('auth/register/', api_views.register, name='api_register'),
    path('auth/login/', api_views.login_view, name='api_login'),
    path('auth/otp/request/', api_views.request_login_otp, name='api_otp_request'),
    path('auth/otp/verify/', api_views.verify_login_otp_view, name='api_otp_verify'),
    path('auth/logout/', api_views.logout_view, name='api_logout'),
    path('auth/session/', api_views.auth_session, name='api_auth_session'),
    # Ask for the CSRF cookie at boot; public catalogue GETs no longer carry it
    # because a Set-Cookie makes them uncacheable for shared caches.
    path('auth/csrf/', api_views.csrf_token, name='api_csrf_token'),
    path('levels/', api_views.access_levels, name='api_levels'),

    # Signed official-provider callbacks (no browser/session authentication).
    path('messaging/webhooks/whatsapp/', whatsapp_webhook, name='api_whatsapp_webhook'),

    # Profile Route
    path('profile/', api_views.user_profile, name='api_profile'),
    path('profile/avatar/', api_views.user_avatar, name='api_profile_avatar'),

    # Reference data: geography and agricultural input doses
    path('locations/', reference_views.locations, name='api_locations'),
    path('agri/inputs/', reference_views.agri_inputs, name='api_agri_inputs'),
    path('agri/crops/', reference_views.agri_crops, name='api_agri_crops'),
    path('agri/calculate/', reference_views.calculate_dose, name='api_agri_calculate'),

    # Orders and interim payment coordination
    path('orders/checkout/', api_views.checkout, name='api_checkout'),
    path('orders/lookup/', api_views.order_lookup, name='api_order_lookup'),
    path('orders/cancel/', api_views.cancel_order, name='api_order_cancel'),
    path('orders/mine/', api_views.my_orders, name='api_my_orders'),

    # Agriculture services, farmer procurement and marketplace storefronts
    path('services/requests/', api_views.create_service_request, name='api_service_request'),
    path('procurement/requests/', api_views.create_procurement_request, name='api_procurement_request'),
    path('marketplace/storefront/', api_views.my_storefront, name='api_my_storefront'),
    path('marketplace/storefront/availability/', marketplace_views.storefront_name_available, name='api_storefront_availability'),
    path('marketplace/following/', marketplace_views.my_following, name='api_my_following'),

    # Direct messages between buyers and storefronts
    path('marketplace/conversations/', marketplace_views.my_conversations, name='api_my_conversations'),
    path(
        'marketplace/conversations/<int:conversation_id>/messages/',
        marketplace_views.conversation_messages,
        name='api_conversation_messages',
    ),
    # Edit / delete one of the caller's own messages.
    path(
        'marketplace/conversations/<int:conversation_id>/messages/<int:message_id>/',
        marketplace_views.conversation_message_detail,
        name='api_conversation_message_detail',
    ),
    path(
        'marketplace/conversations/<int:conversation_id>/stream/',
        marketplace_views.conversation_events,
        name='api_conversation_stream',
    ),
    path(
        'marketplace/storefronts/<str:slug>/conversation/',
        marketplace_views.storefront_conversation,
        name='api_storefront_conversation',
    ),
    # The unified inbox: support, consulting and comment-reply threads all
    # resolve through the same conversation/message endpoints as storefront chat.
    path(
        'marketplace/conversations/service/<str:channel>/',
        marketplace_views.service_conversation,
        name='api_service_conversation',
    ),
    path(
        'marketplace/conversations/farmer/<int:user_id>/',
        marketplace_views.start_farmer_conversation,
        name='api_start_farmer_conversation',
    ),

    # Service desks: duty windows, presence, canned replies, closing, survey.
    # The farmer's chat and the operator's queue read the same object, so the
    # «کی آنلاین است / ساعت کاری» sentence can never disagree between them.
    path('desk/state/', desk_views.desk_state, name='api_desk_state'),
    path('desk/queue/', desk_views.desk_queue, name='api_desk_queue'),
    path(
        'desk/conversations/<int:conversation_id>/customer-card/',
        desk_views.conversation_customer_card,
        name='api_desk_customer_card',
    ),
    path('desk/ratings/', desk_views.desk_ratings, name='api_desk_ratings'),
    path(
        'desk/conversations/<int:conversation_id>/close/',
        desk_views.close_conversation,
        name='api_desk_close_conversation',
    ),
    path(
        'desk/conversations/<int:conversation_id>/rate/',
        desk_views.rate_conversation,
        name='api_desk_rate_conversation',
    ),
    path(
        'desk/conversations/<int:conversation_id>/handoff/',
        desk_views.handoff_thread,
        name='api_desk_handoff',
    ),

    # Farm profile: lands, calendars and consultation
    path('farm/lands/', farm_views.my_lands, name='api_farm_lands'),
    path('farm/lands/<int:land_id>/', farm_views.land_detail, name='api_farm_land_detail'),
    path('farm/lands/<int:land_id>/events/', farm_views.land_events, name='api_farm_land_events'),
    path('farm/events/<int:event_id>/', farm_views.event_detail, name='api_farm_event_detail'),
    path('farm/calendar/', farm_views.my_calendar, name='api_farm_calendar'),
    path('farm/consultations/', farm_views.my_consultations, name='api_farm_consultations'),

    # Consultant side (level 3+)
    path('farm/consulting/requests/', farm_views.consulting_requests, name='api_consulting_requests'),
    path('farm/consulting/requests/<int:consultation_id>/reply/', farm_views.consulting_reply, name='api_consulting_reply'),
    path('farm/consulting/farmers/', farm_views.consulting_farmers, name='api_consulting_farmers'),
    path('farm/consulting/farmers/<int:user_id>/', farm_views.consulting_farmer_dossier, name='api_consulting_farmer_dossier'),
    path('farm/consulting/lands/<int:land_id>/events/', farm_views.consulting_land_event, name='api_consulting_land_event'),
    path('marketplace/finance/', api_views.storefront_finance, name='api_storefront_finance'),
    path('marketplace/finance/withdraw/', api_views.storefront_finance_withdraw, name='api_storefront_finance_withdraw'),
    path('marketplace/finance/export/', api_views.storefront_finance_export, name='api_storefront_finance_export'),
    # Editorial/landing content, contact channels and the newsletter
    path('site/contact/', content_views.site_contact, name='api_site_contact'),
    path('site/about/', content_views.site_about, name='api_site_about'),
    # Legal documents: the hub, then one document by slug.
    # Catalogue landing pages, buyer experiences and the shop's own policies.
    path('catalog/index/', catalog_views.catalog_index, name='api_catalog_index'),
    # ``str`` rather than the slug converter: a Persian brand or tag slug is
    # legitimately non-ASCII and must not 404 on its own address.
    path(
        'catalog/landing/<str:kind>/<str:slug>/',
        catalog_views.catalog_landing,
        name='api_catalog_landing',
    ),
    path('testimonials/', catalog_views.buyer_experiences, name='api_testimonials'),
    path('site/policies/', catalog_views.site_policies, name='api_site_policies'),
    path('legal/', content_views.legal_index, name='api_legal_index'),
    path('legal/<slug:slug>/', content_views.legal_document, name='api_legal_document'),
    path('guides/index/', content_views.growing_index, name='api_growing_index'),
    path('newsletter/subscribe/', content_views.newsletter_subscribe, name='api_newsletter_subscribe'),
    path('newsletter/unsubscribe/', content_views.newsletter_unsubscribe, name='api_newsletter_unsubscribe'),

    path('features/', api_views.feature_flags_view, name='api_feature_flags'),
    path('shipping/quote/', api_views.shipping_quote_view, name='api_shipping_quote'),
    path('payments/options/', api_views.payment_options_view, name='api_payment_options'),
    path('payments/zarinpal/restart/', api_views.restart_zarinpal_payment, name='api_zarinpal_restart'),
    path('payments/zarinpal/callback/', api_views.zarinpal_callback, name='zarinpal_callback'),
    path('notifications/webpush/', api_views.webpush_subscriptions, name='api_webpush_subscriptions'),
    path('affiliate/me/', api_views.affiliate_me, name='api_affiliate_me'),
    path('feedback/', api_views.submit_feedback, name='api_feedback'),
    path('complaints/storefront/', api_views.submit_storefront_complaint, name='api_storefront_complaint'),
    path('visual-search/', api_views.visual_search, name='api_visual_search'),
    path('rewards/me/', api_views.my_rewards, name='api_my_rewards'),
    path('wallet/me/', api_views.my_wallet, name='api_my_wallet'),

    # Staff command centre
    path('management/dashboard/', api_views.management_dashboard, name='management_dashboard'),
    path('management/staff/', api_views.management_staff, name='management_staff'),
    path('management/audit/', api_views.management_audit, name='management_audit'),
    path('management/orders/<str:code>/mark-paid/', api_views.management_mark_order_paid, name='management_mark_order_paid'),
    path(
        'management/shipments/<uuid:shipment_id>/events/',
        api_views.management_record_tracking_event,
        name='management_shipment_tracking_event',
    ),
    path('management/users/', api_views.management_users, name='management_users'),
    # Operations: the health of the machine, the notebook of what broke, and the
    # inbox for a visitor's own report of an error. Staff session or ops token.
    path('ops/health/', ops_views.health, name='ops_health'),
    path('ops/logs/', ops_views.log_list, name='ops_logs'),
    path('ops/logs/<int:pk>/resolve/', ops_views.log_resolve, name='ops_log_resolve'),
    path('system/report/', ops_views.client_report, name='system_report'),
    path('ops/admission/', ops_views.admission_state, name='ops_admission'),
    path('management/moderation/queue/', api_views.management_moderation_queue, name='management_moderation_queue'),
    path('management/moderation/bulk/', api_views.management_bulk_moderate, name='management_bulk_moderate'),
    path('management/moderate/<str:content_type>/<int:object_id>/', api_views.management_moderate_content, name='management_moderate_content'),
]