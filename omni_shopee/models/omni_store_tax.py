# License OPL-1 or later (https://www.odoo.com/documentation/user/14.0/legal/licenses/licenses.html#odoo-apps).
# pylint: disable=protected-access,no-member,abstract-method,consider-merging-classes-inherited
"""Multi-rate VAT on Shopee orders: tax resolution, order-level voucher split, rounding difference."""

from collections import defaultdict
import logging

from odoo import api, fields, models
from odoo.exceptions import ValidationError
from odoo.fields import Command
from odoo.tools.float_utils import float_compare, float_round
from odoo.addons.omni_core.exceptions import OmniError  # pylint: disable=import-error,no-name-in-module

_logger = logging.getLogger(__name__)


class OmniStore(models.Model):
    """Per-category VAT map, effective by date, and the allocation of order-level amounts across tax groups."""

    _inherit = 'omni.store'

    shopee_multi_tax = fields.Boolean(
        string='Multiple VAT Rates',
        help='Resolve the VAT of each line from the order, the product, the category map below and finally the '
             'store default, and split seller vouchers and the buyer-paid shipping fee across the tax groups of '
             'the order. Off: every line takes the store default tax, as before.',
    )
    shopee_tax_map_ids = fields.One2many(
        comodel_name='omni.store.shopee.tax.map',
        inverse_name='store_id',
        string='VAT by Product Category',
        copy=True,
    )
    shopee_shipping_tax_id = fields.Many2one(
        comodel_name='account.tax',
        string='Shopee Shipping VAT (Tax Included)',
        check_company=True,
        domain=[('type_tax_use', '=', 'sale'), ('amount_type', '=', 'percent')],
        help='Optional fixed tax for the buyer-paid shipping fee of every order. Empty: the fee follows the tax '
             'groups of the goods of the order.',
    )

    @api.constrains('shopee_shipping_tax_id', 'company_id')
    def _check_shopee_shipping_tax(self):
        for rec in self:
            tax = rec.shopee_shipping_tax_id
            if tax and (msg := rec._shopee_vat_tax_error(tax, allow_zero=True)):
                raise ValidationError(msg)

    def _shopee_vat_tax_error(self, tax, allow_zero=False):
        """Return why ``tax`` cannot be used on this store's Shopee lines, or False when it can.

        ``allow_zero`` accepts a 0% tax (0%, KCT, KKKNT) without the tax-included flag or a tax account.
        """
        self.ensure_one()
        zero_ok = allow_zero and tax.amount_type == 'percent' and not tax.amount
        if tax.type_tax_use != 'sale':
            return self.env._('Tax %(tax)s must be a sales tax.', tax=tax.display_name)
        if tax.amount_type != 'percent':
            return self.env._('Tax %(tax)s must be percentage-based.', tax=tax.display_name)
        if not tax.price_include and not zero_ok:
            return self.env._(
                'Tax %(tax)s must be included in the price: Shopee prices include tax.',
                tax=tax.display_name,
            )
        if self.company_id and tax.company_id != self.company_id:
            return self.env._(
                'Tax %(tax)s does not belong to company %(co)s.',
                tax=tax.display_name,
                co=self.company_id.name,
            )
        if not zero_ok and any(
            ln.repartition_type == 'tax' and not ln.account_id
            for ln in tax.invoice_repartition_line_ids | tax.refund_repartition_line_ids
        ):
            return self.env._(
                'Tax %(tax)s is missing a tax account on an invoice or refund repartition line: duplicate the'
                ' verified 8%% tax instead of creating a new one.',
                tax=tax.display_name,
            )
        return False

    @api.constrains('shopee_sale_tax_id', 'company_id')
    def _check_shopee_sale_tax(self):
        for rec in self:
            tax = rec.shopee_sale_tax_id
            if tax and (msg := rec._shopee_vat_tax_error(tax)):
                raise ValidationError(msg)

    # ------------------------------------------------------------------ tax resolution

    def _shopee_valid_product_taxes(self, product):
        """Sales taxes of ``product`` that fit Shopee prices (tax included, or 0%) in this store's company."""
        self.ensure_one()
        return product.taxes_id.filtered(
            lambda t: t.type_tax_use == 'sale'
            and t.amount_type == 'percent'
            and (not t.company_id or t.company_id == self.company_id)
            and (t.price_include or not t.amount)
        )

    def _shopee_category_tax(self, categ, tax_date):
        """VAT mapped to ``categ`` on ``tax_date``; the nearest ancestor with a map wins."""
        self.ensure_one()
        maps = self.shopee_tax_map_ids.filtered(
            lambda m: (not m.date_from or m.date_from <= tax_date) and (not m.date_to or tax_date <= m.date_to)
        )
        while categ:
            hit = maps.filtered(lambda m, c=categ: m.categ_id == c)
            if hit:
                return hit[0].tax_id
            categ = categ.parent_id
        return self.env['account.tax']

    def _shopee_resolve_line_tax(self, product, external_tax_ids, tax_date):
        """Return ``(taxes, source)`` for a product line: external > product > category map > store default."""
        self.ensure_one()
        none = self.env['account.tax']
        if external_tax_ids and (taxes := self.try_get_odoo_tax(external_tax_ids)):
            return taxes, 'external'
        if product and product != self.fallback_product_id:
            if taxes := self._shopee_valid_product_taxes(product):
                return taxes, 'product'
        if product and (taxes := self._shopee_category_tax(product.categ_id, tax_date)):
            return taxes, 'category'
        default = self.shopee_sale_tax_id
        if default and (not default.company_id or default.company_id == self.company_id):
            return default, 'default'
        return none, False

    def _shopee_tax_date(self, data):
        """Tax date used while an order is imported: the order date in the shop time zone, else today there.

        A store dating invoices at their creation is also taxed at the order date here; ``_create_invoices``
        re-taxes with the invoice date.
        """
        try:
            ordered = self._omni_parse_datetime(data.get('date_order'))
        except (ValueError, OverflowError):
            ordered = None
        return fields.Date.context_today(self.with_context(tz=self.shop_tz or 'UTC'), ordered)

    def _omni_prepare_order_line_vals(self, line, data):
        vals = super()._omni_prepare_order_line_vals(line, data)
        if self.channel == 'shopee' and self.shopee_multi_tax:
            product = self.env['product.product'].browse(vals['product_id'])
            source = self._shopee_resolve_line_tax(
                product, line.get('taxes') or [], self._shopee_tax_date(data))[1]
            vals['omni_tax_source'] = source
        return vals

    # ------------------------------------------------------------------ allocation across tax groups

    @api.model
    def _shopee_tax_group_bases(self, items):
        """Sum ``(tax ids, amount)`` pairs per tax group; groups whose total is not positive are dropped."""
        bases = defaultdict(float)
        for tax_ids, amount in items:
            bases[tuple(sorted(tax_ids))] += amount
        return {key: val for key, val in bases.items() if val > 0}

    @api.model
    def _shopee_vals_tax_ids(self, vals):
        """Tax ids of a sale.order.line create-values dict (``Command.set`` / ``Command.clear`` lists)."""
        ids = set()
        for cmd in vals.get('tax_ids') or []:
            if cmd[0] == Command.SET:
                ids = set(cmd[2])
            elif cmd[0] == Command.LINK:
                ids.add(cmd[1])
            elif cmd[0] == Command.CLEAR:
                ids = set()
        return ids

    @api.model
    def _shopee_split_amount(self, currency, amount, bases, capped=True):
        """Split ``amount`` over the tax groups of ``bases`` ({group: S_k}) as round(amount * S_k / S).

        Every part stays in [0, S_k] (``capped``; the shipping fee is not bounded by the goods, so it uses
        ``capped=False`` and only keeps parts non-negative). The rounding remainder, positive or negative, goes to
        the group with the largest S_k (smallest tax id on a tie) as far as that group allows, then to the next one.
        The parts add up to ``amount`` unless a capped ``amount`` exceeds the sum of the groups: the caller finds the
        unallocated rest with ``amount - sum(parts)``.
        """
        total = sum(bases.values())
        if total <= 0 or amount <= 0:
            return dict.fromkeys(bases, 0.0)
        unit = currency.rounding
        order = sorted(bases, key=lambda key: (-bases[key], key))
        caps = {
            key: float_round(base, precision_rounding=unit, rounding_method='DOWN') if capped else float('inf')
            for key, base in bases.items()
        }
        shares = {key: min(max(currency.round(amount * base / total), 0.0), caps[key]) for key, base in bases.items()}
        left = currency.round(amount - sum(shares.values()))
        for key in order:
            if currency.is_zero(left):
                break
            room = caps[key] - shares[key] if left > 0 else -shares[key]
            moved = min(left, room) if left > 0 else max(left, room)
            shares[key] = currency.round(shares[key] + moved)
            left = currency.round(left - moved)
        return shares

    def _shopee_group_label(self, group):
        taxes = self.env['account.tax'].browse(group)
        return ', '.join(taxes.mapped('name')) or self.env._('No tax')

    def _shopee_split_discount_vals(self, order, vals, bases):
        """Turn one order-level discount (create-values with a negative price_unit) into one line per tax group.

        With a single group the line is kept whole and carries that group's tax. Each line keeps the base S_k it
        was computed from (``omni_tax_alloc_base``) so the allocation stays readable on the order. A discount larger
        than the goods it can be spread on is allocated up to those goods and the order is flagged for review.
        """
        self.ensure_one()
        currency = order.currency_id
        amount = -vals['price_unit']
        shares = self._shopee_split_amount(currency, amount, bases)
        left = currency.round(amount - sum(shares.values()))
        if left > 0:
            self._shopee_flag_tax_review(order, self.env._(
                'The discount %(name)s of %(amount)s is larger than the goods it can be spread on (%(base)s): '
                '%(left)s was not allocated across the tax groups.',
                name=vals['name'],
                amount=amount,
                base=sum(bases.values()),
                left=left,
            ))
        parts = [(group, share) for group, share in sorted(shares.items()) if share]
        if not parts:
            parts = [(min(bases), 0.0)]
        result = []
        for group, share in parts:
            part = dict(
                vals,
                price_unit=-share,
                tax_ids=[Command.set(list(group))] if group else [Command.clear()],
                omni_tax_alloc_type='voucher',
                omni_tax_alloc_base=bases[group],
                omni_tax_alloc_ref=vals['name'],
            )
            if len(bases) > 1:
                part['name'] = f"{vals['name']} ({self._shopee_group_label(group)})"
            result.append(part)
        return result

    def _omni_create_order_discount_line_vals(self, order, data, lines_vals):
        result = super()._omni_create_order_discount_line_vals(order, data, lines_vals)
        if self.channel != 'shopee' or not result:
            return result
        bases = self._shopee_tax_group_bases(
            (self._shopee_vals_tax_ids(cmd[2]), cmd[2]['price_unit'] * cmd[2].get('product_uom_qty', 1.0))
            for cmd in lines_vals
        ) if self.shopee_multi_tax else {}
        split = []
        if bases:
            discounts = [d for d in data.get('discounts') or [] if float(d.get('amount') or 0.0) > 0]
            for disc, vals in zip(discounts, result):
                if disc.get('taxes') and self.try_get_odoo_tax(disc['taxes']):
                    split.append(vals)  # the channel names the tax of this voucher: keep it as it is
                else:
                    split.extend(self._shopee_split_discount_vals(order, vals, bases))
        else:
            split = result
        # Mark every Shopee discount line as a voucher so historical returns/P&L survive discount_product_id changes.
        return [dict(vals, omni_tax_alloc_type='voucher') for vals in split]

    # ------------------------------------------------------------------ rounding difference

    def _shopee_review_users(self):
        """Who is asked to check an order whose total is off: accountants, else the store's alert users."""
        self.ensure_one()
        group = self.env.ref('account.group_account_user')
        users = self.env['res.users'].search([
            ('all_group_ids', 'in', group.ids),
            ('company_ids', 'in', self.company_id.ids),
            ('share', '=', False),
        ])
        return users or self.alert_user_ids or self.user_id or self.env.user

    def _shopee_flag_tax_review(self, order, reason):
        """Mark ``order`` for tax review with ``reason`` and ask the accountants to check it."""
        self.ensure_one()
        if order.omni_tax_review_needed:
            order.message_post(body=reason)
            return
        # sudo: technical write to flag tax review on sale.order from order sync workers.
        order.sudo().omni_tax_review_needed = True
        summary = self.env._('Check the VAT of the order')
        for user in self._shopee_review_users():
            order.activity_schedule(
                'mail.mail_activity_data_todo', summary=summary, note=reason, user_id=user.id,
                omni_alert_key=f'shopee_tax_review:{user.id}',
            )

    def _shopee_fold_difference(self, order, diff):
        """Add a small ``diff`` to the largest taxed goods line; return what is left to book (``diff`` if none)."""
        self.ensure_one()
        currency = order.currency_id
        goods = order.order_line.filtered(
            lambda ln: not ln.display_type and not ln.is_delivery and not ln.omni_tax_alloc_type
            and ln.price_unit > 0 and any(ln.tax_ids.mapped('amount'))
        )
        if not goods:
            return diff
        biggest = max(goods, key=lambda ln: (ln.price_unit * ln.product_uom_qty, -ln.id))
        total_before = order.amount_total
        biggest.price_unit += diff / biggest.product_uom_qty
        order.message_post(body=self.env._(
            'Rounding difference of %(diff)s added to the price of %(line)s.',
            diff=diff,
            line=biggest.name,
        ))
        return float_round(diff - (order.amount_total - total_before), precision_rounding=currency.rounding)

    def _omni_prepare_price_difference_vals(self, order, diff, data):
        """Review large gaps and only inherit a single included VAT rate."""
        if self.channel != 'shopee':
            return super()._omni_prepare_price_difference_vals(order, diff, data)
        currency = order.currency_id
        over_tolerance = float_compare(
            abs(diff), self.price_difference_tolerance, precision_rounding=currency.rounding) > 0
        returned = data.get('is_cancelled') or data.get('is_returned')
        # sudo: technical write to store computed VAT difference metadata on sale.order.
        order.sudo().write({
            'omni_tax_difference': diff,
            'omni_tax_review_reason': 'unknown' if over_tolerance or returned else 'rounding',
        })
        if returned:
            if over_tolerance:
                self._shopee_flag_difference(order, diff)
            return None
        if not over_tolerance and self.shopee_multi_tax:
            diff = self._shopee_fold_difference(order, diff)
            if currency.is_zero(diff):
                return None
        try:
            vals = super()._omni_prepare_price_difference_vals(order, diff, data)
        except OmniError:
            self._shopee_flag_tax_review(order, self.env._(
                'The order total differs from the Shopee total by %(diff)s and the store has no price difference '
                'product (nor fallback product) to book it: the difference was not booked. Configure one, then '
                'check the VAT mapping of the order.',
                diff=diff,
            ))
            return None
        if over_tolerance:
            self._shopee_flag_difference(order, diff)
        taxes = order._shopee_difference_tax()
        # Invoice lines copy the sale line description, independent of the sync user's language.
        label_env = order.with_context(lang='vi_VN').env if self.env['res.lang']._lang_get('vi_VN') else order.env
        return dict(
            vals, name=label_env._('Discount/price adjustment'),
            tax_ids=[Command.set(taxes.ids)], omni_tax_alloc_type='price_difference',
        )

    def _shopee_flag_difference(self, order, diff):
        """Explain the signed difference and the configured threshold on the review activity."""
        self._shopee_flag_tax_review(order, self.env._(
            'The order total differs from the Shopee total by %(diff)s, more than the tolerance of '
            '%(tolerance)s. Check the VAT mapping of the products (tax included, category map).',
            diff=diff,
            tolerance=self.price_difference_tolerance,
        ))

    def try_get_odoo_tax(self, external_tax_ids):
        """Hook for mapping external tax IDs to Odoo account.tax records."""
        del external_tax_ids
        return False

    def get_taxes_from_external_list(self, product, external_tax_ids):
        """Resolve Odoo account.tax for product given external tax IDs."""
        self.ensure_one()
        del product
        if self.channel == 'shopee':
            if not external_tax_ids and self.shopee_sale_tax_id:
                if not self.shopee_sale_tax_id.company_id or self.shopee_sale_tax_id.company_id == self.company_id:
                    return self.shopee_sale_tax_id
            if external_tax_ids:
                odoo_tax = self.try_get_odoo_tax(external_tax_ids)
                if odoo_tax:
                    return odoo_tax
            return self.env['account.tax']
        if external_tax_ids:
            odoo_tax = self.try_get_odoo_tax(external_tax_ids)
            if odoo_tax:
                return odoo_tax
        return self.env['account.tax']

    def _omni_line_taxes(self, line: dict, data: dict, product=None):
        """Shopee line taxes resolution hook: uses shopee_sale_tax_id if no external taxes."""
        self.ensure_one()
        if self.channel == 'shopee':
            if product is None:
                product = self._omni_get_line_product(line)
            external_tax_ids = line.get('taxes') or []
            if self.shopee_multi_tax:
                return self._shopee_resolve_line_tax(product, external_tax_ids, self._shopee_tax_date(data))[0]
            return self.get_taxes_from_external_list(product, external_tax_ids)
        return super()._omni_line_taxes(line, data, product=product)

    def _omni_discount_taxes(self, disc: dict, data: dict):
        """Shopee discount taxes hook: uses shopee_sale_tax_id (same company) when set."""
        self.ensure_one()
        if self.channel == 'shopee':
            external_tax_ids = disc.get('taxes') or []
            return self.get_taxes_from_external_list(self.discount_product_id, external_tax_ids)
        return super()._omni_discount_taxes(disc, data)
