# License OPL-1 (https://www.odoo.com/documentation/user/14.0/legal/licenses/licenses.html#odoo-apps).
# pylint: disable=abstract-method,protected-access
"""Daily comparison of the Shopee wallet and its journal."""
from collections import Counter, defaultdict
from datetime import datetime, timedelta

from odoo import api, fields, models
from odoo.tools import SQL

from ..const import BALANCE_STATUSES, ESCROW_TYPES, WALLET_PAYMENT_STATES

EPOCH = datetime(1970, 1, 1)


# The upgrade must revisit exactly the pre-start pairs that this rule sends to review.
# Another pre-start line, or a later line still waiting for a decision, makes the pair ambiguous.
# A payment already claimed by a matched line cannot explain another movement, even on the same day.
PRE_START_MATCH = SQL("""
    p.state IN %s AND t.currency_id = p.currency_id
    AND t.amount = CASE WHEN p.payment_type = 'inbound' THEN p.amount ELSE -p.amount END
    AND NOT EXISTS (
        SELECT 1 FROM omni_shopee_wallet_transaction other
         WHERE other.store_id = t.store_id AND other.order_sn = t.order_sn
           AND other.transaction_type IN %s AND other.id <> t.id
           AND (other.pre_start OR other.state IN ('new', 'to_review')
                OR (other.state = 'matched' AND other.payment_id = p.id))
    )
""", WALLET_PAYMENT_STATES, ESCROW_TYPES)


class OmniShopeeWalletBalanceCheck(models.Model):
    """Daily comparison of wallet and journal *movements* since the start date."""

    _name = 'omni.shopee.wallet.balance.check'
    _description = 'Shopee Wallet Daily Balance Check'
    _order = 'date desc'
    _rec_name = 'date'

    store_id = fields.Many2one('omni.store', required=True, ondelete='cascade', index=True)
    # Stored so accountants, who cannot read stores, still see and search the label; the id tells twins apart.
    store_name = fields.Char(compute='_compute_store_name', store=True, compute_sudo=True)
    company_id = fields.Many2one(related='store_id.company_id', store=True)
    currency_id = fields.Many2one('res.currency', required=True)
    date = fields.Date(required=True, index=True)
    wallet_balance = fields.Monetary()
    wallet_movement = fields.Monetary()
    journal_movement = fields.Monetary()
    timing_amount = fields.Monetary(string='Difference from Different Days')
    difference = fields.Monetary()
    residual = fields.Monetary(string='Unexplained Difference')
    unprocessed_count = fields.Integer(string='Unprocessed')
    orphan_payment_count = fields.Integer(string='Payments without Wallet Transaction')
    opening_gap = fields.Monetary(string='Opening Balance Gap')
    status = fields.Selection(BALANCE_STATUSES, required=True, index=True)
    computed_at = fields.Datetime()

    _store_date_unique = models.Constraint('unique(store_id, date)', 'Each day has only one balance check.')

    @api.depends('store_id.name')
    def _compute_store_name(self):
        for check in self:
            check.store_name = f'{check.store_id.name} (#{check.store_id.id})'

    @api.model
    def _collect(self, store, state, date_to, query_from=None):
        """Per-day aggregates from ``query_from`` (or start date) to ``date_to``, read with SQL."""
        for model in ('omni.shopee.wallet.transaction', 'account.move', 'account.move.line', 'account.payment',
                      'omni.shopee.escrow'):
            self.env[model].flush_model()
        cr = self.env.cr
        settings = store._shopee_wallet_settings()
        range_from = query_from or settings['start_date']
        company = settings['company']
        journal = store._shopee_payment_settings()['wallet_journal']
        column = (
            'amount_currency' if (journal.currency_id and journal.currency_id != company.currency_id) else 'balance'
        )
        data = {}
        cr.execute("""
            SELECT DISTINCT ON (local_date) local_date, current_balance FROM omni_shopee_wallet_transaction
             WHERE store_id = %s AND NOT pre_start AND local_date >= %s AND local_date <= %s
             ORDER BY local_date, create_time DESC, sequence_key DESC
        """, [store.id, range_from, date_to])
        data['wallet_close'] = dict(cr.fetchall())
        cr.execute("""
            SELECT local_date, count(*) FROM omni_shopee_wallet_transaction
             WHERE store_id = %s AND NOT pre_start AND state IN ('new', 'to_review')
               AND local_date >= %s AND local_date <= %s
             GROUP BY local_date
        """, [store.id, range_from, date_to])
        data['unprocessed'] = Counter(dict(cr.fetchall()))
        # An account may be shared by several companies: only this company's lines count.
        col = SQL.identifier(column)
        cr.execute(SQL("""
            SELECT date, sum(%s) FROM account_move_line
             WHERE account_id = %s AND company_id = %s AND parent_state = 'posted' AND date >= %s AND date <= %s
             GROUP BY date
        """, col, journal.default_account_id.id, company.id, range_from, date_to))
        data['journal'] = dict(cr.fetchall())
        if query_from is None:
            cr.execute(SQL("""
                SELECT coalesce(sum(%s), 0) FROM account_move_line
                 WHERE account_id = %s AND company_id = %s AND parent_state = 'posted' AND date < %s
            """, col, journal.default_account_id.id, company.id, settings['start_date']))
            data['journal_before'] = cr.fetchone()[0]
        else:
            data['journal_before'] = None
        data['pairs'], review = self._classify_timing_pairs(store, query_from=query_from)
        data['unprocessed'].update(review.values())
        # Escrow payments whose order has no wallet line at all: released after the watermark means not
        # synchronized yet (pending), otherwise an orphan.
        cr.execute("""
            SELECT m.date, e.release_time > %s
              FROM omni_shopee_escrow e
              JOIN account_payment p ON p.id = e.payment_id
              JOIN account_move m ON m.id = p.move_id
             WHERE e.store_id = %s AND e.state = 'posted' AND m.state = 'posted'
               AND m.date >= %s AND m.date <= %s
               AND NOT EXISTS (SELECT 1 FROM omni_shopee_wallet_transaction t
                                WHERE t.store_id = e.store_id AND t.order_sn = e.order_sn
                                  AND t.transaction_type IN %s)
        """, [state.last_create_time or EPOCH, store.id, range_from, date_to, ESCROW_TYPES])
        data['orphans'] = cr.fetchall()
        return data

    @api.model
    def _mark_pre_start_payments(self, lines=None):
        """Revisit an order's payment day when an escrow line changes its pre-start pairing.
        At upgrade, revisit all pairs that the previous rule accepted but now require review.
        """
        if lines is None:
            scope = SQL('(%s) IS NOT TRUE', PRE_START_MATCH)
        else:
            if not lines:
                return
            scope = SQL("""
                (t.store_id, t.order_sn) IN (
                    SELECT store_id, order_sn FROM omni_shopee_wallet_transaction WHERE id IN %s
                )
            """, tuple(lines.ids))
        for model in ('omni.store', 'omni.shopee.wallet.transaction', 'omni.shopee.escrow', 'account.payment',
                      'account.move'):
            self.env[model].flush_model()
        self.env.cr.execute(SQL("""
            INSERT INTO omni_shopee_wallet_dirty_date (store_id, date)
            SELECT t.store_id, min(m.date)
              FROM omni_shopee_wallet_transaction t
              JOIN omni_store s ON s.id = t.store_id
              JOIN omni_shopee_escrow e ON e.store_id = t.store_id AND e.order_sn = t.order_sn
              JOIN account_payment p ON p.id = e.payment_id
              JOIN account_move m ON m.id = p.move_id
             WHERE t.pre_start AND t.transaction_type IN %s AND e.state = 'posted' AND m.state = 'posted'
               AND m.date >= s.shopee_wallet_start_date AND %s
             GROUP BY t.store_id
        """, ESCROW_TYPES, scope))

    @api.model
    def _timing_pairs(self, store, query_from=None):
        pairs, _review = self._classify_timing_pairs(store, query_from)
        return pairs

    @api.model
    def _classify_timing_pairs(self, store, query_from=None):
        """Pairs ``(transaction id, amount, wallet day or None, payment day)`` shared by the check and its
        "different days" list: matched ledger transactions with their escrow payment, and pre-start escrow
        lines whose escrow payment falls inside the period (wallet day None: outside the ledger).
        Also return pre-start lines requiring review, keyed by transaction id and dated by payment."""
        for model in ('omni.shopee.wallet.transaction', 'account.move', 'account.payment', 'omni.shopee.escrow'):
            self.env[model].flush_model()
        cr = self.env.cr
        if query_from:
            cr.execute("""
                SELECT t.id, t.amount, t.local_date, m.date
                  FROM omni_shopee_wallet_transaction t
                  JOIN account_payment p ON p.id = t.payment_id
                  JOIN account_move m ON m.id = p.move_id
                 WHERE t.store_id = %s AND t.state = 'matched' AND m.state = 'posted'
                   AND t.local_date <> m.date
                   AND (t.local_date >= %s OR m.date >= %s)
            """, [store.id, query_from, query_from])
        else:
            cr.execute("""
                SELECT t.id, t.amount, t.local_date, m.date
                  FROM omni_shopee_wallet_transaction t
                  JOIN account_payment p ON p.id = t.payment_id
                  JOIN account_move m ON m.id = p.move_id
                 WHERE t.store_id = %s AND t.state = 'matched' AND m.state = 'posted'
                   AND t.local_date <> m.date
            """, [store.id])
        pairs = cr.fetchall()
        payment_from = query_from or store._shopee_wallet_settings()['start_date']
        cr.execute(SQL("""
            SELECT t.id, t.amount, m.date,
                   %s
              FROM omni_shopee_wallet_transaction t
              JOIN omni_shopee_escrow e ON e.store_id = t.store_id AND e.order_sn = t.order_sn
              JOIN account_payment p ON p.id = e.payment_id
              JOIN account_move m ON m.id = p.move_id
             WHERE t.store_id = %s AND t.pre_start AND t.transaction_type IN %s
               AND e.state = 'posted' AND m.state = 'posted' AND m.date >= %s
        """, PRE_START_MATCH, store.id, ESCROW_TYPES, payment_from))
        review = {}
        for tx_id, amount, day, matched in cr.fetchall():
            if matched:
                pairs.append((tx_id, amount, None, day))
            else:
                review[tx_id] = day
        return pairs, review

    @staticmethod
    def _pair_contributes(start, day, wallet_day, payment_day):
        """Whether a pair adds to ``timing_amount`` on ``day``:
        ``[wallet_day <= day] != [start <= payment_day <= day]``."""
        return bool(wallet_day and wallet_day <= day) != bool(payment_day and start <= payment_day <= day)

    def _tx_action(self, name, domain):
        """A list of ledger transactions."""
        return {'type': 'ir.actions.act_window', 'name': name, 'res_model': 'omni.shopee.wallet.transaction',
                'view_mode': 'list,form', 'domain': domain}

    def action_open_timing(self):
        """Exactly the pairs whose contribution to this day's ``timing_amount`` is non-zero, including pre-start
        lines and payments before the start date."""
        self.ensure_one()
        start = self.store_id._shopee_wallet_settings()['start_date']
        ids = [tx_id for tx_id, _amount, wallet_day, payment_day in self._timing_pairs(self.store_id)
               if self._pair_contributes(start, self.date, wallet_day, payment_day)]
        return self._tx_action(self.env._('Wallet / payment day differences on %s', self.date), [('id', 'in', ids)])

    def action_open_unprocessed(self):
        """Transactions still to be processed up to this day."""
        self.ensure_one()
        self.check_access('read')
        _pairs, review = self._classify_timing_pairs(self.store_id)
        ids = [tx_id for tx_id, day in review.items() if day <= self.date]
        return self._tx_action(self.env._('Unprocessed transactions up to %s', self.date), [
            ('store_id', '=', self.store_id.id), '|', ('id', 'in', ids),
            '&', '&', ('pre_start', '=', False),
            ('state', 'in', ('new', 'to_review')), ('local_date', '<=', self.date)])

    def action_open_orphans(self):
        """Escrow payments up to this day whose order has no wallet line in the ledger."""
        self.ensure_one()
        self.check_access('read')
        start = self.store_id._shopee_wallet_settings()['start_date']
        escrow_model = self.env['omni.shopee.escrow']
        tx_model = self.env['omni.shopee.wallet.transaction']
        # Compose both searches so their ACLs and record rules apply to the anti-join.
        escrows = escrow_model._search([
            ('store_id', '=', self.store_id.id), ('state', '=', 'posted'),
            ('payment_id.date', '>=', start), ('payment_id.date', '<=', self.date)], order=escrow_model._order)
        wallet_lines = tx_model._search([
            ('store_id', '=', self.store_id.id), ('transaction_type', 'in', ESCROW_TYPES)])
        wallet_lines.add_where(SQL('%s = %s', wallet_lines.table.order_sn, escrows.table.order_sn))
        escrows.add_where(SQL('NOT EXISTS %s', wallet_lines.subselect(SQL('1'))))
        orphan_ids = [escrow_id for escrow_id, in self.env.execute_query(escrows.select())]
        return {'type': 'ir.actions.act_window', 'name': self.env._('Payments without wallet transaction'),
                'res_model': 'omni.shopee.escrow', 'view_mode': 'list,form', 'domain': [('id', 'in', orphan_ids)]}

    @staticmethod
    def _recompute_events(data, start, query_from):
        """Bucket timing pairs and orphan escrow payments by day."""
        wallet_events, journal_events = defaultdict(float), defaultdict(float)
        min_payment_day = query_from or start
        for _tx_id, amount, wallet_day, payment_day in data['pairs']:
            if wallet_day and (query_from is None or wallet_day >= query_from):
                wallet_events[wallet_day] += amount
            if payment_day and payment_day >= min_payment_day:
                journal_events[payment_day] += amount
        orphans, orphans_pending = Counter(), Counter()
        for payment_day, not_synced in data['orphans']:
            (orphans_pending if not_synced else orphans)[payment_day] += 1
        return wallet_events, journal_events, orphans, orphans_pending

    @api.model
    def _recompute(self, store, date_from, date_to):  # pylint: disable=too-many-locals
        """(Re)write every check from ``date_from`` to ``date_to``; running sums start at the start date."""
        state = store._shopee_wallet_state()  # company check first
        start = store._shopee_wallet_settings()['start_date']
        if not state.opening_set or not start or date_from > date_to:
            return self.browse()
        date_from = max(date_from, start)
        if date_from > date_to:
            return self.browse()
        # sudo: checks are computed data nobody writes by hand; the store and its company were checked above.
        checks_model = self.sudo()
        prev_check = checks_model.search([
            ('store_id', '=', store.id), ('date', '=', date_from - timedelta(days=1)),
        ], limit=1) if date_from > start else checks_model.browse()
        query_from = date_from if prev_check else None
        data = self._collect(store, state, date_to, query_from=query_from)
        currency = store._shopee_wallet_currency()
        wallet_events, journal_events, orphans, orphans_pending = self._recompute_events(data, start, query_from)
        existing = {check.date: check for check in checks_model.search([
            ('store_id', '=', store.id), ('date', '>=', date_from), ('date', '<=', date_to)])}
        opening = state.opening_balance
        opening_gap = prev_check.opening_gap if prev_check else (data['journal_before'] - opening)
        # A failed or broken sync can leave the watermark day and any later days only partly synchronized.
        pending_from = (
            store._shopee_local_date(state.last_create_time or EPOCH)
            if (state.break_tx_ref or state.sync_incomplete) else None
        )
        wallet_balance, journal_sum, timing, waiting_sum, orphan_sum, day = (
            (prev_check.wallet_balance, prev_check.journal_movement, prev_check.timing_amount,
             prev_check.unprocessed_count, prev_check.orphan_payment_count, date_from)
            if prev_check else (opening, 0.0, 0.0, 0, 0, start)
        )
        now = fields.Datetime.now()
        checks = self.browse()
        while day <= date_to:
            wallet_balance = data['wallet_close'].get(day, wallet_balance)
            journal_sum += data['journal'].get(day, 0.0)
            timing += wallet_events.get(day, 0.0) - journal_events.get(day, 0.0)
            waiting_sum += data['unprocessed'].get(day, 0) + orphans_pending.get(day, 0)
            orphan_sum += orphans.get(day, 0)
            if day >= date_from:
                difference = (wallet_balance - opening) - journal_sum
                residual = difference - timing
                is_pending = waiting_sum or (pending_from is not None and day >= pending_from)
                vals = {
                    'currency_id': currency.id,
                    'wallet_balance': wallet_balance,
                    'wallet_movement': wallet_balance - opening,
                    'journal_movement': journal_sum,
                    'timing_amount': timing,
                    'difference': difference,
                    'residual': residual,
                    'unprocessed_count': waiting_sum,
                    'orphan_payment_count': orphan_sum,
                    'opening_gap': opening_gap,
                    # Pending first, whatever the difference; then ok / mismatch.
                    'status': 'pending' if is_pending else ('ok' if currency.is_zero(residual) else 'mismatch'),
                    'computed_at': now,
                }
                check = existing.get(day)
                if check:
                    check.write(vals)
                else:
                    check = checks_model.create({'store_id': store.id, 'date': day, **vals})
                checks |= check
            day += timedelta(days=1)
        return checks
