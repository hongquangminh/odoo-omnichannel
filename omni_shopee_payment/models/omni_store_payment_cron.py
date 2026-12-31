# License OPL-1 or later (https://www.odoo.com/documentation/user/14.0/legal/licenses/licenses.html#odoo-apps).
# pylint: disable=consider-merging-classes-inherited
# pylint: disable=abstract-method,no-member,protected-access,import-error,no-name-in-module
"""Shopee escrow cron, discovery windowing, reopen, and return credit-note backlogs."""
from datetime import datetime, timedelta, timezone

import logging
import time

import psycopg2

from odoo import api, fields, models
from odoo.exceptions import AccessError, UserError
from odoo.tools import plaintext2html

from odoo.addons.omni_shopee import const as shopee_const
from odoo.addons.omni_shopee import ship_cutoff
from odoo.addons.omni_shopee.exceptions import ShopeeAPIError, ShopeeResponseFormatError
from odoo.addons.queue_job.exception import RetryableJobError

from ..const import (
    DISCOVERY_MIN_SLICE_SECONDS, DISCOVERY_OVERLAP_SECONDS, ESCROW_RECOVERY_MAX_DAYS,
    ESCROW_RESYNC_COOLDOWN_HOURS, RETURN_CREDIT_NOTE_BACKLOG_DAYS, RRAOC_ESCROW_WAIT_ALERT_BATCH,
    RRAOC_ESCROW_WAIT_ALERT_KEY,
)
from .omni_store_payment import EscrowListingIncomplete, REOPEN_BUSY_ERRORS
from .sale_order import BUSINESS_ERRORS


_logger = logging.getLogger('odoo.addons.omni_shopee_payment.models.omni_store_payment')


class OmniStorePaymentCron(models.Model):
    """Extend omni.store with Shopee escrow discovery, reopen, and backlog cron flows."""

    _inherit = 'omni.store'

    @api.model
    def _cron_shopee_escrow(self):
        """Discover releases and recover accounting work independently for each active shop."""
        if not self._omni_cron_user_is_safe('omni_shopee_payment.ir_cron_shopee_escrow'):
            return False
        stores = self.search([('channel', '=', 'shopee'), ('state', '=', 'active'),
                              ('shopee_escrow_sync_enabled', '=', True)])
        # sudo: discovery cursor is internal state; read-only ordering for active stores the cron user already read.
        states = self.env['omni.shopee.escrow.sync.state'].sudo().search([('store_id', 'in', stores.ids)])
        stores = stores._omni_sort_stores_by_last_cron(states)
        for idx, store in enumerate(stores, 1):
            store = store.with_company(store.company_id)
            missing = store._shopee_payment_config_missing()
            if missing:
                _logger.warning('Shopee store %s: escrow sync skipped, missing %s', store.id, missing)
                continue
            remaining = len(stores) - idx
            try:
                with self.env.cr.savepoint():
                    store._omni_stamp_sync_state_cron(store._shopee_escrow_sync_state())
            except (*BUSINESS_ERRORS, psycopg2.Error, RetryableJobError) as ex:
                # Independent recovery stages can still run when discovery state is unavailable.
                _logger.warning('Shopee store %s: escrow cron stamp failed [%s]', store.id, type(ex).__name__)
            else:
                # Once stamped, give this store its turn even if the commit uses up the remaining time.
                self._omni_cron_commit_progress(0, remaining=remaining + 1)
            for stage in ('_shopee_escrow_discovery', '_shopee_escrow_reopen_no_order', '_shopee_escrow_backlog',
                          '_shopee_return_credit_note_backlog', '_shopee_post_release_recheck'):
                try:
                    if stage == '_shopee_escrow_discovery' and self.env.context.get('cron_id'):
                        # Discovery manages per-slice savepoints so each completed slice can commit progress.
                        store._shopee_escrow_discovery()
                    else:
                        with self.env.cr.savepoint():
                            getattr(store, stage)()
                except Exception as ex:  # pylint: disable=broad-exception-caught
                    # The next cron retries this stage; preserve other shops' queued work.
                    _logger.warning('Shopee store %s: escrow stage %s failed [%s]', store.id, stage, type(ex).__name__)
            if not self._omni_cron_commit_progress(1, remaining=remaining):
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

    def _shopee_recently_synced_escrow_sns_to_skip(self, order_sns):
        """Return unposted escrow order_sns whose last Shopee detail sync is inside the re-sync cooldown.

        Only ``last_escrow_sync_at`` counts: a NULL stamp (never synced) never matches, so it is not skipped (#229).
        """
        if not order_sns:
            return set()
        recent_cutoff = fields.Datetime.now() - timedelta(hours=ESCROW_RESYNC_COOLDOWN_HOURS)
        # sudo: read the sync stamp of this store's unposted escrows; discovery runs as the cron operator.
        escrows = self.env['omni.shopee.escrow'].sudo().search([
            ('store_id', '=', self.id), ('state', '!=', 'posted'), ('order_sn', 'in', order_sns),
            # A detail-only refresh must not suppress the first release timestamp (#400).
            ('release_time', '!=', False),
            ('last_escrow_sync_at', '>=', recent_cutoff),
        ])
        return set(escrows.mapped('order_sn'))

    @staticmethod
    def _shopee_parse_release_time(raw_time):
        """Convert a positive Shopee Unix timestamp to the naive UTC datetime Odoo stores."""
        try:
            timestamp = int(raw_time)
            if isinstance(raw_time, bool) or timestamp <= 0:
                return None
            return datetime.fromtimestamp(timestamp, tz=timezone.utc).replace(tzinfo=None)
        except (TypeError, ValueError, OverflowError, OSError):
            return None

    def _shopee_queue_released_escrow(self, order_sn, released):
        """Share the discovery job identity and run settlement as the requesting user."""
        self.sudo(False).with_company(self.company_id).with_delay(
            identity_key=f'shopee_escrow:{self.id}:{order_sn}',
            description=f'{self.name}: Shopee escrow {order_sn}',
            channel='root.shopee',
        )._shopee_sync_escrow(order_sn, release_time=released)

    def _shopee_enqueue_escrows(self, items, blockers=None):
        """Queue one ordinary-user sync per release, sharing identity with refund evidence jobs."""
        self.ensure_one()
        order_sns = sorted({item['order_sn'] for item in items if item.get('order_sn')})
        reasons = self._shopee_escrow_cutover_reasons(order_sns)
        unknown_sns = sorted(sn for sn, reason in reasons.items() if reason == 'unknown_create_time')
        unknown_count = len(unknown_sns)
        legacy_count = sum(reason == 'before_cutover' for reason in reasons.values())
        if legacy_count:
            _logger.info('Shopee store %s: bypassed %s pre-cutoff escrow releases', self.id, legacy_count)
        if unknown_count:
            _logger.warning('Shopee store %s: creation time unknown for %s escrow releases', self.id, unknown_count)
            if blockers is not None:
                blockers.extend(unknown_sns)
        complete = not unknown_count
        skip_sns = (self._shopee_posted_escrow_sns_to_skip(order_sns)
                    | self._shopee_recently_synced_escrow_sns_to_skip(order_sns))
        for item in items:
            order_sn = item.get('order_sn')
            if not order_sn:
                _logger.warning('Shopee store %s: escrow item skipped, missing order_sn', self.id)
                if blockers is not None:
                    blockers.append(self.env._('missing order_sn'))
                complete = False
                continue
            if reasons.get(order_sn) or order_sn in skip_sns:
                continue
            released = self._shopee_parse_release_time(item.get('escrow_release_time'))
            if not released:
                _logger.warning('Shopee store %s: escrow item skipped, invalid release time', self.id)
                if blockers is not None:
                    blockers.append(order_sn)
                complete = False
                continue
            self._shopee_queue_released_escrow(order_sn, released)
        return complete

    def _shopee_recovery_dates(self, date_from, date_to):
        try:
            date_from = fields.Date.to_date(date_from)
            date_to = fields.Date.to_date(date_to)
        except (TypeError, ValueError):
            raise UserError(self.env._('Enter a valid start date and end date.')) from None
        if not date_from or not date_to or date_from > date_to:
            raise UserError(self.env._('Enter a date range with the start on or before the end.'))
        if (date_to - date_from).days + 1 > ESCROW_RECOVERY_MAX_DAYS:
            raise UserError(self.env._('Select at most %s days for escrow recovery.', ESCROW_RECOVERY_MAX_DAYS))
        return date_from, date_to

    def _shopee_find_escrow_release(self, order_sn, date_from, date_to):
        try:
            start = self._shopee_day_start_utc(date_from)
            end = self._shopee_day_start_utc(date_to + timedelta(days=1))
        except OverflowError:
            raise UserError(self.env._('Enter a valid start date and end date.')) from None
        window_from = int(start.replace(tzinfo=timezone.utc).timestamp())
        window_to = int(end.replace(tzinfo=timezone.utc).timestamp())
        step = shopee_const.ESCROW_LIST_MAX_WINDOW_DAYS * 86400
        try:
            for slice_from in range(window_from, window_to, step):
                for item in self._shopee_escrow_list_window(slice_from, min(slice_from + step, window_to)):
                    if item.get('order_sn') == order_sn:
                        released = self._shopee_parse_release_time(item.get('escrow_release_time'))
                        if released and start <= released < end:
                            return released
        # Transient, HTTP and auth errors are already UserError outside a job; these are not.
        except ShopeeAPIError as ex:
            raise UserError(self.env._('Shopee refused the escrow list request (%s).', ex.error_code)) from None
        except ShopeeResponseFormatError:
            raise UserError(self.env._(
                'Shopee returned an invalid escrow list. Try again later or contact technical support.')) from None
        except EscrowListingIncomplete as ex:
            raise UserError(str(ex)) from None
        raise UserError(self.env._(
            'Order %(order_sn)s was not found in Shopee escrow releases between %(date_from)s and %(date_to)s.',
            order_sn=order_sn, date_from=date_from, date_to=date_to))

    def _shopee_recovery_cutover_reason(self, order_sn):
        """Ask the job's cutover gate before queuing, so an excluded order is never reported as queued."""
        try:
            return self.with_company(self.company_id)._shopee_escrow_cutover_reasons([order_sn]).get(order_sn)
        except ShopeeAPIError as ex:
            raise UserError(self.env._('Shopee refused the order detail request (%s).', ex.error_code)) from None
        except ShopeeResponseFormatError:
            raise UserError(self.env._(
                'Shopee returned invalid order details. Try again later or contact technical support.')) from None

    def action_shopee_recover_escrow(self, order_sn, date_from, date_to):
        """Recover one release without changing the discovery cursor or reopening a closed escrow."""
        self.ensure_one()
        if not (self.env.user.has_group('omni_core.group_omni_user')
                and self.env.user.has_group('account.group_account_user')):
            raise AccessError(self.env._('Omnichannel and accounting permissions are required to recover escrow.'))
        self.check_access('read')
        if self.channel != 'shopee':
            raise UserError(self.env._('Select a Shopee store to recover escrow.'))
        if not isinstance(order_sn, str) or not order_sn.strip():
            raise UserError(self.env._('Enter a Shopee order number.'))
        order_sn = order_sn.strip()
        date_from, date_to = self._shopee_recovery_dates(date_from, date_to)
        escrow = self.env['omni.shopee.escrow'].with_company(self.company_id).search([
            ('store_id', '=', self.id), ('order_sn', '=', order_sn)], limit=1)
        released = escrow.release_time
        if escrow.state == 'posted':
            status = 'already_settled'
        elif escrow.state == 'skipped' and escrow.skip_reason == 'manual':
            status = 'manual'
        else:
            released = released or self._shopee_find_escrow_release(order_sn, date_from, date_to)
            reason = self._shopee_recovery_cutover_reason(order_sn)
            if reason == 'unknown_create_time':
                status = 'unverified'
            elif reason:
                status = 'excluded'
            else:
                status = 'queued'
                self._shopee_queue_released_escrow(order_sn, released)

        requested_at = fields.Datetime.now()
        body = self.env._(
            'Shopee escrow recovery requested by %(user)s at %(requested_at)s UTC for order %(order_sn)s. '
            'Release time (UTC): %(released)s. Result: %(status)s.',
            user=self.env.user.name, requested_at=requested_at, order_sn=order_sn,
            released=released or self.env._('Unknown'), status=status)
        # sudo: the authorized requester can read this store but may lack write access to post the audit note.
        self.sudo().message_post(body=body, author_id=self.env.user.partner_id.id, subtype_xmlid='mail.mt_note')
        _logger.info('Shopee store %s: escrow recovery %s requested by user %s [%s]',
                     self.id, order_sn, self.env.uid, status)
        return {'status': status, 'release_time': released, 'escrow_id': escrow.id}

    def _shopee_stalled_enqueue_note(self, slice_from, blockers):
        """Format the operator note naming the releases that prevented cursor advancement."""
        unique = list(dict.fromkeys(blockers))
        shown = ', '.join(unique[:10])
        if len(unique) > 10:
            shown = f'{shown} (+{len(unique) - 10})'
        return self.env._(
            'Escrow discovery is blocked at UTC timestamp %(timestamp)s because some releases cannot '
            'be verified or queued: %(orders)s. Contact technical support before advancing the cursor.',
            timestamp=slice_from, orders=shown)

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
                items = self._shopee_escrow_list_window(slice_from, slice_to)
                blockers = []
                with self.env.cr.savepoint():
                    if not self._shopee_enqueue_escrows(items, blockers=blockers):
                        self._omni_alert(
                            summary=self.env._('Shopee escrow discovery needs attention'),
                            note=self._shopee_stalled_enqueue_note(slice_from, blockers),
                            key='shopee_escrow_discovery_stalled',
                        )
                        break  # re-scan this window until Shopee provides the missing order_sn or timestamps
                    state.last_release_time = datetime.fromtimestamp(
                        slice_to, tz=timezone.utc).replace(tzinfo=None)
                completed_until = slice_from = slice_to
                if slice_from < window_to and not self._omni_cron_commit_progress(0, remaining=0):
                    break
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
            elif isinstance(ex, ShopeeResponseFormatError):
                self._omni_alert(
                    summary=self.env._('Shopee escrow discovery needs attention'),
                    note=self.env._(
                        'Escrow discovery is blocked at UTC timestamp %(timestamp)s because Shopee returned '
                        'an invalid escrow list payload. Contact technical support before advancing the cursor.',
                        timestamp=slice_from),
                    key='shopee_escrow_discovery_stalled',
                )
        if completed_until == window_to:
            self.activity_ids.filtered(
                lambda activity: activity.omni_alert_key == 'shopee_escrow_discovery_stalled'
            ).action_feedback()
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
            detail = self._omni_unwrap_order_data(record.raw_data) if record.raw_data else None
            created = ship_cutoff.creation_epoch(detail) if isinstance(detail, dict) else 0
            if not created and record.shopee_create_time > 0:
                # #233 stamp survives the #319 minimal polling payload, which omits create_time.
                created = record.shopee_create_time
            keep = ship_cutoff.decide_creation({'create_time': created}, cutoff).keep if created else False
            if keep:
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
            escrow._write_synced({'no_order_checked_at': checked_at})
            return False
        blocker = escrow._shopee_reopen_blocker()
        if blocker:
            escrow._write_synced({'review_reason': blocker, 'no_order_checked_at': checked_at})
            escrow._shopee_alert_reopen_blocker(blocker)
            return False

        escrow._write_synced({'order_id': order.id})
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
        # A blocked return (goods still in transit, kit components not received, ...) cannot succeed yet: no job (#229)
        ready = settled.filtered(lambda o: not o._shopee_credit_note_wait_blocker())
        for return_so in ready:
            return_so.with_company(self.company_id).with_delay(
                identity_key=f'shopee_credit_note:{return_so.id}',
                description=f'Shopee: Credit note {return_so.name}',
                channel='root.shopee',
            )._shopee_credit_note_safely()
        self._shopee_alert_rraoc_waiting_for_escrow()
        self._shopee_enqueue_refund_evidence(returns)

    def _shopee_alert_rraoc_waiting_for_escrow(self):
        """One to-do per overdue RRAOC return, whatever its age: not limited to the credit-note backlog window."""
        settings = self._shopee_payment_settings()
        if not settings['auto_credit_note']:
            return
        wait_days = settings['escrow_wait_days']
        candidates = self.env['sale.order'].search([
            ('omni_is_return', '=', True),
            ('omni_shopee_return_sn', '!=', False),
            ('omni_shopee_return_refund_type', '=', 'RRAOC'),
            ('state', '=', 'sale'),
            ('create_date', '<', fields.Datetime.now() - timedelta(days=wait_days)),
            ('omni_return_origin_id.omni_store_id', '=', self.id),
            ('invoice_ids', 'not any', [('move_type', '=', 'out_refund'), ('state', '!=', 'cancel')]),
        ], order='create_date, id')
        # sudo: search only; alerts assigned to other users count too. A to-do marked Done is never created again.
        alerted = set(self.env['mail.activity'].sudo().with_context(active_test=False).search([
            ('res_model', '=', 'sale.order'), ('res_id', 'in', candidates.ids),
            ('omni_alert_key', '=', RRAOC_ESCROW_WAIT_ALERT_KEY),
        ]).mapped('res_id'))
        quota = RRAOC_ESCROW_WAIT_ALERT_BATCH  # alerted and ineligible returns do not use it up
        for return_so in candidates.filtered(lambda o: o.id not in alerted):
            if not quota:
                break
            if not return_so._shopee_needs_rraoc_escrow_wait_alert():
                continue
            user = return_so._shopee_rraoc_alert_user()
            if not user:
                _logger.warning('Shopee return %s: no valid recipient for the escrow wait to-do; configure the '
                                'alert users of the store with an accountant', return_so.id)
                continue
            origin = return_so.omni_return_origin_id
            try:
                with self.env.cr.savepoint():
                    # sudo: the backlog user may lack permission to schedule activities on return orders.
                    return_so.sudo().activity_schedule(
                        'mail.mail_activity_data_todo',
                        summary=self.env._('Shopee RRAOC return waiting for escrow: %s',
                                           return_so.omni_shopee_return_sn),
                        note=plaintext2html(self.env._(
                            'Return %(return_sn)s has waited more than %(days)s days for origin order %(order_sn)s '
                            'to have a released Shopee escrow. If the escrow was released before "Sync Escrow From", '
                            'review and use Create Shopee Credit Note.', return_sn=return_so.omni_shopee_return_sn,
                            days=wait_days, order_sn=origin.omni_external_ref or origin.name)),
                        omni_alert_key=RRAOC_ESCROW_WAIT_ALERT_KEY,
                        user_id=user.id,
                    )
                    self.env.flush_all()
                quota -= 1
            except psycopg2.errors.UniqueViolation as ex:
                if ex.diag.constraint_name != 'mail_activity_omni_unique_alert_key':
                    raise

    def _shopee_enqueue_refund_evidence(self, returns):
        """Refresh old posted escrows at most once per day while their non-CLOSED accepted returns await evidence."""
        self.ensure_one()
        pending = returns.filtered(
            lambda order: (
                order.state == 'sale'
                and order.omni_shopee_return_sn
                and order.omni_shopee_return_status != 'CLOSED'
                and order.currency_id.compare_amounts(order.omni_shopee_paid_amount, abs(order.amount_total))
            )
        )
        origins = pending.omni_return_origin_id
        if not origins:
            return
        # sudo: evidence lookup of posted escrows; Billing may lack escrow read ACL for enqueue.
        escrows = self.env['omni.shopee.escrow'].sudo().search([
            ('store_id', '=', self.id), ('state', '=', 'posted'), ('order_id', 'in', origins.ids)])
        escrows = escrows.filtered(lambda escrow: any(
            not order._shopee_late_refund_matches(escrow)
            for order in escrow._uncredited_return_orders() & pending))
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


class OmniInputRecordShopee(models.Model):
    """Preserve verified Shopee create_time before raw_data retention purges it (#233)."""

    _inherit = 'omni.input.record'

    _INT4_MAX = 2147483647
    shopee_create_time = fields.Integer(readonly=True, copy=False)

    def _omni_channel_data_fields(self):
        return super()._omni_channel_data_fields() | {'shopee_create_time'}

    def _omni_before_gc_raw_data(self, cutoff):
        """Stamp verified Shopee create_time on rows whose raw_data is about to be cleared."""
        res = super()._omni_before_gc_raw_data(cutoff)
        self.env.cr.execute(
            """SELECT record.id FROM omni_input_record record
               JOIN omni_store store ON store.id = record.store_id
               WHERE store.channel = 'shopee' AND record.order_id IS NOT NULL
                     AND record.raw_data IS NOT NULL
                     AND (record.shopee_create_time IS NULL OR record.shopee_create_time = 0)
                     AND record.write_date < %s""",
            (cutoff,),
        )
        # sudo: autovacuum has no user; read only Shopee import rows the purge is about to clear.
        records = self.sudo().browse([row[0] for row in self.env.cr.fetchall()])
        for record in records:
            detail = record.store_id._omni_unwrap_order_data(record.raw_data)
            created = ship_cutoff.creation_epoch(detail) if isinstance(detail, dict) else 0
            # shopee_create_time is PostgreSQL int4 (max 2038-01-19); skip wider epochs so GC cannot abort.
            if created > self._INT4_MAX:
                _logger.warning('Shopee input record %s: create_time exceeds int4 range, skipping stamp', record.id)
                continue
            if created:
                # Raw SQL keeps write_date unchanged, so the purge still selects this row.
                self.env.cr.execute(
                    "UPDATE omni_input_record SET shopee_create_time = %s WHERE id = %s",
                    (created, record.id),
                )
        self.invalidate_model(['shopee_create_time'])
        return res
