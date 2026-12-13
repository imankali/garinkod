"""Coverage for the messaging provider adapters' remaining paths.

The happy paths for the main providers live in ``tests_messaging.py``; this
module pins the failure and configuration branches: non-success provider
responses, free-form WhatsApp policy, PII redaction, missing credentials and
the transport error mapping in ``_http_post``.
"""

import json
from types import SimpleNamespace
from unittest.mock import patch
from urllib import error as urlerror

from django.test import SimpleTestCase, override_settings

from .messaging.providers import (
    ProviderConfigurationError,
    ProviderError,
    _decode_response,
    _http_post,
    _local_phone,
    _require,
    _safe_response,
    send_delivery,
    send_otp,
)


@override_settings(
    MESSAGING_FAKE=False,
    MESSAGING_ENABLE_SMS=True,
    MESSAGING_ENABLE_BALE=True,
    MESSAGING_ENABLE_TELEGRAM=True,
    MESSAGING_ENABLE_WHATSAPP=True,
    SMS_PROVIDER='smsir',
    SMSIR_API_KEY='smsir-secret',
    SMSIR_OTP_TEMPLATE_ID=123,
    SMSIR_OTP_PARAMETER='Code',
    SMSIR_LINE_NUMBER=30001234,
    KAVENEGAR_API_KEY='kavenegar-secret',
    KAVENEGAR_OTP_TEMPLATE='login-template',
    KAVENEGAR_SENDER='10001234',
    BALE_SAFIR_API_KEY='bale-safir-secret',
    BALE_SAFIR_BOT_ID=456,
    BALE_BOT_TOKEN='bale-bot-secret',
    TELEGRAM_BOT_TOKEN='123:telegram-secret',
    WHATSAPP_ACCESS_TOKEN='meta-secret',
    WHATSAPP_PHONE_NUMBER_ID='phone-number-id',
    WHATSAPP_API_VERSION='v23.0',
    WHATSAPP_ALLOW_FREEFORM=False,
)
class ProviderFailureAndConfigTests(SimpleTestCase):
    @patch('shop.messaging.providers._http_post')
    def test_smsir_otp_non_success_status_raises_non_retryable(self, post):
        post.return_value = {'status': 0, 'message': 'خطا'}
        with self.assertRaises(ProviderError) as ctx:
            send_otp('sms', '09123456789', '123456', 'req')
        self.assertFalse(ctx.exception.retryable)

    @patch('shop.messaging.providers._http_post')
    def test_smsir_text_success_returns_message_id(self, post):
        post.return_value = {'status': 1, 'data': [{'messageId': 55}]}
        delivery = SimpleNamespace(
            id='delivery-1', channel='sms', recipient='09123456789',
            rendered_content='متن', payload={},
        )
        result = send_delivery(delivery)
        self.assertEqual(result.message_id, '55')
        self.assertEqual(post.call_args.args[0], 'https://api.sms.ir/v1/send/bulk')

    @patch('shop.messaging.providers._http_post')
    def test_smsir_text_failure_status_raises(self, post):
        post.return_value = {'status': -1, 'message': 'خطای سرویس'}
        delivery = SimpleNamespace(
            id='delivery-1', channel='sms', recipient='09123456789',
            rendered_content='متن', payload={},
        )
        with self.assertRaises(ProviderError):
            send_delivery(delivery)

    @patch('shop.messaging.providers._http_post')
    def test_kavenegar_text_uses_sender_and_returns_message_id(self, post):
        post.return_value = {
            'return': {'status': 200},
            'entries': [{'messageid': 99}],
        }
        delivery = SimpleNamespace(
            id='delivery-1', channel='sms', recipient='09123456789',
            rendered_content='متن', payload={},
        )
        with override_settings(SMS_PROVIDER='kavenegar'):
            result = send_delivery(delivery)
        self.assertEqual(result.message_id, '99')
        self.assertEqual(post.call_args.kwargs['payload']['sender'], '10001234')

    @patch('shop.messaging.providers._http_post')
    def test_kavenegar_non_200_return_raises_with_retryable_mapping(self, post):
        post.return_value = {'return': {'status': 429, 'message': 'بالانس'}}
        # kavenegar is not the SMS_PROVIDER here; call the adapter directly.
        from .messaging.providers import _send_kavenegar_otp

        with self.assertRaises(ProviderError) as ctx:
            _send_kavenegar_otp('09123456789', '123456')
        self.assertTrue(ctx.exception.retryable)

    @patch('shop.messaging.providers._http_post')
    def test_kavenegar_non_retryable_error_code(self, post):
        from .messaging.providers import _send_kavenegar_otp

        post.return_value = {'return': {'status': 201, 'message': 'نامعتبر'}}
        with self.assertRaises(ProviderError) as ctx:
            _send_kavenegar_otp('09123456789', '123456')
        self.assertFalse(ctx.exception.retryable)

    @patch('shop.messaging.providers._http_post')
    def test_bale_safir_error_data_raises(self, post):
        post.return_value = {'error_data': [{'code': 2, 'description': 'نامعتبر'}]}
        from .messaging.providers import _send_bale_safir

        with self.assertRaises(ProviderError) as ctx:
            _send_bale_safir('09123456789', text='متن')
        self.assertTrue(ctx.exception.retryable)

    @patch('shop.messaging.providers._http_post')
    def test_bale_bot_ok_false_raises(self, post):
        post.return_value = {'ok': False, 'description': 'چت معتبر نیست'}
        from .messaging.providers import _send_bale_bot

        with self.assertRaises(ProviderError):
            _send_bale_bot('chat:123', 'متن')

    @patch('shop.messaging.providers._http_post')
    def test_bale_bot_success(self, post):
        post.return_value = {'ok': True, 'result': {'message_id': 11}}
        from .messaging.providers import _send_bale_bot

        result = _send_bale_bot('chat:123', 'متن')
        self.assertEqual(result.message_id, '11')

    @patch('shop.messaging.providers._http_post')
    def test_telegram_ok_false_raises(self, post):
        post.return_value = {'ok': False, 'description': 'چت غیرفعال'}
        delivery = SimpleNamespace(
            id='delivery-1', channel='telegram', recipient='12345',
            rendered_content='متن', payload={},
        )
        with self.assertRaises(ProviderError):
            send_delivery(delivery)

    @patch('shop.messaging.providers._http_post')
    def test_whatsapp_without_template_or_freeform_is_refused(self, post):
        delivery = SimpleNamespace(
            id='delivery-1', channel='whatsapp', recipient='09123456789',
            rendered_content='متن', payload={'provider_options': {}},
        )
        with self.assertRaises(ProviderConfigurationError):
            send_delivery(delivery)

    @override_settings(WHATSAPP_ALLOW_FREEFORM=True)
    @patch('shop.messaging.providers._http_post')
    def test_whatsapp_freeform_is_allowed_when_enabled(self, post):
        post.return_value = {'messages': [{'id': 'wamid.free'}]}
        delivery = SimpleNamespace(
            id='delivery-1', channel='whatsapp', recipient='09123456789',
            rendered_content='متن آزاد', payload={'provider_options': {}},
        )
        result = send_delivery(delivery)
        self.assertEqual(result.message_id, 'wamid.free')
        payload = post.call_args.kwargs['payload']
        self.assertEqual(payload['type'], 'text')
        self.assertEqual(payload['text']['body'], 'متن آزاد')

    @patch('shop.messaging.providers._http_post')
    def test_whatsapp_without_message_id_raises_retryable(self, post):
        post.return_value = {'messages': []}
        delivery = SimpleNamespace(
            id='delivery-1', channel='whatsapp', recipient='09123456789',
            rendered_content='متن',
            payload={'provider_options': {'template_name': 't'}},
        )
        with self.assertRaises(ProviderError) as ctx:
            send_delivery(delivery)
        self.assertTrue(ctx.exception.retryable)

    def test_missing_credentials_raise_configuration_error(self):
        with override_settings(SMSIR_API_KEY=''):
            with self.assertRaises(ProviderConfigurationError):
                send_otp('sms', '09123456789', '123456', 'req')

    def test_unsupported_otp_channel_is_refused(self):
        with self.assertRaises(ProviderConfigurationError):
            send_otp('email', '09123456789', '123456', 'req')

    def test_disabled_channel_is_refused(self):
        with override_settings(MESSAGING_ENABLE_SMS=False):
            with self.assertRaises(ProviderConfigurationError):
                send_otp('sms', '09123456789', '123456', 'req')

    def test_unknown_sms_provider_is_refused(self):
        with override_settings(SMS_PROVIDER='unknown'):
            with self.assertRaises(ProviderConfigurationError):
                send_otp('sms', '09123456789', '123456', 'req')

    def test_invalid_recipient_phone_is_configuration_error(self):
        with self.assertRaises(ProviderConfigurationError):
            _local_phone('02112345678')

    def test_require_rejects_empty_values(self):
        with self.assertRaises(ProviderConfigurationError):
            _require('', 'SOME_KEY')
        with self.assertRaises(ProviderConfigurationError):
            _require(0, 'SOME_KEY')
        self.assertEqual(_require('value', 'SOME_KEY'), 'value')


class SafeResponseTests(SimpleTestCase):
    def test_pii_and_secret_like_keys_are_dropped(self):
        payload = {
            'status': 1,
            'token': 'secret-token',
            'mobile': '09123456789',
            'wa_id': '989123456789',
            'api_key': 'abc',
            'message': 'ok',
        }
        safe = _safe_response(payload)
        self.assertEqual(safe['status'], 1)
        self.assertEqual(safe['message'], 'ok')
        for dropped in ('token', 'mobile', 'wa_id', 'api_key'):
            self.assertNotIn(dropped, safe)

    def test_nested_structures_are_filtered_and_bounded(self):
        safe = _safe_response({
            'data': {
                'messageId': 5,
                'phone': '0912',
                'nested': {'access': 'x', 'ok': True},
                'items': [{'id': 1, 'contacts': 'a'}] * 20,
            },
        })
        self.assertEqual(safe['data']['messageId'], 5)
        self.assertNotIn('phone', safe['data'])
        self.assertNotIn('access', safe['data']['nested'])
        self.assertEqual(len(safe['data']['items']), 10)
        self.assertNotIn('contacts', safe['data']['items'][0])

    def test_non_dict_input_returns_empty(self):
        self.assertEqual(_safe_response('text'), {})
        self.assertEqual(_safe_response(None), {})


class DecodeResponseTests(SimpleTestCase):
    def test_empty_raw_returns_empty_dict(self):
        self.assertEqual(_decode_response(b''), {})

    def test_invalid_json_returns_truncated_detail(self):
        decoded = _decode_response('not json'.encode('utf-8'))
        self.assertIn('detail', decoded)

    def test_non_dict_json_is_wrapped(self):
        decoded = _decode_response(json.dumps([1, 2, 3]).encode('utf-8'))
        self.assertEqual(decoded, {'result': [1, 2, 3]})


class HttpPostTransportTests(SimpleTestCase):
    @patch('shop.messaging.providers.request.urlopen')
    def test_http_error_maps_to_retryable_for_server_side_status(self, urlopen):
        error = urlerror.HTTPError('https://x', 500, 'boom', {}, None)
        urlopen.side_effect = error
        with self.assertRaises(ProviderError) as ctx:
            _http_post('https://x', payload={})
        self.assertTrue(ctx.exception.retryable)

    @patch('shop.messaging.providers.request.urlopen')
    def test_http_error_maps_to_non_retryable_for_client_status(self, urlopen):
        error = urlerror.HTTPError('https://x', 400, 'boom', {}, None)
        urlopen.side_effect = error
        with self.assertRaises(ProviderError) as ctx:
            _http_post('https://x', payload={})
        self.assertFalse(ctx.exception.retryable)

    @patch('shop.messaging.providers.request.urlopen')
    def test_connection_errors_are_retryable(self, urlopen):
        urlopen.side_effect = urlerror.URLError('connection refused')
        with self.assertRaises(ProviderError) as ctx:
            _http_post('https://x', payload={})
        self.assertTrue(ctx.exception.retryable)

    @patch('shop.messaging.providers.request.urlopen')
    def test_successful_post_decodes_the_body(self, urlopen):
        response = SimpleNamespace(read=lambda: json.dumps({'ok': True}).encode('utf-8'))
        urlopen.return_value.__enter__ = lambda self_inner: response
        urlopen.return_value.__exit__ = lambda *args: False
        decoded = _http_post('https://x', payload={'a': 1})
        self.assertEqual(decoded, {'ok': True})
