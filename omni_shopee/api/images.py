# License OPL-1 or later (https://www.odoo.com/documentation/user/14.0/legal/licenses/licenses.html#odoo-apps).
"""Shopee product image representation and download."""

import ipaddress
import socket
from urllib.parse import urlparse

import requests

from odoo.tools import LazyTranslate

from ..exceptions import raise_transient_error
from . import _logger
from ._pinned_image import _PinnedImageAdapter, _read_image_data, _reject_image_redirect

_lt = LazyTranslate(__name__, default_lang='en_US')


class ExternalImage:
    """Representation of an external product image."""

    def __init__(self, **kwargs):
        for key, value in kwargs.items():
            setattr(self, key, value)


class ImagesMixin:
    """Shopee product image representation and download."""

    # pylint: disable-next=inconsistent-return-statements
    def get_image_data(self, src):
        """Download an HTTPS image from a public host and return its base64 content."""
        try:
            if not isinstance(src, str) or urlparse(src).scheme != 'https':
                return False
            # Validate the hostname Requests will use after normalizing the URL.
            src = requests.Request('GET', src).prepare().url
            url = urlparse(src)
            host = url.hostname
            port = url.port or 443
        except (ValueError, requests.exceptions.InvalidURL):
            return False
        if not host:
            return False

        try:
            addresses = socket.getaddrinfo(host, port, type=socket.SOCK_STREAM)
            for address_info in addresses:
                address = ipaddress.ip_address(address_info[4][0])
                address = getattr(address, 'ipv4_mapped', None) or address
                if (not address.is_global or address.is_multicast or address.is_reserved
                        or getattr(address, 'is_site_local', False)):
                    _logger.warning('Shopee image host %s resolves to a non-public address', host)
                    return False

            with requests.Session() as session:
                # A proxy could resolve the origin independently of the vetted addresses.
                session.trust_env = False
                session.mount('https://', _PinnedImageAdapter(addresses))
                with session.get(src, timeout=20, stream=True, allow_redirects=False,
                                 hooks={'response': _reject_image_redirect}) as resp:
                    resp.raise_for_status()
                    return _read_image_data(resp, host)
        except (socket.gaierror, requests.exceptions.Timeout, requests.exceptions.ConnectionError) as ex:
            _logger.info(
                'Shopee "%s": image download transient network error: [%s]',
                self._store_name,
                ex.__class__.__name__,
            )
            raise_transient_error(
                self._bound_env(),
                self._translate(_lt(
                    'Shopee image download transient network error: [%(__name__)s]',
                    __name__=ex.__class__.__name__,
                )),
            )
        except requests.exceptions.HTTPError as ex:
            status = getattr(ex.response, 'status_code', 'HTTP error')
            if isinstance(status, int) and 300 <= status < 400:
                _logger.info('Shopee image host %s returned a redirect (status %s)', host, status)
            else:
                _logger.warning('Shopee "%s": image not downloadable (status %s)', self._store_name, status)
            return False
