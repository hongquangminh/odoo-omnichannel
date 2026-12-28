import logging

from odoo.exceptions import UserError

from odoo.addons.omni_shopee.exceptions import ShopeeAPIError, ShopeeResponseFormatError, format_safe_error

_logger = logging.getLogger(__name__)


def pass_format_safe_error_with_exc_info():
    try:
        raise RuntimeError('internal')
    except Exception as ex:
        _logger.warning('Failed: %s', format_safe_error(ex), exc_info=True)
        error = format_safe_error(ex)
        return error[:250]


def pass_class_name():
    try:
        raise RuntimeError('internal')
    except Exception as ex:
        _logger.warning('Failed: %s', type(ex).__name__)
        return type(ex).__name__


def pass_guarded_allowlist():
    try:
        raise RuntimeError('internal')
    except Exception as ex:
        msg = str(ex) if isinstance(ex, (UserError, ShopeeAPIError, ShopeeResponseFormatError)) else type(ex).__name__
        return msg


def pass_narrow_shopee_api_error():
    try:
        raise ShopeeAPIError('get_escrow_detail', 'error_not_found', 'Not ready')
    except ShopeeAPIError as ex:
        _logger.info('Escrow unavailable: %s', ex)
        return None
