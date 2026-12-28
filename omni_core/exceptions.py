# License OPL-1 or later (https://www.odoo.com/documentation/user/14.0/legal/licenses/licenses.html#odoo-apps).
"""Omnichannel exceptions."""
from odoo.addons.queue_job.exception import RetryableJobError  # pylint: disable=import-error,no-name-in-module
from odoo.exceptions import UserError, ValidationError


class OmniError(UserError):
    """Base exception for Omnichannel errors."""


class OmniProductNotFound(OmniError):
    """Raised when an external product cannot be found in Odoo."""


class OmniNotMapped(OmniError):
    """Raised when an external entity is not mapped to an Odoo record."""


def format_safe_error(ex: BaseException, extra_safe_types: tuple[type[BaseException], ...] = ()) -> str:
    """Return a safe message for curated errors; otherwise return the exception class name."""
    if isinstance(ex, (UserError, ValidationError, *extra_safe_types)):
        return str(ex)
    return type(ex).__name__


__all__ = [
    "RetryableJobError",
    "OmniError",
    "OmniProductNotFound",
    "OmniNotMapped",
    "format_safe_error",
]
