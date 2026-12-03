# License OPL-1 (https://www.odoo.com/documentation/user/14.0/legal/licenses/licenses.html#odoo-apps).
"""Mark COD orders that already have a booked failed-delivery fee (FSF) as failed (COD-01).

Wallet transactions booked before COD-01 never reported to the order. This only sets the status: no alert is
raised for history. A fee booked before its order was synchronized (no order on the transaction) is linked to the
order that exists now. Idempotent: setting a status an order already has changes nothing, and a linked
transaction is no longer a candidate.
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


def link_late_failed_deliveries(env, batch=BATCH):
    """Link the booked FSF that name an order SN but no order to the order synchronized since, and mark it."""
    transactions = env['omni.shopee.wallet.transaction'].sudo()
    orders = env['sale.order'].sudo()
    domain = [('transaction_type', '=', T_FSF), ('state', '=', 'booked'), ('order_id', '=', False),
              ('ref_order_sn', '!=', False)]
    linked = last_id = 0
    while True:
        chunk = transactions.search(domain + [('id', '>', last_id)], order='id', limit=batch)
        if not chunk:
            return linked
        for transaction in chunk:
            order = orders._omni_from_external(transaction.store_id, transaction.ref_order_sn)
            if order and order.omni_payment_type == 'cod':
                with transaction._wallet_grant(transaction):  # order_id is frozen once booked
                    transaction._wallet_write({'order_id': order.id})
                order._omni_set_cod_status('failed_loss')
                linked += 1
        last_id = chunk[-1].id
        env.invalidate_all()


def migrate(cr, version):
    """Run on upgrade only."""
    if not version:
        return
    env = api.Environment(cr, SUPERUSER_ID, {})
    _logger.info('COD-01: %s COD orders marked as failed deliveries', mark_failed_deliveries(env))
    _logger.info('COD-01: %s fees booked before their order linked to it', link_late_failed_deliveries(env))
