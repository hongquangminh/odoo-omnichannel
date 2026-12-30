# License OPL-1 (https://www.odoo.com/documentation/user/14.0/legal/licenses/licenses.html#odoo-apps).
# pylint: disable=missing-function-docstring,protected-access,too-many-public-methods,c-extension-no-member
# pylint: disable=duplicate-code
"""Access rights, store choice and menus of the Shopee fee invoice, for accountants without Omnichannel rights."""

from lxml import etree

from odoo.exceptions import AccessError, UserError
from odoo.fields import Command
from odoo.tests.common import new_test_user
from odoo.tools.binary import BinaryBytes

from .common import SELLER_VAT, ShopeeInvoiceCase
from .invoice_fixtures import build_invoice_xml

WIZARDS = ('import', 'itemised', 'confirm', 'reason', 'store')
MENUS = ('menu_shopee_fee_invoice',)


class TestInvoiceSecurity(ShopeeInvoiceCase):
    """The four tests kept from XEDAP: rights, record rule, every action and the forged context."""

    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls.plain = new_test_user(cls.env, login='si_plain4', groups='base.group_user')
        cls.billing = new_test_user(cls.env, login='si_billing', groups='account.group_account_invoice')

    def _rights(self, user, model):
        return tuple(self.env[model].with_user(user).has_access(mode) for mode in ('read', 'write', 'create', 'unlink'))

    def test_access_matrix(self):
        read_only = (True, False, False, False)
        crud = (True,) * 4
        none = (False,) * 4
        expected = {
            'omni.shopee.fee.invoice': {'accountant': (True, True, True, False), 'manager': crud,
                                        'plain': none, 'billing': none},
            'omni.shopee.fee.invoice.line': {'accountant': (True, True, True, False), 'manager': crud,
                                             'plain': none, 'billing': none},
            'omni.shopee.fee.invoice.item': {'accountant': read_only, 'manager': read_only, 'plain': none,
                                             'billing': none},
            'omni.shopee.fee.invoice.settlement': {'accountant': read_only, 'manager': read_only, 'plain': none,
                                                   'billing': none},
            **{f'omni.shopee.fee.invoice.{wizard}.wizard': {'accountant': crud, 'manager': crud, 'plain': none,
                                                            'billing': none} for wizard in WIZARDS},
        }
        users = {'accountant': self.accountant, 'manager': self.manager, 'plain': self.plain, 'billing': self.billing}
        for model, per_user in expected.items():
            for name, rights in per_user.items():
                with self.subTest(model=model, user=name):
                    self.assertEqual(self._rights(users[name], model), rights)

    def test_the_record_rule_hides_other_companies(self):
        invoice = self.make_invoice()
        other = self.env['res.company'].create({'name': 'Other Co invoice rule'})
        outsider = new_test_user(self.env, login='si_outsider2', groups='account.group_account_manager',
                                 company_id=other.id, company_ids=[Command.set(other.ids)])
        with self.assertRaises(AccessError):
            invoice.with_user(outsider).check_access('read')
        self.assertFalse(self.env['omni.shopee.fee.invoice'].with_user(outsider).search([('id', '=', invoice.id)]))
        self.assertFalse(self.env['omni.shopee.fee.invoice.item'].with_user(outsider).search(
            [('invoice_id', '=', invoice.id)]))

    def test_actions_refuse_users_without_the_group(self):
        invoice = self.make_invoice()
        accountant_actions = (('action_create_bill', ()), ('action_check_bill', ()), ('action_recompute', ()),
                              ('action_open_itemised_wizard', ()), ('action_open_store_wizard', ()),
                              ('action_change_store', (str(self.shopee_store.id),)))
        manager_actions = (('action_cancel_bill', ()), ('action_detach_bill', ()), ('action_requeue', ()),
                           ('action_confirm_settle', ()), ('action_cancel_settlement', ('x',)),
                           ('action_open_confirm_wizard', ()), ('action_open_reason_wizard', ()))
        for user in (self.plain, self.billing):
            for action, args in accountant_actions + manager_actions:
                with self.subTest(user=user.login, action=action), self.assertRaises(AccessError):
                    getattr(invoice.with_user(user), action)(*args)
        for action, args in manager_actions:
            with self.subTest(user='accountant', action=action), self.assertRaises(AccessError):
                getattr(invoice.with_user(self.accountant), action)(*args)

    def test_wizards_belong_to_their_creator(self):
        """Another accounting user cannot read, change or confirm an open window."""
        invoice = self.make_invoice()
        values = {
            'import': {'xml_file': BinaryBytes(b'<x/>')},
            'itemised': {'invoice_id': invoice.id, 'itemised_file': BinaryBytes(b'x')},
            'confirm': {'invoice_id': invoice.id, 'reason': 'Mine'},
            'reason': {'invoice_id': invoice.id, 'reason': 'Mine'},
            'store': {'invoice_id': invoice.id, 'store_key': str(self.shopee_store.id)},
        }
        self.assertEqual(set(values), set(WIZARDS))
        for name, vals in values.items():
            wizard = self.env[f'omni.shopee.fee.invoice.{name}.wizard'].with_user(self.accountant).create(vals)
            self.env.flush_all()
            self.env.invalidate_all()
            other = wizard.with_user(self.manager)
            field = next(iter(vals))
            with self.subTest(wizard=name):
                self.assertFalse(other.search([('id', '=', wizard.id)]))
                with self.assertRaises(AccessError):
                    other.read([field])
                with self.assertRaises(AccessError):
                    other.write({field: vals[field]})
                with self.assertRaises(AccessError):
                    getattr(other, 'action_import' if name in ('import', 'itemised') else 'action_confirm')()
                with self.assertRaises(AccessError):
                    other.unlink()
                self.assertTrue(wizard.read([field]))

    def test_a_forged_internal_context_does_not_open_the_protected_fields(self):
        invoice = self.make_invoice()
        forged = invoice.with_user(self.manager).with_context(shopee_invoice_unfreeze=True)
        for vals in ({'amount_total': 1}, {'state': 'settled'}, {'bill_id': 1}, {'items_digest': 'x'}):
            with self.subTest(vals=vals), self.assertRaises(UserError):
                forged.write(vals)


class TestInvoiceStoreAccess(ShopeeInvoiceCase):
    """The 8 tests of the plan: an accountant who is not in the Omnichannel group picks, imports and changes."""

    def _store(self, shop_id, name='Synthetic shop'):
        return self.env['omni.store'].create({
            'name': name, 'channel': 'shopee', 'company_id': self.company.id,
            'shopee_shop_id': shop_id, 'shopee_vendor_partner_id': self.shopee_partner.id,
        })

    def _xml(self, **kwargs):
        kwargs.setdefault('seller_vat', SELLER_VAT)
        kwargs.setdefault('buyer_vat', self.company.partner_id.vat)
        kwargs.setdefault('shop_id', '')
        return build_invoice_xml(**kwargs)

    def _import_wizard(self, store_key, user=None, **kwargs):
        return self.env['omni.shopee.fee.invoice.import.wizard'].with_user(user or self.accountant).create({
            'xml_file': BinaryBytes(self._xml(**kwargs)), 'xml_filename': 'a.xml', 'store_key': store_key})

    def _choices(self, user, **context):
        field = self.env['omni.shopee.fee.invoice.import.wizard'].with_user(user).with_context(
            **context).fields_get(['store_key'])['store_key']
        return field['selection']

    def test_accountant_has_no_omnichannel_group(self):
        self.assertFalse(self.accountant.has_group('omni_core.group_omni_user'))
        with self.assertRaises(AccessError):
            self.shopee_store.with_user(self.accountant).read(['name'])

    def test_accountant_opens_import_wizard_from_the_list_header_picks_store_and_imports(self):
        action = self.env.ref('omni_shopee_invoice.action_shopee_fee_invoice_import_wizard')
        arch = self.env['omni.shopee.fee.invoice'].with_user(self.accountant).get_view(view_type='list')['arch']
        buttons = etree.fromstring(arch).xpath('//header/button[@type="action"]')
        self.assertEqual([(button.get('name'), button.get('display')) for button in buttons],
                         [(str(action.id), 'always')], 'Import Fee Invoice is the one list-header button')
        self.assertEqual((action.res_model, action.target), ('omni.shopee.fee.invoice.import.wizard', 'new'))
        wizard_model = self.env[action.res_model].with_user(self.accountant)
        self.assertTrue(wizard_model.get_view(view_type='form')['arch'])
        selection = wizard_model.fields_get(['store_key'])['store_key']['selection']
        key = str(self.shopee_store.id)
        self.assertIn(key, [value for value, _label in selection])
        invoice_action = wizard_model.create({
            'xml_file': BinaryBytes(self._xml(number='2000001')), 'xml_filename': 'a.xml',
            'store_key': key}).action_import()
        invoice = self.env['omni.shopee.fee.invoice'].browse(invoice_action['res_id'])
        self.assertEqual((invoice_action['res_model'], invoice.state, invoice.store_id),
                         ('omni.shopee.fee.invoice', 'draft', self.shopee_store))

    def test_change_store_wizard_and_back_to_list(self):
        invoice = self.make_invoice(number='3000001', itemised=False)
        other = self._store('other-shop', name='Second shop')
        action = invoice.with_user(self.accountant).action_open_store_wizard()
        self.assertEqual((action['res_model'], action['context']['default_invoice_id']),
                         ('omni.shopee.fee.invoice.store.wizard', invoice.id))
        wizard = self.env[action['res_model']].with_user(self.accountant).with_context(
            **action['context']).create({'invoice_id': invoice.id, 'store_key': str(other.id)})
        form = wizard.action_confirm()
        self.assertEqual((form['res_model'], form['res_id']), ('omni.shopee.fee.invoice', invoice.id))
        rows = self.env['omni.shopee.fee.invoice'].with_user(self.accountant).search_read(
            [('id', '=', invoice.id)], ['store_name'])
        self.assertEqual(rows[0]['store_name'], f'Second shop (#{other.id})')

    def test_change_store_wizard_is_refused_once_the_invoice_is_billed(self):
        invoice, _fees = self.billed_case()
        wizard = self.env['omni.shopee.fee.invoice.store.wizard'].with_user(self.accountant).create(
            {'invoice_id': invoice.id, 'store_key': str(self.shopee_store.id)})
        with self.assertRaises(UserError):
            wizard.action_confirm()
        self.assertEqual(invoice.store_id, self.shopee_store)

    def test_invoice_views_load_without_store_read(self):
        invoice = self.make_invoice()
        with self.assertRaises(AccessError):
            self.shopee_store.with_user(self.accountant).read(['name'])
        model = self.env['omni.shopee.fee.invoice'].with_user(self.accountant)
        for view_type in ('list', 'form', 'search'):
            with self.subTest(view_type=view_type):
                view = model.get_view(view_type=view_type)
                fields = set(etree.fromstring(view['arch']).xpath('//field/@name')) & set(model._fields)
                self.assertTrue(model.browse(invoice.id).read(sorted(fields)))
                if view_type != 'search':
                    self.assertIn('store_name', fields)
                    self.assertIn('store_id', fields)
        # the arch shows only the label; the Many2one stays invisible so no widget opens an omni.store list
        for view_type in ('list', 'form'):
            arch = etree.fromstring(model.get_view(view_type=view_type)['arch'])
            node = arch.xpath('//field[@name="store_id"]')[0]
            self.assertTrue(node.get('column_invisible') == '1' or node.get('invisible') == '1',
                            f'store_id must not be visible in the {view_type} view')
        search = etree.fromstring(model.get_view(view_type='search')['arch'])
        self.assertFalse(search.xpath('//field[@name="store_id"]'))
        self.assertTrue(search.xpath('//field[@name="store_name"]'))
        self.assertTrue(search.xpath('//filter[contains(@context, "store_name")]'))
        self.assertFalse(search.xpath('//filter[contains(@context, "store_id")]'))
        wizard = self.env['omni.shopee.fee.invoice.import.wizard'].with_user(self.accountant)
        self.assertEqual(wizard.fields_get(['store_key'])['store_key']['type'], 'selection')

    def test_selection_lists_only_allowed_companies(self):
        shown = [value for value, _label in self._choices(self.accountant)]
        self.assertEqual(shown, [str(self.shopee_store.id)])
        mine, foreign = self.shopee_store.id, self.foreign_store.id
        for allowed, wanted in (([self.company.id], {mine}), ([self.company_b.id], {foreign}),
                                ([self.company_b.id, self.company.id], {mine, foreign})):
            with self.subTest(allowed=allowed):
                keys = {int(value) for value, _label in self._choices(self.manager_ab, allowed_company_ids=allowed)}
                self.assertEqual(keys & {mine, foreign}, wanted)

    def test_forged_store_key_is_refused_at_the_action(self):
        wizard = self._import_wizard(str(self.shopee_store.id))
        self.env.cr.execute('UPDATE omni_shopee_fee_invoice_import_wizard SET store_key = %s WHERE id = %s',
                            [str(self.foreign_store.id), wizard.id])            # bypasses the selection
        wizard.invalidate_recordset()
        count = self.env['omni.shopee.fee.invoice'].search_count([])
        with self.assertRaises(AccessError):
            wizard.action_import()
        self.assertEqual(self.env['omni.shopee.fee.invoice'].search_count([]), count)

    def test_forged_store_key_outside_the_allowed_companies_is_refused(self):
        """The user may use both companies, but only company A is selected: a store of B must still be refused."""
        user = self.manager_ab
        wizard = self.env['omni.shopee.fee.invoice.import.wizard'].with_user(user).with_context(
            allowed_company_ids=[self.company.id]).create({
                'xml_file': BinaryBytes(self._xml()), 'xml_filename': 'a.xml', 'store_key': str(self.shopee_store.id)})
        self.env.cr.execute('UPDATE omni_shopee_fee_invoice_import_wizard SET store_key = %s WHERE id = %s',
                            [str(self.foreign_store.id), wizard.id])            # bypasses the selection
        wizard.invalidate_recordset()
        count = self.env['omni.shopee.fee.invoice'].search_count([])
        # QA Task 11: the check itself (not the store record rule) must refuse the forged key.
        with self.assertRaisesRegex(AccessError, 'The selected Shopee store was not found'):
            wizard.with_context(allowed_company_ids=[self.company.id]).action_import()
        self.assertEqual(self.env['omni.shopee.fee.invoice'].search_count([]), count)
        invoice = self.make_invoice()
        with self.assertRaises(AccessError):
            invoice.with_user(user).with_context(allowed_company_ids=[self.company.id]).action_change_store(
                str(self.foreign_store.id))
        self.assertEqual(invoice.store_id, self.shopee_store)

    def test_forged_store_key_of_a_store_that_is_not_shopee_is_refused(self):
        plain = self.env['omni.store'].create({'name': 'Plain store', 'company_id': self.company.id, 'channel': 'none'})
        wizard = self._import_wizard(str(self.shopee_store.id))
        self.env.cr.execute('UPDATE omni_shopee_fee_invoice_import_wizard SET store_key = %s WHERE id = %s',
                            [str(plain.id), wizard.id])
        wizard.invalidate_recordset()
        count = self.env['omni.shopee.fee.invoice'].search_count([])
        with self.assertRaises(AccessError):
            wizard.action_import()
        self.assertEqual(self.env['omni.shopee.fee.invoice'].search_count([]), count)
        invoice = self.make_invoice()
        with self.assertRaises(AccessError):
            invoice.with_user(self.accountant).action_change_store(str(plain.id))
        self.assertEqual(invoice.store_id, self.shopee_store)

    def test_company_revoked_between_opening_and_confirming_the_wizard(self):
        user = new_test_user(
            self.env, login='si_acc_two', groups='account.group_account_user', company_id=self.company.id,
            company_ids=[Command.set((self.company | self.company_b).ids)])
        wizard = self._import_wizard(str(self.shopee_store.id), user=user)       # allowed when the wizard opens
        count = self.env['omni.shopee.fee.invoice'].search_count([])
        user.write({'company_id': self.company_b.id, 'company_ids': [Command.set(self.company_b.ids)]})
        self.env.invalidate_all()
        with self.assertRaises(AccessError):
            wizard.with_user(user).action_import()
        self.assertEqual(self.env['omni.shopee.fee.invoice'].search_count([]), count)

    def test_menus_visible_to_accountant_without_omnichannel(self):
        menus = self.env['ir.ui.menu'].with_user(self.accountant)
        visible = menus.search([]).ids
        loaded = menus.load_menus(False)                     # what the web client really receives (QA Task 11)
        for xmlid in MENUS:
            with self.subTest(menu=xmlid):
                menu = self.env.ref(f'omni_shopee_invoice.{xmlid}')
                self.assertIn(menu.id, visible)
                self.assertIn(menu.id, loaded, f'{xmlid} is not in load_menus for the accountant')
                self.assertEqual(menu.group_ids, self.env.ref('account.group_account_user')
                                 | self.env.ref('account.group_account_manager'))
        menu = self.env.ref('omni_shopee_invoice.menu_shopee_fee_invoice')
        self.assertEqual(menu.parent_id, self.env.ref('omni_core.menu_omni_finance'))
        self.assertEqual(menu.action, self.env.ref('omni_shopee_invoice.action_shopee_fee_invoice'))
        for gone in ('menu_shopee_fee_invoice_import', 'menu_shopee_fee_invoice_accounting',
                     'menu_shopee_fee_invoice_import_accounting'):
            self.assertFalse(self.env.ref(f'omni_shopee_invoice.{gone}', raise_if_not_found=False),
                             f'{gone} was removed: the import wizard is a list-header button now')

    def test_menus_visible_to_accounting_manager_without_user_and_omnichannel_groups(self):
        """A user with only ``account.group_account_manager`` (which does not imply ``group_account_user``) is
        allowed everywhere else, so the menus must show for them too: the four menus and the Shopee parent menu."""
        pure = new_test_user(self.env, login='si_pure_mgr', groups='account.group_account_manager',
                             company_id=self.company.id)
        for xmlid in ('account.group_account_user', 'omni_core.group_omni_user', 'omni_core.group_omni_manager'):
            self.assertNotIn(self.env.ref(xmlid), pure.group_ids, f'fixture must not carry {xmlid}')
        loaded = self.env['ir.ui.menu'].with_user(pure).load_menus(False)
        wanted = {xmlid: self.env.ref(f'omni_shopee_invoice.{xmlid}') for xmlid in MENUS}
        wanted['omni_core.menu_omni_finance'] = self.env.ref('omni_core.menu_omni_finance')
        wanted['omni_core.menu_omni_root'] = self.env.ref('omni_core.menu_omni_root')
        for xmlid, menu in wanted.items():
            with self.subTest(menu=xmlid):
                self.assertIn(menu.id, loaded, f'{xmlid} is not in load_menus for the accounting manager')
                self.assertIn(menu.id, self.env['ir.ui.menu'].with_user(pure).search([]).ids)
        for parent in ('omni_core.menu_omni_finance', 'omni_core.menu_omni_root'):
            self.assertIn(self.env.ref('account.group_account_manager'), self.env.ref(parent).group_ids)
            self.assertIn(self.env.ref('account.group_account_user'), self.env.ref(parent).group_ids)

    def test_renaming_a_store_renames_the_store_column_of_its_invoices(self):
        """``store_name`` is stored: it must follow the store's name, or the list, its filter and its grouping keep
        the old label (QA Task 11)."""
        store = self._store('rename-shop', name='Before shop')
        invoice_id = self._import_wizard(str(store.id), number='4100001').action_import()['res_id']
        model = self.env['omni.shopee.fee.invoice'].with_user(self.accountant)
        self.assertEqual(model.browse(invoice_id).store_name, f'Before shop (#{store.id})')
        store.name = 'After shop'
        self.assertEqual(model.browse(invoice_id).store_name, f'After shop (#{store.id})')
        self.assertEqual(model.search([('store_name', '=', f'After shop (#{store.id})')]).ids, [invoice_id])
        self.assertFalse(model.search([('store_name', '=', f'Before shop (#{store.id})')]))
        self.env.cr.execute('SELECT store_name FROM omni_shopee_fee_invoice WHERE id = %s', [invoice_id])
        self.assertEqual(self.env.cr.fetchone()[0], f'After shop (#{store.id})')       # the stored column itself

    def test_two_stores_with_the_same_name_have_distinct_labels_and_groups(self):
        first = self._store('same-name-1', name='Twin shop')
        second = self._store('same-name-2', name='Twin shop')
        labels = dict(self._choices(self.accountant))
        self.assertEqual(labels[str(first.id)], f'Twin shop (#{first.id})')
        self.assertEqual(labels[str(second.id)], f'Twin shop (#{second.id})')
        self.assertNotEqual(labels[str(first.id)], labels[str(second.id)])
        invoices = {}
        for number, store in (('4000001', first), ('4000002', second)):
            invoices[store] = self._import_wizard(str(store.id), number=number).action_import()['res_id']
        model = self.env['omni.shopee.fee.invoice'].with_user(self.accountant)
        groups = model.formatted_read_group([('id', 'in', list(invoices.values()))], groupby=['store_name'],
                                            aggregates=['__count'])
        self.assertEqual({group['store_name']: group['__count'] for group in groups},
                         {f'Twin shop (#{first.id})': 1, f'Twin shop (#{second.id})': 1})
        for store, invoice_id in invoices.items():
            with self.subTest(store=store.id):
                opened = model.search([('store_name', '=', f'Twin shop (#{store.id})')])
                self.assertEqual(opened.ids, [invoice_id])
        other = invoices[first]
        model.browse(other).action_change_store(str(second.id))
        reopened = model.search([('store_name', '=', f'Twin shop (#{second.id})')])
        self.assertEqual(set(reopened.ids), set(invoices.values()))
        form = etree.fromstring(model.get_view(view_type='form')['arch'])
        fields = sorted(set(form.xpath('//field/@name')) & set(model._fields))
        self.assertEqual(model.browse(other).read(['store_name'])[0]['store_name'], f'Twin shop (#{second.id})')
        self.assertTrue(model.browse(other).read(fields))
