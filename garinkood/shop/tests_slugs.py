"""Coverage for the Persian slug helpers.

The slug pipeline is what keeps storefront and listing addresses readable and
unique, so the cases below pin the folding rules (Arabic lookalikes, zero-width
marks), the truncation arithmetic, and the race-safe save that retries on the
database's own unique constraint rather than trusting a prior existence check.
"""

from unittest.mock import patch

from django.contrib.auth import get_user_model
from django.db import IntegrityError
from django.test import SimpleTestCase, TestCase

from .models import Category, MarketplaceListing, Storefront
from .slugs import (
    _next_candidate,
    save_with_unique_slug,
    slugify_fa,
    unique_listing_slug,
    unique_slug,
    unique_storefront_slug,
)


class SlugifyFaTests(SimpleTestCase):
    def test_empty_and_blank_inputs_produce_empty_slug(self):
        self.assertEqual(slugify_fa(''), '')
        self.assertEqual(slugify_fa('   '), '')

    def test_arabic_lookalikes_fold_onto_persian(self):
        # ی/ك are Arabic forms of Persian ي/ک; folding must make visually
        # identical names slug to the same address.
        self.assertEqual(slugify_fa('كتاب'), slugify_fa('کتاب'))
        # ۀ / ة fold to ه, and the alef forms collapse to ا.
        self.assertEqual(slugify_fa('كۀ'), slugify_fa('که'))
        self.assertEqual(slugify_fa('ملة'), slugify_fa('مله'))
        self.assertEqual(slugify_fa('أحمد'), slugify_fa('احمد'))

    def test_zero_width_marks_are_stripped_and_joiners_become_dashes(self):
        self.assertEqual(slugify_fa('گل‌خانه'), slugify_fa('گل-خانه'))
        self.assertNotIn('‌', slugify_fa('دانش‌گاه'))
        self.assertNotIn('‎', slugify_fa('دانشگاه'))
        self.assertNotIn('‏', slugify_fa('دانشگاه'))

    def test_whitespace_collapses_to_dashes_and_edges_are_trimmed(self):
        self.assertEqual(slugify_fa('  کود  سم  بذر '), 'کود-سم-بذر')
        self.assertEqual(slugify_fa('---کود---'), 'کود')

    def test_underscore_becomes_dash_and_slug_is_truncated_to_180(self):
        self.assertEqual(slugify_fa('kood_sam'), 'kood-sam')
        self.assertEqual(len(slugify_fa('x' * 400)), 180)
        self.assertEqual(slugify_fa('x' * 400), 'x' * 180)


class NextCandidateTests(SimpleTestCase):
    def test_first_attempt_returns_base_unchanged(self):
        self.assertEqual(_next_candidate('عنوان', 0), 'عنوان')

    def test_suffixes_grow_and_long_bases_are_trimmed_to_fit(self):
        self.assertEqual(_next_candidate('عنوان', 1), 'عنوان-2')
        self.assertEqual(_next_candidate('عنوان', 2), 'عنوان-3')
        candidate = _next_candidate('ب' * 200, 1)
        self.assertTrue(candidate.endswith('-2'))
        self.assertLessEqual(len(candidate), 180)


class UniqueSlugTests(TestCase):
    def test_returns_base_when_no_collision(self):
        self.assertEqual(unique_slug(Category, 'کود'), 'کود')

    def test_appends_numeric_suffix_until_free(self):
        Category.objects.create(name='کود', slug='کود')
        Category.objects.create(name='کود', slug='کود-2')
        self.assertEqual(unique_slug(Category, 'کود'), 'کود-3')

    def test_fallback_is_used_when_value_slugifies_to_empty(self):
        self.assertEqual(unique_slug(Category, ''), 'item')
        self.assertEqual(unique_slug(Category, '  '), 'item')

    def test_exclude_pk_ignores_the_instance_being_updated(self):
        category = Category.objects.create(name='کود', slug='کود')
        self.assertEqual(unique_slug(Category, 'کود', exclude_pk=category.pk), 'کود')

    def test_custom_field_name_is_honoured(self):
        user = get_user_model().objects.create_user(username='slug-field-seller')
        Storefront.objects.create(user=user, name='غرفه', slug='ghorfe-1')
        # The collision is looked up in the named field, not the default.
        self.assertEqual(unique_slug(Storefront, 'ghorfe-1', field='slug'), 'ghorfe-1-2')

    def test_storefront_and_listing_helpers_use_their_fallbacks(self):
        self.assertEqual(unique_storefront_slug(''), 'ghorfe')
        self.assertEqual(unique_listing_slug(''), 'agahi')


class SaveWithUniqueSlugTests(TestCase):
    def test_saves_without_collision_and_keeps_the_slug(self):
        category = Category(name='کود')
        save_with_unique_slug(category, 'کود')
        self.assertEqual(category.slug, 'کود')
        self.assertEqual(category.pk, Category.objects.get(slug='کود').pk)

    def test_retries_with_suffix_when_the_unique_index_rejects_the_candidate(self):
        Category.objects.create(name='کود', slug='کود')
        category = Category(name='کود')
        real_save = Category.save

        def racing_save(self, *args, **kwargs):
            # Simulate another request claiming the slug between the existence
            # check and the commit — exactly the race this helper is built for.
            if self.slug == 'کود':
                raise IntegrityError('UNIQUE constraint failed')
            return real_save(self, *args, **kwargs)

        with patch.object(Category, 'save', racing_save):
            save_with_unique_slug(category, 'کود')
        self.assertEqual(category.slug, 'کود-2')

    def test_raises_after_max_attempts_when_every_save_is_rejected(self):
        category = Category(name='کود')

        def always_integrity_error(self, *args, **kwargs):
            raise IntegrityError('UNIQUE constraint failed')

        with patch.object(Category, 'save', always_integrity_error):
            with self.assertRaises(IntegrityError):
                save_with_unique_slug(category, 'کود', max_attempts=3)

    def test_re_saving_an_existing_row_keeps_its_slug_intact(self):
        category = Category.objects.create(name='کود', slug='کود')
        save_with_unique_slug(category, 'کود')
        category.refresh_from_db()
        self.assertEqual(category.slug, 'کود')


class UniqueSlugHelpersAgainstRealModelsTests(TestCase):
    def test_listing_helper_avoids_an_existing_listing_slug(self):
        user = get_user_model().objects.create_user(username='slug-seller-3')
        storefront = Storefront.objects.create(user=user, name='غرفه تست')
        listing = MarketplaceListing.objects.create(
            storefront=storefront,
            title='آگهی',
            slug='اگهی',
            crop_name='گندم',
            description='تست',
            price=100_000,
            quantity_available=10,
        )
        self.assertEqual(unique_listing_slug('آگهی'), 'اگهی-2')
        self.assertEqual(listing.slug, 'اگهی')

    def test_storefront_helper_avoids_an_existing_storefront_slug(self):
        user = get_user_model().objects.create_user(username='slug-seller-4')
        Storefront.objects.create(user=user, name='غرفه', slug='غرفه')
        self.assertEqual(unique_storefront_slug('غرفه'), 'غرفه-2')
