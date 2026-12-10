# License OPL-1 or later (https://www.odoo.com/documentation/user/14.0/legal/licenses/licenses.html#odoo-apps).
# pylint: disable=protected-access,no-member,duplicate-code,too-many-public-methods
# pylint: disable=too-many-lines,too-many-arguments,too-many-positional-arguments
# pylint: disable=unused-argument,import-error,no-name-in-module,missing-module-docstring
# pylint: disable=missing-class-docstring,missing-function-docstring,too-many-locals,broad-exception-caught,invalid-name
"""Shared fixtures for the ship cut-off tests."""
from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo

from odoo import fields
from odoo.addons.omni_core.tests.common import OmniCase
from odoo.addons.queue_job.job import Job


B5_CUTOFF_TS = 1798736400
B5_CUTOFF_UTC = datetime.fromtimestamp(B5_CUTOFF_TS, tz=timezone.utc).replace(tzinfo=None)
B5_LOCAL_DAY = datetime.fromtimestamp(B5_CUTOFF_TS, tz=ZoneInfo('Asia/Ho_Chi_Minh')).date()
B5_PREVIOUS_DAY = B5_LOCAL_DAY - timedelta(days=1)


def shopee_ts(ts):
    return datetime.fromtimestamp(ts, tz=timezone.utc).strftime('%Y-%m-%d %H:%M:%S')


class ShipCutoffCase(OmniCase):

    def setUp(self):
        super().setUp()
        if hasattr(self, 'fake_adapter_patcher'):
            self.fake_adapter_patcher.stop()
        self.integration = self.env['omni.store'].create({
            'name': 'Ship Cutoff Store',
            'channel': 'shopee',
            'state': 'active',
        })
        self.integration.orders_cut_off_datetime = False
        self.cutoff = fields.Datetime.now().replace(microsecond=0) - timedelta(hours=1)
        self.integration.shopee_ship_cutoff_datetime = self.cutoff
        self.integration.last_receive_orders_datetime = self.cutoff - timedelta(days=14)
        self.cut_ts = self.integration._shopee_cutoff_ts()
        self.before = self.cut_ts - 300   # handed to the carrier at 23:55 the evening before
        self.after = self.cut_ts + 300
        self.Skipped = self.env['omni.shopee.order.skipped']
        self.InputFile = self.env['omni.input.record']

    def order(self, sn, status='READY_TO_SHIP', pickup=0, created=None, packages=None):
        """One order as ShopeeAPIClient.receive_orders / receive_order return it."""
        create_ts = created if created is not None else self.cut_ts - 86400
        detail = {
            'order_sn': sn,
            'order_status': status,
            'create_time': create_ts,
            'update_time': create_ts + 600,
            'pickup_done_time': pickup,
            'package_list': packages if packages is not None
            else [{'package_number': f'{sn}-1', 'logistics_status': 'LOGISTICS_READY'}],
        }
        return {'id': sn, 'data': detail, 'updated_at': shopee_ts(create_ts + 600), 'created_at': shopee_ts(create_ts)}

    def row(self, sn):
        return self.Skipped.search([('store_id', '=', self.integration.id), ('order_sn', '=', sn)])

    def input_file(self, sn):
        return self.InputFile.search([('store_id', '=', self.integration.id), ('name', '=', sn)])

    def make_row(self, sn, state, reason='shipped_before_cutoff'):
        return self.Skipped.create({
            'store_id': self.integration.id,
            'order_sn': sn,
            'reason': reason,
            'state': state,
        })

    def jobs(self, method_name, needle=None):
        domain = [('method_name', '=', method_name)]
        if needle:
            domain.append(('args', 'ilike', needle))
        return self.env['queue.job'].search(domain, order='id')

    def perform(self, job_record):
        """Run a stored queue job for real, in this transaction."""
        for j in job_record:
            Job.load(self.env, j.uuid).perform()


def fake_create_order_from_input(store, record):
    """Stand-in for store._omni_create_order_from_input (no Shopee parsing)."""
    env = store.sudo().env
    partner = env['res.partner'].create({'name': f'Buyer {record.name}'})
    product = env['product.product'].create({'name': f'P {record.name}', 'is_storable': True})
    order = env['sale.order'].create({
        'partner_id': partner.id,
        'omni_store_id': store.id,
        'order_line': [(0, 0, {'product_id': product.id, 'product_uom_qty': 1, 'price_unit': 10})],
    })
    order._omni_create_mapping(store, record.name)
    record.sudo().write({'order_id': order.id})
    return order


fake_create_order_from_input.__name__ = '_omni_create_order_from_input'
