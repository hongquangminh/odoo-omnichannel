# License OPL-1 or later (https://www.odoo.com/documentation/user/14.0/legal/licenses/licenses.html#odoo-apps).
"""Implementation of the Shopee API client."""

import logging

# Keep the logger name used by callers and logging configuration before the split.
_logger = logging.getLogger(f"{__name__.removesuffix('.api')}.shopee_api")
