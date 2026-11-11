# License OPL-1 or later (https://www.odoo.com/documentation/user/14.0/legal/licenses/licenses.html#odoo-apps).
# pylint: disable=protected-access,no-member,duplicate-code,too-many-public-methods
# pylint: disable=too-many-lines,too-many-arguments,too-many-positional-arguments
# pylint: disable=unused-argument,import-error,no-name-in-module,missing-module-docstring
# pylint: disable=missing-class-docstring,missing-function-docstring,too-many-locals,broad-exception-caught
# pylint: disable=abstract-method,prefer-env-translation,translation-not-lazy
# pylint: disable=try-except-raise
"""Orders not imported because of the ship cut-off (spec 9.1)."""
from datetime import datetime, timedelta, timezone
import logging

import psycopg2.errors

from odoo import api, fields, models, _
from odoo.exceptions import AccessError, UserError

from odoo.addons.queue_job.exception import RetryableJobError

from .. import ship_cutoff

_logger = logging.getLogger(__name__)

REASONS = [
    ('shipped_before_cutoff', 'Đã giao vận chuyển trước mốc cắt'),
    ('unknown_ship_time', 'Đã giao, không rõ giờ lấy hàng'),
    ('multi_package', 'Đơn nhiều kiện hàng'),
]
STATES = [
    ('pending_review', 'Chờ đối chiếu'),
    ('auto_legacy', 'Hệ thống cũ (tự động)'),
    ('confirmed_legacy', 'Hệ thống cũ (KT xác nhận)'),
    ('import_requested', 'Đã yêu cầu nhập vào Odoo'),
]
IMPORT_STATUSES = [
    ('waiting', 'Đang chờ lấy dữ liệu'),
    ('fetch_failed', 'Lỗi lấy dữ liệu'),
    ('failed_create_order', 'Lỗi tạo đơn bán'),
    ('failed_pipeline', 'Lỗi xử lý đơn'),
    ('in_progress', 'Đang xử lý'),
    ('imported', 'Đã nhập'),
]
REOPEN_STATES = ('pending_review', 'auto_legacy')
LEGACY_STATES = ('auto_legacy', 'confirmed_legacy')
ACCOUNTANT_GROUP = 'account.group_account_user'
REVIEW_OVERDUE_DAYS = 7


class OmniShopeeOrderSkipped(models.Model):
    _name = 'omni.shopee.order.skipped'
    _description = 'Đơn Shopee bỏ qua khi chuyển hệ thống'
    _inherit = ['mail.thread']
    _order = 'first_seen desc, id desc'
    _rec_name = 'order_sn'
    _check_company_auto = True

    _store_order_uniq = models.Constraint(
        'unique(store_id, order_sn)',
        'Mỗi đơn Shopee chỉ có một dòng trong danh sách bỏ qua.',
    )

    store_id = fields.Many2one(
        comodel_name='omni.store', string='Cửa hàng', required=True, index=True, ondelete='cascade',
        readonly=True, check_company=True)
    company_id = fields.Many2one(
        'res.company', string='Company', related='store_id.company_id', store=True, readonly=True, index=True)
    order_sn = fields.Char(string='Mã đơn Shopee', required=True, index=True, readonly=True)
    reason = fields.Selection(REASONS, string='Lý do', required=True, readonly=True)
    order_status = fields.Char(string='Trạng thái Shopee', readonly=True)
    pickup_done_time = fields.Datetime(string='Giờ lấy hàng', readonly=True)
    first_seen = fields.Datetime(string='Thấy lần đầu', required=True, default=fields.Datetime.now, readonly=True)
    last_seen = fields.Datetime(string='Thấy lần cuối', readonly=True)
    state = fields.Selection(STATES, string='Kết luận', required=True, tracking=True, readonly=True)
    legacy_confirmed_by = fields.Many2one('res.users', string='KT xác nhận', readonly=True)
    legacy_confirmed_at = fields.Datetime(string='Thời điểm xác nhận', readonly=True)
    legacy_evidence = fields.Text(string='Căn cứ đối chiếu', readonly=True)
    import_requested_by = fields.Many2one('res.users', string='Người yêu cầu nhập', readonly=True)
    import_requested_at = fields.Datetime(string='Thời điểm yêu cầu nhập', readonly=True)
    import_fetch_error = fields.Text(string='Lỗi lấy dữ liệu', readonly=True)
    input_record_id = fields.Many2one(
        comodel_name='omni.input.record', string='Bản ghi đầu vào', compute='_compute_input_record_id')
    input_file_id = fields.Many2one(
        comodel_name='omni.input.record', string='File đầu vào', compute='_compute_input_record_id')
    import_status = fields.Selection(
        IMPORT_STATUSES, string='Tiến độ nhập', compute='_compute_import_status')
    input_record_last_error = fields.Text(
        string='Lỗi xử lý file đầu vào', compute='_compute_import_status',
        help='Lỗi chi tiết từ job tạo đơn bán của file đầu vào.')
    order_state_error = fields.Text(
        string='Lỗi xử lý trạng thái đơn', compute='_compute_import_status',
        help='Lỗi chi tiết từ bước xử lý trạng thái của đơn bán.')
    is_review_overdue = fields.Boolean(string='Chờ đối chiếu quá 7 ngày', compute='_compute_is_review_overdue')

    def write(self, vals):
        if not self.env.su:
            raise AccessError(_('Không được sửa trực tiếp danh sách đơn bỏ qua.'))
        return super().write(vals)

    @api.private
    def _shopee_lookup_input_records(self):
        """Checked private helper: return map (store_id, order_sn) -> input_record_id."""
        self.sudo(False).check_access('read')
        records = self.env['omni.input.record'].sudo().search([
            ('store_id', 'in', self.store_id.ids),
            ('name', 'in', self.mapped('order_sn')),
        ])
        return {(r.store_id.id, r.name): r.id for r in records}

    @api.private
    def _compute_input_record_id(self):
        self.sudo(False).check_access('read')
        by_key = self._shopee_lookup_input_records()
        for rec in self:
            rec_id = by_key.get((rec.store_id.id, rec.order_sn), False)
            rec.input_record_id = rec_id
            rec.input_file_id = rec_id

    @api.private
    def _shopee_lookup_import_status_data(self):
        """Checked private helper: return map row_id -> (status, last_error, state_error)."""
        self.sudo(False).check_access('read')
        result = {}
        for rec in self:
            if rec.state != 'import_requested':
                result[rec.id] = (False, False, False)
                continue
            input_rec = rec.input_record_id.sudo()
            order = input_rec.order_id if input_rec else False
            last_error = (input_rec and input_rec.last_error) or False
            state_error = (order and order.omni_state_error) or False

            if not input_rec:
                status = 'fetch_failed' if rec.import_fetch_error else 'waiting'
            elif order and order.omni_state_error:
                status = 'failed_pipeline'
            elif not order and input_rec.state == 'failed':
                status = 'failed_create_order'
            elif order and input_rec.state == 'done':
                status = 'imported'
            else:
                status = 'in_progress'
            result[rec.id] = (status, last_error, state_error)
        return result

    @api.private
    def _compute_import_status(self):
        self.sudo(False).check_access('read')
        status_data = self._shopee_lookup_import_status_data()
        for rec in self:
            status, last_error, state_error = status_data.get(rec.id, (False, False, False))
            rec.import_status = status
            rec.input_record_last_error = last_error
            rec.order_state_error = state_error

    def _compute_is_review_overdue(self):
        limit = fields.Datetime.now() - timedelta(days=REVIEW_OVERDUE_DAYS)
        for rec in self:
            rec.is_review_overdue = bool(rec.state == 'pending_review' and rec.first_seen and rec.first_seen < limit)

    def _shopee_check_operational(self):
        """Operational actions: Omni User or Omni Manager."""
        if not (self.env.user.has_group('omni_core.group_omni_user')
                or self.env.user.has_group('omni_core.group_omni_manager')):
            raise AccessError(_('Chỉ người dùng Omni hoặc quản trị viên được thực hiện thao tác này.'))
        self.sudo(False).check_access('read')

    def _shopee_check_accountant(self):
        """Accounting decisions: Accountant or Omni Manager."""
        if not (self.env.user.has_group(ACCOUNTANT_GROUP)
                or self.env.user.has_group('omni_core.group_omni_manager')):
            raise AccessError(_('Chỉ kế toán hoặc quản trị viên được thực hiện thao tác này.'))
        self.sudo(False).check_access('read')

    def action_open_confirm_wizard(self):
        return self._shopee_confirm_wizard_action('confirm')

    def action_open_unconfirm_wizard(self):
        return self._shopee_confirm_wizard_action('unconfirm')

    def _shopee_confirm_wizard_action(self, mode):
        self._shopee_check_accountant()
        return {
            'type': 'ir.actions.act_window',
            'res_model': 'omni.shopee.order.skipped.confirm',
            'views': [(False, 'form')],
            'target': 'new',
            'context': {
                'default_mode': mode,
                'default_skipped_ids': self.ids,
            },
        }

    def _shopee_confirm_legacy(self, evidence):
        """KT checked legacy system: lock the row."""
        self._shopee_check_accountant()
        evidence = (evidence or '').strip()
        if not evidence:
            raise UserError(_('Nhập căn cứ đối chiếu (ví dụ số chứng từ xuất kho hoặc doanh thu ở hệ thống cũ).'))
        wrong = self.filtered(lambda r: r.state not in REOPEN_STATES)
        if wrong:
            raise UserError(_('Chỉ xác nhận được đơn đang chờ đối chiếu hoặc thuộc hệ thống cũ (tự động): %s')
                            % ', '.join(wrong.mapped('order_sn')))
        self.sudo().write({'state': 'confirmed_legacy', 'legacy_confirmed_by': self.env.uid,
                           'legacy_confirmed_at': fields.Datetime.now(), 'legacy_evidence': evidence})
        for rec in self.sudo():
            rec.message_post(body=_('Xác nhận thuộc hệ thống cũ. Căn cứ: %s') % evidence,
                             author_id=self.env.user.partner_id.id)

    def _shopee_unconfirm_legacy(self, reason):
        """Undo confirmation."""
        self._shopee_check_accountant()
        reason = (reason or '').strip()
        if not reason:
            raise UserError(_('Nhập lý do huỷ xác nhận.'))
        wrong = self.filtered(lambda r: r.state != 'confirmed_legacy')
        if wrong:
            raise UserError(_('Chỉ huỷ được đơn đã xác nhận thuộc hệ thống cũ: %s')
                            % ', '.join(wrong.mapped('order_sn')))
        self.sudo().write({'state': 'pending_review', 'legacy_confirmed_by': False, 'legacy_confirmed_at': False,
                           'legacy_evidence': False})
        for rec in self.sudo():
            rec.message_post(body=_('Huỷ xác nhận thuộc hệ thống cũ. Lý do: %s') % reason,
                             author_id=self.env.user.partner_id.id)

    def action_import_order(self):
        """Operational: import this skipped order into Odoo."""
        self._shopee_check_operational()
        locked = self.filtered(lambda r: r.state == 'confirmed_legacy')
        if locked:
            raise UserError(_('Đơn %s đã được KT xác nhận thuộc hệ thống cũ; huỷ xác nhận trước khi nhập.')
                            % ', '.join(locked.mapped('order_sn')))
        for rec in self.filtered(lambda r: r.state in REOPEN_STATES):
            rec._shopee_request_import(user=self.env.user)
            rec.sudo(False)._shopee_fetch_order()
        return True

    @api.private
    def _shopee_fetch_order(self):
        self.ensure_one()
        self.sudo(False).check_access('read')
        self.store_id.sudo(False).check_access('read')
        error = False
        try:
            with self.env.cr.savepoint():
                input_record = self.store_id.sudo(False)._omni_import_order(self.order_sn)
            if not input_record:
                error = _('Shopee không trả dữ liệu cho đơn %s.') % self.order_sn
        except (
            RetryableJobError,
            psycopg2.errors.SerializationFailure,
            psycopg2.errors.DeadlockDetected,
            psycopg2.errors.LockNotAvailable,
        ):
            raise
        except Exception as ex:  # noqa: BLE001 - shown on the row, "Thử lại" runs it again
            if self.env.context.get('job_uuid'):
                self.store_id.sudo(False)._omni_reraise_if_transient(ex)
            _logger.warning('Shopee "%s": import of skipped order %s failed: %s',
                            self.store_id.sudo(False).name, self.order_sn, ex)
            error = str(ex)
        self.sudo().write({'import_fetch_error': error and f'{fields.Datetime.now()} UTC: {error}'})

    def action_retry_import(self):
        """Re-run the step that failed."""
        self._shopee_check_operational()
        for rec in self:
            status = rec.import_status
            if status == 'fetch_failed':
                rec.sudo(False)._shopee_fetch_order()
            elif status == 'failed_create_order':
                if rec.input_record_id:
                    rec.input_record_id.sudo(False).action_retry()
            elif status == 'failed_pipeline':
                order = rec.input_record_id.order_id if rec.input_record_id else False
                if order:
                    order.sudo(False).action_omni_retry_status()
        return True

    @api.model
    def _shopee_seen_vals(self, detail):
        pickup = ship_cutoff.as_epoch(detail.get('pickup_done_time'))
        return {
            'last_seen': fields.Datetime.now(),
            'order_status': detail.get('order_status') or False,
            'pickup_done_time': datetime.fromtimestamp(pickup, tz=timezone.utc).replace(tzinfo=None)
            if pickup else False,
        }

    @api.private
    def _shopee_touch(self, detail):
        """Refresh what Shopee says now; the conclusion (state) is left alone."""
        self.sudo(False).check_access('read')
        self.sudo().write(self._shopee_seen_vals(detail))

    @api.private
    def _shopee_request_import(self, detail=None, user=False):
        """The order is to be imported."""
        self.sudo(False).check_access('read')
        vals = self._shopee_seen_vals(detail) if detail else {}
        vals.update(state='import_requested', import_requested_by=user.id if user else False,
                    import_requested_at=fields.Datetime.now(), import_fetch_error=False)
        self.sudo().write(vals)

    @api.model
    @api.private
    def _shopee_record_skip(self, store, order_sn, detail, decision, row=None):
        """Insert or update the row of an order the filter skips."""
        store.sudo(False).check_access('read')
        if row:
            row.sudo(False).check_access('read')
            vals = self._shopee_seen_vals(detail)
            if row.state in REOPEN_STATES:
                vals.update(reason=decision.reason, state=decision.state)
            row.sudo().write(vals)
            return row
        vals = self._shopee_seen_vals(detail)
        self.env.flush_all()
        try:
            with self.env.cr.savepoint():
                created = self.sudo().with_context(mail_create_nolog=True).create(dict(
                    vals, store_id=store.id, order_sn=order_sn, reason=decision.reason,
                    state=decision.state, first_seen=vals['last_seen']))
                self.env.flush_all()
                return created
        except psycopg2.errors.UniqueViolation as ex:
            cname = ex.diag.constraint_name or ''
            if cname and 'store' not in cname and 'order' not in cname:
                raise
        row = self.sudo().search([('store_id', '=', store.id), ('order_sn', '=', order_sn)], limit=1)
        if not row:
            _logger.info('Shopee "%s": skipped row of order %s written concurrently, retrying',
                         store.name, order_sn)
            if self.env.context.get('job_uuid'):
                raise RetryableJobError(_(
                    'Đơn Shopee %s vừa được ghi vào danh sách bỏ qua bởi một tác vụ khác; thử lại sau.') % order_sn)
            raise UserError(_(
                'Đơn Shopee %s vừa được ghi vào danh sách bỏ qua bởi một tác vụ khác; thử lại sau.') % order_sn)
        return self._shopee_record_skip(store, order_sn, detail, decision, row=row)
