# License OPL-1 or later (https://www.odoo.com/documentation/user/14.0/legal/licenses/licenses.html#odoo-apps).
# pylint: disable=protected-access,no-member,consider-merging-classes-inherited
# pylint: disable=no-name-in-module
# pylint: disable=missing-class-docstring
# pylint: disable=abstract-method,prefer-env-translation,translation-not-lazy
"""Ship cut-off at go-live (spec 9.1)."""
from datetime import timezone

from odoo import api, fields, models
from odoo.exceptions import UserError, ValidationError

from .. import ship_cutoff
from .omni_shopee_order_skipped import LEGACY_STATES


class OmniStore(models.Model):
    _inherit = 'omni.store'

    shopee_ship_cutoff_datetime = fields.Datetime(
        string='Skip Orders Handed to Carrier Before',
        copy=False,
        tracking=True,
        help=('System migration: orders not yet in Odoo that Shopee handed to a carrier before this time belong to'
              ' the legacy system. They are not imported and are recorded in "Skipped Shopee Orders". No orders '
              'are imported before this time. Leave empty to disable filtering.'),
    )

    @api.constrains('shopee_ship_cutoff_datetime', 'orders_cut_off_datetime')
    def _check_shopee_ship_cutoff_alone(self):
        for rec in self:
            if rec.channel == 'shopee' and rec.shopee_ship_cutoff_datetime and rec.orders_cut_off_datetime:
                raise ValidationError(self.env._(
                    'Store "%s": do not set both "Skip Orders Handed to Carrier Before" and the order creation '
                    'date cutoff; the shipping cutoff replaces the creation date cutoff.') % rec.name)

    @api.constrains('orders_cut_off_datetime', 'shop_tz', 'shopee_orders_since', 'channel')
    def _check_shopee_order_cutover_dates(self):
        self._shopee_check_cutover_start('shopee_orders_since')

    def _shopee_check_cutover_start(self, start_field):
        # sudo: read cutover fields across store ACLs to enforce date-order constraint.
        for store in self.sudo().filtered(lambda rec: rec.channel == 'shopee' and rec.orders_cut_off_datetime):
            local_day = fields.Date.context_today(
                store.with_context(tz=store.shop_tz or 'UTC'), store.orders_cut_off_datetime)
            if store[start_field] and store[start_field] < local_day:
                raise ValidationError(self.env._(
                    'The synchronization start date must be on or after the shop-local order cutoff date (%s).',
                    local_day))

    @api.model_create_multi
    def create(self, vals_list):
        records = super().create(vals_list)
        for rec in records:
            if (
                rec.channel == 'shopee'
                and rec.import_enabled
                and rec._shopee_before_ship_cutoff()
            ):
                raise ValidationError(self.env._(
                    'Store "%(store)s": order import cannot be enabled before the shipping cutoff (%(cutoff)s '
                    'UTC).', store=rec.name, cutoff=rec.shopee_ship_cutoff_datetime))
        return records

    def write(self, vals):
        watched = {'shopee_ship_cutoff_datetime', 'import_enabled'} & set(vals)
        result = super().write(vals)
        if watched:
            for rec in self:
                if (
                    rec.channel == 'shopee'
                    and rec.import_enabled
                    and rec._shopee_before_ship_cutoff()
                ):
                    raise ValidationError(self.env._(
                        'Store "%(store)s": order import cannot be enabled before the shipping cutoff (%(cutoff)s'
                        ' UTC).', store=rec.name, cutoff=rec.shopee_ship_cutoff_datetime))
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
            raise UserError(self.env._(
                'Store "%(store)s": the shipping cutoff (%(cutoff)s UTC) has not been reached; no orders will be '
                'imported.',
                store=self.name, cutoff=self.shopee_ship_cutoff_datetime))

    def _shopee_cutoff_ts(self, cutoff=None):
        cutoff = fields.Datetime.to_datetime(cutoff or self.shopee_ship_cutoff_datetime)
        if not cutoff:
            raise UserError(self.env._('No shipping cutoff is set for timestamp conversion.'))
        return int(cutoff.replace(tzinfo=timezone.utc).timestamp())

    @api.private
    def _shopee_lookup_skipped_rows(self, sns):
        """Checked private helper: return map order_sn -> skipped_row."""
        self.ensure_one()
        self.sudo(False).check_access('read')
        # sudo: skipped orders are read-only for users; read store rows after verifying store read access.
        skipped_model = self.env['omni.shopee.order.skipped'].sudo()
        return {row.order_sn: row for row in skipped_model.search([
            ('store_id', '=', self.id), ('order_sn', 'in', sns)
        ])}

    @api.private
    def _shopee_cutover_gate(self, order, order_sn, *, rows=None, log_skip=True, allow_manual=True):
        """Guard on the raw Shopee timestamp. Return a skip reason or False."""
        self.ensure_one()
        if self.channel != 'shopee' or not self.orders_cut_off_datetime:
            return False
        detail = self._omni_unwrap_order_data(order)
        if rows is None:
            rows = self._shopee_lookup_skipped_rows([order_sn])
        row = rows.get(order_sn)
        decision = ship_cutoff.decide_creation(detail, self._shopee_cutoff_ts(self.orders_cut_off_datetime))
        if row and row.state == 'cutover_legacy':
            decision = ship_cutoff.Decision(False, 'before_cutover', 'cutover_legacy')
        if decision.keep:
            return False
        manually_approved = (row and row.state == 'import_requested' and row.import_requested_by
                             and row.reason == 'unknown_create_time')
        if (allow_manual and manually_approved and decision.reason == 'unknown_create_time'
                and fields.Datetime.now() >= self.orders_cut_off_datetime):
            return False
        if log_skip and order_sn:
            self.env['omni.shopee.order.skipped'].with_context(tracking_disable=True)._shopee_record_skip(
                self, order_sn, detail, decision, row=row)
        return decision.reason

    @api.private
    def _omni_filter_received_orders(self, orders: list[dict]) -> list[dict]:
        """Override core filter: skip orders shipped before cutoff."""
        self.sudo(False).check_access('read')
        orders = super()._omni_filter_received_orders(orders)
        if self.channel != 'shopee' or not orders:
            return orders
        if self.orders_cut_off_datetime:
            orders_with_sn = [(str(order.get('id') or order.get('order_sn') or ''), order) for order in orders]
            rows = self._shopee_lookup_skipped_rows([sn for sn, _order in orders_with_sn])
            # The release scan visits the same rows in SN order. Keep a consistent write order across batches.
            blocked = {sn for sn, order in sorted(orders_with_sn, key=lambda entry: entry[0])
                       if self._shopee_cutover_gate(order, sn, rows=rows)}
            return [order for sn, order in orders_with_sn if sn not in blocked]
        if not self.shopee_ship_cutoff_datetime:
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
        # sudo: read store input records across ACLs to detect orders already imported in Odoo.
        files = self.env['omni.input.record'].sudo().search([
            ('store_id', '=', self.id), ('name', 'in', sns_list),
        ])
        # sudo: read store sale.order mappings across ACLs to detect already-mapped orders.
        mappings = self.env['omni.external.mapping'].sudo().search([
            ('store_id', '=', self.id), ('res_model', '=', 'sale.order'),
            ('code', 'in', sns_list), ('res_id', '!=', False),
        ])
        # sudo: read store sale.order rows across record rules to detect already-imported orders.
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
        # sudo: skipped orders are read-only for users; read legacy rows after verifying store read access.
        rows = self.env['omni.shopee.order.skipped'].sudo().search([
            ('store_id', '=', self.id), ('state', 'in', LEGACY_STATES),
        ])
        return {row.order_sn: 'confirmed' if row.state == 'confirmed_legacy' else 'auto' for row in rows}
