# License OPL-1 or later (https://www.odoo.com/documentation/user/14.0/legal/licenses/licenses.html#odoo-apps).
# pylint: disable=protected-access,too-many-return-statements
# pylint: disable=import-error,no-name-in-module
"""Shopee webhook controller."""

import hashlib
import hmac
import json
from collections import Counter
from contextvars import ContextVar
from threading import Lock
from time import monotonic

from odoo.http import request, route
from odoo.addons.omni_core.controllers.webhook_base import WebhookBaseController

_SIGNATURE_CACHE = ContextVar('shopee_webhook_signature_cache', default=None)
_APP_RATE_WINDOWS = {}
_APP_RATE_LOCK = Lock()
_APP_RATE_ADMITTED = 'omni_shopee.webhook_app_admitted'
_APP_RATE_DEFAULT = 60


class _AppRateWindow:
    """One database's 60-second admission budget in this worker process."""

    def __init__(self, expires_at, params):
        self.expires_at = expires_at
        self.remaining = params.get_int(
            'omni_shopee.webhook_app_rate_limit_per_minute', _APP_RATE_DEFAULT,
        )
        self.per_ip = params.get_int(
            'omni_shopee.webhook_app_rate_limit_per_ip_per_minute', _APP_RATE_DEFAULT,
        )
        self.remaining = self.remaining if self.remaining > 0 else _APP_RATE_DEFAULT
        self.per_ip = self.per_ip if self.per_ip > 0 else _APP_RATE_DEFAULT
        self.by_ip = Counter()


def _admit_app_request():
    """Spend quota before authentication and reuse admission on Odoo transaction retries."""
    http_request = request.httprequest
    if http_request.environ.get(_APP_RATE_ADMITTED) is True:
        return True

    with _APP_RATE_LOCK:
        now = monotonic()
        window = _APP_RATE_WINDOWS.get(request.db)
        if window is None or now >= window.expires_at:
            # Read configuration only on rollover so throttled requests never query it.
            params = request.env['ir.config_parameter'].sudo()
            window = _APP_RATE_WINDOWS[request.db] = _AppRateWindow(now + 60, params)

        address = http_request.remote_addr
        if window.remaining <= 0 or window.by_ip[address] >= window.per_ip:
            return False

        window.remaining -= 1
        window.by_ip[address] += 1
        http_request.environ[_APP_RATE_ADMITTED] = True
        return True


class ShopeeWebhook(WebhookBaseController):
    """Controller handling Shopee Push Mechanism webhooks."""

    def _get_missing_headers(self):
        """Case-insensitive check for Authorization header."""
        headers = request.httprequest.headers
        has_auth = headers.get('Authorization') or headers.get('authorization')
        return [] if has_auth else ['Authorization']

    def _get_raw_body(self) -> bytes:
        """Reuse raw bytes while keeping core's signature contract on every path."""
        cache = _SIGNATURE_CACHE.get()
        return cache['raw_body'] if cache is not None else super()._get_raw_body()

    def _verify_channel_signature(self, store, raw_body: bytes, signature: str) -> bool:
        """Verify HMAC-SHA256 signature against candidate URLs."""
        if not signature or not isinstance(signature, str) or not signature.isascii():
            return False

        secret_key = store.sudo()._shopee_push_secret() if store else ''
        # Missing stores/keys still pay the HMAC cost; a dummy match never authenticates.
        signing_key = secret_key.encode('utf-8') if secret_key else b'\0' * 32

        candidate_urls = [request.httprequest.url]
        base_url = (store.sudo().get_base_url_config() if store else
                    request.env['ir.config_parameter'].sudo().get_str('web.base.url') or '').rstrip('/')
        if base_url:
            canonical_url = f"{base_url}{request.httprequest.path}"
            if canonical_url not in candidate_urls:
                candidate_urls.append(canonical_url)

        cache = _SIGNATURE_CACHE.get()
        if cache is None:
            cache = {'messages': {}, 'matches': {}}

        matched = False
        for url in candidate_urls:
            if '|' in url:
                continue
            pair = (signing_key, url)
            if pair not in cache['matches']:
                if url not in cache['messages']:
                    cache['messages'][url] = self._omni_signing_message(url, raw_body)
                expected_sign = hmac.new(signing_key, cache['messages'][url], hashlib.sha256).hexdigest()
                try:
                    cache['matches'][pair] = hmac.compare_digest(expected_sign.lower(), signature.strip().lower())
                except (TypeError, ValueError):
                    return False
            matched |= cache['matches'][pair]

        return bool(secret_key and matched)

    def _authentication_failure(self):
        """Do not disclose which identity, header, key or signature check failed."""
        return self._json_response({'error': 'Unauthorized'}, status=401)

    @route([
        '/omni/shopee/webhook/<int:store_id>',
    ], type='http', auth='public', methods=['POST'], csrf=False, max_content_length=1024 * 1024)
    def receive_store_webhook(self, store_id=None, **_kw):
        """Store-specific webhook endpoint."""
        if self._get_missing_headers():
            return self._authentication_failure()

        auth_header = (
            request.httprequest.headers.get('Authorization')
            or request.httprequest.headers.get('authorization')
            or ''
        ).strip()
        if not auth_header or not auth_header.isascii():
            return self._authentication_failure()

        store = request.env['omni.store'].sudo().browse(store_id).exists()
        if store and store.channel != 'shopee':
            store = store.browse()

        if not self._omni_check_signature(store, auth_header):
            return self._authentication_failure()

        post_data, is_valid_dict = self._parse_post_json()
        if not is_valid_dict:
            return self._json_response({'error': 'Malformed JSON body'}, status=400)

        return self._receive_authenticated_webhook(store, post_data)

    def _receive_authenticated_webhook(self, store, post_data):
        """Acknowledge authenticated Verify messages and bind event pushes to their shop."""
        code = post_data.get('code')
        payload_data = post_data.get('data')
        is_verify_code = isinstance(code, int) and not isinstance(code, bool) and code == 0
        if (is_verify_code and 'shop_id' not in post_data
                and isinstance(payload_data, dict) and isinstance(payload_data.get('verify_info'), str)
                and payload_data['verify_info'].strip()):
            return self._json_response({'code': 0, 'message': 'Success'}, status=200)

        payload_shop_id = post_data.get('shop_id')
        if not store or not isinstance(payload_shop_id, (str, int)) or isinstance(payload_shop_id, bool):
            return self._authentication_failure()
        if (not payload_shop_id or not store.shopee_shop_id
                or str(payload_shop_id) != store.shopee_shop_id):
            return self._authentication_failure()

        if not store.is_active:
            return self._json_response({'code': 0, 'message': 'Store inactive'}, status=200)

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

        if not isinstance(payload_data, dict):
            return self._json_response({'error': 'Event data must be an object'}, status=400)

        return self._accept_event(store, code, payload_data)

    def _accept_event(self, store, code, data):
        """Acknowledge only after handing the event to the selected durable path."""
        inbox = request.env['omni.shopee.webhook.inbox'].sudo()
        if inbox._enabled():
            try:
                canonical = json.dumps(data, ensure_ascii=False, sort_keys=True, separators=(',', ':'), allow_nan=False)
            except ValueError:
                return self._json_response({'error': 'Malformed JSON body'}, status=400)
            retry_after = inbox._accept(store, code, data, canonical)
            if retry_after is not None:
                response = self._json_response({'error': 'Webhook backlog full'}, status=503)
                response.headers['Retry-After'] = str(retry_after)
                return response
        else:
            store._shopee_dispatch_webhook_event(code, data)
        return self._json_response({'code': 0, 'message': 'Success'}, status=200)

    @route([
        '/omni/shopee/webhook',
    ], type='http', auth='public', methods=['POST'], csrf=False, max_content_length=1024 * 1024)
    def receive_app_webhook(self, **_kw):
        """Authenticate before parsing JSON, then resolve shop only among authenticated stores."""
        if not _admit_app_request():
            return self._authentication_failure()

        if self._get_missing_headers():
            return self._authentication_failure()

        auth_header = (
            request.httprequest.headers.get('Authorization')
            or request.httprequest.headers.get('authorization')
            or ''
        ).strip()
        if not auth_header or not auth_header.isascii():
            return self._authentication_failure()

        stores = request.env['omni.store'].sudo().search([('channel', '=', 'shopee')])
        token = _SIGNATURE_CACHE.set({
            'raw_body': self._get_raw_body(), 'messages': {}, 'matches': {},
        })
        try:
            # Inspect every store, but hash/compare each shared key/URL only once.
            authenticated_stores = stores.filtered(lambda store: self._omni_check_signature(store, auth_header))
            if not stores:
                self._omni_check_signature(stores, auth_header)
        finally:
            # No body, key or authentication result survives into another request.
            _SIGNATURE_CACHE.reset(token)
        if not authenticated_stores:
            return self._authentication_failure()

        post_data, is_valid_dict = self._parse_post_json()
        if not is_valid_dict:
            return self._json_response({'error': 'Malformed JSON body'}, status=400)

        shop_id = post_data.get('shop_id')
        store = authenticated_stores.filtered(lambda candidate: candidate.shopee_shop_id == str(shop_id))[:1]
        return self._receive_authenticated_webhook(store, post_data)
