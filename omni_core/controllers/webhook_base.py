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

    def _get_post_json(self) -> dict:
        """Parse raw request body as JSON dict."""
        try:
            raw = self._get_raw_body()
            if not raw:
                return {}
            data = json.loads(raw.decode('utf-8'))
            if not isinstance(data, dict):
                _logger.info("Webhook JSON payload is not an object (got %s)", type(data).__name__)
                return {}
            return data
        except (ValueError, UnicodeDecodeError) as ex:
            _logger.info("Failed to decode webhook JSON body: %s", ex)
            return {}

    def _json_response(self, data: dict, status: int = 200) -> Response:
        """Create JSON HTTP Response."""
        return Response(
            json.dumps(data),
            status=status,
            content_type='application/json;charset=utf-8',
        )

    def _verify_channel_signature(self, store, raw_body: str, signature: str) -> bool:
        """Hook for channels to verify signature against the store secret."""
        raise NotImplementedError
