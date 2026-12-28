import logging

import psycopg2.errors
import requests
from odoo.addons.queue_job.exception import RetryableJobError

_logger = logging.getLogger(__name__)


def fail_logger():
    try:
        raise RuntimeError('secret')
    except Exception as ex:
        _logger.warning('Failed: %s', ex)


def fail_assignment():
    try:
        raise RuntimeError('secret')
    except Exception as ex:
        error = str(ex)
        return error


def fail_return_slice():
    try:
        raise RuntimeError('secret')
    except Exception as ex:
        return str(ex)[:250]


def fail_requests_logger():
    try:
        raise requests.exceptions.ConnectionError('https://api.example?sign=secret')
    except requests.exceptions.RequestException as ex:
        _logger.warning('Request failed: %s', ex)


def fail_unique_violation():
    try:
        raise psycopg2.errors.UniqueViolation('duplicate key value violates unique constraint')
    except Exception as ex:
        if isinstance(ex, psycopg2.errors.UniqueViolation):
            raise RetryableJobError(str(ex)) from ex


def fail_extra_formats(record):
    try:
        raise RuntimeError('secret')
    except Exception as ex:
        _a = '%s' % ex
        _b = '{}'.format(ex)
        _c = repr(ex)
        _d = ex.args
        record.message_post(body=ex)
        return (_a, _b, _c, _d)
