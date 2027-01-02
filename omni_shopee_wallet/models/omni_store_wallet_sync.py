# License OPL-1 (https://www.odoo.com/documentation/user/14.0/legal/licenses/licenses.html#odoo-apps).
# pylint: disable=abstract-method,no-member,protected-access,import-error,no-name-in-module
"""Hourly wallet read of one store: strict slices, a watermark that never passes a slice not fully read."""
import logging
import time
from datetime import datetime, timezone
from zoneinfo import ZoneInfo

from markupsafe import escape

from odoo import api, fields, models
from odoo.exceptions import UserError

from odoo.addons.omni_shopee import const as shopee_const
from odoo.addons.omni_shopee.exceptions import ShopeeAPIError, ShopeeResponseFormatError

from ..const import ALERT_BREAK, ALERT_FORMAT, ALERT_STALLED, BREAK_ALERT_COUNT, OVERLAP_SECONDS, PRE_START_SECONDS
from ..wallet_normalizer import (
    WalletFormatError, dedupe_sorted, extract_order_sn, is_withdrawal_completion, normalize_wallet_tx,
    sequence_key, stored_mismatch, stored_mismatch_fields, walk_chain,
)

_logger = logging.getLogger(__name__)

LIST_OPERATION = 'get_wallet_transaction_list'


class WalletListingIncomplete(Exception):
    """Shopee kept answering more=True up to the page limit inside one slice."""


def _ts(naive_utc):
    return int(naive_utc.replace(tzinfo=timezone.utc).timestamp())


def _dt(timestamp):
    return datetime.fromtimestamp(timestamp, tz=timezone.utc).replace(tzinfo=None)


class OmniStoreWalletSync(models.Model):
    """Wallet transaction listing and storing on ``omni.store``."""

    _inherit = 'omni.store'  # pylint: disable=consider-merging-classes-inherited

    def _shopee_wallet_list_window(self, time_from, time_to):
        """Every wallet transaction of one slice, page 1 to the last."""
        self.ensure_one()
        adapter = self.adapter
        items, page_no, more = [], 1, True
        while more:
            if page_no > shopee_const.WALLET_LIST_MAX_PAGES:
                raise WalletListingIncomplete(f'more than {shopee_const.WALLET_LIST_MAX_PAGES} pages in one slice')
            page, more = adapter.get_wallet_transaction_list(time_from, time_to, page_no=page_no)
            items.extend(page)
            page_no += 1
        return items

    def _shopee_wallet_sync(self):
        """Read the window slice by slice and store only what chains. True: read up to now.

        A slice that was not read or checked completely is dropped whole: the watermark stays before it
        and the earlier slices are kept.
        """
        self.ensure_one()
        state = self._shopee_wallet_state()
        if not state._lock():
            _logger.info('Shopee store %s: wallet sync already running, skipped', self.id)
            return False
        start_ts = _ts(self._shopee_wallet_start_utc())
        shop_tz = self._shopee_payment_settings()['shop_tz']
        window_from = self._shopee_wallet_begin_pass(state, start_ts)
        previous_watermark = state.last_create_time
        confirmed = self._shopee_wallet_read_pass(state, start_ts, shop_tz, window_from)
        if not confirmed:
            return False
        if state.break_stored_mismatch:
            self._shopee_wallet_keep_mismatch(state)
            return False
        self._shopee_wallet_finish_sync(state, previous_watermark, confirmed)
        return True

    def _shopee_wallet_read_pass(self, state, start_ts, shop_tz, slice_from):
        """Read forward, then replay the pass origin if the window was not read in one slice.

        Returns the confirmed read-through time, or False while the pass is unfinished.
        """
        started_with_resume = self._shopee_wallet_resume_is_active(state)
        slices_read = 0
        now = int(time.time())
        if state.sync_replaying and not state.sync_confirm_until:
            # An upgraded replay has no frozen target. Restart it from the saved origin.
            restart = state.sync_pass_from or state.sync_resume_time
            # sudo: the sync state is read-only for users and the sync holds its lock.
            state.sudo().write({
                'sync_confirm_until': _dt(now),
                'sync_resume_time': restart,
                'sync_resume_date': fields.Datetime.now(),
            })
            slice_from = _ts(restart) if restart else slice_from
        while True:
            target = now
            if state.sync_replaying and state.sync_confirm_until:
                target = min(now, _ts(state.sync_confirm_until))
            slice_from, stored = self._shopee_wallet_read_slices(state, start_ts, shop_tz, slice_from, target)
            slices_read += stored
            if slice_from is None or slice_from < target:
                return False
            if state.sync_replaying and target < now:
                if state.break_stored_mismatch:
                    self._shopee_wallet_keep_mismatch(state)
                    return False
                # Confirm only the frozen target, then read the newer interval from its own overlap.
                self._shopee_wallet_finish_sync(state, state.last_create_time, _dt(target))
                if not self._shopee_wallet_resume_after_confirm(state, start_ts, shop_tz):
                    return False
                slice_from = self._shopee_wallet_begin_pass(state, start_ts)
                started_with_resume = False
                slices_read = 0
                continue
            if not self._shopee_wallet_needs_replay(state, started_with_resume, slices_read):
                return _dt(target)
            slice_from = self._shopee_wallet_start_replay(state, start_ts, now)
            started_with_resume = True
            # The confirming re-read is more API work. Stop here if the cron budget is gone.
            self._shopee_wallet_mark_unfinished(state)
            if slice_from < now and not self._shopee_wallet_continue_next_slice(
                    state, slice_from, start_ts, shop_tz):
                return False

    def _shopee_wallet_read_slices(self, state, start_ts, shop_tz, slice_from, now):
        """Read slices until now, a stop, or a failed continue. None means the read stopped."""
        step = shopee_const.WALLET_LIST_MAX_WINDOW_DAYS * 86400
        max_step = step
        stored = 0
        while slice_from < now:
            slice_to = min(slice_from + step, now)
            try:
                items = self._shopee_wallet_normalize_slice(self._shopee_wallet_list_window(slice_from, slice_to))
            except WalletListingIncomplete:
                if step > shopee_const.WALLET_LIST_MIN_SLICE_SECONDS:
                    step = max(step // 2, shopee_const.WALLET_LIST_MIN_SLICE_SECONDS)
                    continue
                self._shopee_wallet_mark_incomplete(state)
                self._shopee_wallet_alert_stalled(state, slice_from)
                return None, stored
            except (ShopeeResponseFormatError, WalletFormatError) as ex:
                self._shopee_wallet_mark_incomplete(state)
                self._shopee_wallet_alert_format(state, slice_from, ex)
                return None, stored
            except (ShopeeAPIError, UserError) as ex:
                self._shopee_wallet_mark_incomplete(state)
                # Class name and operation only: str(ex) of a Shopee error carries the request id.
                _logger.warning('Shopee store %s: wallet sync stopped at %s: %s in %s', self.id, slice_from,
                                type(ex).__name__, getattr(ex, 'operation', LIST_OPERATION))
                return None, stored
            with self.env.cr.savepoint():
                if not self._shopee_wallet_store_slice(state, items, start_ts, slice_to):
                    return slice_from, stored
            stored += 1
            slice_from = slice_to
            step = min(step * 2, max_step)
            if slice_from < now:
                # Persist the unfinished read while this run still holds the lock.
                self._shopee_wallet_mark_unfinished(state)
                if not self._shopee_wallet_continue_next_slice(state, slice_from, start_ts, shop_tz):
                    return slice_from, stored
        return slice_from, stored

    def _shopee_wallet_begin_pass(self, state, start_ts):
        """Choose this run's start and remember the overlap origin of an unfinished pass."""
        window_from = self._shopee_wallet_window_from(state, start_ts)
        if self._shopee_wallet_resume_is_active(state) or state.sync_pass_from:
            if not state.sync_pass_from:
                # Upgraded unfinished read: keep the resume point, replay from the current overlap.
                # sudo: the sync state is read-only for users and the sync holds its lock.
                state.sudo().write({'sync_pass_from': _dt(self._shopee_wallet_overlap_from(state, start_ts))})
            return window_from
        # sudo: the sync state is read-only for users and the sync holds its lock.
        state.sudo().write({
            'sync_pass_from': _dt(window_from),
            'sync_replaying': False,
        })
        return window_from

    def _shopee_wallet_overlap_from(self, state, start_ts):
        """Overlap start used when a new pass begins or an upgraded resume has no saved origin."""
        pre_start_from = start_ts - PRE_START_SECONDS
        if not state.last_create_time:
            return pre_start_from
        overlap_from = _ts(state.last_create_time) - OVERLAP_SECONDS
        if not state.opening_set:
            return max(pre_start_from, overlap_from)
        return max(start_ts, overlap_from)

    def _shopee_wallet_window_from(self, state, start_ts):
        """Start of this read: resume an unfinished slice, otherwise rewind the overlap from the watermark."""
        pre_start_from = start_ts - PRE_START_SECONDS  # wallet lines just before the cut
        if self._shopee_wallet_resume_is_active(state):
            # Continue the unfinished pass, including when the resume point equals the watermark.
            resume_ts = _ts(state.sync_resume_time)
            floor = pre_start_from if not state.opening_set else start_ts
            return max(floor, resume_ts)
        if state.sync_pass_from:
            # An API error keeps the unconfirmed origin even after the resume point expires.
            floor = pre_start_from if not state.opening_set else start_ts
            return max(floor, _ts(state.sync_pass_from))
        if not state.last_create_time:
            return pre_start_from
        overlap_from = _ts(state.last_create_time) - OVERLAP_SECONDS
        if not state.opening_set:
            # enabled before the start date: keep capturing pre-start lines until the opening exists
            return max(pre_start_from, overlap_from)
        return max(start_ts, overlap_from)

    def _shopee_wallet_needs_replay(self, state, started_with_resume, slices_read):
        """Replay the pass origin before finish when the window was split across slices or runs."""
        return not state.sync_replaying and (started_with_resume or slices_read > 1)

    def _shopee_wallet_start_replay(self, state, start_ts, now):
        """Re-read the pass origin so a late row in an earlier slice is stored before the watermark moves."""
        replay_from = _ts(state.sync_pass_from) if state.sync_pass_from else self._shopee_wallet_window_from(
            state, start_ts)
        # sudo: the sync state is read-only for users and the sync holds its lock.
        state.sudo().write({
            'sync_replaying': True,
            'sync_confirm_until': _dt(now),
            'sync_resume_time': _dt(replay_from),
            'sync_resume_date': fields.Datetime.now(),
            'sync_incomplete': True,
        })
        return replay_from

    def _shopee_wallet_resume_after_confirm(self, state, start_ts, shop_tz):
        """Commit the confirmed target and re-check the cron budget before reading newer time."""
        if not self._omni_cron_commit_progress(0, remaining=0):
            return False
        if not state._lock():
            _logger.info('Shopee store %s: wallet sync already running, skipped', self.id)
            return False
        return (
            _ts(self._shopee_wallet_start_utc()) == start_ts
            and self._shopee_payment_settings()['shop_tz'] == shop_tz
        )

    def _shopee_wallet_keep_mismatch(self, state):
        """Keep a stored mismatch blocked until the same transaction is read again with matching values."""
        resume = state.sync_pass_from or state.sync_resume_time
        # sudo: the sync state is read-only for users and the sync holds its lock.
        state.sudo().write({
            'sync_incomplete': True,
            'sync_resume_time': resume,
            'sync_resume_date': fields.Datetime.now(),
            'sync_replaying': True,
            'break_count': state.break_count + 1,
        })
        _logger.warning(
            'Shopee store %s: stored wallet mismatch %s was not seen again (%s run(s))',
            self.id, state.break_tx_ref, state.break_count)
        if state.break_count >= BREAK_ALERT_COUNT:
            self.env['omni.shopee.wallet.alert']._notify(
                state, ALERT_BREAK, self._shopee_wallet_break_summary(), escape(state.break_info or ''))

    def _shopee_wallet_resume_is_active(self, state):
        """Keep an unfinished read only while it is younger than the overlap window."""
        if not state.sync_resume_time:
            return False
        if not state.sync_resume_date:
            return True
        age = (fields.Datetime.now() - state.sync_resume_date).total_seconds()
        return age <= OVERLAP_SECONDS

    def _shopee_wallet_continue_next_slice(self, state, slice_from, start_ts, shop_tz):
        """Commit the saved slice and re-acquire the sync lock before the next slice."""
        if not self._omni_cron_commit_progress(0, remaining=0):
            return False
        if not state._lock():
            _logger.info('Shopee store %s: wallet sync already running, skipped', self.id)
            return False
        # A reset or another sync can take the lock between commits. Resume only at our own cut, timezone and cursor.
        progress = state.sync_resume_time or state.last_create_time
        return (
            progress == _dt(slice_from)
            and _ts(self._shopee_wallet_start_utc()) == start_ts
            and self._shopee_payment_settings()['shop_tz'] == shop_tz
        )

    def _shopee_wallet_finish_sync(self, state, previous_watermark, confirmed):
        """Advance the durable cursor and clear pass state only after the pass is confirmed."""
        if state.last_create_time and confirmed < state.last_create_time:
            confirmed = state.last_create_time
        # sudo: the sync state is read-only for users and the sync holds its lock.
        state.sudo().write({
            'last_create_time': confirmed,
            'sync_resume_time': False, 'sync_resume_date': False,
            'sync_pass_from': False, 'sync_replaying': False, 'sync_confirm_until': False,
        })
        if state.sync_incomplete or state.break_count or state.break_tx_ref:
            # sudo: the sync state is read-only for users and the sync holds its lock.
            state.sudo().write({
                'sync_incomplete': False, 'break_count': 0, 'break_tx_ref': False, 'break_info': False,
                'break_stored_mismatch': False, 'break_snapshot': False,
                'break_unclassified': False, 'break_accepted_note': False,
            })
            if previous_watermark:
                # sudo: insert-only technical worklist for this store's balance check.
                self.env['omni.shopee.wallet.dirty.date'].sudo().create({
                    'store_id': self.id, 'date': self._shopee_local_date(previous_watermark),
                })
        alerts = self.env['omni.shopee.wallet.alert']
        feedback = self.env._('The wallet sync read up to now.')
        alerts._resolve(state, ALERT_STALLED, feedback)
        alerts._resolve(state, ALERT_FORMAT, feedback)

    def _shopee_wallet_mark_unfinished(self, state):
        """Keep the resume point, but mark the read unfinished so daily checks stay pending."""
        # sudo: the sync state is read-only for users and the sync holds its lock.
        state.sudo().write({'sync_incomplete': True})
        if state.last_create_time:
            # sudo: insert-only technical worklist for this store's balance check.
            self.env['omni.shopee.wallet.dirty.date'].sudo().create({
                'store_id': self.id, 'date': self._shopee_local_date(state.last_create_time),
            })

    def _shopee_wallet_mark_incomplete(self, state):
        """Record an incomplete sync and mark its watermark day dirty so balance checks turn pending."""
        # sudo: the sync state is read-only for users and the sync holds its lock.
        # Keep the unconfirmed pass: the cursor may already sit past a row the replay has not confirmed.
        state.sudo().write({'sync_incomplete': True})
        if state.last_create_time:
            # sudo: insert-only technical worklist for this store's balance check.
            self.env['omni.shopee.wallet.dirty.date'].sudo().create({
                'store_id': self.id, 'date': self._shopee_local_date(state.last_create_time),
            })

    def _shopee_wallet_alert_stalled(self, state, slice_from):
        _logger.warning('Shopee store %s: wallet sync stopped at %s: slice too dense', self.id, slice_from)
        start = datetime.fromtimestamp(slice_from, tz=ZoneInfo(self._shopee_payment_settings()['shop_tz']))
        note = self.env._(
            'The time slice starting %(start)s (%(tz)s) holds more than %(count)s transactions within '
            '%(minutes)s minutes: Shopee data cannot be read completely.',
            start=start.strftime('%d/%m/%Y %H:%M:%S'), tz=start.tzname(),
            count=shopee_const.WALLET_LIST_MAX_PAGES * shopee_const.WALLET_LIST_PAGE_SIZE,
            minutes=shopee_const.WALLET_LIST_MIN_SLICE_SECONDS // 60)
        self.env['omni.shopee.wallet.alert']._notify(
            state, ALERT_STALLED, self.env._(shopee_const.WALLET_SYNC_STALLED_SUMMARY), note)

    def _shopee_wallet_alert_format(self, state, slice_from, error):
        operation = error.operation if isinstance(error, ShopeeResponseFormatError) else LIST_OPERATION
        # Class, field and operation come from this code, never from the data.
        _logger.warning('Shopee store %s: wallet sync stopped at %s: %s, field %s, operation %s', self.id,
                        slice_from, type(error).__name__, error.field, operation)
        note = self.env._(
            'Shopee returned wallet data in an unexpected format (field %(field)s, operation %(operation)s). '
            'The time slice starting at %(start)s (UTC) was dropped whole; earlier slices are kept.',
            field=error.field, operation=operation, start=_dt(slice_from))
        self.env['omni.shopee.wallet.alert']._notify(
            state, ALERT_FORMAT, self.env._('Shopee wallet data in an unexpected format'), note)

    def _shopee_wallet_anchor(self, state, first_item, start_ts=None):
        """Balance right before ``first_item``: include the last pre-start row when establishing the opening."""
        created = _dt(first_item['create_time'])
        key = sequence_key(first_item['transaction_id'])
        if state.opening_set or start_ts is None:
            boundary = ('pre_start', '=', False)
        else:
            boundary = ('create_time', '>=', _dt(start_ts - PRE_START_SECONDS))
        previous = self.env['omni.shopee.wallet.transaction'].search([
            ('store_id', '=', self.id), boundary,
            '|', ('create_time', '<', created), '&', ('create_time', '=', created), ('sequence_key', '<', key),
        ], order='create_time desc, sequence_key desc', limit=1)
        if previous:
            return previous.current_balance
        return state.opening_balance if state.opening_set else None

    @api.model
    def _shopee_wallet_normalize_slice(self, raw_items):
        """Normalize and validate the whole slice: one invalid item raises before anything is written."""
        return dedupe_sorted([normalize_wallet_tx(raw) for raw in raw_items])

    def _shopee_wallet_stored(self, items):
        """Transactions of ``items`` already stored for this store."""
        if not items:
            return self.env['omni.shopee.wallet.transaction']
        return self.env['omni.shopee.wallet.transaction'].search([
            ('store_id', '=', self.id),
            ('transaction_id', 'in', [item['transaction_id'] for item in items]),
        ])

    def _shopee_wallet_accepted_anchors(self, ledger):
        """Look up approvals for the overlap, including approvals recorded before the upgrade.

        Only an approval accepted with this version carries a snapshot to compare with; one that predates it
        (no ``accepted_date``) has ``gap`` None and is not compared on amounts, because its amounts were copied
        from the stored row, or are unknown when the transaction was not stored yet.
        """
        if not ledger:
            return {}
        domain = [('store_id', '=', self.id), ('transaction_id', 'in', [item['transaction_id'] for item in ledger])]
        anchors = {
            record.transaction_id: {
                'amount': record.amount, 'current_balance': record.current_balance,
                'gap': record.gap if record.accepted_date else None, 'reason': record.reason,
            }
            for record in self.env['omni.shopee.wallet.accepted.gap'].search(domain)
        }
        legacy = self.env['omni.shopee.wallet.transaction'].search(domain + [('chain_break_note', '!=', False)])
        for record in legacy:
            anchors.setdefault(record.transaction_id, {
                'amount': record.amount, 'current_balance': record.current_balance,
                'gap': None, 'reason': record.chain_break_note,
            })
        return anchors

    def _shopee_wallet_break_vals(self, state, broken, good, anchor):
        """Sync state values after a balance break: where the chain stopped and what was expected."""
        previous = good[-1]['current_balance'] if good else anchor
        vals = {}
        vals.update(
            break_count=state.break_count + 1,
            break_tx_ref=broken['transaction_id'],
            break_stored_mismatch=False,
            break_snapshot={
                'amount': broken['amount'], 'current_balance': broken['current_balance'],
                'prev_balance': previous, 'gap': broken['current_balance'] - previous - broken['amount'],
            },
            break_info=self.env._(
                'Transaction %(tx)s (%(time)s, %(type)s, %(amount)s): Shopee balance %(actual)s, '
                'expected %(expected)s.', tx=broken['transaction_id'], time=_dt(broken['create_time']),
                type=broken['transaction_type'], amount=broken['amount'], actual=broken['current_balance'],
                expected=previous + broken['amount']),
        )
        return vals

    def _shopee_wallet_mismatch_break_vals(self, state, broken, saved):
        """Sync state values after a stored transaction came back with different values on a re-read."""
        vals = {}
        changed = stored_mismatch_fields(saved, broken, exact_money=True)
        details = self.env._(
            'Transaction %(tx)s (%(time)s) is already stored with amount %(stored_amount)s, balance '
            '%(stored_balance)s and fee %(stored_fee)s, but Shopee now returns amount %(amount)s, '
            'balance %(balance)s and fee %(fee)s.',
            tx=broken['transaction_id'], time=_dt(broken['create_time']),
            stored_amount=saved['amount'], stored_balance=saved['current_balance'],
            stored_fee=saved['transaction_fee'], amount=broken['amount'], balance=broken['current_balance'],
            fee=broken['transaction_fee'])
        details += ' ' + self.env._('Changed fields: %s.', ', '.join(changed))
        if 'status' in changed:
            details += ' ' + self.env._('Status changed from %(old)s to %(new)s.',
                                        old=saved['status'][:64], new=broken['status'][:64])
        vals.update(
            break_count=state.break_count + 1,
            break_tx_ref=broken['transaction_id'],
            break_stored_mismatch=True,
            break_snapshot=False,
            break_info=details,
        )
        return vals

    def _shopee_wallet_break_vals_for(self, state, broken, good, anchor, stored):
        """Break values: a re-read mismatch when the stored values changed, else a plain balance break."""
        saved = stored.get(broken['transaction_id'])
        if saved is not None and stored_mismatch(saved, broken):
            return self._shopee_wallet_mismatch_break_vals(state, broken, saved)
        return self._shopee_wallet_break_vals(state, broken, good, anchor)

    def _shopee_wallet_good_vals(self, good, stored, accepted, anchors):
        """Ledger values of the chained items not stored yet; a new ledger row at an accepted gap gets its note.

        ``stored`` maps a transaction id to its stored values: an item whose id is a key was already written.
        """
        vals = []
        for item in good:
            if item['transaction_id'] in stored:
                continue
            note = False
            tx_ref = item['transaction_id']
            if tx_ref in accepted:
                note = self.env._('%(note)s (balance difference %(gap)s)', note=anchors[tx_ref]['reason'],
                                  gap=accepted[tx_ref])
            vals.append(self._shopee_wallet_tx_vals(item, chain_note=note))
        return vals

    def _shopee_wallet_store_pre_start(self, writer, items, start_ts, stored):
        """Write the lines before the start date that only anchor the chain; they are never booked."""
        vals = [
            self._shopee_wallet_tx_vals(item, pre_start=True)
            for item in items
            if item['create_time'] < start_ts and item['transaction_id'] not in stored
        ]
        if vals:
            writer.create(vals)

    def _shopee_wallet_update_completions(self, good, completions):
        for item in good:
            tx = completions.get(item['transaction_id'])
            if not tx:
                continue
            tx._lock_tx()
            with tx._wallet_grant(tx):  # the transaction's metadata only, including on a booked row
                tx._wallet_write({'status': item['status'], 'raw_data': item['raw_data']})
            # sudo: sync actors can read the ledger but need to record the metadata change on this row.
            tx.sudo().message_post(
                body=self.env._('Shopee withdrawal status changed from PENDING to COMPLETED.'),
                subtype_xmlid='mail.mt_note',
            )

    def _shopee_wallet_chain_snapshot(self, items, start_ts):
        """Prepare stored values for validation and set aside eligible status updates."""
        incoming = {item['transaction_id']: item for item in items}
        stored, completions = {}, {}
        for record in self._shopee_wallet_stored(items):
            ref = record.transaction_id
            saved = {
                'amount': record.amount,
                'current_balance': record.current_balance,
                'transaction_fee': record.transaction_fee,
                'transaction_type': record.transaction_type or '',
                'order_sn': record.order_sn or '',
                'create_time': _ts(record.create_time) if record.create_time else None,
                'status': record.status or '',
                'withdrawal_id': record.withdrawal_id or '',
                'extracted_order_sn': (
                    extract_order_sn(record.reason, record.description) if not record.order_sn else ''
                ),
            }
            item = incoming[ref]
            if item['create_time'] >= start_ts and is_withdrawal_completion(saved, item):
                completions[ref] = record
                # Let the status-only change pass the stored check. The row still has to chain.
                saved['status'] = item['status']
            stored[ref] = saved
        return stored, completions

    def _shopee_wallet_store_slice(self, state, items, start_ts, slice_to):
        """Store one fully read and normalized slice; False at a balance break.

        The opening balance is written in the same database transaction as the first ledger rows, so both
        exist or neither does.
        """
        if not state.last_create_time and not state.opening_set:
            # The first checkpoint may still be invisible to a concurrent store editor. Write a new store
            # row version after listing so REPEATABLE READ rejects the stale writer in either commit order.
            self.env.cr.execute(
                'UPDATE omni_store SET write_date = write_date WHERE id = %s', [self.id], log_exceptions=False,
            )
        stored, completions = self._shopee_wallet_chain_snapshot(items, start_ts)
        # sudo: users only read the ledger; the sync alone creates its rows (the company was checked by the settings).
        writer = self.env['omni.shopee.wallet.transaction'].sudo().with_context(mail_create_nolog=True)
        self._shopee_wallet_store_pre_start(writer, items, start_ts, stored)
        items = [item for item in items if item['create_time'] >= start_ts]
        anchor = self._shopee_wallet_anchor(state, items[0], start_ts) if items else None
        anchors = self._shopee_wallet_accepted_anchors(items)
        good, broken, accepted = walk_chain(anchor, items, accepted_refs=anchors, stored=stored)
        self._shopee_wallet_update_completions(good, completions)
        vals = {}
        if good and not state.opening_set:
            vals.update(opening_balance=good[0]['current_balance'] - good[0]['amount'], opening_set=True)
        good_vals = self._shopee_wallet_good_vals(good, stored, accepted, anchors)
        if good_vals:
            writer.create(good_vals)
        if broken is None:
            vals['sync_resume_time'] = _dt(slice_to)
            vals['sync_resume_date'] = fields.Datetime.now()
            if state.break_stored_mismatch and state.break_tx_ref in {
                    str(item['transaction_id']) for item in items}:
                # The mismatch clears only after this pass sees the same transaction with the stored values.
                vals.update(
                    break_stored_mismatch=False, break_count=0, break_tx_ref=False, break_info=False,
                    break_snapshot=False)
            # The durable cursor moves only when the pass is confirmed in _shopee_wallet_finish_sync.
        else:
            vals.update(self._shopee_wallet_break_vals_for(state, broken, good, anchor, stored))
            if state.sync_pass_from:
                # Keep the unconfirmed origin so a later run can still re-read rows before the break.
                vals.update(
                    sync_incomplete=True, sync_resume_time=state.sync_pass_from,
                    sync_resume_date=fields.Datetime.now(), sync_replaying=True,
                    break_unclassified=False, break_accepted_note=False)
            else:
                vals.update(
                    sync_incomplete=True, sync_resume_time=False, sync_resume_date=False,
                    sync_pass_from=False, sync_replaying=False, sync_confirm_until=False,
                    break_unclassified=False, break_accepted_note=False)
        # sudo: the sync state is read-only for users; only the sync moves its watermark and break counters.
        state.sudo().write(vals)
        if broken is None:
            return True
        if state.last_create_time:
            # sudo: insert-only technical worklist for this store's balance check.
            self.env['omni.shopee.wallet.dirty.date'].sudo().create({
                'store_id': self.id, 'date': self._shopee_local_date(state.last_create_time),
            })
        _logger.warning('Shopee store %s: wallet balance chain broken at transaction %s (%s run(s))',
                        self.id, broken['transaction_id'], state.break_count)
        if state.break_count >= BREAK_ALERT_COUNT:
            self.env['omni.shopee.wallet.alert']._notify(
                state, ALERT_BREAK, self._shopee_wallet_break_summary(), escape(state.break_info))
        return False

    def _shopee_wallet_break_summary(self):
        return self.env._('Shopee wallet balance chain broken')
