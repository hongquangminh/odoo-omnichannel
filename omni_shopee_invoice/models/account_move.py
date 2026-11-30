# License OPL-1 (https://www.odoo.com/documentation/user/14.0/legal/licenses/licenses.html#odoo-apps).
# pylint: disable=abstract-method,no-member,protected-access,missing-function-docstring,no-raise-unlink
"""Guards: bills, settlement entries and partials change only through fee invoice actions."""

from odoo import api, fields, models
from odoo.exceptions import UserError

from .omni_shopee_invoice_locked import internal_granted

# write() keys worth an ownership query: every other write on account.move skips the guard entirely.
GUARDED_MOVE_KEYS = frozenset({'state', 'partner_id', 'company_id', 'currency_id', 'move_type', 'journal_id',
                               'line_ids', 'invoice_line_ids', 'date', 'invoice_date', 'ref'})
IDENTITY_FIELDS = ('partner_id', 'company_id', 'currency_id', 'move_type', 'journal_id')
FROZEN_FIELDS = ('line_ids', 'invoice_line_ids', 'date', 'invoice_date', 'ref')
FROZEN_LINE_KEYS = frozenset({'account_id', 'balance', 'debit', 'credit', 'amount_currency', 'price_unit',
                              'quantity', 'tax_ids', 'partner_id', 'currency_id', 'product_id', 'discount',
                              'move_id', 'tax_line_id'})
# account.partial.reconcile fields that carry the amount or the two items of a partial: a settlement in force
# keeps them as created (full_reconcile_id and exchange_move_id stay free, Odoo itself writes them later).
FROZEN_PARTIAL_KEYS = ('amount', 'debit_amount_currency', 'credit_amount_currency', 'debit_move_id',
                       'credit_move_id', 'company_id')


def _value_changes(record, name, value):
    """True when writing ``value`` to field ``name`` of ``record`` would change it: the guard looks at the
    value, not at the presence of the key."""
    field = record._fields[name]
    if field.type == 'many2one':
        new = value.id if isinstance(value, models.BaseModel) else value
        return (record[name].id or False) != (new or False)
    if field.type == 'date':
        return (fields.Date.to_date(value) or False) != (record[name] or False)
    return (record[name] or False) != (value or False)


class AccountMove(models.Model):
    """Refuse changes to bills and entries owned by a Shopee fee invoice."""

    _inherit = 'account.move'

    def _shopee_invoice_scope(self):
        if internal_granted(self.env):
            return {}
        return self.env['omni.shopee.fee.invoice']._shopee_invoice_guard_scope(self)

    def _shopee_invoice_refuse(self, scope, action):
        for move in self:
            if move.id in scope:
                raise UserError(self.env._(
                    'Document %(move)s belongs to Shopee fee invoice %(invoice)s: %(action)s only through the '
                    'invoice actions.', move=move.display_name, invoice=scope[move.id][1], action=action))

    def _post(self, soft=True):
        todo = self.filtered(lambda move: move.state != 'posted')
        if todo:
            todo._shopee_invoice_refuse(todo._shopee_invoice_scope(), self.env._('posting'))
        return super()._post(soft)

    def write(self, vals):
        if GUARDED_MOVE_KEYS.intersection(vals):
            scope = self._shopee_invoice_scope()
            for move in self:
                if move.id not in scope:
                    continue
                level, invoice_name = scope[move.id]
                changed = []
                if 'state' in vals and vals['state'] != move.state:
                    changed.append('state')
                changed += [name for name in IDENTITY_FIELDS if name in vals and _value_changes(move, name, vals[name])]
                if level == 'frozen':
                    changed += [name for name in FROZEN_FIELDS if name in vals and (
                        name in ('line_ids', 'invoice_line_ids') or _value_changes(move, name, vals[name]))]
                if changed:
                    raise UserError(self.env._(
                        'Document %(move)s belongs to Shopee fee invoice %(invoice)s: do not edit %(fields)s '
                        'directly.', move=move.display_name, invoice=invoice_name, fields=', '.join(changed)))
        return super().write(vals)

    def button_draft(self):
        self._shopee_invoice_refuse(self._shopee_invoice_scope(), self.env._('resetting to draft'))
        return super().button_draft()

    def button_cancel(self):
        self._shopee_invoice_refuse(self._shopee_invoice_scope(), self.env._('cancelling'))
        return super().button_cancel()

    def unlink(self):
        self._shopee_invoice_refuse(self._shopee_invoice_scope(), self.env._('deleting'))
        return super().unlink()

    def _reverse_moves(self, default_values_list=None, cancel=False):
        self._shopee_invoice_refuse(self._shopee_invoice_scope(), self.env._('reversing'))
        return super()._reverse_moves(default_values_list=default_values_list, cancel=cancel)


class AccountMoveLine(models.Model):
    """Freeze the lines of a bill or entry that is settling, settled or in force."""

    _inherit = 'account.move.line'

    def _shopee_invoice_refuse_frozen(self, moves):
        if internal_granted(self.env) or not moves:
            return
        scope = self.env['omni.shopee.fee.invoice']._shopee_invoice_guard_scope(moves)
        for move in moves:
            if scope.get(move.id, ('', ''))[0] == 'frozen':
                raise UserError(self.env._(
                    'Lines of document %(move)s belong to Shopee fee invoice %(invoice)s, which is settling or '
                    'settled: do not edit the lines.', move=move.display_name, invoice=scope[move.id][1]))

    @api.model_create_multi
    def create(self, vals_list):
        move_ids = set()
        for vals in vals_list:
            move = vals.get('move_id')
            if isinstance(move, models.BaseModel):
                move_ids.add(move.id)
            elif isinstance(move, int):
                move_ids.add(move)
        if move_ids:
            self._shopee_invoice_refuse_frozen(self.env['account.move'].browse(move_ids))
        return super().create(vals_list)

    def write(self, vals):
        if FROZEN_LINE_KEYS.intersection(vals):
            moves = self.move_id
            if vals.get('move_id'):                      # the TARGET document: a line cannot be slipped into a
                target = vals['move_id']                 # frozen document, nor taken out of one
                moves |= self.env['account.move'].browse(target.id if isinstance(target, models.BaseModel) else target)
            self._shopee_invoice_refuse_frozen(moves)
        return super().write(vals)

    def unlink(self):
        self._shopee_invoice_refuse_frozen(self.move_id)
        return super().unlink()


class AccountPartialReconcile(models.Model):
    """Keep the partials of a settlement in force as created."""

    _inherit = 'account.partial.reconcile'

    def _shopee_invoice_owners(self):
        """Names of the settlements in force that own one of these partials."""
        if internal_granted(self.env) or not self:
            return {}
        # The user editing a partial cannot read settlements: ids and invoice names only.
        rows = self.env['omni.shopee.fee.invoice.settlement'].sudo().search_read(
            [('partial_ids', 'in', self.ids), ('cancelled_at', '=', False)], ['invoice_id', 'partial_ids'])
        return {partial_id: row['invoice_id'][1] for row in rows for partial_id in row['partial_ids']}

    def write(self, vals):
        keys = [name for name in FROZEN_PARTIAL_KEYS if name in vals]
        if keys:
            owners = self._shopee_invoice_owners()
            changed = owners and self.filtered(lambda partial: partial.id in owners and any(
                _value_changes(partial, name, vals[name]) for name in keys))
            if changed:
                raise UserError(self.env._(
                    'This reconciliation belongs to the settlement of Shopee fee invoice %(invoice)s: do not '
                    'change its amount or items.', invoice=', '.join(sorted({owners[p.id] for p in changed}))))
        return super().write(vals)

    def unlink(self):
        owners = self._shopee_invoice_owners()
        owned = [partial.id for partial in self if partial.id in owners]
        if owned:
            raise UserError(self.env._(
                'This reconciliation belongs to the settlement of Shopee fee invoice %(invoice)s: remove it only '
                'with "Cancel settlement".', invoice=', '.join(sorted({owners[pid] for pid in owned}))))
        return super().unlink()
