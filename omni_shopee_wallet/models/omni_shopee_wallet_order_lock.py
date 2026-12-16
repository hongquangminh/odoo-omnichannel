# License OPL-1 (https://www.odoo.com/documentation/user/14.0/legal/licenses/licenses.html#odoo-apps).
# pylint: disable=import-error,no-name-in-module,abstract-method
"""One lock row per (store, order) shared by escrow posting and wallet booking."""
import psycopg2.errors

from odoo import api, fields, models
from odoo.tools import SQL

from odoo.addons.omni_shopee.exceptions import raise_transient_error


class OmniShopeeWalletOrderLock(models.Model):
    """One row per (store, order_sn), written by the escrow payment and by the wallet alike."""

    _name = 'omni.shopee.wallet.order.lock'
    _description = 'Shopee Wallet Order Lock'
    _log_access = False
    _rec_name = 'order_sn'

    store_id = fields.Many2one('omni.store', required=True, ondelete='cascade', index=True)
    company_id = fields.Many2one(related='store_id.company_id', store=True)
    order_sn = fields.Char(required=True)
    suspense_tx_id = fields.Many2one('omni.shopee.wallet.transaction', ondelete='set null')
    touched_at = fields.Datetime()

    _store_order_unique = models.Constraint(
        'unique(store_id, order_sn)', 'Each order can have only one wallet lock row.')

    @api.model
    def _acquire(self, store, order_sn):
        """Lock first, then write the order lock so an older snapshot cannot decide on stale data.

        Existing rows use NOWAIT. The first creator reserves this order with a transaction-scoped
        advisory try-lock before the unique insert. A snapshot conflict is left to PostgreSQL so
        the caller retries in a fresh transaction.
        """
        cr = self.env.cr
        table = SQL.identifier(self._table)
        self.flush_model()
        select = SQL(
            'SELECT id FROM %s WHERE store_id = %s AND order_sn = %s FOR UPDATE NOWAIT',
            table, store.id, order_sn,
        )
        try:
            row = self._select_lock_row(select)
            if row is None:
                key = f'omni.shopee.wallet.order.lock:{store.id}:{order_sn}'
                cr.execute(SQL('SELECT pg_try_advisory_xact_lock(hashtextextended(%s, 0))', key))
                if not cr.fetchone()[0]:
                    self._raise_order_busy(order_sn)
                cr.execute(SQL(
                    "INSERT INTO %s (store_id, order_sn, touched_at) VALUES (%s, %s, now() AT TIME ZONE 'UTC') "
                    "ON CONFLICT (store_id, order_sn) DO NOTHING RETURNING id", table, store.id, order_sn,
                ))
                row = cr.fetchone() or self._select_lock_row(select)
        except psycopg2.errors.LockNotAvailable:  # pylint: disable=no-member
            self._raise_order_busy(order_sn)
        if row is None:
            self._raise_order_busy(order_sn)

        lock_id = row[0]
        cr.execute(SQL("UPDATE %s SET touched_at = now() AT TIME ZONE 'UTC' WHERE id = %s", table, lock_id))
        lock = self.browse(lock_id)
        lock.invalidate_recordset()
        return lock

    def _select_lock_row(self, query):
        with self.env.cr.savepoint(flush=False):
            self.env.cr.execute(query)
            return self.env.cr.fetchone()

    def _raise_order_busy(self, order_sn):
        raise_transient_error(
            self.env, self.env._('Order %s is being processed by another transaction; try again later.',
                                 order_sn), seconds=30)

    @api.model
    def _active_suspense_txs(self, store_id, order_sn):
        """Transactions of this order whose suspense booking is still active; the escrow payment stays blocked
        while any exists. Read under the lock: every suspense booking and its cancellation write this row first.
        Searched with the caller's own rights."""
        return self.env['omni.shopee.wallet.booking'].search([
            ('kind', '=', 'suspense'), ('cancelled_at', '=', False),
            ('wallet_tx_id.store_id', '=', store_id),
            ('wallet_tx_id.order_sn', '=', order_sn)], order='id desc').wallet_tx_id
