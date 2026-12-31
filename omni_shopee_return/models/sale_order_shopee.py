# License OPL-1 or later (https://www.odoo.com/documentation/user/14.0/legal/licenses/licenses.html#odoo-apps).
# pylint: disable=abstract-method,no-member,missing-module-docstring,missing-class-docstring
# pylint: disable=consider-merging-classes-inherited
from odoo import api, fields, models
from odoo.exceptions import AccessError

_REFUND_EVIDENCE_FIELDS = {'omni_shopee_refund_paid', 'omni_shopee_return_status', 'omni_shopee_paid_amount'}
_REFUND_EVIDENCE_KEY = 'shopee_refund_evidence_grant'
_REFUND_EVIDENCE_GRANT = object()
# What Shopee says about the return: it matches the return and decides its credit note. Not a superuser grant: the
# synchronization keeps the rights of the user who runs it.
_RETURN_DATA_FIELDS = {
    'omni_shopee_return_quantity_hold',
    'omni_shopee_return_sn', 'omni_shopee_return_solution', 'omni_shopee_return_refund_type',
    'omni_shopee_reverse_logistics_status', 'omni_shopee_refund_amount', 'omni_shopee_refund_amount_missing',
}
_RETURN_DATA_KEY = 'shopee_return_data_grant'
_RETURN_DATA_GRANT = object()


class SaleOrder(models.Model):
    _inherit = 'sale.order'

    omni_shopee_return_sn = fields.Char(
        string='Shopee Return SN',
        index=True,
        copy=False,
        help='Shopee Return Serial Number',
    )
    omni_shopee_return_solution = fields.Selection(
        [
            ('RETURN_AND_REFUND', 'Return & Refund'),
            ('REFUND_ONLY', 'Refund Only'),
        ],
        string='Shopee Return Solution',
        copy=False,
    )
    omni_shopee_return_quantity_hold = fields.Boolean(
        string='Review Shopee return quantities', readonly=True, copy=False,
    )
    omni_shopee_return_status = fields.Char(
        string='Shopee Return Status',
        readonly=True,
        copy=False,
    )
    omni_shopee_refund_paid = fields.Boolean(
        string='Shopee Refund Reported',
        readonly=True,
        copy=False,
        help='Set once Shopee has reported REFUND_PAID for this return; never cleared, so a later CLOSED keeps it.',
    )
    omni_shopee_return_refund_type = fields.Char(
        string='Shopee Refund Type',
        copy=False,
        help='RRBOC: refunded before the order completed (deducted from the escrow); '
             'RRAOC: refunded after it (taken back from the wallet).',
    )
    omni_shopee_reverse_logistics_status = fields.Char(
        string='Shopee Return Shipping Status',
        copy=False,
        help='Whether the goods really come back (LOGISTICS_DELIVERY_DONE) or not (LOGISTICS_REQUEST_CANCELED).',
    )
    omni_shopee_refund_amount = fields.Monetary(
        string='Shopee Refund Amount',
        copy=False,
        currency_field='currency_id',
    )
    omni_shopee_paid_amount = fields.Monetary(
        string='Latest Shopee Paid Refund Amount',
        readonly=True,
        copy=False,
        currency_field='currency_id',
    )
    # Monetary coerces None to 0.0, so the flag tells "Shopee gave no amount" apart from an explicit 0.0.
    omni_shopee_refund_amount_missing = fields.Boolean(
        string='Shopee Refund Amount Missing',
        copy=False,
        default=False,
    )
    omni_shopee_return_dest_location_id = fields.Many2one(
        'stock.location',
        check_company=True,
        string='Shopee Return Destination Location',
        copy=False,
        domain=[('usage', '=', 'internal')],
        help='Destination location for returned goods from Shopee',
    )

    def _shopee_check_escrow_repairable(self):
        if self.omni_is_return or self.omni_return_order_ids:
            return 'returned'
        reason = super()._shopee_check_escrow_repairable()
        if reason:
            return reason
        if self.with_context(active_test=False).activity_ids.filtered_domain([
            ('omni_alert_key', '=like', r'shopee\_return\_mismatch:%'),
        ]):
            return 'returned'
        if self.env['omni.shopee.order.skipped.return'].search_count([
            ('store_id', '=', self.omni_store_id.id), ('order_sn', '=', self.omni_external_ref),
        ], limit=1):
            return 'returned'
        return None

    def _get_message_create_valid_field_names(self):
        """Allow the refund warning marker in the standard message creation API."""
        return super()._get_message_create_valid_field_names() | {'omni_shopee_refund_key'}

    def _shopee_guard_refund_evidence(self, vals_list):
        """Only the return sync can supply refund evidence, including through defaults."""
        if self.env.su and self.env.context.get(_REFUND_EVIDENCE_KEY) is _REFUND_EVIDENCE_GRANT:
            return
        if (any(_REFUND_EVIDENCE_FIELDS.intersection(vals) for vals in vals_list)
                or any(f'default_{field}' in self.env.context for field in _REFUND_EVIDENCE_FIELDS)):
            raise AccessError(self.env._('Only Shopee return synchronization can set refund evidence.'))

    def _shopee_with_return_data(self):
        """Let the return synchronization store Shopee's return data with the caller's own rights."""
        return self.with_context(**{_RETURN_DATA_KEY: _RETURN_DATA_GRANT})

    def _shopee_set_quantity_hold(self, hold):
        """The order holds the decision even if a user completes the reminder."""
        self.ensure_one()
        if self.omni_shopee_return_quantity_hold != hold:
            self._shopee_with_return_data().write({'omni_shopee_return_quantity_hold': hold})
        elif not hold:
            return
        key = f'shopee_return_quantity_mismatch:{self.omni_shopee_return_sn}'
        alerts = self.activity_ids.filtered(lambda activity: activity.active and activity.omni_alert_key == key)
        if not hold:
            alerts.action_feedback()
        elif not alerts:
            self.activity_schedule(
                'mail.mail_activity_data_todo',
                summary=self.env._('Review Shopee return quantities'),
                user_id=self.user_id.id or self.env.user.id,
                omni_alert_key=key,
            )

    def _shopee_guard_return_data(self, vals_list):
        """Only the return sync and server code can supply Shopee's return data, including through defaults."""
        if self.env.su or self.env.context.get(_RETURN_DATA_KEY) is _RETURN_DATA_GRANT:
            return
        if (any(_RETURN_DATA_FIELDS.intersection(vals) for vals in vals_list)
                or any(f'default_{field}' in self.env.context for field in _RETURN_DATA_FIELDS)):
            raise AccessError(self.env._('Only Shopee return synchronization can set Shopee return data.'))

    @api.model
    def default_get(self, fields):  # pylint: disable=redefined-outer-name
        """Shopee data never comes from the client context or from a default value saved by a user."""
        guarded = _RETURN_DATA_FIELDS | _REFUND_EVIDENCE_FIELDS
        return super().default_get([name for name in fields if name not in guarded])

    def _shopee_set_return_status(self, status, refund_amount=None):
        """Remember a reported refund even if Shopee later closes the return."""
        vals = {'omni_shopee_return_status': status}
        if status == 'REFUND_PAID':
            vals['omni_shopee_refund_paid'] = True
            # Unlike the displayed refund amount, never carry an earlier estimate into a paid update.
            vals['omni_shopee_paid_amount'] = refund_amount or 0.0
        elif status != 'CLOSED':  # closing keeps the confirmed amount: the origin may be invoiced later
            vals['omni_shopee_paid_amount'] = 0.0
        # Sudo only for these evidence fields from the synced return detail.
        self.sudo().with_context(**{_REFUND_EVIDENCE_KEY: _REFUND_EVIDENCE_GRANT, 'tracking_disable': True}).write(vals)

    @api.model_create_multi
    def create(self, vals_list):
        self._shopee_guard_refund_evidence(vals_list)
        self._shopee_guard_return_data(vals_list)
        return super().create(vals_list)

    def write(self, vals):
        self._shopee_guard_refund_evidence([vals])
        self._shopee_guard_return_data([vals])
        return super().write(vals)

    _shopee_return_sn_unique = models.Constraint(
        'unique(omni_shopee_return_sn, company_id)',
        'Shopee Return SN must be unique per company!',
    )
