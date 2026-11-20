# License OPL-1 or later (https://www.odoo.com/documentation/user/14.0/legal/licenses/licenses.html#odoo-apps).
# pylint: disable=protected-access,no-member
"""The returnable basis extension point feeds the return cap and the returnable quantity."""
from unittest.mock import patch

from odoo.exceptions import ValidationError
from odoo.tests.common import tagged

from .common import ReturnCase


@tagged("post_install", "-at_install")
class TestReturnableBasis(ReturnCase):
    """The base module measures returns against delivered quantity unless a bridge overrides it."""

    def test_default_basis_is_delivered(self):
        """Without an override the basis is exactly qty_delivered."""
        origin, _invoice = self.make_origin([(100000, 2)])
        line = origin.order_line
        self.assertEqual(line.qty_delivered, 2.0)
        self.assertEqual(line._omni_returnable_basis(), line.qty_delivered)

    def test_returnable_quantity_and_limit_follow_basis_override(self):
        """The computed returnable quantity and the limit both read the basis hook."""
        origin, _invoice = self.make_origin([(100000, 2)])
        line = origin.order_line
        with patch.object(type(line), "_omni_returnable_basis", lambda self: 1.0):
            line.invalidate_recordset(["omni_qty_returnable"])
            self.assertEqual(line.omni_qty_returnable, 1.0)
            with self.assertRaisesRegex(
                ValidationError, r"Delivered: 1\.0; already returned: 0(?:\.0)?; returnable: 1\.0\.",
            ):
                self.make_return(origin, {line: 2})
