# License OPL-1 or later (https://www.odoo.com/documentation/user/14.0/legal/licenses/licenses.html#odoo-apps).
# pylint: disable=protected-access,no-member,duplicate-code,too-many-return-statements
# pylint: disable=too-many-branches,broad-exception-caught,missing-class-docstring,missing-function-docstring
# pylint: disable=import-error,no-name-in-module
"""Shopee webhook controller."""

import hashlib
import hmac
import logging

from odoo.http import request, route
from odoo.addons.omni_core.controllers.webhook_base import WebhookBaseController

_logger = logging.getLogger(__name__)


class ShopeeWebhook(WebhookBaseController):
    """Controller handling Shopee Push Mechanism webhooks."""

    def _get_essential_headers(self):
        """Essential headers required by Shopee push mechanism."""
        return ['Authorization']

    def _get_missing_headers(self):
        """Case-insensitive check for Authorization header."""
        headers = request.httprequest.headers
        has_auth = headers.get('Authorization') or headers.get('authorization')
        return [] if has_auth else ['Authorization']

    def _get_post_data(self):
        """Helper alias for parsing POST JSON data."""
        return self._get_post_json()

    def get_webhook_topic(self, store=None, code=None):
        """Map push code to topic string."""
        if code is None:
            post_data = self._get_post_data()
            code = post_data.get('code')
        try:
            code = int(code)
        except (TypeError, ValueError, AttributeError):
            return 'unknown'
        store_model = store or request.env['omni.store']
        handlers = store_model._shopee_webhook_handlers()
        handler = handlers.get(code)
        return handler[0] if handler else 'unknown'

    def _verify_channel_signature(self, store, raw_body: str, signature: str) -> bool:
        """Verify HMAC-SHA256 signature against candidate URLs."""
        if not signature or not isinstance(signature, str) or not signature.isascii():
            return False

        secret_key = store.sudo()._shopee_push_secret()
        if not secret_key:
            return False

        candidate_urls = [request.httprequest.url]
        base_url = store.sudo().get_base_url_config()
        if base_url:
            canonical_url = f"{base_url}{request.httprequest.path}"
            if canonical_url not in candidate_urls:
                candidate_urls.append(canonical_url)

        raw_body_str = raw_body if isinstance(raw_body, str) else (raw_body or b'').decode('utf-8', errors='replace')

        for url in candidate_urls:
            base_string = f"{url}|{raw_body_str}"
            expected_sign = hmac.new(
                secret_key.encode('utf-8'),
                base_string.encode('utf-8'),
                hashlib.sha256
            ).hexdigest()
            try:
                if hmac.compare_digest(expected_sign.lower(), signature.strip().lower()):
                    return True
            except (TypeError, ValueError):
                return False

        return False

    def _check_webhook_digital_sign(self, store):
        """Compatibility wrapper delegating to _verify_channel_signature."""
        headers = request.httprequest.headers
        received_sign = (headers.get('Authorization') or headers.get('authorization') or '').strip()
        body = request.httprequest.get_data(as_text=True)
        return self._verify_channel_signature(store, body, received_sign)

    @route([
        '/omni/shopee/webhook/<int:store_id>',
    ], type='http', auth='public', methods=['POST'], csrf=False)
    def receive_store_webhook(self, store_id=None, **kw):
        """Store-specific webhook endpoint."""
        if store_id is None:
            store_id = kw.get('store_id') or kw.get('integration_id')

        if self._get_missing_headers():
            return self._json_response({'error': 'Missing Authorization header'}, status=401)

        auth_header = (
            request.httprequest.headers.get('Authorization')
            or request.httprequest.headers.get('authorization')
            or ''
        ).strip()
        if not auth_header or not auth_header.isascii():
            return self._json_response({'error': 'Wrong digital signature'}, status=401)

        store = request.env['omni.store'].sudo().browse(store_id).exists()
        if not store or store.channel != 'shopee':
            return self._json_response({'error': 'Store not found'}, status=404)

        raw = self._get_raw_body()
        post_data = self._get_post_data()
        if raw and not post_data:
            return self._json_response({'error': 'Malformed JSON body'}, status=400)

        payload_shop_id = post_data.get('shop_id')
        if not payload_shop_id or not store.shopee_shop_id or str(payload_shop_id) != str(store.shopee_shop_id):
            _logger.info(
                "Shopee webhook shop_id %s rejected for store %s (configured: %s)",
                payload_shop_id, store.id, store.shopee_shop_id,
            )
            return self._json_response({'error': 'Payload shop_id does not match store'}, status=401)

        secret_key = store.sudo()._shopee_push_secret()
        if not secret_key:
            return self._json_response({'error': 'Push secret not configured'}, status=401)

        raw_body_text = request.httprequest.get_data(as_text=True)
        if not self._verify_channel_signature(store, raw_body_text, auth_header):
            return self._json_response({'error': 'Wrong digital signature'}, status=401)

        if not store.is_active:
            return self._json_response({'code': 0, 'message': 'Store inactive'}, status=200)

        code = post_data.get('code')
        try:
            code = int(code)
        except (TypeError, ValueError):
            return self._json_response({'code': 0, 'message': 'Invalid code ignored'}, status=200)

        handlers = store._shopee_webhook_handlers()
        if code not in handlers:
            return self._json_response({'code': 0, 'message': 'Push code ignored'}, status=200)

        topic = handlers[code][0]
        if topic == 'order_status_update' and not store.shopee_webhook_order_status:
            return self._json_response({'code': 0, 'message': 'Muted topic ignored'}, status=200)
        if topic == 'order_tracking_no' and not store.shopee_webhook_tracking:
            return self._json_response({'code': 0, 'message': 'Muted topic ignored'}, status=200)

        payload_data = post_data.get('data')
        if not isinstance(payload_data, dict):
            return self._json_response({'error': 'Event data must be an object'}, status=400)

        store._shopee_dispatch_webhook_event(code, payload_data)
        return self._json_response({'code': 0, 'message': 'Success'}, status=200)

    @route([
        '/omni/shopee/webhook',
    ], type='http', auth='public', methods=['POST'], csrf=False)
    def receive_app_webhook(self, **kw):
        """App-level webhook endpoint resolving store by shop_id."""
        if self._get_missing_headers():
            return self._json_response({'error': 'Missing Authorization header'}, status=401)

        auth_header = (
            request.httprequest.headers.get('Authorization')
            or request.httprequest.headers.get('authorization')
            or ''
        ).strip()
        if not auth_header or not auth_header.isascii():
            return self._json_response({'error': 'Wrong digital signature'}, status=401)

        raw = self._get_raw_body()
        post_data = self._get_post_data()
        if raw and not post_data:
            return self._json_response({'error': 'Malformed JSON body'}, status=400)

        shop_id = post_data.get('shop_id')
        if not shop_id:
            return self._json_response({'error': 'Missing shop_id in payload'}, status=400)

        store = request.env['omni.store'].sudo().search([
            ('channel', '=', 'shopee'),
            ('shopee_shop_id', '=', str(shop_id)),
        ], limit=1)
        if not store:
            return self._json_response({'error': 'Store not found'}, status=404)

        return self.receive_store_webhook(store_id=store.id, **kw)
