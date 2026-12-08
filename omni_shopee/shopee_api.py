# License OPL-1 or later (https://www.odoo.com/documentation/user/14.0/legal/licenses/licenses.html#odoo-apps).
"""Compatibility imports for the Shopee API client."""

# Existing callers patch requests.get/post through this module.
import requests

from .api._pinned_image import (
    _PinnedImageAdapter,
    _PinnedImageConnection,
    _PinnedImagePool,
    _is_promotion_rejection,
    _read_image_data,
    _reject_image_redirect,
)
from .api.catalog import ProductType
from .api.client import ShopeeAPIClient
from .api.images import ExternalImage

__all__ = [
    'ExternalImage', 'ProductType', 'ShopeeAPIClient', 'requests',
    '_PinnedImageAdapter', '_PinnedImageConnection', '_PinnedImagePool',
    '_is_promotion_rejection', '_read_image_data', '_reject_image_redirect',
]
