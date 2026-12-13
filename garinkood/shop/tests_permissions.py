"""Coverage for the level-aware DRF permission gates.

These classes decide who may reach an endpoint at all, so the cases below pin
each rank's floor, the human-readable level number inside the message, and the
object-level owner rule that protects a storefront's content from strangers.
"""

from types import SimpleNamespace

from django.contrib.auth import get_user_model
from django.test import SimpleTestCase, TestCase

from . import levels
from .models import Storefront, UserAccount
from .permissions import (
    IsAdminLevel,
    IsAtLeastLevel,
    IsDeskAgent,
    IsModerator,
    IsOwnerLevel,
    IsSeller,
    IsStorefrontOwnerOrReadOnly,
    IsVerifiedBuyer,
)
from .persian import fa_digits

User = get_user_model()


class AnonymousUserLike:
    is_authenticated = False
    id = None


class _PermissionHarness(TestCase):
    """A user factory plus a fake request, so each gate is tested in isolation."""

    def make_user(self, level: int, *, superuser: bool = False):
        user = User.objects.create_user(username=f'level-{level}-{superuser}-{self._counter()}')
        if superuser:
            user.is_superuser = True
            user.save(update_fields=['is_superuser'])
        # The ensure_user_account signal already created the profile row; the
        # ladder promotion paths are separate, so set the rank directly.
        account = user.account
        account.level = level
        account.save(update_fields=['level'])
        return user

    @staticmethod
    def _counter():
        _PermissionHarness.counter = getattr(_PermissionHarness, 'counter', 0) + 1
        return _PermissionHarness.counter

    def request_for(self, user):
        request = SimpleNamespace(user=user)
        return request


class IsAtLeastLevelTests(_PermissionHarness):
    def test_default_floor_is_buyer_and_denies_anonymous(self):
        permission = IsAtLeastLevel()
        self.assertFalse(permission.has_permission(self.request_for(AnonymousUserLike()), None))

    def test_anonymous_users_are_denied_at_any_floor(self):
        permission = IsAtLeastLevel()
        request = SimpleNamespace(user=AnonymousUserLike())
        self.assertFalse(permission.has_permission(request, None))

    def test_buyer_meets_the_default_floor_and_passes(self):
        user = self.make_user(levels.LEVEL_BUYER)
        permission = IsAtLeastLevel()
        self.assertTrue(permission.has_permission(self.request_for(user), None))

    def test_a_higher_level_passes_a_lower_floor(self):
        user = self.make_user(levels.LEVEL_MODERATOR)
        self.assertTrue(IsAtLeastLevel().has_permission(self.request_for(user), None))

    def test_message_names_the_configured_floor(self):
        permission = IsVerifiedBuyer()
        self.assertIn(fa_digits(str(levels.LEVEL_VERIFIED_BUYER)), permission.message)


class RankFloorTests(_PermissionHarness):
    def _floor_permissions(self):
        return {
            IsVerifiedBuyer: levels.LEVEL_VERIFIED_BUYER,
            IsSeller: levels.LEVEL_SELLER,
            IsDeskAgent: levels.LEVEL_DESK_AGENT,
            IsModerator: levels.LEVEL_MODERATOR,
            IsAdminLevel: levels.LEVEL_ADMIN,
            IsOwnerLevel: levels.LEVEL_OWNER,
        }

    # Gates whose message is built with _level_word carry the rank number.
    _NUMERIC_MESSAGE_GATES = (
        IsVerifiedBuyer, IsDeskAgent, IsModerator, IsAdminLevel, IsOwnerLevel,
    )

    def test_each_gate_passes_at_its_own_level(self):
        for permission_class, floor in self._floor_permissions().items():
            user = self.make_user(floor)
            self.assertTrue(
                permission_class().has_permission(self.request_for(user), None),
                f'{permission_class.__name__} must pass at level {floor}',
            )

    def test_each_gate_rejects_one_level_below(self):
        for permission_class, floor in self._floor_permissions().items():
            user = self.make_user(floor - 1)
            self.assertFalse(
                permission_class().has_permission(self.request_for(user), None),
                f'{permission_class.__name__} must reject level {floor - 1}',
            )

    def test_superuser_is_treated_as_owner_by_the_ladder(self):
        user = self.make_user(levels.LEVEL_BUYER, superuser=True)
        self.assertTrue(IsOwnerLevel().has_permission(self.request_for(user), None))

    def test_messages_carry_the_rank_number_in_persian_digits(self):
        for permission_class in self._NUMERIC_MESSAGE_GATES:
            permission = permission_class()
            self.assertIn(fa_digits(str(permission.required_level)), permission.message)


class IsStorefrontOwnerOrReadOnlyTests(_PermissionHarness):
    def _storefront_for(self, user):
        return Storefront.objects.create(user=user, name='غرفه تست')

    def test_safe_methods_are_open_to_everyone(self):
        stranger = self.make_user(levels.LEVEL_BUYER)
        owner = self.make_user(levels.LEVEL_SELLER)
        storefront = self._storefront_for(owner)
        permission = IsStorefrontOwnerOrReadOnly()
        request = self.request_for(stranger)
        for method in ('GET', 'HEAD', 'OPTIONS'):
            request.method = method
            self.assertTrue(permission.has_object_permission(request, None, storefront))

    def test_owner_may_mutate_their_own_storefront(self):
        owner = self.make_user(levels.LEVEL_SELLER)
        storefront = self._storefront_for(owner)
        request = self.request_for(owner)
        request.method = 'PATCH'
        self.assertTrue(IsStorefrontOwnerOrReadOnly().has_object_permission(request, None, storefront))

    def test_a_different_user_may_not_mutate(self):
        owner = self.make_user(levels.LEVEL_SELLER)
        stranger = self.make_user(levels.LEVEL_VERIFIED_BUYER)
        storefront = self._storefront_for(owner)
        request = self.request_for(stranger)
        request.method = 'DELETE'
        self.assertFalse(IsStorefrontOwnerOrReadOnly().has_object_permission(request, None, storefront))

    def test_moderators_may_mutate_any_storefront(self):
        owner = self.make_user(levels.LEVEL_SELLER)
        moderator = self.make_user(levels.LEVEL_MODERATOR)
        storefront = self._storefront_for(owner)
        request = self.request_for(moderator)
        request.method = 'PATCH'
        self.assertTrue(IsStorefrontOwnerOrReadOnly().has_object_permission(request, None, storefront))

    def test_object_without_any_owner_identity_is_denied_for_writes(self):
        stray = SimpleNamespace(storefront_id=None, user_id=None)
        request = self.request_for(self.make_user(levels.LEVEL_SELLER))
        request.method = 'PATCH'
        self.assertFalse(IsStorefrontOwnerOrReadOnly().has_object_permission(request, None, stray))

    def test_object_exposing_user_id_is_matched_against_the_caller(self):
        owner = self.make_user(levels.LEVEL_SELLER)
        listing = SimpleNamespace(storefront_id=None, user_id=owner.id)
        request = self.request_for(owner)
        request.method = 'PATCH'
        self.assertTrue(IsStorefrontOwnerOrReadOnly().has_object_permission(request, None, listing))

    def test_message_is_storefront_scoped(self):
        self.assertIn('غرفه', IsStorefrontOwnerOrReadOnly.message)
