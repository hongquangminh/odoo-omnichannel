# License OPL-1 or later (https://www.odoo.com/documentation/user/14.0/legal/licenses/licenses.html#odoo-apps).
# pylint: disable=missing-class-docstring,missing-function-docstring
"""Generic webhook controller base for Omnichannel connectors."""

import json
import logging
from werkzeug.wrappers import Response
from odoo.http import Controller, request

_logger = logging.getLogger(__name__)


class WebhookBaseController(Controller):
    """Generic base webhook controller.

    Provides common frame for reading raw body, parsing JSON,
    and responding with standard HTTP JSON responses.
    """

    def _get_raw_body(self) -> bytes:
        """Read raw body bytes from current HTTP request."""
        return request.httprequest.get_data()

    def _parse_post_json(self) -> tuple[dict, bool]:
        """Parse raw request body into (dict, is_valid_json_object)."""
        raw = self._get_raw_body()
        if not raw:
            return {}, True
        try:
            data = json.loads(raw.decode('utf-8'))
            if isinstance(data, dict):
                return data, True
            _logger.info("Webhook JSON payload is not an object (got %s)", type(data).__name__)
            return {}, False
        except (ValueError, UnicodeDecodeError) as ex:
            _logger.info("Failed to decode webhook JSON body: %s", ex)
            return {}, False

    def _get_post_json(self) -> dict:
        """Parse raw request body as JSON dict."""
        data, _valid = self._parse_post_json()
        return data

    def _json_response(self, data: dict, status: int = 200) -> Response:
        """Create JSON HTTP Response."""
        return Response(
            json.dumps(data),
            status=status,
            content_type='application/json;charset=utf-8',
        )

    def _verify_channel_signature(self, store, raw_body: bytes, signature: str) -> bool:
        """Sign raw bytes, never decode or stringify the body before verification.

        Use ``_omni_signing_message`` for URL/body signatures. Core validates
        strict UTF-8 only after this hook returns True, before JSON or logging.
        """
        raise NotImplementedError

    @staticmethod
    def _omni_signing_message(url: str, raw_body: bytes) -> bytes:
        """Sign raw bytes, never decode; reject ambiguous URL/body delimiters."""
        assert isinstance(raw_body, bytes)
        if '|' in url:
            raise ValueError('Ambiguous signing URL')
        return url.encode('utf-8') + b'|' + raw_body

    def _omni_check_signature(self, store, signature: str) -> bool:
        """Fail closed on contract errors, then enforce UTF-8 before parsing/logging."""
        raw_body = self._get_raw_body()
        try:
            assert isinstance(raw_body, bytes)
            if not self._verify_channel_signature(store, raw_body, signature):
                return False
            raw_body.decode('utf-8')
        except (AssertionError, AttributeError, TypeError, ValueError):
            # Legacy connectors may call encode() on bytes. Never log request data.
            return False
        return True
