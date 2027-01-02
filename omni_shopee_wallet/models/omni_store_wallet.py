# License OPL-1 (https://www.odoo.com/documentation/user/14.0/legal/licenses/licenses.html#odoo-apps).
# pylint: disable=consider-merging-classes-inherited
# pylint: disable=abstract-method,no-member,protected-access
"""Wallet accounting settings of a store, read without granting access to store operations."""

from datetime import datetime, timedelta, timezone

import psycopg2
import pytz

from odoo import api, fields, models
from odoo.exceptions import AccessError, ConcurrencyError, UserError, ValidationError
from odoo.fields import Domain

from ..const import OVERLAP_SECONDS, WALLET_CURRENCY
from ..wallet_normalizer import sequence_key


_OFFLINE_TRANSITION = object()  # RPC context cannot supply this identity.


def _same_calendar(old, new):
    """Compare full timezone rules, including DST, rather than today's offset."""
    if old == new:
        return True
    if not old or not new:
        return False
    with pytz.open_resource(old) as before, pytz.open_resource(new) as after:
        return before.read() == after.read()


class OmniStoreWallet(models.Model):
    """Shopee wallet reconciliation settings on ``omni.store``."""

    _inherit = 'omni.store'

    shopee_wallet_sync_enabled = fields.Boolean(string='Sync Shopee Wallet')
    shopee_wallet_start_date = fields.Date(string='Reconcile Wallet From')
    shopee_wallet_wait_days = fields.Integer(string='Days to Wait for Escrow / Credit Note', default=2)
    shopee_wallet_bank_journal_id = fields.Many2one(
        'account.journal', string='Bank Journal Receiving Withdrawals', domain=[('type', '=', 'bank')])
    shopee_wallet_suspense_account_id = fields.Many2one('account.account', string='Wallet Suspense Account')
    shopee_wallet_withdrawal_fee_enabled = fields.Boolean(string='Book Withdrawal Fee')
    shopee_wallet_withdrawal_fee_account_id = fields.Many2one('account.account', string='Withdrawal Fee Account')
    shopee_wallet_account_ids = fields.One2many(
        'omni.shopee.wallet.account.map', 'store_id', string='Accounts per Wallet Transaction Type')

    def _shopee_wallet_currency(self):
        """The wallet of a Vietnamese shop is in VND; not a setting: another currency would mis-book the amounts."""
        return self.env.ref(WALLET_CURRENCY)

    @api.private
    def _shopee_wallet_settings(self):
        """Read the wallet configuration without granting access to store operations or secrets."""
        self.ensure_one()
        # Accountants cannot read stores: only company_id is read before the company check.
        store = self.sudo().with_context(prefetch_fields=False)
        company = store.company_id
        if company not in self.env.companies:
            raise AccessError(self.env._('The store does not belong to an allowed company.'))
        return {
            'company': company.with_env(self.env),
            'sync_enabled': store.shopee_wallet_sync_enabled,
            'start_date': store.shopee_wallet_start_date,
            'order_cutoff': store.orders_cut_off_datetime,
            'wait_days': store.shopee_wallet_wait_days,
            'bank_journal': store.shopee_wallet_bank_journal_id.with_env(self.env),
            'suspense_account': store.shopee_wallet_suspense_account_id.with_env(self.env),
            'withdrawal_fee_enabled': store.shopee_wallet_withdrawal_fee_enabled,
            'withdrawal_fee_account': store.shopee_wallet_withdrawal_fee_account_id.with_env(self.env),
            'type_accounts': store.shopee_wallet_account_ids.with_env(self.env),
            'transfer_account': company.transfer_account_id.with_env(self.env),
        }

    def _shopee_wallet_state(self):
        self.ensure_one()
        self._shopee_wallet_settings()
        # The cursor row is internal state: users never write it, so it is created and found after the company check.
        state_model = self.env['omni.shopee.wallet.sync.state'].sudo()
        domain = [('store_id', '=', self.id)]
        state = state_model.search(domain, limit=1)
        if not state:
            try:
                with self.env.cr.savepoint():
                    state = state_model.create({'store_id': self.id})
            except psycopg2.errors.UniqueViolation as ex:
                if ex.diag.constraint_name != f'{state_model._table}_store_unique':
                    raise
                state = state_model.search(domain, limit=1)
                if not state:
                    # Under REPEATABLE READ the winner may only be visible in a new transaction.
                    raise ConcurrencyError('Wallet sync state was created concurrently') from ex
        return state.with_env(self.env)

    def _shopee_wallet_start_utc(self):
        """Naive UTC of 00:00 of the start date in the shop timezone: the opening cut."""
        self.ensure_one()
        settings = self._shopee_wallet_settings()
        start = self._shopee_day_start_utc(settings['start_date'])
        return max(start, settings['order_cutoff'] or start)

    @api.constrains('orders_cut_off_datetime', 'shop_tz', 'shopee_wallet_start_date', 'channel')
    def _check_shopee_wallet_cutover_start(self):
        self._shopee_check_cutover_start('shopee_wallet_start_date')

    def _shopee_wallet_type_account(self, transaction_type):
        self.ensure_one()
        line = self._shopee_wallet_settings()['type_accounts'].filtered(
            lambda mapping: mapping.transaction_type == transaction_type)[:1]
        return line.account_id or self._shopee_payment_settings()['fee_clearing_account']

    def _shopee_wallet_tx_vals(self, item, pre_start=False, chain_note=False):
        """Ledger values of one normalized wallet item."""
        self.ensure_one()
        created = datetime.fromtimestamp(item['create_time'], tz=timezone.utc).replace(tzinfo=None)
        vals = {
            'store_id': self.id,
            'transaction_id': str(item['transaction_id']),
            'sequence_key': sequence_key(item['transaction_id']),
            'create_time': created,
            'local_date': self._shopee_local_date(created),
            'transaction_type': item['transaction_type'],
            'status': item['status'],
            'currency_id': self._shopee_wallet_currency().id,
            'amount': item['amount'],
            'current_balance': item['current_balance'],
            'order_sn': item['order_sn'] or False,
            'withdrawal_id': item['withdrawal_id'] or False,
            'reason': item['reason'] or False,
            'description': item['description'] or False,
            'transaction_fee': item['transaction_fee'],
            'raw_data': item['raw_data'],
            'pre_start': pre_start,
            'chain_ok': not pre_start,
            'chain_break_note': chain_note or False,
        }
        if pre_start:
            vals.update(state='skipped', skip_reason='pre_start')
        return vals

    @api.onchange('shopee_wallet_sync_enabled')
    def _onchange_shopee_wallet_sync_enabled(self):
        if self.shopee_wallet_sync_enabled and not self.shopee_wallet_start_date:
            self.shopee_wallet_start_date = self.shopee_escrow_start_date

    def _shopee_wallet_journal_problems(self, journal):
        """Default account and payment method lines of the wallet journal: every payment the wallet posts goes
        through an incoming or an outgoing line that uses the default account."""
        self.ensure_one()
        problems = []
        default = journal.default_account_id
        if journal and not default:
            problems.append(self.env._('Journal "%s" has no default account.', journal.display_name))
        if journal and default:
            lines = journal.inbound_payment_method_line_ids | journal.outbound_payment_method_line_ids
            wrong = lines.filtered(lambda line: line.payment_account_id != default)
            if wrong:
                problems.append(self.env._(
                    'Payment methods %(lines)s of journal "%(journal)s" must use the journal default account '
                    '%(account)s (journal settings, incoming/outgoing payments tabs).',
                    lines=', '.join(wrong.mapped('name')), journal=journal.display_name,
                    account=default.display_name))
        for kind, method_lines in (('incoming', journal.inbound_payment_method_line_ids),
                                   ('outgoing', journal.outbound_payment_method_line_ids)):
            if journal and not method_lines:
                problems.append(self.env._(
                    'Journal "%(journal)s" has no %(kind)s payment method line (journal settings, '
                    'incoming/outgoing payments tabs): payments cannot be posted.',
                    journal=journal.display_name, kind=kind))
        return problems

    def _shopee_wallet_config_missing(self):
        """Preflight, re-run before every booking: editing the journal's payment method lines bypasses the
        constraint, which lives on this model."""
        self.ensure_one()
        problems = []
        missing = self._shopee_payment_config_missing()
        if missing:
            problems.append(self.env._('Missing payment configuration: %s', ', '.join(missing)))
        settings = self._shopee_wallet_settings()
        company = settings['company']
        journal = self._shopee_payment_settings()['wallet_journal']
        problems += self._shopee_wallet_journal_problems(journal)
        currency = self._shopee_wallet_currency()
        if journal and (journal.currency_id or company.currency_id) != currency:
            problems.append(self.env._(
                'Currency of journal "%(journal)s" (%(jc)s) must be the Shopee wallet currency (%(wc)s).',
                journal=journal.display_name, jc=(journal.currency_id or company.currency_id).name,
                wc=currency.name))
        if not settings['transfer_account']:
            problems.append(self.env._('The company has no Liquidity Transfer account (accounting settings).'))
        if not settings['suspense_account']:
            problems.append(self.env._('Choose the wallet suspense account.'))
        if settings['withdrawal_fee_enabled'] and not settings['withdrawal_fee_account']:
            problems.append(self.env._('Withdrawal fee booking is on but no withdrawal fee account is chosen.'))
        bank = settings['bank_journal']
        if bank and company and bank.company_id != company:
            problems.append(self.env._(
                'The bank journal receiving withdrawals must belong to company %s.', company.name))
        accounts = (settings['suspense_account'] | settings['withdrawal_fee_account']
                    | settings['type_accounts'].account_id)
        for account in accounts:
            if company and company not in account.company_ids:
                problems.append(self.env._(
                    'Account %(acc)s does not belong to company %(co)s.', acc=account.display_name, co=company.name))
        return problems

    def _shopee_wallet_legacy_payment_count(self):
        """Posted payments of the wallet journal from the start date whose liquidity line is not on the journal's
        default account (payments booked before the wallet used one account)."""
        self.ensure_one()
        journal = self._shopee_payment_settings()['wallet_journal']
        for model in ('account.payment', 'account.move', 'account.move.line'):
            self.env[model].flush_model()
        self.env.cr.execute("""
            SELECT count(*)
              FROM account_payment p
              JOIN account_move m ON m.id = p.move_id
             WHERE p.journal_id = %s AND m.state = 'posted' AND m.date >= %s
               AND NOT EXISTS (SELECT 1 FROM account_move_line l WHERE l.move_id = m.id AND l.account_id = %s)
        """, [journal.id, self._shopee_wallet_settings()['start_date'], journal.default_account_id.id])
        return self.env.cr.fetchone()[0]

    def _shopee_wallet_enable_errors(self):
        """Everything required before the wallet sync may be switched on."""
        self.ensure_one()
        problems = self._shopee_wallet_config_missing()
        start = self._shopee_wallet_settings()['start_date']
        payment_settings = self._shopee_payment_settings()
        escrow_start = payment_settings['escrow_start_date']
        if not start:
            problems.append(self.env._('Choose the wallet reconciliation start date.'))
        elif escrow_start and start < escrow_start:
            problems.append(self.env._(
                'The wallet reconciliation start date cannot be earlier than the escrow sync start date (%s).',
                escrow_start))
        journal = payment_settings['wallet_journal']
        if start and journal.default_account_id:
            legacy = self._shopee_wallet_legacy_payment_count()
            if legacy:
                problems.append(self.env._(
                    '%(count)s payments of the wallet journal since %(start)s go through an account different from '
                    'the default account (earlier configuration): choose a start date after the configuration '
                    'change, or set the wallet journal\'s incoming and outgoing payment accounts to its default '
                    'account, then cancel and repost those payments.', count=legacy, start=start))
        return problems

    @api.constrains('company_id', 'shopee_wallet_sync_enabled', 'shopee_wallet_journal_id')
    def _check_shopee_wallet_liquidity_account(self):
        # sudo: a store hidden by record rules can still post to the same company account.
        stores = self.sudo().with_context(active_test=False)
        conflicts = []
        for store in stores.filtered('shopee_wallet_sync_enabled'):
            account = store.shopee_wallet_journal_id.default_account_id
            if account:
                conflicts.append([
                    ('id', '!=', store.id), ('company_id', '=', store.company_id.id),
                    ('shopee_wallet_journal_id.default_account_id', '=', account.id),
                ])
        if conflicts and stores.search_count(Domain('shopee_wallet_sync_enabled', '=', True)
                                             & Domain.OR(conflicts), limit=1):
            raise ValidationError(self.env._(
                'Each wallet-synced store in a company must have a dedicated liquidity account.'))

    @api.constrains(
        'shopee_wallet_sync_enabled', 'shopee_wallet_start_date', 'shopee_wallet_suspense_account_id',
        'shopee_wallet_withdrawal_fee_enabled', 'shopee_wallet_withdrawal_fee_account_id',
        'shopee_wallet_bank_journal_id', 'shopee_wallet_journal_id', 'shopee_escrow_start_date',
    )
    def _check_shopee_wallet_config(self):
        for store in self.filtered('shopee_wallet_sync_enabled'):
            problems = store._shopee_wallet_enable_errors()
            if problems:
                raise ValidationError(self.env._(
                    'Cannot enable the Shopee wallet sync:\n- %s', '\n- '.join(problems)))

    def _shopee_wallet_has_ledger(self):
        """Whether the stores already hold an opening balance, a sync cursor or a wallet transaction."""
        if not self.ids:
            return False
        stores = [('store_id', 'in', self.ids)]
        # sudo: the manager may lack access to these stores’ sync checkpoints.
        states = self.env['omni.shopee.wallet.sync.state'].sudo()
        # sudo: check only for existing rows in the same stores, without exposing ledger details.
        transactions = self.env['omni.shopee.wallet.transaction'].sudo()
        return bool(
            states.search_count(stores + [
                '|', '|', '|',
                ('opening_set', '=', True), ('last_create_time', '!=', False),
                ('sync_resume_time', '!=', False), ('sync_pass_from', '!=', False),
            ], limit=1)
            or transactions.search_count(stores, limit=1))

    @api.private
    def _shopee_wallet_transition(self, new_tz, checkpoint):
        """Offline, accountant-approved change for a posted store. See docs/MAINTENANCE.md."""
        self.ensure_one()
        if not self.env.su:
            raise ValueError('Offline maintenance requires a superuser environment')
        if new_tz not in pytz.all_timezones_set:
            raise ValueError('Choose a valid store timezone')
        state = self._shopee_wallet_state()
        if self.shopee_wallet_sync_enabled or not state._lock():
            raise ValueError('Disable wallet sync and drain running jobs before maintenance')
        if not checkpoint or state.last_create_time != checkpoint:
            raise ValueError('The approved wallet checkpoint does not match the cursor')
        if not state.opening_set or state.sync_incomplete or state.break_count or state.break_tx_ref:
            raise ValueError('Pause sync at a complete and reconciled wallet checkpoint')
        boundary = checkpoint - timedelta(seconds=OVERLAP_SECONDS)
        cut = self._shopee_wallet_start_utc()
        old_tz = self.shop_tz
        if boundary <= cut or self._shopee_local_date(boundary) != fields.Date.context_today(
                self.with_context(tz=new_tz), boundary):
            raise ValueError('Choose a later checkpoint with a common boundary day')
        # No existing row in the replay window may move to another date. Older dates remain stored.
        rows = self.env['omni.shopee.wallet.transaction'].search([
            ('store_id', '=', self.id), ('create_time', '>=', boundary)])
        with self.env.cr.savepoint():
            self.with_context(wallet_transition=_OFFLINE_TRANSITION).write({'shop_tz': new_tz})
            if self._shopee_wallet_start_utc() != cut or any(
                    row.create_time > checkpoint or self._shopee_local_date(row.create_time) != row.local_date
                    for row in rows):
                raise ValueError('Calendar change would move the opening or a stored wallet day')
            # Invalidate a concurrent pre-cutover snapshot.
            state.write({
                'last_create_time': checkpoint, 'sync_resume_time': False, 'sync_resume_date': False,
                'sync_pass_from': False, 'sync_replaying': False, 'sync_confirm_until': False,
            })
            state.message_post(body=self.env._(
                'Wallet calendar %(old)s to %(new)s from %(start)s UTC, checkpoint %(cursor)s UTC.',
                old=old_tz, new=new_tz, start=boundary, cursor=checkpoint))

    def write(self, vals):
        start_error = self.env._('Reset the wallet opening balance before changing the reconciliation start date.')
        if 'shopee_wallet_start_date' in vals:
            new_start = fields.Date.to_date(vals['shopee_wallet_start_date'])
            changed = self.filtered(lambda store: store.shopee_wallet_start_date != new_start)
            if changed._shopee_wallet_has_ledger():
                raise UserError(start_error)
        # The opening cut depends on the order cut-off and the shop timezone; the ledger calendar depends on shop_tz.
        tz_before = {store.id: store.shop_tz for store in self} if 'shop_tz' in vals else {}
        cut_fields = {'orders_cut_off_datetime', 'shop_tz'}.intersection(vals)
        start_before = (
            {store.id: store._shopee_wallet_start_utc() for store in self.filtered('shopee_wallet_start_date')}
            if cut_fields else {}
        )
        result = super().write(vals)
        if 'shopee_wallet_sync_enabled' in vals and not vals.get('shopee_wallet_sync_enabled'):
            for store in self:
                state = store._shopee_wallet_state()
                # Lock first: a pass can commit its resume point after an unlocked read.
                if not state._lock():
                    raise UserError(self.env._('The wallet synchronization state is busy; try again later.'))
                if (state.sync_resume_time or state.sync_resume_date or state.sync_pass_from
                        or state.sync_replaying or state.sync_confirm_until):
                    # sudo: resume is technical cursor state; disabling sync must drop an unfinished read.
                    state.sudo().write({
                        'sync_resume_time': False, 'sync_resume_date': False,
                        'sync_pass_from': False, 'sync_replaying': False, 'sync_confirm_until': False,
                    })
        if tz_before and not (self.env.su and self.env.context.get('wallet_transition') is _OFFLINE_TRANSITION):
            tz_changed = self.filtered(lambda store: not _same_calendar(tz_before[store.id], store.shop_tz))
            if tz_changed._shopee_wallet_has_ledger():
                raise UserError(self.env._(
                    'Reset the wallet opening balance before changing the store timezone.'))
        if start_before:
            moved = self.filtered(
                lambda store: store.id in start_before and store.shopee_wallet_start_date
                and store._shopee_wallet_start_utc() != start_before[store.id])
            if moved._shopee_wallet_has_ledger():
                raise UserError(start_error)
        return result
