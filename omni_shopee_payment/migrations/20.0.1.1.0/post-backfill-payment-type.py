# License OPL-1 or later (https://www.odoo.com/documentation/user/14.0/legal/licenses/licenses.html#odoo-apps).
"""Classify Shopee orders imported before ``omni_payment_type`` existed (COD-01).

The stored label (``omni_payment_method``) is the only input: Shopee is never called again, and orders whose
label fell back to "Shopee" become ``unknown``. Idempotent: only orders still unclassified are touched, so a
second run finds nothing. Orders are written through the ORM in batches, which also computes their COD status
and refreshes the stored payment type of their escrows.
"""
import logging

from odoo import SUPERUSER_ID, api

from odoo.addons.omni_shopee.order_parser import payment_type_of  # pylint: disable=import-error,no-name-in-module

_logger = logging.getLogger(__name__)
BATCH = 1000


def backfill_payment_type(env, batch=BATCH):
    """Classify every unclassified Shopee order; returns the number of orders classified."""
    orders = env['sale.order'].with_context(tracking_disable=True, mail_notrack=True).sudo()
    domain = [('omni_store_id.channel', '=', 'shopee'), ('omni_payment_type', '=', False)]
    done = last_id = 0
    while True:
        chunk = orders.search(domain + [('id', '>', last_id)], order='id', limit=batch)
        if not chunk:
            return done
        by_type = {}
        for order in chunk:
            kind = payment_type_of(order.omni_payment_method)
            by_type[kind] = by_type.get(kind, orders.browse()) | order
        for kind, group in by_type.items():
            group.write({'omni_payment_type': kind})
        done += len(chunk)
        last_id = chunk[-1].id
        _logger.info('COD-01 backfill: %s Shopee orders classified so far', done)
        env.invalidate_all()


def migrate(cr, version):
    """Backfill on upgrade (a fresh install has no old orders)."""
    if not version:
        return
    env = api.Environment(cr, SUPERUSER_ID, {})
    total = backfill_payment_type(env)
    _logger.info('COD-01 backfill finished: %s Shopee orders classified', total)
