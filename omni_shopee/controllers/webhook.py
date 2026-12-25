# License OPL-1 or later (https://www.odoo.com/documentation/user/14.0/legal/licenses/licenses.html#odoo-apps).
# pylint: disable=protected-access,too-many-return-statements
# pylint: disable=import-error,no-name-in-module
"""Shopee webhook controller."""

import hashlib
import hmac
import logging
from collections import Counter
from contextvars import ContextVar
from math import ceil
from threading import Lock
from time import monotonic

from odoo.http import request, route
from odoo.addons.omni_core.controllers.webhook_base import WebhookBaseController

from ..models.omni_shopee_webhook_inbox import canonical_payload

_SIGNATURE_CACHE = ContextVar('shopee_webhook_signature_cache', default=None)
_logger = logging.getLogger(__name__)
_APP_RATE_WINDOWS = {}
_APP_RATE_LOCK = Lock()
_RATE_WINDOW = 'omni_shopee.webhook_rate_window'
_SHOP_ADMISSION = 'omni_shopee.webhook_shop_admission'
_AUTH_FAILURE_RECORDED = 'omni_shopee.webhook_auth_failure_recorded'


class _AppRateWindow:
    """One database's 60-second budget in this Odoo worker."""

    def __init__(self, expires_at, params):
        self.expires_at = expires_at
        self.remaining = self._positive_limit(params, 'app_rate_limit_per_minute', 3000)
        self.per_ip = self._positive_limit(params, 'app_rate_limit_per_ip_per_minute', 1200)
        self.per_shop = self._positive_limit(params, 'shop_rate_limit_per_minute', 600)
        self.failed_auth_threshold = self._positive_limit(params, 'failed_auth_threshold_per_ip_per_minute', 40)
        self.by_source = Counter()
        self.by_shop = Counter()

    @staticmethod
    def _positive_limit(params, parameter, default):
        value = params.get_int(f'omni_shopee.webhook_{parameter}', default)
        return value if value > 0 else default

    def admit_ip(self, address):
        """Spend raw IP and DB quota only when both have capacity."""
        key = ('requests', address)
        if self.remaining <= 0 or self.by_source[key] >= self.per_ip:
            return False
        self.remaining -= 1
        self.by_source[key] += 1
        return True

    def admit_shop(self, shop_id):
        """Spend quota for the authenticated shop."""
        if self.by_shop[shop_id] >= self.per_shop:
            return False
        self.by_shop[shop_id] += 1
        return True

    def record_failed_auth(self, address):
        """Signal a burst once per address per window, without changing admission."""
        key = ('failures', address)
        count = self.by_source[key]
        if count < self.failed_auth_threshold:
            self.by_source[key] += 1
        return count + 1 == self.failed_auth_threshold


def _admit_raw_request():
    """Apply the flood ceiling before reading the body or resolving the shop."""
    http_request = request.httprequest
    if _RATE_WINDOW in http_request.environ:
        return None

    with _APP_RATE_LOCK:
        now = monotonic()
        window = _APP_RATE_WINDOWS.get(request.db)
        if window is None or now >= window.expires_at:
            # sudo: public webhook endpoint is unauthenticated; read rate-limit system parameters.
            params = request.env['ir.config_parameter'].sudo()
            window = _APP_RATE_WINDOWS[request.db] = _AppRateWindow(now + 60, params)

        if not window.admit_ip(http_request.remote_addr):
            return window.expires_at
        http_request.environ[_RATE_WINDOW] = window
        return None


def _admit_authenticated_shop(store):
    """Charge only a shop bound to a valid signature, once across transaction retries."""
    environ = request.httprequest.environ
    if _SHOP_ADMISSION not in environ:
        window = environ[_RATE_WINDOW]
        with _APP_RATE_LOCK:
            admitted = window.admit_shop(store.shopee_shop_id)
        environ[_SHOP_ADMISSION] = None if admitted else window.expires_at
    return environ[_SHOP_ADMISSION]


class ShopeeWebhook(WebhookBaseController):
    """Controller handling Shopee Push Mechanism webhooks."""

    @staticmethod
    def _get_authorization_header() -> str:
        """Read and validate Authorization using Werkzeug's case-insensitive headers."""
        signature = request.httprequest.headers.get('Authorization', '').strip()
        return signature if signature.isascii() else ''

    def _get_raw_body(self) -> bytes:
        """Reuse raw bytes while keeping core's signature contract on every path."""
        cache = _SIGNATURE_CACHE.get()
        return cache['raw_body'] if cache is not None else super()._get_raw_body()

    def _verify_channel_signature(self, store, raw_body: bytes, signature: str) -> bool:
        """Verify HMAC-SHA256 signature against candidate URLs."""
        if not signature or not isinstance(signature, str) or not signature.isascii():
            return False

        # sudo: unauthenticated webhook verifies HMAC against the store's push secret.
        secret_key = store.sudo()._shopee_push_secret() if store else ''
        # Missing stores/keys still pay the HMAC cost; a dummy match never authenticates.
        signing_key = secret_key.encode('utf-8') if secret_key else b'\0' * 32

        candidate_urls = [request.httprequest.url]
        if store:
            # sudo: unauthenticated webhook reads store base URL config to verify signature URL.
            base_url = (store.sudo().get_base_url_config() or '').rstrip('/')
        else:
            # sudo: unauthenticated webhook fallback to read web.base.url system parameter.
            base_url = (request.env['ir.config_parameter'].sudo().get_str('web.base.url') or '').rstrip('/')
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
        """Keep the failure response uniform regardless of the diagnostic count."""
        http_request = request.httprequest
        environ = http_request.environ
        if not environ.get(_AUTH_FAILURE_RECORDED):
            environ[_AUTH_FAILURE_RECORDED] = True
            with _APP_RATE_LOCK:
                report = environ[_RATE_WINDOW].record_failed_auth(http_request.remote_addr)
            if report:
                _logger.warning('Shopee webhook authentication failure threshold reached for a source IP')
        return self._json_response({'error': 'Unauthorized'}, status=401)

    def _throttled(self, deadline):
        response = self._json_response({'error': 'Too Many Requests'}, status=429)
        response.headers['Retry-After'] = str(max(1, ceil(deadline - monotonic())))
        return response

    @route([
        '/omni/shopee/webhook/<int:store_id>',
    ], type='http', auth='public', methods=['POST'], csrf=False, max_content_length=1024 * 1024)
    def receive_store_webhook(self, store_id=None, **_kw):
        """Store-specific webhook endpoint."""
        deadline = _admit_raw_request()
        if deadline is not None:
            return self._throttled(deadline)
        auth_header = self._get_authorization_header()
        if not auth_header:
            return self._authentication_failure()

        # sudo: unauthenticated webhook resolves target store before verifying HMAC signature.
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

        deadline = _admit_authenticated_shop(store)
        if deadline is not None:
            return self._throttled(deadline)

        if not store.is_active:
            return self._json_response({'code': 0, 'message': 'Store inactive'}, status=200)

        # Never truncate fractional codes to a different, actionable event.
        if isinstance(code, str):
            try:
                code = int(code)
            except ValueError:
                code = None
        if not isinstance(code, int) or isinstance(code, bool):
            return self._json_response({'code': 0, 'message': 'Invalid code ignored'}, status=200)

        handlers = store._shopee_webhook_handlers()
        if code not in handlers:
            return self._json_response({'code': 0, 'message': 'Push code ignored'}, status=200)

        if store._shopee_webhook_topic_muted(code):
            return self._json_response({'code': 0, 'message': 'Muted topic ignored'}, status=200)

        if not isinstance(payload_data, dict):
            return self._json_response({'error': 'Event data must be an object'}, status=400)

        return self._accept_event(store, code, payload_data)

    def _accept_event(self, store, code, data):
        """Acknowledge only after handing the event to the selected durable path."""
        # sudo: public webhook endpoint requires system privilege to access webhook inbox.
        inbox = request.env['omni.shopee.webhook.inbox'].sudo()
        if inbox._enabled():
            try:
                canonical = canonical_payload(data)
            except ValueError:
                return self._json_response({'error': 'Malformed JSON body'}, status=400)
            retry_after = inbox._accept(store, code, data, canonical)
            if retry_after is not None:
                response = self._json_response({'error': 'Webhook inbox unavailable'}, status=503)
                response.headers['Retry-After'] = str(retry_after)
                return response
        else:
            if store._shopee_dispatch_webhook_event(code, data) is False:
                return self._json_response({'error': 'Webhook dispatch deferred'}, status=503)
        return self._json_response({'code': 0, 'message': 'Success'}, status=200)

    @route([
        '/omni/shopee/webhook',
    ], type='http', auth='public', methods=['POST'], csrf=False, max_content_length=1024 * 1024)
    def receive_app_webhook(self, **_kw):
        """Authenticate before parsing JSON, then resolve shop only among authenticated stores."""
        deadline = _admit_raw_request()
        if deadline is not None:
            return self._throttled(deadline)

        auth_header = self._get_authorization_header()
        if not auth_header:
            return self._authentication_failure()

        # sudo: unauthenticated shared webhook searches Shopee stores to match HMAC signature.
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
