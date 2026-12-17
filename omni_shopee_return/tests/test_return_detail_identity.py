# License OPL-1 or later (https://www.odoo.com/documentation/user/14.0/legal/licenses/licenses.html#odoo-apps).
"""Only the matching Shopee return detail may update refund evidence."""
from unittest import TestCase
from unittest.mock import patch

from odoo.tests import tagged

# pylint: disable-next=import-error,no-name-in-module
from odoo.addons.omni_shopee.exceptions import ShopeeResponseFormatError
# pylint: disable-next=import-error,no-name-in-module
from odoo.addons.omni_shopee.shopee_api import ShopeeAPIClient

from .common import ShopeeReturnCase


@tagged('post_install', '-at_install')
class TestReturnDetailIdentity(ShopeeReturnCase):
    """Exercise the adapter and the existing-return update together."""

    def test_invalid_detail_identity_preserves_refund_evidence(self):
        """Either identifier alone can invalidate otherwise actionable refund evidence."""
        order_sn, return_sn = 'TEST-ORIGIN', 'TEST-RETURN'
        origin, _invoice = self.make_origin([(17, 1)], invoice=False)
        self._create_order_mapping(origin, order_sn)
        returned = self.make_return(origin, {origin.order_line: 1})
        returned.write({'omni_shopee_return_sn': return_sn, 'omni_shopee_refund_amount': 17,
                        'omni_shopee_return_refund_type': 'RRBOC'})
        returned._shopee_set_return_status('ACCEPTED')  # pylint: disable=protected-access
        evidence = ['omni_shopee_return_status', 'omni_shopee_refund_paid', 'omni_shopee_refund_amount',
                    'omni_shopee_return_refund_type']
        before = returned.read(evidence)
        for identity in ({'return_sn': 'OTHER-RETURN', 'order_sn': order_sn},
                         {'return_sn': return_sn, 'order_sn': 'OTHER-ORDER'},
                         {'order_sn': order_sn}, {'return_sn': return_sn}, {}):
            detail = dict(identity, status='REFUND_PAID', refund_amount=31, return_refund_type='RRAOC')
            with self.subTest(identity=identity), patch.object(ShopeeAPIClient, '_shopee_request', return_value=detail):
                # Odoo's assertRaises rolls back writes, masking mutations made before rejection.
                with TestCase.assertRaises(self, ShopeeResponseFormatError):
                    self.shopee_store._shopee_process_return(return_sn)  # pylint: disable=protected-access
                self.assertEqual(returned.read(evidence), before)
