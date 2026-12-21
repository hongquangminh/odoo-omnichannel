# License OPL-1 or later (https://www.odoo.com/documentation/user/14.0/legal/licenses/licenses.html#odoo-apps).
# pylint: disable=protected-access,abstract-method
"""Product category to VAT map of a Shopee store, effective by date."""

from odoo import api, fields, models
from odoo.exceptions import ValidationError


class OmniStoreShopeeTaxMap(models.Model):
    """One VAT rate for a product category (and its sub-categories) on a store, optionally for a date range."""

    _name = 'omni.store.shopee.tax.map'
    _description = 'Shopee Store VAT by Product Category'
    _order = 'store_id, categ_id, date_from desc, id'

    store_id = fields.Many2one(
        comodel_name='omni.store',
        required=True,
        index=True,
        ondelete='cascade',
    )
    company_id = fields.Many2one(related='store_id.company_id', store=True, index=True)
    categ_id = fields.Many2one(
        comodel_name='product.category',
        string='Product Category',
        required=True,
        index=True,
        help='Also applies to the sub-categories that have no map of their own.',
    )
    tax_id = fields.Many2one(
        comodel_name='account.tax',
        string='Sales VAT (Tax Included)',
        required=True,
        check_company=True,
        domain="[('type_tax_use', '=', 'sale'), ('amount_type', '=', 'percent')]",
        help='Percentage-based sales tax included in the price. A 0% tax (0%, KCT, KKKNT) needs neither the '
             'tax-included flag nor a tax account.',
    )
    date_from = fields.Date(
        string='Valid From',
        help='Tax date from which this rate applies. Empty: no lower limit.',
    )
    date_to = fields.Date(
        string='Valid To',
        help='Last tax date on which this rate applies. Empty: no upper limit.',
    )

    @api.constrains('tax_id', 'store_id')
    def _check_tax(self):
        for rec in self:
            if msg := rec.store_id._shopee_vat_tax_error(rec.tax_id, allow_zero=True):
                raise ValidationError(msg)

    @api.constrains('date_from', 'date_to', 'store_id', 'categ_id')
    def _check_dates(self):
        for rec in self:
            if rec.date_from and rec.date_to and rec.date_from > rec.date_to:
                raise ValidationError(self.env._('Valid From must not be later than Valid To.'))
        if not self:
            return
        candidates = self.search([
            ('store_id', 'in', self.store_id.ids),
            ('categ_id', 'in', self.categ_id.ids),
        ])
        by_key = {}
        for other in candidates:
            by_key.setdefault((other.store_id.id, other.categ_id.id), []).append(other)
        for rec in self:
            others = by_key.get((rec.store_id.id, rec.categ_id.id), ())
            if any(other.id != rec.id and rec._overlaps(other) for other in others):
                raise ValidationError(self.env._(
                    'Category %(categ)s already has a VAT map whose dates overlap this one.',
                    categ=rec.categ_id.display_name,
                ))

    def _overlaps(self, other):
        """Whether the validity periods of two maps share at least one day (an empty bound is open)."""
        self.ensure_one()
        starts_before_other_ends = not other.date_to or not self.date_from or self.date_from <= other.date_to
        ends_after_other_starts = not self.date_to or not other.date_from or other.date_from <= self.date_to
        return starts_before_other_ends and ends_after_other_starts
