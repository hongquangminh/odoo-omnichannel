# License OPL-1 or later (https://www.odoo.com/documentation/user/14.0/legal/licenses/licenses.html#odoo-apps).
# pylint: disable=consider-merging-classes-inherited
# pylint: disable=abstract-method,no-member,protected-access,import-error,no-name-in-module
"""Escrow foundation ported from XEDAP P/ at 7c945c2."""
from datetime import datetime, timedelta, timezone

import logging
import time

import psycopg2
import pytz

from odoo import api, fields, models
from odoo.exceptions import AccessError, ValidationError

from odoo.addons.omni_shopee.exceptions import ShopeeAPIError, ShopeeResponseFormatError, raise_transient_error
from odoo.addons.omni_shopee import const as shopee_const
from odoo.addons.omni_shopee import ship_cutoff

from ..escrow_normalizer import normalize_escrow
from ..const import DISCOVERY_MIN_SLICE_SECONDS, DISCOVERY_OVERLAP_SECONDS, FEE_TYPES, RETURN_CREDIT_NOTE_BACKLOG_DAYS
from .sale_order import BUSINESS_ERRORS


_logger = logging.getLogger(__name__)

REOPEN_BUSY_ERRORS = BUSINESS_ERRORS + (
    psycopg2.errors.LockNotAvailable, psycopg2.errors.SerializationFailure, psycopg2.errors.DeadlockDetected,
)


class EscrowListingIncomplete(Exception):
    """Shopee still reports more pages in the smallest discovery window."""


FEE_ACCOUNT_FIELDS = (
    'shopee_fee_clearing_account_id', 'shopee_fee_account_commission_id', 'shopee_fee_account_service_id',
    'shopee_fee_account_transaction_id', 'shopee_fee_account_ams_id', 'shopee_fee_account_shipping_id',
    'shopee_fee_account_return_shipping_id', 'shopee_fee_account_other_id', 'shopee_adjustment_account_id',
)


class OmniStorePayment(models.Model):
    """Accounting settings separated from marketplace credentials and operations."""

    _inherit = 'omni.store'
    shopee_escrow_sync_enabled = fields.Boolean(string='Sync Escrow')
    shopee_escrow_start_date = fields.Date(string='Sync Escrow From')
    shopee_escrow_sync_state_ids = fields.One2many('omni.shopee.escrow.sync.state', 'store_id')
    shopee_wallet_journal_id = fields.Many2one('account.journal',
                                               domain=[('type', '=', 'bank')])

    shopee_vendor_partner_id = fields.Many2one('res.partner', string='Shopee Partner (Vendor)')
    shopee_fee_clearing_account_id = fields.Many2one('account.account', string='Shopee Provisional Payable Account')
    shopee_fee_account_commission_id = fields.Many2one('account.account', string='Fixed Fee Account')
    shopee_fee_account_service_id = fields.Many2one('account.account', string='Service Fee Account')
    shopee_fee_account_transaction_id = fields.Many2one('account.account', string='Transaction Fee Account')
    shopee_fee_account_ams_id = fields.Many2one('account.account', string='AMS Fee Account')
    shopee_fee_account_shipping_id = fields.Many2one('account.account', string='Shipping Fee Account')
    shopee_fee_account_return_shipping_id = fields.Many2one('account.account', string='Return Shipping Fee Account')
    shopee_fee_account_other_id = fields.Many2one('account.account', string='Other Fees Account')
    shopee_adjustment_account_id = fields.Many2one('account.account')
    shopee_payment_tolerance = fields.Float(string='Allowed Difference', default=1.0)
    shopee_escrow_wait_days = fields.Integer(string='Days to Wait for Invoice / Credit Note', default=7)
    shopee_auto_credit_note = fields.Boolean(string='Automatically Create Return Credit Notes', default=True)
    shopee_return_allowance_account_id = fields.Many2one(
        'account.account', string='Sales Allowance Account (Customer Keeps Goods)',
        domain=[('account_type', 'in', ('income', 'income_other'))],
        help=('Income line on a return credit note with no goods returned (refund only, or Shopee cancelled / has '
              "not collected the return), e.g. 5213. Leave empty to keep the product's income account."))

    shopee_return_goods_account_id = fields.Many2one(
        'account.account', string='Sales Returns Account',
        domain=[('account_type', 'in', ('income', 'income_other'))],
        help=('Income line on a return credit note with goods received back into stock, e.g. 5212. Different from '
              "the sales allowance account. Leave empty to keep the product's income account."))

    def _shopee_wallet_method_lines(self):
        journal = self.shopee_wallet_journal_id
        return journal.inbound_payment_method_line_ids | journal.outbound_payment_method_line_ids

    @api.constrains('shopee_wallet_journal_id', 'shopee_vendor_partner_id', 'company_id',
                    'shopee_return_allowance_account_id', 'shopee_return_goods_account_id', *FEE_ACCOUNT_FIELDS)
    def _check_shopee_payment_config(self):
        for integration in self:
            company = integration.company_id
            journal = integration.shopee_wallet_journal_id
            if journal:
                lines = integration._shopee_wallet_method_lines()
                if not lines or lines.filtered(lambda line: not line.payment_account_id):
                    raise ValidationError(self.env._(
                        'Journal "%s": all inbound/outbound payment methods must have an outstanding account, '
                        'otherwise payments will not generate fee entries.', journal.display_name))
                if company and journal.company_id != company:
                    raise ValidationError(self.env._(
                        'The Shopee wallet journal must belong to company %s.', company.name))
            for field in FEE_ACCOUNT_FIELDS:
                account = integration[field]
                if account and company and company not in account.company_ids:
                    raise ValidationError(self.env._(
                        'Account %(acc)s does not belong to company %(co)s.',
                        acc=account.display_name, co=company.name))
            partner = integration.shopee_vendor_partner_id
            if partner.company_id and company and partner.company_id != company:
                raise ValidationError(self.env._(
                    'The Shopee partner must be shared or belong to company %s.', company.name))
            for field in ('shopee_return_allowance_account_id', 'shopee_return_goods_account_id'):
                account = integration[field]
                if account and (account.account_type not in ('income', 'income_other')
                                or (company and company not in account.company_ids)):
                    raise ValidationError(self.env._(
                        '%(label)s %(acc)s must be an income account of company %(co)s.',
                        label=integration._fields[field].string, acc=account.display_name, co=company.name))
            allowance = integration.shopee_return_allowance_account_id
            if allowance and allowance == integration.shopee_return_goods_account_id:
                raise ValidationError(self.env._(
                    'The sales allowance and sales returns accounts must be different (%s).', allowance.display_name))

    def _shopee_escrow_sync_state(self):
        self.ensure_one()
        self._shopee_payment_settings()
        # sudo: discovery cursor is internal state; company was checked above, users never write it.
        state_model = self.env['omni.shopee.escrow.sync.state'].sudo()
        state = state_model.search([('store_id', '=', self.id)], limit=1)
        if not state:
            try:
                with self.env.cr.savepoint():
                    state = state_model.create({'store_id': self.id})
            except psycopg2.errors.UniqueViolation:
                raise_transient_error(
                    self.env, self.env._('The escrow sync state is being created in another transaction.'), seconds=30)
        return state

    @api.private
    def _shopee_payment_settings(self):
        """Read accounting configuration without granting access to store operations or secrets."""
        self.ensure_one()
        # Accountants cannot read stores: only company_id may be read before the company check.
        company = self.sudo().with_context(prefetch_fields=False).company_id
        if company not in self.env.companies:
            raise AccessError(self.env._('The store does not belong to an allowed company.'))
        # Read only accounting configuration after the company check; never return an elevated recordset.
        store = self.sudo().with_context(prefetch_fields=False)
        return {
            'escrow_sync_enabled': store.shopee_escrow_sync_enabled,
            'escrow_start_date': store.shopee_escrow_start_date,
            'wallet_journal': store.shopee_wallet_journal_id.with_env(self.env),
            'vendor_partner': store.shopee_vendor_partner_id.with_env(self.env),
            'fee_clearing_account': store.shopee_fee_clearing_account_id.with_env(self.env),
            'fee_accounts': {
                fee_type: store[f'shopee_fee_account_{fee_type}_id'].with_env(self.env)
                for fee_type, _label in FEE_TYPES if fee_type != 'adjustment'
            },
            'adjustment_account': store.shopee_adjustment_account_id.with_env(self.env),
            'payment_tolerance': store.shopee_payment_tolerance,
            'escrow_wait_days': store.shopee_escrow_wait_days,
            'auto_credit_note': store.shopee_auto_credit_note,
            'return_allowance_account': store.shopee_return_allowance_account_id.with_env(self.env),
            'return_goods_account': store.shopee_return_goods_account_id.with_env(self.env),
            'shop_tz': store.shop_tz,
        }

    def _shopee_fee_account(self, fee_type):
        """Resolve a configured fee account, falling back to the clearing account."""
        settings = self._shopee_payment_settings()
        if fee_type == 'adjustment':
            return settings['adjustment_account']
        return settings['fee_accounts'][fee_type] or settings['fee_clearing_account']

    def _shopee_local_date(self, dt_utc):
        """Calendar day in the shop timezone, independent of the accountant's timezone."""
        settings = self._shopee_payment_settings()
        return fields.Date.context_today(self.with_context(tz=settings['shop_tz']), dt_utc)

    def _shopee_day_start_utc(self, day):
        """Convert the shop's local midnight to naive UTC."""
        settings = self._shopee_payment_settings()
        local = pytz.timezone(settings['shop_tz']).localize(datetime.combine(day, datetime.min.time()))
        return local.astimezone(pytz.utc).replace(tzinfo=None)

    def _shopee_payment_config_missing(self):
        """List missing mandatory accounting settings without reading the store directly."""
        settings = self._shopee_payment_settings()
        required = {
            'escrow_start_date': self.env._('Start Date'),
            'wallet_journal': self.env._('Shopee Wallet Journal'),
            'vendor_partner': self.env._('Shopee Partner'),
            'fee_clearing_account': self.env._('Shopee Provisional Payable Account'),
            'adjustment_account': self.env._('Shopee Adjustment Account'),
        }
        return [label for key, label in required.items() if not settings[key]]

    @api.constrains('orders_cut_off_datetime', 'shop_tz', 'shopee_escrow_start_date', 'channel')
    def _check_shopee_escrow_cutover_start(self):
        self._shopee_check_cutover_start('shopee_escrow_start_date')

    def _shopee_escrow_cutover_reasons(self, order_sns):
        """Batch-classify releases whose sales orders have not yet been mapped locally."""
        if self.channel != 'shopee' or not self.orders_cut_off_datetime or not order_sns:
            return {}
        rows = self._shopee_lookup_skipped_rows(order_sns)
        legacy = {sn for sn, row in rows.items() if row.state == 'cutover_legacy'}
        mapping = self.env['omni.external.mapping'].search([
            ('store_id', '=', self.id), ('res_model', '=', 'sale.order'), ('code', 'in', order_sns),
        ])
        existing_ids = set(self.env['sale.order'].browse(mapping.mapped('res_id')).exists().ids)
        mapped = {entry.code for entry in mapping if entry.res_id in existing_ids}
        unresolved = sorted(set(order_sns) - legacy - mapped)
        details = self.adapter._fetch_order_details(unresolved) if unresolved else []
        by_sn = {detail['order_sn']: detail for detail in details}
        return {sn: self._shopee_cutover_gate(by_sn.get(sn, {}), sn, rows=rows, allow_manual=False)
                for sn in sorted(legacy.union(unresolved))}

    def _shopee_allow_escrow_sync(self, order_sn):
        try:
            reason = self._shopee_escrow_cutover_reasons([order_sn]).get(order_sn)
        except ShopeeAPIError as ex:
            self._omni_reraise_if_transient(ex)
            raise
        except ShopeeResponseFormatError:
            reason = 'unknown_create_time'
        if reason == 'unknown_create_time':
            raise_transient_error(
                self.env, self.env._('The creation time of Shopee order %s could not be verified.', order_sn),
                seconds=300)
        return not reason

    def _shopee_sync_escrow(self, order_sn, release_time=None):
        """Job: refresh one escrow from Shopee and try to settle it (spec §4.4)."""
        self.ensure_one()
        self = self.with_company(self.company_id)  # pylint: disable=self-cls-assignment
        if not self._shopee_allow_escrow_sync(order_sn):
            return None
        escrow_model = self.env['omni.shopee.escrow']
        escrow = escrow_model.search([('store_id', '=', self.id), ('order_sn', '=', order_sn)], limit=1)
        if escrow and escrow.state == 'skipped' and escrow.skip_reason == 'manual':
            escrow._return_orders().with_env(self.env)._shopee_credit_note_safely()
            return escrow
        if escrow and escrow.state == 'posted' and not escrow._uncredited_return_orders():
            escrow._check_post_release_return()
            return escrow
        try:
            detail = self.adapter.get_escrow_detail_full(order_sn)
        except ShopeeAPIError as ex:
            self._omni_reraise_if_transient(ex)
            # A discovered release already has a durable job. Surface the failure there.
            if release_time:
                raise ShopeeResponseFormatError('get_escrow_detail', 'released_escrow') from None
            _logger.info('Shopee escrow unavailable [%s]', ex.base_code)
            return None
        if not isinstance(detail, dict) or detail.get('order_sn') != str(order_sn):
            raise ShopeeResponseFormatError('get_escrow_detail', 'order_sn')
        if escrow:
            # The API call may outlast a backlog settlement; re-read under its posting lock.
            escrow._lock_row()
        if escrow and escrow.state == 'posted':
            normalize_escrow(detail)
            escrow._refresh_refund_evidence(detail)
            escrow._uncredited_return_orders().with_env(self.env)._shopee_credit_note_safely()
            escrow._check_post_release_return()
            return escrow
        # Roll back partial changes even if an inline caller catches the validation error.
        with self.env.cr.savepoint():
            order = self.env['sale.order']._omni_from_external(self, order_sn, raise_error=False)
            if not escrow:
                try:
                    with self.env.cr.savepoint():
                        escrow = escrow_model.create({
                            'store_id': self.id, 'order_sn': order_sn, 'order_id': order.id})
                except psycopg2.errors.UniqueViolation:
                    raise_transient_error(
                        self.env, self.env._('Escrow %s is being created in another transaction.', order_sn),
                        seconds=30,
                    )
            elif order and not escrow.order_id:
                escrow.order_id = order
            if not escrow.currency_id:
                escrow.currency_id = self._shopee_order_currency(order_sn)
            escrow._apply_escrow_detail(detail, release_time=release_time)
        escrow._sync_state_after_apply()
        escrow._try_post()
        # The escrow is where a refund shows up (Shopee's return status does not move): credit notes of its
        # returns are created now; each posting re-evaluates the escrow (trigger e). After _try_post, so a
        # refund taken back after the release meets an escrow already settled for what was paid (§5.3).
        escrow._return_orders().with_env(self.env)._shopee_credit_note_safely()
        return escrow

    def _shopee_order_currency(self, order_sn):
        """Shopee currency of the order, from Shopee itself (spec U1); empty when unknown."""
        try:
            detail = self.adapter.get_order_detail(order_sn) or {}
        except ShopeeAPIError as ex:
            self._omni_reraise_if_transient(ex)
            _logger.info('Shopee currency unavailable [%s]', ex.base_code)
            return self.env['res.currency']
        code = (detail.get('currency') or '').strip()
        return self.env['res.currency'].search([('name', '=', code)], limit=1) if code else self.env['res.currency']

    @api.model
    def _cron_shopee_escrow(self):
        """Discover releases and recover accounting work independently for each active shop."""
        if not self._omni_cron_user_is_safe('omni_shopee_payment.ir_cron_shopee_escrow'):
            return False
        stores = self.search([('channel', '=', 'shopee'), ('state', '=', 'active'),
                              ('shopee_escrow_sync_enabled', '=', True)])
        for idx, store in enumerate(stores, 1):
            store = store.with_company(store.company_id)
            missing = store._shopee_payment_config_missing()
            if missing:
                _logger.warning('Shopee store %s: escrow sync skipped, missing %s', store.id, missing)
                continue
            for stage in ('_shopee_escrow_discovery', '_shopee_escrow_reopen_no_order', '_shopee_escrow_backlog',
                          '_shopee_return_credit_note_backlog', '_shopee_post_release_recheck'):
                try:
                    with self.env.cr.savepoint():
                        getattr(store, stage)()
                except Exception as ex:  # pylint: disable=broad-exception-caught
                    # The next cron retries this stage; preserve other shops' queued work.
                    _logger.warning('Shopee store %s: escrow stage %s failed [%s]', store.id, stage, type(ex).__name__)
            if not self._omni_cron_commit_progress(1, remaining=len(stores) - idx):
                break
        return None

    def _shopee_escrow_list_window(self, time_from, time_to):
        """List the whole window, bisecting when the page cap would leave releases unseen."""
        self.ensure_one()
        items, page_no, more = [], 1, True
        while more and page_no <= shopee_const.ESCROW_LIST_MAX_PAGES:
            page, more = self.adapter.get_escrow_list(time_from, time_to, page_no=page_no)
            items.extend(page)
            page_no += 1
        if not more:
            return items
        if time_to - time_from <= DISCOVERY_MIN_SLICE_SECONDS:
            raise EscrowListingIncomplete(self.env._(
                'Too many escrows in %s seconds; cannot scan them all.', time_to - time_from))
        middle = (time_from + time_to) // 2
        return self._shopee_escrow_list_window(time_from, middle) + self._shopee_escrow_list_window(middle, time_to)

    def _shopee_posted_escrow_sns_to_skip(self, order_sns):
        """Return posted escrow order_sns that have no uncredited confirmed return awaiting evidence."""
        if not order_sns:
            return set()
        # sudo: skip re-enqueueing already-posted escrows that have no uncredited return awaiting evidence.
        posted_escrows = self.env['omni.shopee.escrow'].sudo().search([
            ('store_id', '=', self.id), ('state', '=', 'posted'), ('order_sn', 'in', order_sns),
        ])
        if not posted_escrows:
            return set()
        posted_order_ids = [e.order_id.id for e in posted_escrows if e.order_id]
        uncredited_origin_ids = set(self.env['sale.order'].search([
            ('omni_is_return', '=', True),
            ('omni_shopee_return_sn', '!=', False),
            ('state', '=', 'sale'),
            ('omni_return_origin_id', 'in', posted_order_ids),
            ('invoice_ids', 'not any', [('move_type', '=', 'out_refund'), ('state', '!=', 'cancel')]),
        ]).mapped('omni_return_origin_id').ids) if posted_order_ids else set()
        return {
            e.order_sn for e in posted_escrows
            if not e.order_id or e.order_id.id not in uncredited_origin_ids
        }

    def _shopee_enqueue_escrows(self, items):
        """Queue one ordinary-user sync per release, sharing identity with refund evidence jobs."""
        self.ensure_one()
        order_sns = sorted({item['order_sn'] for item in items if item.get('order_sn')})
        reasons = self._shopee_escrow_cutover_reasons(order_sns)
        unknown_count = sum(reason == 'unknown_create_time' for reason in reasons.values())
        legacy_count = sum(reason == 'before_cutover' for reason in reasons.values())
        if legacy_count:
            _logger.info('Shopee store %s: bypassed %s pre-cutoff escrow releases', self.id, legacy_count)
        if unknown_count:
            _logger.warning('Shopee store %s: creation time unknown for %s escrow releases', self.id, unknown_count)
        complete = not unknown_count
        skip_posted_sns = self._shopee_posted_escrow_sns_to_skip(order_sns)
        for item in items:
            order_sn = item.get('order_sn')
            if not order_sn:
                _logger.warning('Shopee store %s: escrow item skipped, missing order_sn', self.id)
                complete = False
                continue
            if reasons.get(order_sn) or order_sn in skip_posted_sns:
                continue
            raw_time = item.get('escrow_release_time')
            try:
                timestamp = int(raw_time)
                if isinstance(raw_time, bool) or timestamp <= 0:
                    raise ValueError
                released = datetime.fromtimestamp(timestamp, tz=timezone.utc).replace(tzinfo=None)
            except (TypeError, ValueError, OverflowError, OSError):
                _logger.warning('Shopee store %s: escrow item skipped, invalid release time', self.id)
                complete = False
                continue
            self.sudo(False).with_company(self.company_id).with_delay(
                identity_key=f'shopee_escrow:{self.id}:{order_sn}',
                description=f'{self.name}: Shopee escrow {order_sn}',
                channel='root.shopee',
            )._shopee_sync_escrow(order_sn, release_time=released)
        return complete

    def _shopee_escrow_discovery(self):
        """Stage A: advance only through fully listed slices, overlapping the last pass by 24 hours."""
        self.ensure_one()
        start = self._shopee_day_start_utc(self.shopee_escrow_start_date).replace(tzinfo=timezone.utc)
        window_from = int(start.timestamp())
        state = self._shopee_escrow_sync_state()
        cursor = state.last_release_time
        if cursor:
            window_from = max(window_from,
                              int(cursor.replace(tzinfo=timezone.utc).timestamp()) - DISCOVERY_OVERLAP_SECONDS)
        window_to = int(time.time())
        step = shopee_const.ESCROW_LIST_MAX_WINDOW_DAYS * 86400
        completed_until = None
        slice_from = window_from
        try:
            while slice_from < window_to:
                slice_to = min(slice_from + step, window_to)
                if not self._shopee_enqueue_escrows(self._shopee_escrow_list_window(slice_from, slice_to)):
                    break  # re-scan this window until Shopee provides the missing order_sn or timestamps
                completed_until = slice_from = slice_to
        except Exception as ex:  # pylint: disable=broad-exception-caught
            self._omni_reraise_if_transient(ex)
            _logger.warning('Shopee store %s: escrow discovery stopped at %s [%s]',
                            self.id, slice_from, type(ex).__name__)
            if isinstance(ex, EscrowListingIncomplete):
                self._omni_alert(
                    summary=self.env._('Shopee escrow discovery needs attention'),
                    note=self.env._(
                        'Escrow discovery is blocked at UTC timestamp %(timestamp)s because the smallest '
                        'window still exceeds the page limit. Contact technical support to recover the '
                        'missing releases before advancing the cursor.', timestamp=slice_from),
                    key='shopee_escrow_discovery_stalled',
                )
        if completed_until == window_to:
            self.activity_ids.filtered(
                lambda activity: activity.omni_alert_key == 'shopee_escrow_discovery_stalled'
            ).action_feedback()
        if completed_until:
            state.last_release_time = datetime.fromtimestamp(
                completed_until, tz=timezone.utc).replace(tzinfo=None)
        return completed_until == window_to

    def _shopee_escrow_reopen_no_order(self):
        """Recover orderless escrows using only local order evidence."""
        self.ensure_one()
        self = self.sudo(False)  # pylint: disable=self-cls-assignment
        self.check_access('read')
        self = self.with_company(self.company_id)  # pylint: disable=self-cls-assignment
        # sudo: read the internal batch size without granting system settings access to the cron user.
        batch = self.env['ir.config_parameter'].sudo().get_int('omni_shopee_payment.reopen_batch_size', 25)
        batch = min(100, max(0, batch))
        if not batch:
            return

        escrow_model = self.env['omni.shopee.escrow']
        escrow_model.flush_model([
            'store_id', 'company_id', 'state', 'skip_reason', 'no_order_checked_at',
            'settlement_type', 'settlement_id', 'payment_id',
        ])
        self.env['omni.shopee.escrow.settlement'].flush_model(['escrow_id'])
        self.env.cr.execute(
            """SELECT escrow.id FROM omni_shopee_escrow escrow
               WHERE escrow.store_id = %s AND escrow.company_id = %s
                     AND escrow.state = 'skipped' AND escrow.skip_reason = 'no_order'
                     AND escrow.settlement_type IS NULL AND escrow.settlement_id IS NULL
                     AND escrow.payment_id IS NULL
                     AND NOT EXISTS (
                         SELECT 1 FROM omni_shopee_escrow_settlement settlement
                         WHERE settlement.escrow_id = escrow.id
                     )
               ORDER BY escrow.no_order_checked_at NULLS FIRST, escrow.id
               LIMIT %s FOR UPDATE SKIP LOCKED""",
            [self.id, self.company_id.id, 4 * batch],
        )
        candidates = escrow_model.browse([row[0] for row in self.env.cr.fetchall()])
        candidates.invalidate_recordset()
        orders = self._shopee_escrow_reopen_orders(candidates.mapped('order_sn'))
        checked_at = fields.Datetime.now()
        reopened = busy = 0
        for escrow in candidates:
            try:
                with self.env.cr.savepoint():
                    opened = self._shopee_escrow_reopen_one(escrow, orders.get(escrow.order_sn), checked_at)
            except REOPEN_BUSY_ERRORS as ex:
                busy += 1
                _logger.info('Shopee escrow %s: reopen postponed [%s]', escrow.id, type(ex).__name__)
                continue
            reopened += int(opened)
            if reopened >= batch:
                break
        if busy:
            _logger.info('Shopee store %s: %s escrow reopen candidates postponed', self.id, busy)

    def _shopee_escrow_reopen_orders(self, order_sns):
        """Return unambiguous, store-local orders with qualifying cut-over evidence."""
        mappings = self.env['omni.external.mapping'].search([
            ('store_id', '=', self.id), ('res_model', '=', 'sale.order'), ('code', 'in', order_sns),
        ]).grouped('code')
        # sudo: read only mapped orders in this store/company, including other salespersons' orders.
        orders = self.env['sale.order'].sudo().search([
            ('id', 'in', [rows.res_id for rows in mappings.values() if len(rows) == 1]),
            ('company_id', '=', self.company_id.id), ('omni_store_id', '=', self.id),
            ('omni_is_return', '=', False),
        ])
        by_id = {order.id: order for order in orders}
        resolved = {sn: by_id[rows.res_id] for sn, rows in mappings.items()
                    if len(rows) == 1 and rows.res_id in by_id}
        skipped = self._shopee_lookup_skipped_rows(list(resolved))
        resolved = {sn: order for sn, order in resolved.items()
                    if sn not in skipped or skipped[sn].state != 'cutover_legacy'}
        if not self.orders_cut_off_datetime or not resolved:
            return resolved

        cutoff = self._shopee_cutoff_ts(self.orders_cut_off_datetime)
        # sudo: read raw import evidence for the already checked store and the mapped orders only.
        inputs = self.env['omni.input.record'].sudo().search([
            ('store_id', '=', self.id), ('name', 'in', list(resolved)),
        ])
        eligible = {}
        for record in inputs:
            if record.order_id != resolved[record.name]:
                continue
            detail = self._omni_unwrap_order_data(record.raw_data)
            if isinstance(detail, dict) and ship_cutoff.decide_creation(detail, cutoff).keep:
                eligible[record.name] = resolved[record.name]
        return eligible

    def _shopee_escrow_reopen_one(self, escrow, order, checked_at):
        """Recheck a locked candidate and save its queue job in the same transaction."""
        if (escrow.state != 'skipped' or escrow.skip_reason != 'no_order'
                or escrow.store_id != self or escrow.company_id != self.company_id):
            return False
        if escrow.settlement_type or escrow.settlement_id or escrow.payment_id or escrow.settlement_log_ids:
            return False
        if not order or not escrow.currency_id or (escrow.order_id and escrow.order_id.id != order.id):
            escrow.no_order_checked_at = checked_at
            return False
        blocker = escrow._shopee_reopen_blocker()
        if blocker:
            escrow.write({'review_reason': blocker, 'no_order_checked_at': checked_at})
            escrow._shopee_alert_reopen_blocker(blocker)
            return False

        escrow.order_id = order.id
        escrow._reopen_from_no_order()
        if escrow.state == 'ready':
            self._shopee_enqueue_post(escrow)
        return True

    def _shopee_enqueue_post(self, escrow):
        escrow.with_company(self.company_id).with_delay(
            identity_key=f'shopee_escrow_post:{escrow.id}',
            description=f'Shopee: Post escrow {escrow.order_sn}',
            channel='root.shopee',
        )._shopee_post_from_backlog()

    def _shopee_escrow_backlog(self):
        """Stage B: retry every ready escrow (no API); fires the wait timeouts."""
        self.ensure_one()
        escrows = self.env['omni.shopee.escrow'].search([('store_id', '=', self.id), ('state', '=', 'ready')])
        for escrow in escrows:
            self._shopee_enqueue_post(escrow)

    def _shopee_after_return_sync(self, return_so):
        res = super()._shopee_after_return_sync(return_so)
        return_so._shopee_credit_note_safely()  # trigger (a)
        if not return_so._shopee_refund_settled():
            self._shopee_enqueue_refund_evidence(return_so)
        try:
            with self.env.cr.savepoint():
                # Re-evaluate only the return's origin under accounting privileges, as trigger (e).
                self.env['omni.shopee.escrow'].sudo()._reevaluate_for_origin(return_so.omni_return_origin_id)
        except BUSINESS_ERRORS as ex:
            self._omni_reraise_if_transient(ex)
            _logger.warning('Shopee escrow re-evaluation after return sync failed [%s]', type(ex).__name__)
        return res

    def _shopee_post_release_recheck(self):
        """Stage D (Phase 8 C10 follow-up): re-run the locked two-way check where no trigger will.

        - an unflagged posted escrow of an order with an open posted credit note: the note was posted
          while the escrow was locked (trigger (e) isolates the busy lock so the credit note still posts);
        - every flagged escrow of the integration: its credit note may have been closed by hand
          (reconciliation fires no trigger), and an escrow outside the discovery window is never
          re-synced, so only this stage clears its flag and activity.

        An escrow still busy is retried by the next run."""
        self.ensure_one()
        origins = self._shopee_open_refund_origins()
        escrows = self.env['omni.shopee.escrow'].search([
            ('store_id', '=', self.id), ('state', '=', 'posted'),
            '|', ('post_release_return', '=', True), ('order_id', 'in', origins.ids)])
        for escrow in escrows:
            try:
                with self.env.cr.savepoint():
                    escrow._check_post_release_return()
            except BUSINESS_ERRORS as ex:
                self._omni_reraise_if_transient(ex)
                _logger.info('Shopee escrow %s: post-release check postponed [%s]', escrow.id, type(ex).__name__)

    def _shopee_open_refund_origins(self):
        """Orders of this store with an open posted credit note, on the order itself or on one of its returns
        (a return order has no store of its own). Searched for this store only, not over every credit note."""
        self.ensure_one()
        refunds = self.env['account.move'].search([
            ('move_type', '=', 'out_refund'), ('state', '=', 'posted'), ('amount_residual', '!=', 0),
            '|', ('line_ids.sale_line_ids.order_id.omni_store_id', '=', self.id),
            ('line_ids.sale_line_ids.order_id.omni_return_origin_id.omni_store_id', '=', self.id)])
        orders = refunds.line_ids.sale_line_ids.order_id
        origins = orders.filtered(lambda o: o.omni_is_return).omni_return_origin_id | orders.filtered(
            lambda o: not o.omni_is_return)
        return origins.filtered(lambda o: o.omni_store_id == self)

    def _shopee_return_credit_note_backlog(self):
        """Stage C (spec §5.1 d): every confirmed return without a credit note whose refund Shopee settled,
        by status or by escrow (Phase 9 acceptance findings)."""
        self.ensure_one()
        cutoff = fields.Datetime.now() - timedelta(days=RETURN_CREDIT_NOTE_BACKLOG_DAYS)
        returns = self.env['sale.order'].search([
            ('omni_is_return', '=', True),
            ('omni_shopee_return_sn', '!=', False),
            ('state', '=', 'sale'),
            ('create_date', '>=', cutoff),
            ('omni_return_origin_id.omni_store_id', '=', self.id),
            ('invoice_ids', 'not any', [('move_type', '=', 'out_refund'), ('state', '!=', 'cancel')]),
        ])
        settled = returns.filtered(lambda o: o._shopee_refund_settled())
        for return_so in settled:
            return_so.with_company(self.company_id).with_delay(
                identity_key=f'shopee_credit_note:{return_so.id}',
                description=f'Shopee: Credit note {return_so.name}',
                channel='root.shopee',
            )._shopee_credit_note_safely()
        self._shopee_enqueue_refund_evidence(returns - settled)

    def _shopee_enqueue_refund_evidence(self, returns):
        """Refresh old posted escrows at most once per day while their non-CLOSED accepted returns await evidence."""
        self.ensure_one()
        origins = returns.filtered(
            lambda order: (
                order.state == 'sale'
                and order.omni_shopee_return_sn
                and order.omni_shopee_return_status != 'CLOSED'
            )
        ).omni_return_origin_id
        if not origins:
            return
        # sudo: evidence lookup of posted escrows; Billing may lack escrow read ACL for enqueue.
        escrows = self.env['omni.shopee.escrow'].sudo().search([
            ('store_id', '=', self.id), ('state', '=', 'posted'), ('order_id', 'in', origins.ids)])
        if not escrows:
            return
        recent_cutoff = fields.Datetime.now() - timedelta(hours=24)
        keys = [f'shopee_escrow:{self.id}:{escrow.order_sn}' for escrow in escrows]
        # sudo: check recent completed escrow refresh jobs so we poll at most once per day per order.
        recently_done_keys = {row['identity_key'] for row in self.env['queue.job'].sudo().search_read([
            ('identity_key', 'in', keys),
            ('state', '=', 'done'),
            ('date_done', '>=', recent_cutoff),
        ], ['identity_key'])}
        for escrow in escrows:
            identity_key = f'shopee_escrow:{self.id}:{escrow.order_sn}'
            if identity_key in recently_done_keys:
                continue
            # The whole sync may post accounting documents: retain the enqueue user without sudo.
            self.sudo(False).with_company(self.company_id).with_delay(
                identity_key=identity_key,
                description=f'{self.name}: Shopee refund evidence {escrow.order_sn}',
                channel='root.shopee',
            )._shopee_sync_escrow(escrow.order_sn)
