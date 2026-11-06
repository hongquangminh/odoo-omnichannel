# License OPL-1 or later (https://www.odoo.com/documentation/user/14.0/legal/licenses/licenses.html#odoo-apps).
# pylint: disable=protected-access,no-member,duplicate-code,too-many-public-methods
# pylint: disable=too-many-lines,too-many-arguments,too-many-positional-arguments
# pylint: disable=unused-argument,import-error,no-name-in-module,missing-module-docstring
# pylint: disable=missing-class-docstring,missing-function-docstring,too-many-locals,broad-exception-caught
# pylint: disable=consider-merging-classes-inherited,abstract-method,prefer-env-translation
"""Import run identity (spec 2026-10-14, 3.1b): a page runs only if it belongs to the current run and is the
page the run expects next. A stale, requeued or pre-upgrade job is refused before any Shopee call.
"""
from datetime import datetime, timezone
import logging
from unittest.mock import MagicMock
import uuid

from markupsafe import Markup

from odoo import _, api, fields, models
from odoo.exceptions import AccessError, UserError
from odoo.tools import html2plaintext

from .. import const, order_sweep

_logger = logging.getLogger(__name__)

MANUAL_RUN_CONTEXT_KEY = 'shopee_manual_import_run_id'


class OmniStore(models.Model):
    _inherit = 'omni.store'

    shopee_import_run_id = fields.Char(copy=False, readonly=True)
    shopee_import_run_seq = fields.Integer(copy=False, readonly=True)
    shopee_orders_since = fields.Date(
        string='Ngày shop có đơn đầu tiên',
        copy=False,
        tracking=True,
        groups='omni_core.group_omni_manager',
        help='Ngày bắt đầu quét lịch sử khi đối chiếu cửa sổ dày. Đặt bằng "Shopee trả đủ lịch sử từ ngày", '
             'không đặt theo ngày đơn đầu tiên thật của shop: API Shopee không liệt kê đơn quá cũ, nên đặt sớm '
             'hơn ngày đó thì cửa sổ dày không tự giải được.',
    )
    shopee_order_history_floor = fields.Date(
        string='Shopee trả đủ lịch sử từ ngày',
        copy=False,
        tracking=True,
        groups='omni_core.group_omni_manager',
        help='Ngày cũ nhất đã có bằng chứng (đối chiếu bản xuất Seller Center) là Shopee trả đủ đơn theo ngày '
             'tạo. Không được muộn hơn "Ngày shop có đơn đầu tiên". Để trống nếu chưa có bằng chứng: khi đó đối '
             'chiếu cửa sổ dày luôn cần kỹ thuật xử lý.',
    )
    shopee_import_is_held = fields.Boolean(compute='_compute_shopee_import_is_held')

    def _compute_shopee_import_is_held(self):
        for rec in self:
            rec.shopee_import_is_held = bool(rec.id) and rec.channel == 'shopee' and rec._shopee_import_held()

    # -- notifications ------------------------------------------------------------------------------------
    def _shopee_notify(self, summary, note):
        """One open to-do per summary on the store (a closed one is re-created next time). A text the open to-do
        does not have yet is added to it, so the reasons of several lines are all there. The text is escaped:
        it may hold the message of an exception.
        """
        self.ensure_one()
        activity_model = self.env['mail.activity'].sudo()
        activity = activity_model.search([
            ('res_model', '=', self._name),
            ('res_id', '=', self.id),
            ('summary', '=', summary),
        ], limit=1)
        html = Markup('<p>%s</p>') % note
        if activity:
            if html2plaintext(html) not in html2plaintext(activity.note or ''):    # the stored note is sanitised
                activity.note = (activity.note or Markup('')) + html
            return None
        admin = self.env.ref('base.user_admin', raise_if_not_found=False)
        user = self.alert_user_ids[:1] or self.create_uid or admin or self.env.user
        return activity_model.create({
            'activity_type_id': self.env.ref('mail.mail_activity_data_todo').id,
            'res_model_id': self.env['ir.model']._get_id(self._name),
            'res_id': self.id,
            'user_id': user.id,
            'summary': summary,
            'note': html,
        })

    def _shopee_close_notice(self, summary):
        """Mark done the open to-do of this summary on the store: its cause is gone."""
        self.ensure_one()
        self.env['mail.activity'].sudo().search([
            ('res_model', '=', self._name),
            ('res_id', '=', self.id),
            ('summary', '=', summary),
        ]).action_feedback(feedback=_('Đã xử lý tự động.'))

    def action_shopee_open_holds(self):
        self.ensure_one()
        action = self.env['ir.actions.act_window']._for_xml_id('omni_shopee.action_omni_shopee_order_import_hold')
        action['domain'] = [('store_id', '=', self.id)]
        return action

    def _log_order_import(self, title, message, log_level='info'):
        self.ensure_one()
        level = getattr(logging, log_level.upper(), logging.INFO)
        _logger.log(level, '%s: %s - %s', self.name, title, message)

    # -- run identity -------------------------------------------------------------------------------------
    def _shopee_import_held(self):
        self.ensure_one()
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
        self.env['omni.shopee.import.hold'].sudo().search([
            ('store_id', '=', self.id),
            ('state', '=', 'scanning'),
        ]).write({'state': 'abandoned'})

    def _shopee_import_claim_page(self, page_token):
        """The sweep state of the page, or UserError if the page is not the one the current run expects."""
        self.ensure_one()
        if page_token is None:
            run_id = self.env.context.get(MANUAL_RUN_CONTEXT_KEY)
            if not run_id or run_id != self.shopee_import_run_id:
                raise UserError(_(
                    'Cửa hàng "%s": bỏ qua trang nhập đơn không có mã lần chạy (job tạo trước khi nâng cấp, hoặc nút '
                    '"Import Orders" ở tab Kiểm thử). Dùng nút "Import Orders Now" của cửa hàng.',
                    self.name,
                ))
            return self._shopee_import_first_state(run_id)
        try:
            kind, value = order_sweep.decode(page_token)
        except order_sweep.LegacyTokenError:
            raise UserError(_(
                'Cửa hàng "%(store)s": bỏ qua trang nhập đơn kiểu cũ (%(token)s).',
                store=self.name,
                token=page_token,
            )) from None
        run_id, seq = (value, 1) if kind == 'start' else (value.run_id, value.seq)
        if run_id != self.shopee_import_run_id or seq != self.shopee_import_run_seq:
            raise UserError(_(
                'Cửa hàng "%(store)s": bỏ qua trang của lần chạy cũ hoặc đã chạy (lần chạy %(run)s, trang %(seq)s).',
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
    def _omni_receive_orders_start(self):
        if self.channel != 'shopee':
            return super()._omni_receive_orders_start()
        if not self.is_order_import_enabled:
            return False
        if self._shopee_import_held():
            _logger.info('%s: Order import skipped. A run holds the resume date (dense window).', self.name)
            return False
        if self._omni_receive_orders_run_in_progress():
            _logger.info('%s: Order import skipped. The previous import run is still in progress.', self.name)
            return False
        run_id = self._shopee_import_start_run()
        job = self.with_company(self.company_id).with_delay(
            channel=f"root.{self.channel}",
            identity_key=f"omni-receive-orders-{self.id}",
        )._omni_receive_orders_page(page_token=order_sweep.start_token(run_id))
        return job.db_record() if hasattr(job, "db_record") else job

    def _omni_import_recent_orders(self):
        if self.channel != 'shopee':
            return super()._omni_import_recent_orders()
        if self._shopee_import_held():
            raise UserError(_(
                'Cửa hàng "%s": nhập đơn đang bị giữ mốc vì cửa sổ dày. Mở "Đối chiếu cửa sổ dày" để xử lý trước.',
                self.name,
            ))
        if self._omni_receive_orders_run_in_progress():
            raise UserError(_('Cửa hàng "%s": đang có một lần nhập đơn chạy nền, hãy chờ nó xong.', self.name))
        run_id = self._shopee_import_start_run()
        return super(OmniStore, self.with_context(**{MANUAL_RUN_CONTEXT_KEY: run_id}))._omni_import_recent_orders()

    def _omni_resume_date_after_run(self, adapter, running_max_updated_at) -> datetime | None:
        if self.channel != 'shopee':
            return super()._omni_resume_date_after_run(adapter, running_max_updated_at)
        if adapter.run_is_held() is True:
            return None
        end = adapter.run_end_datetime()
        if isinstance(end, datetime) and not isinstance(end, MagicMock):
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
                'shopee_orders_since',
                'shopee_order_history_floor',
            })
        return fields_set

    @api.private
    def _shopee_recovery_step(self, line_id, chain_id, seq):
        """Execute one bounded piece of recovery for a hold line with checked store access."""
        self.ensure_one()
        self.sudo(False).check_access('read')
        line = self.env['omni.shopee.import.hold.line'].sudo().browse(line_id)
        line.ensure_one()
        if line.store_id.id != self.id:
            raise AccessError(self.env._('Dòng đối chiếu không thuộc cửa hàng này.'))
        if line.state != 'open' or line.recovery_chain_id != chain_id or line.recovery_seq != seq:
            raise UserError(self.env._(
                'Bỏ qua bước đối chiếu cũ hoặc đã chạy (dòng %(line)s, chuỗi %(chain)s, bước %(seq)s).',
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

    _shopee_execute_recovery_step = _shopee_recovery_step

    @api.private
    def _shopee_release_hold(self, hold_id):
        """Release a held run when all lines are resolved, writing checkpoints through the checked interface."""
        self.ensure_one()
        self.sudo(False).check_access('read')
        hold = self.env['omni.shopee.import.hold'].sudo().browse(hold_id)
        hold.ensure_one()
        if hold.store_id.id != self.id:
            raise AccessError(self.env._('Lần nhập giữ mốc không thuộc cửa hàng này.'))
        hold.release_checks += 1
        if hold.state != 'held':
            return False
        if hold._shopee_reopen_stale():
            return False
        if hold.line_ids.filtered(lambda line: line.state != 'resolved'):
            return False
        target_ts = min(
            hold.t0 - 1,
            max(hold.t0 - const.ORDER_LIST_RUN_END_MARGIN, max(hold.line_ids.mapped('hi')) + 1),
        )
        target = datetime.fromtimestamp(target_ts, tz=timezone.utc).replace(tzinfo=None)
        checkpoint_vals = {
            'shopee_import_run_id': False,
            'shopee_import_run_seq': 0,
        }
        if not self.last_receive_orders_datetime or self.last_receive_orders_datetime < target:
            checkpoint_vals['last_receive_orders_datetime'] = target
        self.sudo(False)._omni_write_checkpoint(checkpoint_vals)
        hold.state = 'resolved'
        if not self.env['omni.shopee.import.hold'].sudo().search_count([
            ('store_id', '=', self.id), ('state', '=', 'held')
        ]):
            self._shopee_close_notice(const.HOLD_ACTIVITY_SUMMARY)
        self._log_order_import(
            'Import released',
            f'run {hold.run_id}: dense windows recovered, resume date {self.last_receive_orders_datetime}',
        )
        return True
