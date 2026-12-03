# License OPL-1 (https://www.odoo.com/documentation/user/14.0/legal/licenses/licenses.html#odoo-apps).
"""Mark COD orders that already have a booked failed-delivery fee (FSF) as failed (COD-01).

Wallet transactions booked before COD-01 never reported to the order. This only sets the status: no alert is
raised for history. Idempotent: setting a status an order already has changes nothing.
"""
import logging

from odoo import SUPERUSER_ID, api

from odoo.addons.omni_shopee_wallet.const import T_FSF  # pylint: disable=import-error,no-name-in-module

_logger = logging.getLogger(__name__)
BATCH = 1000


def mark_failed_deliveries(env, batch=BATCH):
    """Set ``failed_loss`` on the COD orders of booked FSF transactions; returns the orders updated."""
    transactions = env['omni.shopee.wallet.transaction'].sudo()
    domain = [('transaction_type', '=', T_FSF), ('state', '=', 'booked'), ('order_id', '!=', False)]
    updated = last_id = 0
    while True:
        chunk = transactions.search(domain + [('id', '>', last_id)], order='id', limit=batch)
        if not chunk:
            return updated
        orders = chunk.order_id.filtered(lambda order: order.omni_cod_status != 'failed_loss')
        updated += len(orders._omni_set_cod_status('failed_loss'))
        last_id = chunk[-1].id
        env.invalidate_all()


def migrate(cr, version):
    """Run on upgrade only."""
    if not version:
        return
    env = api.Environment(cr, SUPERUSER_ID, {})
    _logger.info('COD-01: %s COD orders marked as failed deliveries', mark_failed_deliveries(env))
