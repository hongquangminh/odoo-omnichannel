# License OPL-1 or later (https://www.odoo.com/documentation/user/14.0/legal/licenses/licenses.html#odoo-apps).
# pylint: disable=protected-access,no-member,consider-merging-classes-inherited
# pylint: disable=no-name-in-module
# pylint: disable=missing-class-docstring,missing-function-docstring
# pylint: disable=abstract-method,prefer-env-translation,too-many-return-statements
"""Import run identity (spec 2026-10-14, 3.1b): a page runs only if it belongs to the current run and is the
page the run expects next. A stale, requeued or pre-upgrade job is refused before any Shopee call.
"""
from datetime import datetime, timezone
import logging
import uuid

from markupsafe import Markup

from odoo import api, fields, models
from odoo.exceptions import AccessError, UserError
from odoo.tools import html2plaintext

from .. import const, order_sweep

_logger = logging.getLogger(__name__)


class OmniStore(models.Model):
    _inherit = 'omni.store'

    shopee_import_run_id = fields.Char(copy=False, readonly=True)
    shopee_import_run_seq = fields.Integer(copy=False, readonly=True)
    shopee_orders_since = fields.Date(
        string='Shop First Order Date',
        copy=False,
        tracking=True,
        groups='omni_core.group_omni_manager',
        help=('History scan start date for dense-window recovery. Set this to "Shopee Complete History From", '
              "rather than the shop's actual first order date: the Shopee API cannot list very old orders, so an "
              'earlier date prevents automatic dense-window recovery.'),
    )
    shopee_order_history_floor = fields.Date(
        string='Shopee Complete History From',
        copy=False,
        tracking=True,
        groups='omni_core.group_omni_manager',
        help=('Earliest date with evidence (checked against a Seller Center export) that Shopee returns all orders'
              ' by creation date. Cannot be later than "Shop First Order Date". Leave empty without evidence: '
              'dense-window recovery will always need technical attention.'),
    )
    shopee_import_is_held = fields.Boolean(compute='_compute_shopee_import_is_held')

    def _compute_shopee_import_is_held(self):
        for rec in self:
            rec.shopee_import_is_held = bool(rec.id) and rec.channel == 'shopee' and rec._shopee_import_held()

    # -- notifications ------------------------------------------------------------------------------------
    def _shopee_notify(self, activity_type_xmlid, summary, note):
        """One open activity per stable type on the store (a closed one is re-created next time). A text the open to-do
        does not have yet is added to it, so the reasons of several lines are all there. The text is escaped:
        it may hold the message of an exception.
        """
        self.ensure_one()
        activity_type = self.env.ref(activity_type_xmlid)
        summary = self.env._(summary)
        # sudo: sync workers may lack mail.activity read/write ACL on omni.store alerts.
        activity_model = self.env['mail.activity'].sudo()
        activity = activity_model.search([
            ('res_model', '=', self._name),
            ('res_id', '=', self.id),
            ('activity_type_id', '=', activity_type.id),
        ], limit=1)
        html = Markup('<p>%s</p>') % note
        if activity:
            if html2plaintext(html) not in html2plaintext(activity.note or ''):    # the stored note is sanitised
                activity.note = (activity.note or Markup('')) + html
            return None
        admin = self.env.ref('base.user_admin', raise_if_not_found=False)
        user = self.alert_user_ids[:1] or self.create_uid or admin or self.env.user
        return activity_model.create({
            'activity_type_id': activity_type.id,
            'res_model_id': self.env['ir.model']._get_id(self._name),
            'res_id': self.id,
            'user_id': user.id,
            'summary': summary,
            'note': html,
        })

    def _shopee_close_notice(self, activity_type_xmlid):
        """Mark done open activities of this stable type on the store: its cause is gone."""
        self.ensure_one()
        activity_type = self.env.ref(activity_type_xmlid)
        # sudo: sync workers may lack mail.activity write ACL to close store alerts assigned to others.
        self.env['mail.activity'].sudo().search([
            ('res_model', '=', self._name),
            ('res_id', '=', self.id),
            ('activity_type_id', '=', activity_type.id),
        ]).action_feedback(feedback=self.env._('Resolved automatically.'))

    def action_shopee_open_holds(self):
        self.ensure_one()
        action = self.env['ir.actions.act_window']._for_xml_id('omni_shopee.action_omni_shopee_order_import_hold')
        action['domain'] = [('store_id', '=', self.id)]
        return action

    def _shopee_import_log(self, event, message, level='info'):
        self.ensure_one()
        log_lvl = getattr(logging, level.upper(), logging.INFO)
        _logger.log(log_lvl, '%s: [%s] %s', self.name, event, message)

    # -- run identity -------------------------------------------------------------------------------------
    def _shopee_import_held(self):
        self.ensure_one()
        # sudo: import hold rows are read-only for users; check if this store has an active hold.
        return bool(self.env['omni.shopee.import.hold'].sudo().search_count([
            ('store_id', '=', self.id),
            ('state', '=', 'held'),
        ]))

    def _shopee_import_start_run(self):
        """A new run id, written with the job that carries it (same transaction)."""
        self.ensure_one()
        run_id = uuid.uuid4().hex
        self._shopee_import_abandon_scanning()
        self._omni_write_checkpoint({'shopee_import_run_id': run_id, 'shopee_import_run_seq': 1})
        return run_id

    def _shopee_import_abandon_scanning(self):
        # sudo: import hold rows are read-only for users; abandon stale scanning rows for this store.
        self.env['omni.shopee.import.hold'].sudo().search([
            ('store_id', '=', self.id),
            ('state', '=', 'scanning'),
        ]).write({'state': 'abandoned'})

    def _shopee_import_claim_page(self, page_token):
        """The sweep state of the page, or UserError if the page is not the one the current run expects."""
        self.ensure_one()
        if page_token is None:
            raise UserError(self.env._(
                'Store "%s": skipping an import page without a run identifier (job created before the upgrade). '
                'Click "Import Orders Now" on the store or wait for the scheduled action.',
                self.name,
            ))
        try:
            kind, value = order_sweep.decode(page_token)
        except order_sweep.LegacyTokenError:
            raise UserError(self.env._(
                'Store "%(store)s": skipping a legacy import page (%(token)s).',
                store=self.name,
                token=page_token,
            )) from None
        run_id, seq = (value, 1) if kind == 'start' else (value.run_id, value.seq)
        if run_id != self.shopee_import_run_id or seq != self.shopee_import_run_seq:
            raise UserError(self.env._(
                'Store "%(store)s": skipping a stale or completed run page (run %(run)s, page %(seq)s).',
                store=self.name,
                run=run_id,
                seq=seq,
            ))
        return self._shopee_import_first_state(run_id) if kind == 'start' else value

    def _shopee_import_first_state(self, run_id):
        t0 = order_sweep.now_ts()
        time_from = order_sweep.utc_ts(self.last_receive_orders_datetime) if self.last_receive_orders_datetime \
            else t0 - 14 * 86400
        return order_sweep.first_state(run_id, time_from, t0)

    def _shopee_import_finish_page(self, next_state):
        """Last write of a page, in the page's transaction: the next expected page, or no run at all.
        A page of an older run that is still running fails here on the concurrent update of this row.
        """
        self.ensure_one()
        if next_state is None:
            self._omni_write_checkpoint({'shopee_import_run_id': False, 'shopee_import_run_seq': 0})
        else:
            self._omni_write_checkpoint({'shopee_import_run_seq': next_state.seq})

    # -- entry points -------------------------------------------------------------------------------------
    def _omni_import_first_cursor(self, run) -> str | bool:
        if self.channel != 'shopee':
            return super()._omni_import_first_cursor(run)
        run_id = self._shopee_import_start_run()
        return order_sweep.start_token(run_id)

    def _omni_import_cursor_moved(self, old, new) -> bool:
        if self.channel != 'shopee':
            return super()._omni_import_cursor_moved(old, new)
        if not new:
            return False
        if not old:
            return True
        try:
            old_kind, old_val = order_sweep.decode(old)
            new_kind, new_val = order_sweep.decode(new)
        except (order_sweep.LegacyTokenError, ValueError, TypeError):
            return super()._omni_import_cursor_moved(old, new)

        old_state = self._shopee_import_first_state(old_val) if old_kind == 'start' else old_val
        new_state = self._shopee_import_first_state(new_val) if new_kind == 'start' else new_val

        if not isinstance(old_state, order_sweep.SweepState) or not isinstance(new_state, order_sweep.SweepState):
            return super()._omni_import_cursor_moved(old, new)

        if old_state == new_state:
            return False

        old_lo, _ = order_sweep.window(old_state)
        new_lo, _ = order_sweep.window(new_state)

        return bool(new_lo > old_lo or new_state.seq > old_state.seq)

    def _omni_receive_orders_start(self, *, sync_user=None):
        if self.channel != 'shopee':
            return super()._omni_receive_orders_start(sync_user=sync_user)
        if not self.is_order_import_enabled:
            return False
        if self._shopee_import_held():
            _logger.info('Store "%s": skipping automatic import because a dense-window checkpoint is held.', self.name)
            return False
        if self._omni_receive_orders_run_in_progress():
            _logger.info('Store "%s": skipping automatic import because the previous run is still running in the '
                         'background.', self.name)
            return True
        return super()._omni_receive_orders_start(sync_user=sync_user)

    def action_omni_import_orders_now(self):
        self.ensure_one()
        self.check_access('read')
        if self.channel == 'shopee':
            if self._shopee_import_held():
                raise UserError(self.env._(
                    'Store "%s": order import is held at a dense window. Open "Recover Dense Windows" to resolve '
                    'it first.',
                    self.name,
                ))
            if self._omni_receive_orders_run_in_progress():
                raise UserError(self.env._(
                    'Store "%s": an order import is already running in the background; wait for it '
                    'to finish.', self.name
                ))
        return super().action_omni_import_orders_now()

    def _omni_import_resume_after(self, run, adapter) -> datetime | None:
        if self.channel != 'shopee':
            return super()._omni_import_resume_after(run, adapter)
        if adapter.run_is_held() is True:
            return None
        end = adapter.run_end_datetime()
        if isinstance(end, datetime):
            if not self.last_receive_orders_datetime or end > self.last_receive_orders_datetime:
                return end
        return None

    @api.private
    def _omni_checkpoint_fields(self) -> set[str]:
        fields_set = super()._omni_checkpoint_fields()
        if self.channel == 'shopee':
            fields_set.update({
                'shopee_import_run_id',
                'shopee_import_run_seq',
            })
        return fields_set

    @api.private
    def _shopee_recovery_step(self, line_id, chain_id, seq):
        """Execute one bounded piece of recovery for a hold line with checked store access."""
        self.ensure_one()
        self.sudo(False).check_access('read')
        # sudo: hold lines are read-only for users; load line after verifying store read access and ownership.
        line = self.env['omni.shopee.import.hold.line'].sudo().browse(line_id)
        line.ensure_one()
        if line.store_id.id != self.id:
            raise AccessError(self.env._('The recovery line does not belong to this store.'))
        if line.state != 'open' or line.recovery_chain_id != chain_id or line.recovery_seq != seq:
            raise UserError(self.env._(
                'Skipping a stale or completed recovery step (line %(line)s, chain %(chain)s, step %(seq)s).',
                line=line.id,
                chain=chain_id,
                seq=seq,
            ))
        if line.recovery_phase == 'done':
            line.recovery_seq = seq + 1
            line._shopee_recovery_evaluate()
            line._shopee_recovery_next()
            return
        step = {
            'cursor': line._shopee_recovery_cursor,
            'classify': line._shopee_recovery_classify_step,
            'history': line._shopee_recovery_history,
        }[line.recovery_phase]
        line.write(dict(step(), recovery_seq=seq + 1))
        line._shopee_recovery_enqueue()

    @api.private
    def _shopee_release_hold(self, hold_id):
        """Release a held run when all lines are resolved, writing checkpoints through the checked interface."""
        self.ensure_one()
        self.sudo(False).check_access('read')
        # sudo: import hold rows are read-only for users; load hold after verifying store read access.
        hold = self.env['omni.shopee.import.hold'].sudo().browse(hold_id)
        hold.ensure_one()
        if hold.store_id.id != self.id:
            raise AccessError(self.env._('The held import does not belong to this store.'))
        hold.release_checks += 1
        if hold.state != 'held':
            return False
        if hold._shopee_reopen_stale():
            return False
        if hold.line_ids.filtered(lambda line: line.state != 'resolved'):
            return False
        resume_base = hold.t0 - const.ORDER_LIST_RUN_END_MARGIN
        after_windows = max(hold.line_ids.mapped('hi')) + 1 if hold.line_ids else resume_base
        target_ts = max(min(hold.t0 - 1, resume_base), after_windows)
        target = datetime.fromtimestamp(target_ts, tz=timezone.utc).replace(tzinfo=None)
        checkpoint_vals = {
            'shopee_import_run_id': False,
            'shopee_import_run_seq': 0,
        }
        if not self.last_receive_orders_datetime or self.last_receive_orders_datetime < target:
            checkpoint_vals['last_receive_orders_datetime'] = target
        self.sudo(False)._omni_write_checkpoint(checkpoint_vals)
        hold.state = 'resolved'
        # sudo: import hold rows are read-only for users; check if any remaining held runs exist.
        if not self.env['omni.shopee.import.hold'].sudo().search_count([
            ('store_id', '=', self.id), ('state', '=', 'held')
        ]):
            self._shopee_close_notice(const.HOLD_ACTIVITY_TYPE)
        self._shopee_import_log(
            'run.released',
            f'run {hold.run_id}: dense windows recovered, resume date {self.last_receive_orders_datetime}',
        )
        return True
