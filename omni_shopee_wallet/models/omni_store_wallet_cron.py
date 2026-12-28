# License OPL-1 (https://www.odoo.com/documentation/user/14.0/legal/licenses/licenses.html#odoo-apps).
# pylint: disable=abstract-method,no-member,protected-access
"""Hourly wallet cron of the stores: sync, queue the backlog, watch withdrawals, recompute the balance checks."""
import logging
from datetime import timedelta

import psycopg2

from odoo import api, fields, models

from ..const import ALERT_WITHDRAWAL_LATE, ESCROW_TYPES, T_WD_CREATED

_logger = logging.getLogger(__name__)

CRON_XMLID = 'omni_shopee_wallet.ir_cron_shopee_wallet'
CRON_STAGES = ('_shopee_wallet_log_config', '_shopee_wallet_sync', '_shopee_wallet_backlog',
               '_shopee_wallet_withdrawal_watch', '_shopee_wallet_recompute')
JOB_CHANNEL = 'root.shopee'
BACKLOG_BATCH_LIMIT = 200
CRON_COMMIT_STAGES = ('_shopee_wallet_sync', '_shopee_wallet_backlog')
ACTIVE_JOB_STATES = ('pending', 'enqueued', 'started')


class OmniStoreWalletCron(models.Model):
    """The wallet cron and its stages on ``omni.store``."""

    _inherit = 'omni.store'  # pylint: disable=consider-merging-classes-inherited

    @api.model
    def _cron_shopee_wallet(self):
        """Every stage of every store runs in its own savepoint, as the cron's own user (never the superuser).

        A database error (``psycopg2.Error``) in a stage ends the run and rolls back the uncommitted work.
        Any other stage error stops that stage only and is logged by class name, never by message. Missing
        configuration is no reason to skip a store: handlers put the transactions under review with the missing
        items, and the sync itself needs no accounting setup."""
        if not self._omni_cron_user_is_safe(CRON_XMLID):
            return False
        stores = self.search([('channel', '=', 'shopee'), ('state', '=', 'active'),
                              ('shopee_wallet_sync_enabled', '=', True)])
        # sudo: wallet sync state is internal cursor state; read-only ordering for active stores the cron user read.
        states = self.env['omni.shopee.wallet.sync.state'].sudo().search([('store_id', 'in', stores.ids)])
        stores = stores._omni_sort_stores_by_last_cron(states)
        for idx, store in enumerate(stores, 1):
            store = store.with_company(store.company_id)
            remaining = len(stores) - idx
            # sudo: wallet sync state is internal cursor state; company checked in _shopee_wallet_state().
            store._omni_stamp_sync_state_cron(store._shopee_wallet_state().sudo())
            # Odoo retries failed callbacks when both done and remaining are positive.
            # Publish remaining work only when yielding successfully on the time limit.
            self._omni_cron_commit_progress(0, remaining=0)
            for stage in CRON_STAGES:
                store._shopee_wallet_run_stage(stage)
            if not self._omni_cron_commit_progress(1, remaining=0):
                if remaining:
                    self._omni_cron_commit_progress(0, remaining=remaining)
                break
        return None

    def _shopee_wallet_run_stage(self, stage):
        """One stage of one store in a savepoint. Only non-database errors are contained here."""
        self.ensure_one()
        try:
            if stage in CRON_COMMIT_STAGES and self.env.context.get('cron_id'):
                # Sync and backlog manage their own savepoints so each completed slice or batch can commit progress.
                getattr(self, stage)()
            else:
                with self.env.cr.savepoint():
                    getattr(self, stage)()
        except psycopg2.Error:
            raise
        except Exception as ex:  # pylint: disable=broad-exception-caught
            # The next cron runs this stage again; the other stages and stores must not wait for it.
            _logger.warning('Shopee store %s: wallet stage %s failed [%s]', self.id, stage, type(ex).__name__)

    def _shopee_wallet_log_config(self):
        """Missing configuration is logged only: it never stops the sync or the queueing."""
        self.ensure_one()
        missing = self._shopee_wallet_config_missing()
        if missing:
            _logger.warning('Shopee store %s: wallet configuration incomplete (%s item(s))', self.id, len(missing))

    def _shopee_wallet_pending_tx_ids(self, prefix):
        """Return transaction IDs that already have an active queue job for ``prefix``."""
        # sudo: cron checks active queue.job identity keys for this store to skip already-queued rows.
        rows = self.env['queue.job'].sudo().search_read(
            [('identity_key', '=like', f'{prefix}%'), ('state', 'in', ACTIVE_JOB_STATES)],
            ['identity_key'],
        )
        pending = set()
        for row in rows:
            suffix = (row.get('identity_key') or '').removeprefix(prefix)
            if suffix.isdigit():
                pending.add(int(suffix))
        return pending

    def _shopee_wallet_backlog(self):
        """One job per ``new`` transaction, drained in ``BACKLOG_BATCH_LIMIT`` batches until empty or time is up,
        while skipping already-queued rows. Also one rematch job per escrow transaction left under review
        (``no_escrow``) whose escrow has been posted since."""
        self.ensure_one()
        if not self._shopee_wallet_state().opening_set:
            return
        tx_prefix = f'shopee_wallet_tx:{self.id}:'
        pending_tx_ids = self._shopee_wallet_pending_tx_ids(tx_prefix)
        domain = [('store_id', '=', self.id), ('state', '=', 'new'), ('pre_start', '=', False)]
        if pending_tx_ids:
            domain.append(('id', 'not in', list(pending_tx_ids)))
        cursor_key = f'omni_shopee_wallet.backlog_last_tx_id.{self.id}'
        if not self._shopee_wallet_backlog_queue(domain, tx_prefix, cursor_key):
            return
        with self.env.cr.savepoint():
            rematch_prefix = f'shopee_wallet_rematch:{self.id}:'
            pending_rematch_ids = self._shopee_wallet_pending_tx_ids(rematch_prefix)
            rematch_txs = self._shopee_wallet_rematch_candidates()
            if pending_rematch_ids:
                rematch_txs = rematch_txs.filtered(lambda tx: tx.id not in pending_rematch_ids)
            for tx in rematch_txs.sorted('id')[:BACKLOG_BATCH_LIMIT]:
                self._shopee_wallet_enqueue(
                    tx, '_shopee_wallet_rematch', f'{rematch_prefix}{tx.id}', 'Shopee wallet rematch')

    def _shopee_wallet_backlog_queue(self, domain, tx_prefix, cursor_key):
        """Queue batches after the saved cursor, then wrap once up to the starting cursor. Every batch commits with
        its cursor. Returns False if the cron time budget is spent before draining."""
        start = self._shopee_wallet_backlog_cursor(cursor_key)
        low, high, wrapped = start, None, not start
        while True:
            batch = self._shopee_wallet_backlog_batch(domain, low, high)
            if not batch:
                if wrapped:
                    return True
                low, high, wrapped = 0, start, True
                continue
            with self.env.cr.savepoint():
                for tx in batch:
                    self._shopee_wallet_enqueue(tx, '_shopee_wallet_process', f'{tx_prefix}{tx.id}', 'Shopee wallet')
                self._shopee_wallet_backlog_save_cursor(cursor_key, batch[-1].id)
            low = batch[-1].id
            if not self._omni_cron_commit_progress(0, remaining=0):
                return False

    def _shopee_wallet_backlog_cursor(self, cursor_key):
        """The last queued transaction ID, or 0 when none is saved yet."""
        # Read and write the technical cursor directly, in the same transaction as the jobs.
        self.env.cr.execute('SELECT value FROM ir_config_parameter WHERE key = %s', (cursor_key,))
        cursor_row = self.env.cr.fetchone()
        raw_cursor = cursor_row[0] if cursor_row else ''
        return int(raw_cursor) if raw_cursor and raw_cursor.isdecimal() else 0

    def _shopee_wallet_backlog_batch(self, domain, low, high):
        """Up to ``BACKLOG_BATCH_LIMIT`` eligible transactions with ``low < id`` (and ``id <= high`` when given)."""
        bounds = [('id', '>', low)] + ([('id', '<=', high)] if high is not None else [])
        return self.env['omni.shopee.wallet.transaction'].search(
            domain + bounds, order='id', limit=BACKLOG_BATCH_LIMIT)

    def _shopee_wallet_backlog_save_cursor(self, cursor_key, tx_id):
        """Store the last queued transaction ID in the technical cursor."""
        self.env.cr.execute(
            "INSERT INTO ir_config_parameter "
            "(key, value, create_uid, write_uid, create_date, write_date) "
            "VALUES (%s, %s, %s, %s, NOW() AT TIME ZONE 'UTC', NOW() AT TIME ZONE 'UTC') "
            "ON CONFLICT (key) DO UPDATE "
            "SET value = EXCLUDED.value, write_uid = EXCLUDED.write_uid, write_date = EXCLUDED.write_date",
            (cursor_key, str(tx_id), self.env.uid, self.env.uid),
        )

    def _shopee_wallet_enqueue(self, tx, method, identity_key, label):
        """Queue ``method`` for one transaction: its own record set in its own company, never superuser."""
        tx = tx.sudo(False).with_company(tx.company_id).with_context(company_id=tx.company_id.id)
        getattr(tx.with_delay(
            identity_key=identity_key, description=f'{label} {tx.transaction_id}', channel=JOB_CHANNEL), method)()

    def _shopee_wallet_rematch_candidates(self):
        """Escrow transactions under review ``no_escrow`` whose escrow is now posted with a payment (the wallet
        wait is shorter than the escrow's: the escrow often posts after the wallet line gave up)."""
        self.ensure_one()
        txs = self.env['omni.shopee.wallet.transaction'].search([
            ('store_id', '=', self.id), ('state', '=', 'to_review'), ('review_kind', '=', 'no_escrow'),
            ('transaction_type', 'in', list(ESCROW_TYPES)), ('pre_start', '=', False), ('order_sn', '!=', False)])
        if not txs:
            return txs
        posted = set(self.env['omni.shopee.escrow'].search([
            ('store_id', '=', self.id), ('order_sn', 'in', list(set(txs.mapped('order_sn')))),
            ('state', '=', 'posted'), ('payment_id', '!=', False)]).mapped('order_sn'))
        return txs.filtered(lambda tx: tx.order_sn in posted)

    def _shopee_wallet_withdrawal_watch(self):
        """A withdrawal created more than ``wait_days`` ago with no COMPLETED yet: one keyed alert each."""
        self.ensure_one()
        limit = fields.Datetime.now() - timedelta(days=self._shopee_wallet_settings()['wait_days'])
        late = self.env['omni.shopee.wallet.transaction'].search([
            ('store_id', '=', self.id), ('transaction_type', '=', T_WD_CREATED), ('state', '=', 'booked'),
            ('withdrawal_completed', '=', False), ('create_time', '<', limit)])
        alerts = self.env['omni.shopee.wallet.alert']
        for tx in late:
            alerts._notify(
                tx, ALERT_WITHDRAWAL_LATE, self.env._('Shopee withdrawal not completed'),
                self.env._('Withdrawal %(wid)s created at %(time)s has no WITHDRAWAL_COMPLETED yet.',
                           wid=tx.withdrawal_id or tx.transaction_id, time=tx.create_time), once=True)

    def _shopee_wallet_recompute(self):
        """Recompute every check from the earliest dirty day (yesterday at the latest) to today. Only the marks
        read here are consumed; marks inserted meanwhile stay for the next run."""
        self.ensure_one()
        self._shopee_wallet_state()  # the company check, before anything is read with sudo
        # sudo: the worklist is insert-only technical data; always filtered by this store.
        marks = self.env['omni.shopee.wallet.dirty.date'].sudo().search([('store_id', '=', self.id)])
        # sudo: daily checks are computed technical data; always filtered by this store.
        oldest_pending = self.env['omni.shopee.wallet.balance.check'].sudo().search([
            ('store_id', '=', self.id), ('status', '=', 'pending'),
        ], order='date asc', limit=1)
        today = self._shopee_local_date(fields.Datetime.now())
        candidates = [today - timedelta(days=1), *marks.mapped('date')]
        if oldest_pending:
            candidates.append(oldest_pending.date)
        first = min(candidates)
        self.env['omni.shopee.wallet.balance.check']._recompute(self, first, today)
        marks.unlink()
