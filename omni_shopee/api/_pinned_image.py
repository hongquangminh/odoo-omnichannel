# License OPL-1 or later (https://www.odoo.com/documentation/user/14.0/legal/licenses/licenses.html#odoo-apps).
"""Pinned HTTPS image connections and response limits."""

import base64
from functools import partial
import socket

import requests
from urllib3.connection import HTTPSConnection
from urllib3.connectionpool import HTTPSConnectionPool
from urllib3.exceptions import ConnectTimeoutError, NewConnectionError

from . import _logger

_PROMOTION_MARKERS = ('reserved', 'promotion')
_KIB = 2 ** 10
_IMAGE_MAX_BYTES = 5 * _KIB * _KIB


class _PinnedImageConnection(HTTPSConnection):
    def __init__(self, *args, addresses, **kwargs):
        super().__init__(*args, **kwargs)
        self._addresses = addresses

    def _new_conn(self):
        # Leave the hostname on the HTTPS connection for SNI and certificate verification.
        last_error = None
        for family, socktype, proto, _name, sockaddr in self._addresses:
            sock = None
            try:
                sock = socket.socket(family, socktype, proto)
                for option in self.socket_options or ():
                    sock.setsockopt(*option)
                sock.settimeout(self.timeout)
                sock.connect(sockaddr)
                return sock
            except OSError as error:
                if sock is not None:
                    sock.close()
                last_error = error
        if isinstance(last_error, socket.timeout):
            raise ConnectTimeoutError(self, 'Timed out connecting to Shopee image host') from last_error
        raise NewConnectionError(self, 'Could not connect to Shopee image host') from last_error


class _PinnedImagePool(HTTPSConnectionPool):
    ConnectionCls = _PinnedImageConnection


class _PinnedImageAdapter(requests.adapters.HTTPAdapter):
    def __init__(self, addresses):
        super().__init__()
        self.poolmanager.pool_classes_by_scheme = {
            **self.poolmanager.pool_classes_by_scheme,
            'https': partial(_PinnedImagePool, addresses=addresses),
        }


def _reject_image_redirect(response, **_kwargs):
    # Requests can read a redirect body while preparing Response.next, even with redirects disabled.
    if 300 <= response.status_code < 400:
        response.close()
        raise requests.exceptions.HTTPError(response=response)


def _read_image_data(response, host):
    try:
        content_length = int(response.headers.get('Content-Length', '0'))
    except ValueError:
        content_length = 0
    if content_length > _IMAGE_MAX_BYTES:
        _logger.warning('Shopee image host %s declared a body above the 5 MiB limit', host)
        return False

    data = bytearray()
    for chunk in response.iter_content(chunk_size=64 * _KIB):
        if len(data) + len(chunk) > _IMAGE_MAX_BYTES:
            _logger.warning('Shopee image host %s streamed a body above the 5 MiB limit', host)
            return False
        data.extend(chunk)
    return base64.b64encode(data)


def _is_promotion_rejection(text):
    """Shopee refuses a stock update while stock is reserved for a running promotion."""
    lowered = (text or '').lower()
    return any(marker in lowered for marker in _PROMOTION_MARKERS)
