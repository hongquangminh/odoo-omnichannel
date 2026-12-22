# License OPL-1 (https://www.odoo.com/documentation/user/14.0/legal/licenses/licenses.html#odoo-apps).
# pylint: disable=abstract-method,no-member,protected-access
"""Create the vendor bill and check it line by line against the XML, one tax rate per line."""

from collections import defaultdict

from odoo import fields, models
from odoo.exceptions import UserError


class ShopeeFeeInvoiceBill(models.Model):
    """Create and check the vendor bill of a Shopee fee invoice."""

    _inherit = 'omni.shopee.fee.invoice'  # pylint: disable=consider-merging-classes-inherited

    def _bill_ref(self):
        self.ensure_one()
        return f'{self.form_code}{self.series}-{self.number}'

    # -- preconditions and creation -------------------------------------------------------------------
    def _bill_prerequisites(self):
        self.ensure_one()
        store = self.store_id
        problems = self._invoice_preflight_problems()          # configuration, parties and itemised list
        if self.state != 'draft':
            problems.append(self.env._('Invoice %(invoice)s is no longer a draft.', invoice=self.name))
        untyped = self.line_ids.filtered(lambda line: not line.fee_type)
        if untyped:
            problems.append(self.env._('Choose a fee type for the line(s): %(lines)s.',
                                       lines=', '.join(untyped.mapped('name'))))
        if not (self.period_from and self.period_to) or self.period_to < self.period_from:
            problems.append(self.env._('Set the fee period (from date – to date).'))
        if not self.accounting_date:
            problems.append(self.env._('Set the bill accounting date.'))
        for line in self.line_ids:
            if not store._shopee_invoice_tax_for(line.tax_rate):
                problems.append(self.env._(
                    'No configured tax matches the %(rate)s%% rate of line "%(line)s".',
                    rate=line.tax_rate, line=line.name))
        own = self._own_account_types()
        if own:
            problems.append(self.env._(
                'The following fee types are booked on their own account and cannot be settled: %(types)s.',
                types=', '.join(own)))
        vendor = store._shopee_payment_settings()['vendor_partner']
        bill_ref = self._bill_ref()
        if vendor and bill_ref:
            dup_domain = [
                ('move_type', '=', 'in_invoice'),
                ('partner_id', '=', vendor.id),
                ('company_id', '=', self.company_id.id),
                ('ref', '=', bill_ref),
                ('state', '!=', 'cancel'),
            ]
            if self.bill_id:
                dup_domain.append(('id', '!=', self.bill_id.id))
            existing_bill = self.env['account.move'].search(dup_domain, limit=1)
            if existing_bill:
                problems.append(self.env._(
                    'Vendor bill %(bill)s already exists with reference %(ref)s.',
                    bill=existing_bill.name or existing_bill.id, ref=bill_ref))
        return problems

    def _bill_vals(self):
        self.ensure_one()
        store = self.store_id
        payment = store._shopee_payment_settings()
        return {
            'move_type': 'in_invoice',
            'partner_id': payment['vendor_partner'].id,
            'journal_id': store._shopee_invoice_settings()['journal'].id,
            'company_id': self.company_id.id,
            'currency_id': self.company_id.currency_id.id,
            'invoice_date': self.invoice_date,
            'date': self.accounting_date,
            'ref': self._bill_ref(),
            'invoice_payment_term_id': False,    # one payable line only: settlement needs exactly one
            'invoice_line_ids': [(0, 0, {
                'name': line.name,
                'account_id': store._shopee_invoice_account(line.fee_type).id,
                'quantity': 1,
                'price_unit': line.amount_untaxed,
                'tax_ids': [(6, 0, store._shopee_invoice_tax_for(line.tax_rate).ids)],
            }) for line in self.line_ids.sorted('sequence')],
        }

    def action_create_bill(self):
        """Create the draft vendor bill from the XML lines and mark the invoice billed."""
        self._check_accountant()
        for invoice in self.sorted('id'):
            invoice._lock_invoice_row()
            problems = invoice._bill_prerequisites()
            if problems:
                raise UserError('\n'.join(problems))
            bill = self.env['account.move'].with_company(invoice.company_id).create(invoice._bill_vals())
            payable = bill.line_ids.filtered(lambda line: line.display_type == 'payment_term')
            if len(payable) != 1:
                raise UserError(self.env._('The bill has %(count)s payable lines; exactly one is required.',
                                           count=len(payable)))
            # The payable line sits on the provisional payable account: settlement reconciles against it.
            payable.account_id = invoice.store_id._shopee_payment_settings()['fee_clearing_account']
            # sudo: immutable attachments are copied onto the bill after accounting and company checks (FC item 4).
            for attachment in (invoice.xml_attachment_id | invoice.pdf_attachment_id):
                # sudo: accountant may lack ir.attachment copy ACL on read-only fee invoice attachments.
                attachment.sudo().copy({'res_model': 'account.move', 'res_id': bill.id,
                                        'company_id': invoice.company_id.id})
            invoice._sudo_internal().write({'bill_id': bill.id, 'state': 'billed'})
            invoice.action_check_bill()
            invoice.message_post(body=self.env._('Created draft bill %(bill)s.', bill=bill.display_name))
            bill.message_post(body=self.env._('Created from Shopee fee invoice %(invoice)s.', invoice=invoice.name))
        return True

    # -- the bill check (§5.3 step 3) ----------------------------------------------------------------
    def _bill_line_problems(self, bill, currency):  # pylint: disable=too-many-locals
        """Compare the XML lines and the bill product lines per expense account as two multisets of
        ``(untaxed, tax, tax amount, total)`` (§3.1): a swapped tax between two lines of the same amount on the
        same account changes nothing, a swap across accounts or amounts is caught."""
        store = self.store_id

        def amount(value):
            return int(round(currency.round(value)))

        def money(value):
            # VND amounts in user messages: thousands separators and no trailing ``.0`` (FC Task 6).
            return currency.format(value)

        def signature(untaxed, taxes, tax_amount, total):
            return (amount(untaxed), tuple(sorted(taxes.ids)), amount(tax_amount), amount(total))

        def tax_names(taxes):
            return ', '.join(taxes.mapped('name')) or '-'

        xml_groups = defaultdict(list)
        for line in self.line_ids.sorted('sequence'):
            xml_groups[store._shopee_invoice_account(line.fee_type).id].append(line)
        bill_groups = defaultdict(list)
        products = bill.invoice_line_ids.filtered(lambda line: line.display_type == 'product')
        for line in products:
            bill_groups[line.account_id.id].append(line)

        problems = []
        for account_id in sorted(set(xml_groups) | set(bill_groups)):
            remaining = list(bill_groups.get(account_id, []))
            for line in xml_groups.get(account_id, []):
                signature_xml = signature(
                    line.amount_untaxed, store._shopee_invoice_tax_for(line.tax_rate),
                    line.amount_tax, line.amount_total)
                match = next((candidate for candidate in remaining if signature(
                    candidate.price_subtotal, candidate.tax_ids,
                    candidate.price_total - candidate.price_subtotal, candidate.price_total) == signature_xml),
                    None)
                if match is not None:
                    remaining.remove(match)
                    continue
                closest = min(remaining, key=lambda candidate, line_untaxed=amount(line.amount_untaxed): abs(
                    amount(candidate.price_subtotal) - line_untaxed), default=None)
                if closest is None:
                    problems.append(self.env._(
                        'Fee line "%(line)s" has no matching line in the bill.',
                        line=line.name))
                else:
                    # FC Task 6: the mismatch message already names this bill line, so drop it from ``remaining``
                    # rather than repeating it as an "extra line" (a swapped tax looked like a surplus row).
                    remaining.remove(closest)
                    problems.append(self.env._(
                        'Fee line "%(line)s" does not match the bill: XML untaxed %(x_untaxed)s, '
                        'tax %(x_tax)s, tax amount %(x_tax_amount)s, total %(x_total)s; '
                        'bill untaxed %(b_untaxed)s, tax %(b_tax)s, tax amount %(b_tax_amount)s, total %(b_total)s.',
                        line=line.name, x_untaxed=money(line.amount_untaxed),
                        x_tax=tax_names(store._shopee_invoice_tax_for(line.tax_rate)),
                        x_tax_amount=money(line.amount_tax), x_total=money(line.amount_total),
                        b_untaxed=money(closest.price_subtotal), b_tax=tax_names(closest.tax_ids),
                        b_tax_amount=money(closest.price_total - closest.price_subtotal),
                        b_total=money(closest.price_total)))
            for extra in remaining:
                problems.append(self.env._(
                    'The bill has an extra line "%(line)s" (untaxed %(untaxed)s, tax %(tax)s, '
                    'tax amount %(tax_amount)s, total %(total)s).',
                    line=extra.name, untaxed=money(extra.price_subtotal), tax=tax_names(extra.tax_ids),
                    tax_amount=money(extra.price_total - extra.price_subtotal), total=money(extra.price_total)))
        return problems

    def _bill_problems(self, bill):  # pylint: disable=too-many-locals,too-many-branches
        """Everything that must hold between the XML and the bill. Run at creation, on demand, at confirmation
        and twice in the settlement job (before and after posting). D1 checks the accounting date in both phases."""
        self.ensure_one()
        store = self.store_id
        company = self.company_id
        currency = company.currency_id
        payment = store._shopee_payment_settings()
        clearing = payment['fee_clearing_account']
        vendor = payment['vendor_partner'].commercial_partner_id
        if not bill or not bill.exists():
            return [self.env._('Bill no longer exists.')]
        problems = []
        if bill.move_type != 'in_invoice':
            problems.append(self.env._('The bill must be a vendor bill (in_invoice).'))
        if bill.company_id != company or bill.currency_id != currency:
            problems.append(self.env._('The bill must belong to company %(company)s and use VND.',
                                       company=company.name))
        if bill.partner_id.commercial_partner_id != vendor:
            problems.append(self.env._('The bill partner must be %(partner)s.', partner=vendor.display_name))
        if bill.journal_id.type != 'purchase':
            problems.append(self.env._('The bill journal must be of type purchase.'))
        if bill.invoice_date != self.invoice_date:
            problems.append(self.env._('The bill invoice date must be %(date)s.', date=self.invoice_date))
        # D1: the bill accounting date must match the invoice accounting date before and after posting.
        if bill.date != self.accounting_date:
            problems.append(self.env._(
                'The bill accounting date is missing or differs from the fee invoice accounting date (%(date)s).',
                date=self.accounting_date))
        if bill.ref != self._bill_ref():
            problems.append(self.env._('The bill reference must be %(ref)s.', ref=self._bill_ref()))
        for label, have, want in ((self.env._('Untaxed'), bill.amount_untaxed, self.amount_untaxed),
                                  (self.env._('Tax'), bill.amount_tax, self.amount_tax),
                                  (self.env._('Total'), bill.amount_total, self.amount_total)):
            if currency.compare_amounts(have, want):
                problems.append(self.env._(
                    '%(label)s of the bill is %(have)s, the XML invoice is %(want)s.',
                    label=label, have=currency.format(have), want=currency.format(want)))
        problems.extend(self._bill_line_problems(bill, currency))
        payable = bill.line_ids.filtered(lambda line: line.display_type == 'payment_term')
        if len(payable) != 1:
            problems.append(self.env._('The bill must have exactly one payable line (it has %(count)s).',
                                       count=len(payable)))
        else:
            if payable.account_id != clearing:
                problems.append(self.env._('The payable line of the bill must be on the provisional payable '
                                           'account %(account)s.', account=clearing.display_name))
            if currency.compare_amounts(payable.balance, -self.amount_total):
                problems.append(self.env._('The payable line of the bill must equal -%(total)s (it is %(have)s).',
                                           total=currency.format(self.amount_total),
                                           have=currency.format(payable.balance)))
            if payable.matched_debit_ids or payable.matched_credit_ids:
                problems.append(self.env._('The bill already has a payment or reconciliation.'))
        isolated = store._shopee_invoice_isolated_accounts()
        wallet_lines = bill.line_ids.filtered(lambda line: line.account_id in isolated)
        if wallet_lines:
            problems.append(self.env._('The bill must not use the Shopee wallet accounts (%(accounts)s).',
                                       accounts=', '.join(wallet_lines.account_id.mapped('display_name'))))
        stray = (bill.line_ids - payable).filtered(lambda line: line.account_id == clearing)
        if stray:
            problems.append(self.env._('Only the payable line may use the provisional payable account.'))
        return problems

    def _shopee_invoice_assert_bill(self, bill):
        problems = self._bill_problems(bill)
        if problems:
            raise UserError('\n'.join(problems))

    def action_check_bill(self):
        """Re-check the bill and store the problems on the invoice."""
        self._check_accountant()
        for invoice in self.filtered('bill_id'):
            problems = invoice._bill_problems(invoice.bill_id)
            invoice._sudo_internal().write({'bill_problems': '\n'.join(problems) or False})
        return True

    # -- leaving the billed state ----------------------------------------------------------------------
    def _shopee_invoice_detach_bill(self):
        """One atomic step: forget the bill and every trace of the confirmation, back to ``draft``."""
        self.ensure_one()
        bill = self.bill_id
        self._sudo_internal().write({
            'bill_id': False, 'state': 'draft', 'bill_problems': False, 'settle_error': False,
            'settle_job_uuid': False, 'confirmed_resolution': False, 'confirmed_variance': 0.0,
            'confirmed_lines_digest': False, 'confirmed_type_variances': False, 'confirmed_reason': False,
            'confirmed_ack': False})
        if bill:
            self.message_post(body=self.env._('Detached bill %(bill)s.', bill=bill.display_name))
        return bill

    def action_cancel_bill(self):
        """Delete a draft bill and return the invoice to draft."""
        self._check_manager()
        for invoice in self.sorted('id'):
            invoice._lock_invoice_row()
            if invoice.state != 'billed' or not invoice.bill_id:
                raise UserError(self.env._('Invoice %(invoice)s has no draft bill to cancel.', invoice=invoice.name))
            if invoice.bill_id.state != 'draft':
                raise UserError(self.env._(
                    'Bill %(bill)s is already posted: use "Detach bill" and handle the bill with the standard '
                    'documents.', bill=invoice.bill_id.display_name))
            bill = invoice._shopee_invoice_detach_bill()
            invoice._internal(bill).unlink()
        return True

    def action_detach_bill(self):
        """Detach a bill that was posted outside the flow, back to draft."""
        self._check_manager()
        for invoice in self.sorted('id'):
            invoice._lock_invoice_row()
            if invoice.state != 'billed' or not invoice.bill_id or invoice.bill_id.state == 'draft':
                raise UserError(self.env._(
                    'Only detach a bill that was posted outside the flow; cancel a draft bill instead.'))
            invoice._shopee_invoice_detach_bill()
        return True

    def write(self, vals):
        if 'accounting_date' in vals:
            wanted = fields.Date.to_date(vals['accounting_date'])
            for invoice in self:
                if invoice.bill_id and invoice.bill_id.state == 'posted' and wanted != invoice.accounting_date:
                    raise UserError(self.env._(
                        'Bill %(bill)s is already posted: the accounting date cannot be changed.',
                        bill=invoice.bill_id.display_name))
        result = super().write(vals)
        if 'accounting_date' in vals:
            for invoice in self.filtered(lambda inv: inv.bill_id and inv.bill_id.state == 'draft'):
                invoice._internal(invoice.bill_id).write({'date': invoice.accounting_date})
        return result
