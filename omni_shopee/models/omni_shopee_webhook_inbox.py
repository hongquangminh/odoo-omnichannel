# License OPL-1 or later (https://www.odoo.com/documentation/user/14.0/legal/licenses/licenses.html#odoo-apps).
"""Durable receipt and transactional dispatch of authenticated Shopee pushes."""

import hashlib
import json
import logging
from datetime import timedelta

from psycopg2 import DatabaseError, errorcodes

from odoo import api, fields, models
from odoo.exceptions import UserError
from odoo.tools import SQL

# queue_job is provided by the Odoo addons path at runtime.
# pylint: disable-next=import-error,no-name-in-module
from odoo.addons.queue_job.exception import BaseQueueJobError

_logger = logging.getLogger(__name__)

_KEY_FIELDS = {
    3: ('ordersn', 'status', 'update_time', 'completed_scenario'),
    4: ('ordersn', 'package_number', 'tracking_no', 'update_time'),
}
_PREFIX = 'omni_shopee.inbox_'


def canonical_payload(data):
    """Serialize JSON without envelope metadata or unstable object key order."""
    return json.dumps(data, ensure_ascii=False, sort_keys=True, separators=(',', ':'), allow_nan=False)


def _key_value(value):
    """Keep scalar business fields unambiguous in the delimited event key."""
    if isinstance(value, str):
        return value.strip().replace('%', '%25').replace('|', '%7C')
    if isinstance(value, int) and not isinstance(value, bool):
        return str(value)
    return ''


def _event_key(code, data, canonical):
    """Hash known business fields unless required fields are absent."""
    values = [_key_value(data.get(field)) for field in _KEY_FIELDS.get(code, ())]
    if values and values[0] and values[2 if code == 4 else 1]:
        message = f"v1|{code}|{'|'.join(values)}"
    else:
        if code in _KEY_FIELDS:
            # Do not log user data or values from an unrecognized format.
            _logger.warning('Shopee webhook event key falls back to payload hash for code %s', code)
        message = f'v1h|{code}|{canonical}'
    return hashlib.sha256(message.encode()).hexdigest()


# Odoo supplies BaseModel.onchange through its registry.
# pylint: disable-next=abstract-method
class ShopeeWebhookInboxAdmission(models.Model):
    """A singleton write fences concurrent admissions under repeatable read."""

    _name = 'omni.shopee.webhook.inbox.admission'
    _description = 'Shopee Webhook Inbox Admission'
    _log_access = False

    touched_at = fields.Datetime()


# pylint: disable-next=abstract-method
class ShopeeWebhookInbox(models.Model):
    """Keep proof of acceptance after releasing the payload."""

    _name = 'omni.shopee.webhook.inbox'
    _description = 'Shopee Webhook Inbox'
    _log_access = False
    _rec_name = 'event_key'

    store_id = fields.Many2one('omni.store', required=True, ondelete='restrict')
    code = fields.Integer(required=True)
    event_key = fields.Char(required=True, size=64)
    event_key_version = fields.Integer(required=True, default=1)
    payload = fields.Json()
    state = fields.Selection([('pending', 'Pending'), ('done', 'Done'), ('failed', 'Failed')],
                             required=True, default='pending')
    received_at = fields.Datetime(required=True, default=fields.Datetime.now)
    next_attempt_at = fields.Datetime(required=True, default=fields.Datetime.now)
    done_at = fields.Datetime()
    attempts = fields.Integer(default=0)
    error_type = fields.Char()

    _store_key_unique = models.Constraint(
        'UNIQUE(store_id, event_key)', 'Each Shopee event must be unique per store.',
    )
    _pending_idx = models.Index("(next_attempt_at, id) WHERE state = 'pending'")
    _state_done_idx = models.Index('(state, done_at)')

    @api.model
    def _limit(self, name, default):
        value = self.env['ir.config_parameter'].sudo().get_int(f'{_PREFIX}{name}', default)
        return value if value > 0 else default

    @api.model
    def _enabled(self):
        return self.env['ir.config_parameter'].sudo().get_bool(f'{_PREFIX}enabled', False)

    @api.model
    def _try_lock_admission(self):
        """Fence other writers without letting Odoo retry a stale snapshot in HTTP."""
        gate = self.env.ref('omni_shopee.webhook_inbox_admission')
        cr = self.env.cr
        try:
            with cr.savepoint(flush=False):
                cr.execute(SQL(
                    "SELECT id FROM omni_shopee_webhook_inbox_admission WHERE id = %s FOR UPDATE NOWAIT", gate.id,
                ), log_exceptions=False)
                # A write forces an old repeatable-read snapshot to retry on the
                # next delivery. Dispatch can only decrease backlog concurrently.
                cr.execute(SQL(
                    "UPDATE omni_shopee_webhook_inbox_admission "
                    "SET touched_at = clock_timestamp() AT TIME ZONE 'UTC' WHERE id = %s", gate.id,
                ), log_exceptions=False)
        except DatabaseError as exc:
            if exc.pgcode not in (errorcodes.LOCK_NOT_AVAILABLE, errorcodes.SERIALIZATION_FAILURE):
                raise
            return False
        return True

    @api.model
    def _accept(self, store, code, payload, canonical):
        """Admit a new event or acknowledge a duplicate. Return a retry delay if full or busy."""
        key = _event_key(code, payload, canonical)
        if self.search_count([('store_id', '=', store.id), ('event_key', '=', key)], limit=1):
            return None

        table = SQL.identifier(self._table)
        if not self._try_lock_admission():
            return self._limit('backpressure_retry_seconds', 300)
        limit = self._limit('pending_hard_limit', 50000)
        self.env.cr.execute(SQL(
            "SELECT count(*) FROM (SELECT 1 FROM %s WHERE state = 'pending' LIMIT %s) pending",
            table, limit,
        ))
        pending, = self.env.cr.fetchone()
        if pending >= limit:
            return self._limit('backpressure_retry_seconds', 300)

        now = fields.Datetime.now()
        self.env.cr.execute(SQL(
            "INSERT INTO %s (store_id, code, event_key, event_key_version, payload, state, received_at, "
            "next_attempt_at, attempts) VALUES (%s, %s, %s, 1, %s::jsonb, 'pending', %s, %s, 0) "
            "ON CONFLICT (store_id, event_key) DO NOTHING RETURNING id",
            table, store.id, code, key, canonical, now, now,
        ))
        inserted = self.env.cr.fetchone()
        # An insert can race the end of a cron run, after the worker's snapshot
        # but before it commits. Nudge again as backlog grows instead of relying
        # on the first event of an empty inbox and the minute fallback.
        if inserted and pending % min(25, self._limit('batch_size', 50)) == 0:
            # pylint: disable-next=protected-access
            self.env.ref('omni_shopee.ir_cron_shopee_webhook_inbox')._trigger()
        return None

    def _dispatch_event(self):
        """Reuse the dispatcher within the store's company and finish atomically."""
        self.ensure_one()
        store = self.store_id.with_company(self.store_id.company_id)
        # pylint: disable-next=protected-access
        store.with_context(shopee_webhook_inbox=True)._shopee_dispatch_webhook_event(self.code, self.payload)
        self.write({
            'state': 'done', 'done_at': fields.Datetime.now(), 'payload': False, 'error_type': False,
        })

    def _record_failure(self, exception):
        """Persist retry metadata after the dispatch savepoint rolls back."""
        self.ensure_one()
        attempts = self.attempts + 1
        max_attempts = self._limit('max_attempts', 5)
        delay = min(self._limit('retry_base_seconds', 30) * 2 ** min(attempts - 1, 30),
                    self._limit('retry_max_seconds', 900))
        failed = attempts >= max_attempts
        now = fields.Datetime.now()
        self.write({
            'attempts': attempts, 'state': 'failed' if failed else 'pending',
            'next_attempt_at': now if failed else now + timedelta(seconds=delay),
            'error_type': type(exception).__name__,
        })
        if failed:
            _logger.error('Shopee inbox event %s reached its retry limit (%s)', self.id, type(exception).__name__)

    @api.model
    def _dispatch_batch(self):
        """Claim one bounded batch; a failed event cannot roll back its neighbors."""
        self.flush_model()
        self.env.cr.execute(SQL(
            "SELECT id FROM %s WHERE state = 'pending' AND next_attempt_at <= %s "
            "ORDER BY id LIMIT %s FOR UPDATE SKIP LOCKED",
            SQL.identifier(self._table), fields.Datetime.now(), min(50, self._limit('batch_size', 50)),
        ))
        rows = self.browse([record_id for record_id, in self.env.cr.fetchall()])
        for event in rows:
            try:
                with self.env.cr.savepoint():
                    # pylint: disable-next=protected-access
                    event._dispatch_event()
            except (
                BaseQueueJobError, DatabaseError, UserError, RuntimeError, LookupError, ValueError, TypeError,
            ) as exc:
                if getattr(exc, 'pgcode', None) in (
                    errorcodes.SERIALIZATION_FAILURE, errorcodes.DEADLOCK_DETECTED, errorcodes.LOCK_NOT_AVAILABLE,
                ):
                    # The outer retry must take a fresh snapshot.
                    raise
                # pylint: disable-next=protected-access
                event._record_failure(exc)
        return len(rows)

    @api.model
    def _cron_dispatch(self):
        """Continue immediately when more due records remain."""
        processed = self._dispatch_batch()
        remaining = self.search_count([
            ('state', '=', 'pending'), ('next_attempt_at', '<=', fields.Datetime.now()),
        ])
        # pylint: disable-next=protected-access
        self.env['ir.cron']._commit_progress(processed, remaining=remaining)

    @api.model
    def _cron_cleanup(self):
        """Purge completed receipts in bounded, committed batches."""
        cutoff = fields.Datetime.now() - timedelta(days=self._limit('retention_days', 7))
        domain = [('state', '=', 'done'), ('done_at', '<', cutoff)]
        batch = self.search(domain, order='done_at, id', limit=self._limit('cleanup_batch_size', 1000))
        batch.unlink()
        # pylint: disable-next=protected-access
        self.env['ir.cron']._commit_progress(len(batch), remaining=self.search_count(domain))

    @api.model
    def _cron_monitor(self):
        """Report aged or growing backlog without reading webhook payloads."""
        now = fields.Datetime.now()
        pending = self.search([('state', '=', 'pending')], order='received_at, id', limit=1)
        pending_count = self.search_count([('state', '=', 'pending')])
        age = (now - pending.received_at).total_seconds() if pending else 0
        if age > self._limit('pending_critical_age_seconds', 900):
            _logger.error('Shopee webhook inbox pending age is critical: %d seconds', age)
        elif age > self._limit('pending_warn_age_seconds', 300):
            _logger.warning('Shopee webhook inbox oldest pending receipt: %d seconds', age)
        if pending_count > self._limit('pending_warn_count', 5000):
            _logger.warning('Shopee webhook inbox has %d pending receipts', pending_count)
        if self.search_count([('state', '=', 'failed'), ('next_attempt_at', '<',
                              now - timedelta(seconds=self._limit('failed_alert_age_seconds', 86400)))], limit=1):
            _logger.error('Shopee webhook inbox has aged failed receipts')
