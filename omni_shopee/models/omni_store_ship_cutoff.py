# License OPL-1 or later (https://www.odoo.com/documentation/user/14.0/legal/licenses/licenses.html#odoo-apps).
# pylint: disable=protected-access,no-member,duplicate-code,too-many-public-methods
# pylint: disable=too-many-lines,too-many-arguments,too-many-positional-arguments
# pylint: disable=unused-argument,import-error,no-name-in-module,missing-module-docstring
# pylint: disable=missing-class-docstring,missing-function-docstring,too-many-locals,broad-exception-caught
# pylint: disable=consider-merging-classes-inherited,abstract-method,prefer-env-translation,translation-not-lazy
# pylint: disable=try-except-raise
"""Ship cut-off at go-live (spec 9.1)."""
from datetime import timezone

from odoo import api, fields, models, _
from odoo.exceptions import UserError, ValidationError

from .. import ship_cutoff
LEGACY_STATES = ('auto_legacy', 'confirmed_legacy')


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
    receive_orders_cron_id_active = fields.Boolean(
        related='receive_orders_cron_id.active',
        readonly=False,
    )

    @api.constrains('shopee_ship_cutoff_datetime', 'orders_cut_off_datetime')
    def _check_shopee_ship_cutoff_alone(self):
        for rec in self:
            if rec.channel == 'shopee' and rec.shopee_ship_cutoff_datetime and rec.orders_cut_off_datetime:
                raise ValidationError(_(
                    'Store "%s": do not set both "Skip Orders Handed to Carrier Before" and the order creation '
                    'date cutoff; the shipping cutoff replaces the creation date cutoff.') % rec.name)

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
                    'Store "%(store)s": order import cannot be enabled before the shipping cutoff (%(cutoff)s '
                    'UTC).', store=rec.name, cutoff=rec.shopee_ship_cutoff_datetime))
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
            raise UserError(_(
                'Store "%(store)s": the shipping cutoff (%(cutoff)s UTC) has not been reached; no orders will be '
                'imported.',
                store=self.name, cutoff=self.shopee_ship_cutoff_datetime))

    def _shopee_cutoff_ts(self, cutoff=None):
        cutoff = fields.Datetime.to_datetime(cutoff or self.shopee_ship_cutoff_datetime)
        if not cutoff:
            raise UserError(_('No shipping cutoff is set for timestamp conversion.'))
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
