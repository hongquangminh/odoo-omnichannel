# License OPL-1 or later (https://www.odoo.com/documentation/user/14.0/legal/licenses/licenses.html#odoo-apps).
# pylint: disable=protected-access,no-member,duplicate-code,too-many-public-methods
# pylint: disable=too-many-lines,too-many-arguments,too-many-positional-arguments
# pylint: disable=unused-argument,import-error,no-name-in-module,missing-module-docstring
# pylint: disable=missing-class-docstring,missing-function-docstring,too-many-locals,broad-exception-caught
# pylint: disable=consider-merging-classes-inherited,abstract-method,prefer-env-translation,translation-not-lazy
# pylint: disable=try-except-raise
"""Ship cut-off at go-live (spec 9.1)."""
from collections import Counter
from datetime import timedelta, timezone
import logging
import math
import time

import psycopg2.errors

from odoo import api, fields, models, _
from odoo.exceptions import UserError, ValidationError

from odoo.addons.queue_job.exception import RetryableJobError

from .. import const, ship_cutoff

DRY_RUN_MODES = ('current', 'empty_production')
LEGACY_STATES = ('auto_legacy', 'confirmed_legacy')

_logger = logging.getLogger(__name__)


class OmniStore(models.Model):
    _inherit = 'omni.store'

    shopee_ship_cutoff_datetime = fields.Datetime(
        string='Bỏ qua đơn đã giao vận chuyển trước',
        copy=False,
        tracking=True,
        help='Chuyển hệ thống: đơn chưa có trong Odoo mà Shopee đã giao cho đơn vị vận chuyển trước thời điểm này '
             'thuộc hệ thống cũ, không được nhập và được ghi vào danh sách "Đơn Shopee bỏ qua". '
             'Trước thời điểm này không nhập đơn nào. Để trống: không lọc.',
    )
    receive_orders_cron_id_active = fields.Boolean(
        related='receive_orders_cron_id.active',
        readonly=False,
    )

    @api.constrains('shopee_ship_cutoff_datetime', 'orders_cut_off_datetime')
    def _check_shopee_ship_cutoff_alone(self):
        for rec in self:
            if rec.channel == 'shopee' and rec.shopee_ship_cutoff_datetime and rec.orders_cut_off_datetime:
                raise ValidationError(_(
                    'Cửa hàng "%s": không đặt cùng lúc "Bỏ qua đơn đã giao vận chuyển trước" và ngày cắt theo '
                    'ngày tạo đơn; thời điểm cắt giao vận chuyển thay cho ngày cắt theo ngày tạo đơn.') % rec.name)

    @api.model_create_multi
    def create(self, vals_list):
        records = super().create(vals_list)
        for rec in records:
            if (
                rec.channel == 'shopee'
                and (rec.receive_orders_cron_id_active or rec.import_enabled)
                and rec._shopee_before_ship_cutoff()
            ):
                raise ValidationError(_(
                    'Cửa hàng "%(store)s": không bật nhập đơn trước thời điểm cắt giao vận chuyển '
                    '(%(cutoff)s UTC).', store=rec.name, cutoff=rec.shopee_ship_cutoff_datetime))
        return records

    def write(self, vals):
        watched = {'shopee_ship_cutoff_datetime', 'receive_orders_cron_id_active', 'import_enabled'} & set(vals)
        result = super().write(vals)
        if watched:
            for rec in self:
                if (
                    rec.channel == 'shopee'
                    and (rec.receive_orders_cron_id_active or rec.import_enabled)
                    and rec._shopee_before_ship_cutoff()
                ):
                    raise ValidationError(_(
                        'Cửa hàng "%(store)s": không bật nhập đơn trước thời điểm cắt giao vận chuyển '
                        '(%(cutoff)s UTC).', store=rec.name, cutoff=rec.shopee_ship_cutoff_datetime))
        return result

    def _shopee_before_ship_cutoff(self):
        self.ensure_one()
        return bool(self.channel == 'shopee' and self.shopee_ship_cutoff_datetime
                    and fields.Datetime.now() < self.shopee_ship_cutoff_datetime)

    def _shopee_ship_cutoff_gate(self):
        """Rule 0: nothing is imported before the cut-off."""
        self.ensure_one()
        self.sudo(False).check_access('read')
        if self._shopee_before_ship_cutoff():
            raise UserError(_(
                'Cửa hàng "%(store)s": chưa đến thời điểm cắt giao vận chuyển (%(cutoff)s UTC), chưa nhập đơn nào.',
                store=self.name, cutoff=self.shopee_ship_cutoff_datetime))

    def _shopee_cutoff_ts(self, cutoff=None):
        cutoff = fields.Datetime.to_datetime(cutoff or self.shopee_ship_cutoff_datetime)
        if not cutoff:
            raise UserError(_('Chưa có thời điểm cắt để chuyển đổi timestamp.'))
        return int(cutoff.replace(tzinfo=timezone.utc).timestamp())

    @api.private
    def _shopee_lookup_skipped_rows(self, sns):
        """Checked private helper: return map order_sn -> skipped_row."""
        self.ensure_one()
        self.sudo(False).check_access('read')
        skipped_model = self.env['omni.shopee.order.skipped'].sudo()
        return {row.order_sn: row for row in skipped_model.search([
            ('store_id', '=', self.id), ('order_sn', 'in', sns)
        ])}

    @api.private
    def _omni_filter_received_orders(self, orders: list[dict]) -> list[dict]:
        """Override core filter: skip orders shipped before cutoff."""
        self.sudo(False).check_access('read')
        orders = super()._omni_filter_received_orders(orders)
        if self.channel != 'shopee' or not self.shopee_ship_cutoff_datetime or not orders:
            return orders
        self._shopee_ship_cutoff_gate()
        cutoff_ts = self._shopee_cutoff_ts()
        sns = [str(order.get('id') or order.get('order_sn') or '') for order in orders]
        existing = self._shopee_existing_order_sns(sns)
        rows = self._shopee_lookup_skipped_rows(sns)
        kept = []
        for order in orders:
            sn = str(order.get('id') or order.get('order_sn') or '')
            detail = order.get('data') or {}
            row = rows.get(sn)
            if row and row.state == 'confirmed_legacy':
                row._shopee_touch(detail)
                continue
            if sn in existing or (row and row.state == 'import_requested'):
                if row:
                    row._shopee_touch(detail)
                kept.append(order)
                continue
            decision = ship_cutoff.decide(detail, cutoff_ts)
            if decision.keep:
                if row:
                    row._shopee_request_import(detail, user=False)
                kept.append(order)
            else:
                self.env['omni.shopee.order.skipped']._shopee_record_skip(self, sn, detail, decision, row=row)
        return kept

    @api.private
    def _shopee_existing_order_sns(self, sns):
        """Order numbers that already have an input record or a mapped sales order in this store."""
        self.ensure_one()
        self.sudo(False).check_access('read')
        if not sns:
            return set()
        sns_list = [str(sn) for sn in sns]
        files = self.env['omni.input.record'].sudo().search([
            ('store_id', '=', self.id), ('name', 'in', sns_list),
        ])
        mappings = self.env['omni.external.mapping'].sudo().search([
            ('store_id', '=', self.id), ('res_model', '=', 'sale.order'),
            ('code', 'in', sns_list), ('res_id', '!=', False),
        ])
        orders = self.env['sale.order'].sudo().search([
            ('omni_store_id', '=', self.id),
            '|', ('omni_external_ref', 'in', sns_list), ('client_order_ref', 'in', sns_list),
        ])
        return (
            set(files.mapped('name'))
            | set(mappings.mapped('code'))
            | set(orders.mapped('omni_external_ref'))
            | set(orders.mapped('client_order_ref'))
        )

    @api.private
    def _shopee_legacy_order_sources(self):
        """Orders that belong to the legacy system: order_sn -> 'auto' or 'confirmed'."""
        self.ensure_one()
        self.sudo(False).check_access('read')
        rows = self.env['omni.shopee.order.skipped'].sudo().search([
            ('store_id', '=', self.id), ('state', 'in', LEGACY_STATES),
        ])
        return {row.order_sn: 'confirmed' if row.state == 'confirmed_legacy' else 'auto' for row in rows}

    @api.private
    def _shopee_ship_cutoff_dry_run(self, days=14, cutoff=None, mode='current'):
        """Read-only dry run of the ship cut-off rules on recently updated orders."""
        self.ensure_one()
        self.sudo(False).check_access('read')
        if mode not in DRY_RUN_MODES:
            raise UserError(_('Chế độ chạy thử không hợp lệ: %s (chọn current hoặc empty_production).') % mode)
        cutoff = fields.Datetime.to_datetime(cutoff or self.shopee_ship_cutoff_datetime)
        if not cutoff:
            raise UserError(_('Chưa có thời điểm cắt để chạy thử.'))
        return self._shopee_dry_run_evaluate(self._shopee_dry_run_fetch(days), cutoff, mode)

    @api.private
    def _shopee_dry_run_fetch(self, days):
        """Read-only GETs: the orders updated in the last ``days`` days, with their details."""
        self.ensure_one()
        self.sudo(False).check_access('read')
        adapter = self._omni_get_adapter()
        now = int(time.time())
        sns, list_calls = adapter.list_order_sns(now - days * 86400, now)
        return {'days': days, 'sns': sns, 'details': adapter._fetch_order_details(sns), 'list_calls': list_calls}

    @api.private
    def _shopee_dry_run_evaluate(self, fetched, cutoff, mode):
        """Classify fetched orders with the filter's rules."""
        self.ensure_one()
        self.sudo(False).check_access('read')
        if mode not in DRY_RUN_MODES:
            raise UserError(_('Chế độ chạy thử không hợp lệ: %s (chọn current hoặc empty_production).') % mode)
        cutoff = fields.Datetime.to_datetime(cutoff or self.shopee_ship_cutoff_datetime)
        cutoff_ts = self._shopee_cutoff_ts(cutoff)
        sns, details = fetched['sns'], fetched['details']
        if mode == 'current':
            existing = self._shopee_existing_order_sns(sns)
            row_states = {sn: row.state for sn, row in self._shopee_lookup_skipped_rows(sns).items()}
        else:
            existing, row_states = set(), {}
        decisions, unknown = Counter(), Counter()
        multi_package = synced = 0
        for detail in details:
            if detail.get('order_status') not in const.ORDER_STATUSES_TO_SYNC:
                decisions['not_synced_status'] += 1
                continue
            synced += 1
            if len(detail.get('package_list') or []) > 1:
                multi_package += 1
            unknown.update(ship_cutoff.unknown_logistics_statuses(detail))
            sn = detail.get('order_sn')
            state = row_states.get(sn)
            if state == 'confirmed_legacy':
                decisions['skip:confirmed_legacy'] += 1
            elif sn in existing or state == 'import_requested':
                decisions['keep:in_odoo_or_requested'] += 1
            else:
                decision = ship_cutoff.decide(detail, cutoff_ts)
                decisions['keep:import' if decision.keep else f'skip:{decision.reason}'] += 1
        detail_calls = math.ceil(len(sns) / const.ORDER_DETAIL_BATCH_SIZE)
        return {
            'mode': mode,
            'cutoff_utc': fields.Datetime.to_string(cutoff),
            'days': fetched['days'],
            'orders_listed': len(sns),
            'orders_detailed': len(details),
            'decisions': dict(decisions),
            'multi_package_orders': multi_package,
            'unknown_logistics_statuses': dict(unknown),
            'get_calls': {'get_order_list': fetched['list_calls'], 'get_order_detail': detail_calls},
            'estimated_import_get_calls': fetched['list_calls'] + detail_calls + synced,
        }

    @api.private
    def _shopee_collect_unshipped(self, history_days):
        """Read-only: every order Shopee still shows READY_TO_SHIP or PROCESSED."""
        self.ensure_one()
        self.sudo(False).check_access('read')
        adapter = self._omni_get_adapter()
        window = const.ORDER_LIST_MAX_DAYS_RANGE * 86400
        end = int(time.time())
        oldest = end - int(history_days) * 86400
        windows, orders = [], {}
        while end > oldest:
            start = max(end - window, oldest)
            entry = {'from': start, 'to': end}
            for status in const.UNSHIPPED_ORDER_STATUSES:
                sns, _calls = adapter.list_order_sns(start, end, time_range_field='create_time', order_status=status)
                entry[status] = len(sns)
                orders.update(dict.fromkeys(sns, status))
            windows.append(entry)
            end = start
        return {'windows': windows, 'orders': orders}

    @api.private
    def _shopee_ship_cutoff_backlog_scan(
        self, history_days, snapshot_sns=(), legacy_unshipped_sns=(), commit_each=False
    ):
        """After cut-off: import unshipped backlog orders through normal filter and report coverage."""
        self.ensure_one()
        self.sudo(False).check_access('read')
        if not self.shopee_ship_cutoff_datetime:
            raise UserError(_('Chưa đặt thời điểm cắt giao vận chuyển.'))
        self._shopee_ship_cutoff_gate()
        collected = self._shopee_collect_unshipped(history_days)
        unshipped = list(collected['orders'])
        snapshot_sns = [str(sn) for sn in snapshot_sns]
        legacy_unshipped_sns = [str(sn) for sn in legacy_unshipped_sns]
        checked = list(dict.fromkeys(unshipped + snapshot_sns + legacy_unshipped_sns))
        existing = self._shopee_existing_order_sns(checked)
        errors = {}
        for sn in checked:
            if sn in existing:
                continue
            try:
                with self.env.cr.savepoint():
                    self._omni_import_order(sn)
            except (
                RetryableJobError,
                psycopg2.errors.SerializationFailure,
                psycopg2.errors.DeadlockDetected,
                psycopg2.errors.LockNotAvailable,
            ):
                raise
            except Exception as ex:  # noqa: BLE001 - reported, the scan goes on
                self._omni_reraise_if_transient(ex)
                errors[sn] = str(ex)
            else:
                if commit_each:
                    self.env.cr.commit()  # pylint: disable=invalid-commit
        in_odoo = self._shopee_existing_order_sns(checked)
        skipped = {row.order_sn: row.reason for row in self.env['omni.shopee.order.skipped'].sudo().search([
            ('store_id', '=', self.id), ('order_sn', 'in', checked),
            ('state', '!=', 'import_requested')])}

        def unexplained(sns):
            return sorted(set(sns) - in_odoo - set(skipped))

        unshipped_in_odoo = [sn for sn in unshipped if sn in in_odoo]
        unshipped_skipped = {sn: skipped[sn] for sn in unshipped if sn in skipped and sn not in in_odoo}
        return {
            'windows': collected['windows'],
            'unshipped_on_shopee': len(unshipped),
            'unshipped_in_odoo': len(unshipped_in_odoo),
            'unshipped_skipped': unshipped_skipped,
            'balance_ok': len(unshipped) == len(unshipped_in_odoo) + len(unshipped_skipped),
            'missing_unshipped': unexplained(unshipped),
            'missing_from_snapshot': unexplained(snapshot_sns),
            'missing_from_legacy_list': unexplained(legacy_unshipped_sns),
            'errors': errors,
        }

    @api.private
    def _shopee_ship_cutoff_preflight(self):
        """Spec 5, step 2b: check readiness before starting import after cut-off."""
        self.ensure_one()
        self.sudo(False).check_access('read')
        problems = []
        if not self.shopee_ship_cutoff_datetime:
            problems.append(_('chưa đặt thời điểm cắt giao vận chuyển'))
        if self.receive_orders_cron_id_active or self.import_enabled:
            problems.append(_('nhập đơn đang bật'))
        resume = self.last_receive_orders_datetime
        cutoff = self.shopee_ship_cutoff_datetime
        if resume and cutoff and resume > cutoff:
            problems.append(_('mốc nhập đơn (%(resume)s) sau thời điểm cắt: sẽ bỏ sót đơn cập nhật ở giữa',
                              resume=resume))
        if resume and cutoff and resume < cutoff - timedelta(days=const.SHIP_CUTOFF_RESUME_MAX_DAYS):
            problems.append(_('mốc nhập đơn (%(resume)s) sớm hơn thời điểm cắt quá %(days)s ngày: nhiều khả năng '
                              'đặt nhầm', resume=resume, days=const.SHIP_CUTOFF_RESUME_MAX_DAYS))
        files = self.env['omni.input.record'].sudo().search_count([('store_id', '=', self.id)])
        if files:
            problems.append(_('đã có %s file đầu vào') % files)
        orders = self.env['sale.order'].sudo().search_count([('omni_store_id', '=', self.id)])
        order_mappings = self.env['omni.external.mapping'].sudo().search_count([
            ('store_id', '=', self.id), ('res_model', '=', 'sale.order'), ('res_id', '!=', False)
        ])
        total_orders = max(orders, order_mappings)
        if total_orders:
            problems.append(_('đã có %s đơn bán') % total_orders)
        if problems:
            raise UserError(_('Cửa hàng "%(store)s" chưa sẵn sàng chuyển hệ thống: %(problems)s.',
                              store=self.name, problems='; '.join(problems)))
        return True

    @api.private
    def _shopee_go_live_enable_import(self):
        """Spec 5, step 4: after 00:00, check, then switch the import on."""
        self.ensure_one()
        self.sudo(False).check_access('write')
        self._shopee_ship_cutoff_preflight()
        self._shopee_ship_cutoff_gate()
        self.receive_orders_cron_id_active = True
        return True
