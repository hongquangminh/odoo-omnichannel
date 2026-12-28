# License OPL-1 or later (https://www.odoo.com/documentation/user/14.0/legal/licenses/licenses.html#odoo-apps).
"""Shopee integration exceptions and transient error classification."""

import requests

from odoo.exceptions import UserError
from odoo.tools import LazyTranslate
from odoo.addons.omni_core.exceptions import (  # pylint: disable=import-error,no-name-in-module
    format_safe_error as _core_format_safe_error,
)
from odoo.addons.queue_job.exception import RetryableJobError  # pylint: disable=import-error,no-name-in-module

from . import const

_lt = LazyTranslate(__name__, default_lang='en_US')


class ShopeeResponseFormatError(Exception):
    """Raised when a strict Shopee response has an invalid shape."""

    def __init__(self, operation, field):
        self.operation = operation
        self.field = field
        super().__init__(f'[{operation}] {field}')


class ShopeeAPIError(Exception):
    """Raised when Shopee API returns a business error code in response payload."""

    def __init__(self, operation, error_code, message, request_id=None, response=None):
        self.operation = operation
        self.error_code = error_code
        self.error_message = message
        self.raw_message = message
        self.message = message
        self.request_id = request_id
        self.response = response
        req_part = f" (request_id: {request_id})" if request_id else ""
        safe_text = f"[{operation}] {error_code}{req_part}"
        super().__init__(safe_text)

    def __str__(self):
        req_part = f" (request_id: {self.request_id})" if self.request_id else ""
        return f"[{self.operation}] {self.error_code}{req_part}"

    @property
    def base_code(self):
        """The code without the namespace Shopee puts on some of them ('common.error_server').

        Shopee sometimes sends a numeric error: read it as text.
        """
        return str(self.error_code or '').rpartition('.')[2]


class ShopeeTokenBusy(Exception):
    """Another transaction holds this shop's token lock and the caller refused to wait."""


class ShopeeAuthError(UserError):
    """Shopee refused the token refresh with an authorisation error: the shop authorisation is gone."""

    def __init__(self, error_code, message=None, env=None):
        self.error_code = error_code
        self.raw_message = message
        term = _lt('Shopee refused token refresh (%s)', error_code)
        super().__init__(env._(term) if env is not None else str(term))


class ShopeeHTTPError(UserError):
    """Non-transient HTTP error from Shopee without a JSON business-error envelope."""


SAFE_ERROR_TYPES = (ShopeeAPIError, ShopeeResponseFormatError)


def format_safe_error(ex):
    """Return a safe message preserving UserError, ValidationError, and Shopee protocol errors."""
    return _core_format_safe_error(ex, SAFE_ERROR_TYPES)


def raise_transient_error(env, message, seconds=60):
    """Use queue retry semantics in jobs and a readable UserError in UI calls."""
    msg = str(message)
    if env and env.context.get('job_uuid'):
        raise RetryableJobError(msg, seconds=seconds) from None
    retrying = _lt('Retrying...')
    retrying = env._(retrying) if env is not None else str(retrying)
    msg = msg.replace(' ' + retrying, '').replace(' Retrying...', '')
    raise UserError(msg) from None


def is_expired_timestamp(ex):
    """Shopee refuses a request signed more than 5 minutes away from its clock, e.g. on server clock drift."""
    return (
        isinstance(ex, ShopeeAPIError)
        and ex.base_code == 'error_param'
        and 'timestamp is expired' in (ex.error_message or '').lower()
    )


def is_transient_error(ex):
    """Return True if exception is considered transient and safe for retry."""
    if isinstance(ex, RetryableJobError):
        return True
    if isinstance(ex, (requests.exceptions.Timeout, requests.exceptions.ConnectionError)):
        return True
    if isinstance(ex, ShopeeAPIError):
        return ex.base_code in const.TRANSIENT_ERROR_CODES or is_expired_timestamp(ex)
    return False


def reraise_if_transient(env, ex):
    """Re-raise transient errors with queue retry semantics; return for permanent ones."""
    if isinstance(ex, RetryableJobError):
        raise ex
    if isinstance(ex, (requests.exceptions.Timeout, requests.exceptions.ConnectionError)):
        term = _lt('Shopee transient network error: [%s]', ex.__class__.__name__)
        raise_transient_error(env, env._(term) if env is not None else str(term))
    if is_transient_error(ex):
        raise_transient_error(env, str(ex))


class DenseWindowError(UserError):
    """More than one page of orders in a window that cannot be narrowed."""

    def __init__(self, lo, hi, order_status=None, env=None):
        self.lo, self.hi, self.order_status = lo, hi, order_status
        if order_status:
            term = _lt(
                'Shopee has more than %(limit)s orders with status %(status)s in window %(lo)s..%(hi)s '
                '(epoch), which cannot be narrowed further; stopping because the list would be incomplete.',
                limit=const.ORDER_LIST_PAGE_SIZE, status=order_status, lo=lo, hi=hi,
            )
        else:
            term = _lt(
                'Shopee has more than %(limit)s orders in window %(lo)s..%(hi)s (epoch), which cannot be '
                'narrowed further; stopping because the list would be incomplete.',
                limit=const.ORDER_LIST_PAGE_SIZE, lo=lo, hi=hi,
            )
        super().__init__(env._(term) if env is not None else str(term))
