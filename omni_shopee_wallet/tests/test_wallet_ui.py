# License OPL-1 (https://www.odoo.com/documentation/user/14.0/legal/licenses/licenses.html#odoo-apps).
# pylint: disable=missing-class-docstring,missing-function-docstring,protected-access,too-many-public-methods
# pylint: disable=duplicate-code
# pylint: disable=c-extension-no-member,import-error,no-name-in-module
"""Views, menus, the bulk action and what an accountant without Omnichannel rights sees (Slice 3B Task 9)."""

from datetime import date, datetime, timezone
from unittest.mock import patch

from lxml import etree

from odoo.exceptions import AccessError, UserError
from odoo.fields import Command
from odoo.tests.common import new_test_user
from odoo.tools import convert_file
from odoo.tools.safe_eval import safe_eval

from ..const import ALERT_BREAK, MAX_BULK_RETRY, T_FSF
from ..wallet_normalizer import normalize_wallet_tx
from .common import RELEASE_TS, ShopeeWalletCase

MODULE = 'omni_shopee_wallet'
MENUS = (
    'menu_omni_shopee_wallet_transaction',
    'menu_omni_shopee_wallet_balance_check',
    'menu_omni_shopee_wallet_sync_exceptions',
)   # Omnichannel > Finance
TECHNICAL_MENU = 'menu_omni_shopee_wallet_sync_state'                                      # Omnichannel > Technical
VIEWED = ('omni.shopee.wallet.transaction', 'omni.shopee.wallet.balance.check', 'omni.shopee.wallet.sync.state')
BULK_ACTION = f'{MODULE}.action_omni_shopee_wallet_transaction_bulk_retry'
OCT2 = date(2026, 10, 2)
UNMATCHED = "[('pre_start', '=', False), ('state', 'in', ('new', 'to_review'))]"


class TestWalletUi(ShopeeWalletCase):

    def _tx_of(self, store, amount=-1):
        """A transaction of any store, before the opening cut, without the API."""
        item = normalize_wallet_tx(self.raw_tx(T_FSF, amount))
        return self.Tx.sudo().create(store._shopee_wallet_tx_vals(item, pre_start=True))

    def _check(self, day=OCT2):
        checks = self.env['omni.shopee.wallet.balance.check']
        checks._recompute(self.shopee_store, day, day)
        return checks.search([('store_id', '=', self.shopee_store.id), ('date', '=', day)])

    def _wallet_entry(self, journal=None):
        journal = journal or self.wallet
        move = self.env['account.move'].create({
            'move_type': 'entry', 'journal_id': journal.id, 'date': '2026-10-02',
            'line_ids': [Command.create({'account_id': journal.default_account_id.id, 'balance': 100, 'name': 'x'}),
                         Command.create({'account_id': self.adjust.id, 'balance': -100, 'name': 'x'})]})
        move.action_post()
        return move

    def _review_tx(self, amount=-1, order_sn=''):
        tx = self.make_tx(T_FSF, amount, order_sn=order_sn)
        tx._to_review('config', 'x')
        return tx

    # -- moved from the cron/actions suite ---------------------------------------------------------------
    def test_views_and_menus_load(self):
        for model in (*VIEWED, 'omni.shopee.wallet.reason.wizard'):
            for view_type in ('form',) if model.endswith('wizard') else ('list', 'form', 'search'):
                with self.subTest(model=model, view_type=view_type):
                    self.assertTrue(self.env[model].with_user(self.manager).get_view(view_type=view_type)['arch'])
        search = etree.fromstring(self.Tx.get_view(view_type='search')['arch'])
        ledger = search.find("filter[@name='ledger']")
        self.assertIsNotNone(ledger)
        self.assertEqual(ledger.get('string'), 'On or After Opening Date')
        self.assertEqual(ledger.get('domain'), "[('pre_start', '=', False)]")
        unmatched = search.find("filter[@name='unmatched']")
        self.assertEqual((unmatched.get('string'), unmatched.get('domain')), ('Unmatched', UNMATCHED))
        date_filter = search.find("filter[@name='filter_local_date']")
        self.assertEqual(date_filter.get('date'), 'local_date')
        # filters of one group are OR'ed by the web client: the date needs its own group to narrow "Unmatched"
        self.assertEqual(date_filter.getprevious().tag, 'separator')
        self.assertIsNotNone(search.find("field[@name='local_date']"))
        for name in ('to_review', 'new', 'suspense', 'booked'):
            self.assertIsNotNone(search.find(f"filter[@name='{name}']"), name)
        listing = etree.fromstring(self.Tx.get_view(view_type='list')['arch'])
        self.assertEqual([node.get('optional') for node in listing.xpath('//field[@name="local_date"]')], ['show'])
        context = safe_eval(self.env.ref(f'{MODULE}.action_omni_shopee_wallet_transaction').context)
        self.assertEqual(context, {'search_default_unmatched': 1})
        for xmlid in MENUS:
            self.assertTrue(self.env.ref(f'{MODULE}.{xmlid}'), xmlid)
        sync_action = self.env.ref(f'{MODULE}.action_omni_shopee_wallet_sync_state')
        self.assertIn('No wallet sync yet', sync_action.help or '')
        self.assertTrue(self.env.ref(f'{MODULE}.ir_cron_shopee_wallet').active)

    def _unmatched_domain(self):
        search = etree.fromstring(self.Tx.with_user(self.accountant).get_view(view_type='search')['arch'])
        return safe_eval(search.find("filter[@name='unmatched']").get('domain'))

    def test_unmatched_filter_matches_action_open_unprocessed(self):
        self.init_opening(0)
        sn = self.escrow_alias(278080)
        self.settle_escrow(sn)                                     # a posted escrow payment without a wallet line
        by_state = {}
        for state in ('new', 'to_review', 'matched', 'booked', 'skipped'):
            by_state[state] = self.make_tx(T_FSF, -1)
            by_state[state].write({'state': state})
        earlier = self.make_tx(T_FSF, -2, ts=RELEASE_TS - 86400)
        later = self.make_tx(T_FSF, -3, ts=RELEASE_TS + 86400)
        self.make_tx(T_FSF, -4, pre_start=True)
        check = self._check().with_user(self.accountant)
        records = self.Tx.with_user(self.accountant)
        shown = records.search(self._unmatched_domain() + [
            ('store_id', '=', self.shopee_store.id), ('local_date', '<=', check.date)])
        self.assertEqual(shown, records.search(check.action_open_unprocessed()['domain']))
        self.assertEqual(set(shown), set(by_state['new'] | by_state['to_review'] | earlier))
        self.assertNotIn(later, shown)
        # the pending escrow counts in the check but is not a wallet line, so the filter cannot list it
        self.assertEqual(check.orphan_payment_count, 0)
        self.assertEqual(check.unprocessed_count, len(shown) + 1)

    def test_local_date_filter_respects_shop_tz_over_user_tz(self):
        self.assertEqual(self.shopee_store.shop_tz, 'Asia/Ho_Chi_Minh')
        before, after = (self.make_tx(T_FSF, -1, ts=int(datetime(2026, 10, 1, *at, tzinfo=timezone.utc).timestamp()))
                         for at in ((16, 59, 59), (17, 30)))
        self.accountant.tz = 'UTC'
        records = self.Tx.with_user(self.accountant)

        def between(first, last):
            return set(records.search([('id', 'in', (before | after).ids),
                                       ('local_date', '>=', first), ('local_date', '<=', last)]))

        self.assertEqual(between('2026-10-01', '2026-10-01'), set(before))
        self.assertEqual(between('2026-10-02', '2026-10-02'), set(after))
        self.assertEqual(between('2026-10-01', '2026-10-02'), set(before | after))

    def test_booking_confirmations_by_role(self):
        salesperson = new_test_user(self.env, login='wallet_ui_sales', groups='sales_team.group_sale_salesman')
        for user in (self.accountant, self.manager, salesperson):
            with self.subTest(user=user.login):
                arch = etree.fromstring(self.Tx.with_user(user).get_view(view_type='form')['arch'])
                suspense = arch.xpath('//button[@name="action_book_suspense"]/@confirm')
                self.assertEqual(suspense, [] if user == salesperson else
                                 ['Book this wallet transaction to the suspense account?'])
                self.assertEqual(bool(arch.xpath('//button[@name="action_book_suspense"]')), user != salesperson)
                if user == self.manager:
                    self.assertEqual(arch.xpath('//button[@name="action_close_credit_note_with_difference"]/@confirm'),
                                     ['Close this credit note and book the difference to the adjustment account?'])

    def test_bulk_retry_action(self):
        first, second = self.make_tx(T_FSF, -1), self.make_tx(T_FSF, -2)
        (first | second)._to_review('config', 'x')
        failing = self.make_tx(T_FSF, -3)
        failing._to_review('config', 'x')
        booked = self.make_tx(T_FSF, -4)
        booked._process_one()
        self.assertEqual(booked.state, 'booked')
        records = first | second | failing | booked
        action = self.env.ref(BULK_ACTION)
        self.assertEqual(action.binding_model_id.model, 'omni.shopee.wallet.transaction')
        self.assertEqual(action.binding_view_types, 'list')
        self.assertEqual(action.group_ids, self.env.ref('account.group_account_user')
                         | self.env.ref('account.group_account_manager'))
        tx_model = type(self.Tx)
        original = tx_model._dispatch

        def dispatch(tx):
            if tx.id == failing.id:
                raise UserError(self.env._('broken'))
            return original(tx)

        with patch.object(tx_model, '_dispatch', autospec=True, side_effect=dispatch):
            result = action.with_user(self.accountant).with_context(
                active_model='omni.shopee.wallet.transaction', active_ids=records.ids).run()
        self.assertEqual((first.state, second.state), ('booked', 'booked'))
        self.assertEqual((failing.state, failing.review_kind), ('to_review', 'config'))  # rolled back
        self.assertEqual(booked.booking_id.kind, 'entry')
        self.assertEqual(result['tag'], 'display_notification')
        self.assertIn(failing.transaction_id, result['params']['message'])
        with self.assertRaises(UserError):  # the form button keeps refusing a transaction not under review
            booked.with_user(self.accountant).action_retry()

    def test_reset_opening_confirm_text(self):  # says what the action really does
        arch = self.env.ref(f'{MODULE}.view_omni_shopee_wallet_sync_state_form').arch
        self.assertIn('all wallet transactions', arch)
        self.assertIn('balance checks', arch)
        self.assertIn('booking history', arch)
        self.assertEqual(self.env['omni.store'].get_view(view_type='form')['model'], 'omni.store')

    # -- the bulk cap (SA7-L4) --------------------------------------------------------------------------
    def test_bulk_retry_refuses_more_than_the_cap_and_changes_nothing(self):
        self.assertEqual(MAX_BULK_RETRY, 100)
        too_many = self.Tx.browse(range(1, MAX_BULK_RETRY + 2))
        self.assertEqual(len(too_many), MAX_BULK_RETRY + 1)
        with self.assertRaisesRegex(UserError, f'At most {MAX_BULK_RETRY} transactions'):
            too_many.with_user(self.accountant).with_context(shopee_wallet_bulk_retry=True).action_retry()
        # the boundary, with a small cap and real rows: the cap counts the records, only in bulk mode
        txs = self._review_tx(-1) | self._review_tx(-2) | self._review_tx(-3)
        path = 'odoo.addons.omni_shopee_wallet.models.omni_shopee_wallet_actions.MAX_BULK_RETRY'
        with patch(path, 2):
            with self.assertRaisesRegex(UserError, 'At most 2 transactions can be retried at once; 3 are selected'):
                txs.with_user(self.accountant).with_context(shopee_wallet_bulk_retry=True).action_retry()
            self.assertEqual(set(txs.mapped('state')), {'to_review'})
            result = txs[:2].with_user(self.accountant).with_context(shopee_wallet_bulk_retry=True).action_retry()
        self.assertEqual(result['tag'], 'display_notification')
        self.assertEqual(txs[:2].mapped('state'), ['booked', 'booked'])
        self.assertEqual(txs[2].state, 'to_review')

    # -- FC7-05: the manual entry of the wizard ---------------------------------------------------------
    def test_the_manual_entry_of_the_wizard_is_limited_to_the_wallet_journal(self):
        tx = self._review_tx(-5)
        wizard = self.env['omni.shopee.wallet.reason.wizard'].with_user(self.accountant).create({
            'wallet_tx_id': tx.id, 'action': 'manual', 'reason': 'booked by hand'})
        self.assertEqual(wizard.wallet_journal_id, self.wallet)
        arch = etree.fromstring(wizard.get_view(view_type='form')['arch'])
        domain = arch.xpath('//field[@name="manual_move_id"]')[0].get('domain')
        self.assertIn('wallet_journal_id', domain)
        in_wallet, elsewhere = self._wallet_entry(), self._wallet_entry(self.bank)
        draft = self._wallet_entry()
        draft.button_draft()
        found = self.env['account.move'].search(safe_eval(domain, {'wallet_journal_id': wizard.wallet_journal_id.id}))
        self.assertIn(in_wallet, found)
        self.assertNotIn(elsewhere, found)
        self.assertNotIn(draft, found)
        self.assertEqual(set(found.journal_id), {self.wallet})

    # -- FC8-02: the drill-downs of a balance check, as a pure accountant -----------------------------------
    def test_the_drill_down_actions_work_for_an_accountant_without_omnichannel(self):
        self.init_opening(0)
        sn = self.escrow_alias(278080)
        self.settle_escrow(sn)                                     # a posted escrow payment without a wallet line
        pending = self.make_tx(T_FSF, -10)
        check = self._check().with_user(self.accountant)
        self.assertFalse(self.accountant.has_group('omni_core.group_omni_user'))
        expected = {
            'action_open_unprocessed': ('omni.shopee.wallet.transaction', pending),
            'action_open_orphans': ('omni.shopee.escrow', self.escrow(sn)),
            'action_open_timing': ('omni.shopee.wallet.transaction', self.Tx),
        }
        for name, (model, records) in expected.items():
            with self.subTest(action=name):
                action = getattr(check, name)()
                self.assertEqual((action['type'], action['res_model']), ('ir.actions.act_window', model))
                shown = self.env[model].with_user(self.accountant).search(action['domain'])
                self.assertEqual(shown, records)
                for view_type in ('list', 'form'):
                    self.assertTrue(self.env[model].with_user(self.accountant).get_view(view_type=view_type)['arch'])
        form = etree.fromstring(check.get_view(view_type='form')['arch'])
        for name in expected:
            self.assertTrue(form.xpath(f'//button[@name="{name}"]'), f'{name} is not on the check form')
        listing = etree.fromstring(check.get_view(view_type='list')['arch'])
        for name in expected:
            self.assertTrue(listing.xpath(f'//button[@name="{name}"]'), f'{name} is not on the check list')

    # -- pure accountant -----------------------------------------------------------------------------
    def test_wallet_views_load_and_read_without_store_read(self):
        tx, check, state = self._review_tx(-6), self._check(), self.wallet_state
        records = {'omni.shopee.wallet.transaction': tx, 'omni.shopee.wallet.balance.check': check,
                   'omni.shopee.wallet.sync.state': state}
        with self.assertRaises(AccessError):
            self.shopee_store.with_user(self.accountant).read(['name'])
        for model, record in records.items():
            as_accountant = self.env[model].with_user(self.accountant)
            for view_type in ('list', 'form', 'search'):
                with self.subTest(model=model, view_type=view_type):
                    arch = etree.fromstring(as_accountant.get_view(view_type=view_type)['arch'])
                    fields = set(arch.xpath('//field/@name')) & set(as_accountant._fields)
                    self.assertTrue(as_accountant.browse(record.id).read(sorted(fields)))
                    if view_type == 'search':
                        self.assertFalse(arch.xpath('//field[@name="store_id"]'))
                        self.assertFalse(arch.xpath('//filter[contains(@context, "store_id")]'))
                        self.assertTrue(arch.xpath('//filter[contains(@context, "store_name")]'))
                        continue
                    self.assertIn('store_name', fields)
                    for node in arch.xpath('//field[@name="store_id"]'):
                        self.assertTrue(node.get('column_invisible') == '1' or node.get('invisible') == '1',
                                        f'store_id must stay invisible in the {view_type} view of {model}')
            self.assertEqual(as_accountant.browse(record.id).display_name, record.display_name)
        grouped = self.env['omni.shopee.wallet.transaction'].with_user(self.accountant).formatted_read_group(
            [('id', '=', tx.id)], groupby=['store_name'], aggregates=['__count'])
        self.assertEqual([(group['store_name'], group['__count']) for group in grouped],
                         [(f'{self.shopee_store.name} (#{self.shopee_store.id})', 1)])

    def test_menus_visible_to_accountant_without_omnichannel(self):
        menus = self.env['ir.ui.menu'].with_user(self.accountant)
        visible = menus.search([]).ids
        loaded = menus.load_menus(False)                    # what the web client really receives
        groups = self.env.ref('account.group_account_user') | self.env.ref('account.group_account_manager')
        for xmlid in MENUS:
            with self.subTest(menu=xmlid):
                menu = self.env.ref(f'{MODULE}.{xmlid}')
                self.assertIn(menu.id, visible)
                self.assertIn(menu.id, loaded, f'{xmlid} is not in load_menus for the accountant')
                self.assertEqual(menu.group_ids, groups)
        for xmlid in MENUS:
            self.assertEqual(self.env.ref(f'{MODULE}.{xmlid}').parent_id, self.env.ref('omni_core.menu_omni_finance'))
        for name, action in (('transaction', 'action_omni_shopee_wallet_transaction'),
                             ('balance_check', 'action_omni_shopee_wallet_balance_check'),
                             ('sync_exceptions', 'action_omni_shopee_wallet_sync_exceptions')):
            self.assertEqual(self.env.ref(f'{MODULE}.menu_omni_shopee_wallet_{name}').action,
                             self.env.ref(f'{MODULE}.{action}'))
        exc_action = self.env.ref(f'{MODULE}.action_omni_shopee_wallet_sync_exceptions')
        self.assertEqual(safe_eval(exc_action.context).get('search_default_with_break'), 1)
        sync_menu = self.env.ref(f'{MODULE}.{TECHNICAL_MENU}')
        self.assertEqual(sync_menu.parent_id, self.env.ref('omni_core.menu_omni_technical'))
        self.assertEqual(sync_menu.action, self.env.ref(f'{MODULE}.action_omni_shopee_wallet_sync_state'))
        self.assertEqual(sync_menu.group_ids, self.env.ref('base.group_no_one'))
        self.assertNotIn(sync_menu.id, loaded, 'Wallet Sync is a technical menu: not for the accountant')
        self.assertEqual(len({self.env.ref(f'{MODULE}.{xmlid}').sequence for xmlid in MENUS}), len(MENUS))
        hidden = self.env['ir.ui.menu'].with_user(self.billing).load_menus(False)      # no accounting rights
        for xmlid in MENUS:
            self.assertNotIn(self.env.ref(f'{MODULE}.{xmlid}').id, hidden, f'{xmlid} must stay hidden')

    def test_wallet_sync_menu_upgrade_drops_the_old_accounting_groups(self):
        """A database upgraded from main still carries the two accounting groups on this menu: reloading the XML the
        way ``-u`` does must leave base.group_no_one alone, so an accountant who is also an Omnichannel manager no
        longer sees Wallet Sync with debug off."""
        menu = self.env.ref(f'{MODULE}.{TECHNICAL_MENU}')
        accounting = self.env.ref('account.group_account_user') | self.env.ref('account.group_account_manager')
        menu.group_ids = accounting                                              # the state of the old database
        self.assertEqual(menu.group_ids, accounting)
        convert_file(self.env, MODULE, 'views/menus.xml', None, mode='update')
        menu = self.env.ref(f'{MODULE}.{TECHNICAL_MENU}')
        self.assertEqual(menu.group_ids, self.env.ref('base.group_no_one'))
        user = new_test_user(self.env, login='sw_omni_acc_mgr', company_id=self.company.id,
                             groups='omni_core.group_omni_manager,account.group_account_user')
        self.assertFalse(user.has_group('base.group_no_one'))
        self.assertNotIn(menu.id, self.env['ir.ui.menu'].with_user(user).load_menus(False))

    def test_menus_visible_to_accounting_manager_without_user_and_omnichannel_groups(self):
        """FC9-01: ``account.group_account_manager`` implies ``group_account_invoice``, not ``group_account_user``.
        The pure accounting manager is the only group allowed to run the five manager actions, so the six wallet
        menus and the Shopee accounting parent menu must show for them too."""
        pure = new_test_user(self.env, login='sw_pure_mgr', groups='account.group_account_manager',
                             company_id=self.company.id)
        for xmlid in ('account.group_account_user', 'omni_core.group_omni_user', 'omni_core.group_omni_manager'):
            self.assertNotIn(self.env.ref(xmlid), pure.group_ids, f'fixture must not carry {xmlid}')
        menus = self.env['ir.ui.menu'].with_user(pure)
        loaded = menus.load_menus(False)
        wanted = {xmlid: self.env.ref(f'{MODULE}.{xmlid}') for xmlid in MENUS}
        wanted['omni_core.menu_omni_finance'] = self.env.ref('omni_core.menu_omni_finance')
        wanted['omni_core.menu_omni_root'] = self.env.ref('omni_core.menu_omni_root')
        for xmlid, menu in wanted.items():
            with self.subTest(menu=xmlid):
                self.assertIn(menu.id, loaded, f'{xmlid} is not in load_menus for the accounting manager')
                self.assertIn(menu.id, menus.search([]).ids)

    def test_two_stores_with_the_same_name_have_distinct_labels_and_groups(self):
        first = self.env['omni.store'].create({
            'name': 'Twin wallet shop', 'channel': 'shopee', 'company_id': self.company.id,
            'shopee_shop_id': 'wallet-twin-1', 'shopee_vendor_partner_id': self.shopee_partner.id})
        second = self.env['omni.store'].create({
            'name': 'Twin wallet shop', 'channel': 'shopee', 'company_id': self.company.id,
            'shopee_shop_id': 'wallet-twin-2', 'shopee_vendor_partner_id': self.shopee_partner.id})
        self.assertEqual(first.name, second.name)
        labels = {store: f'Twin wallet shop (#{store.id})' for store in (first, second)}
        self.assertNotEqual(*labels.values())
        for model, make in (('omni.shopee.wallet.transaction', self._tx_of),
                            ('omni.shopee.wallet.sync.state', lambda store: store._shopee_wallet_state())):
            with self.subTest(model=model):
                created = {store: make(store) for store in (first, second)}
                records = self.env[model].with_user(self.accountant)
                domain = [('id', 'in', [record.id for record in created.values()])]
                groups = records.formatted_read_group(domain, groupby=['store_name'], aggregates=['__count'])
                self.assertEqual({group['store_name']: group['__count'] for group in groups},
                                 {label: 1 for label in labels.values()})
                for store, record in created.items():
                    self.assertEqual(records.search([('store_name', '=', labels[store])]), record)
        # a rename is followed by the stored label, so lists, filters and groups never keep the old one
        first.name = 'Renamed wallet shop'
        self.assertEqual(first._shopee_wallet_state().store_name, f'Renamed wallet shop (#{first.id})')
        self.assertEqual(self.Tx.with_user(self.accountant).search([('store_name', '=', labels[second])]).store_id,
                         second)

    def test_open_sync_state_from_the_activity_link(self):
        state = self.wallet_state
        self.shopee_store.alert_user_ids = [Command.set(self.accountant.ids)]
        activity = self.env['omni.shopee.wallet.alert'].with_user(self.cron_operator)._notify(
            state.with_user(self.cron_operator), ALERT_BREAK, 'Chain break', 'The chain is broken.')
        self.assertEqual(activity.user_id, self.accountant)
        self.assertFalse(self.accountant.has_group('omni_core.group_omni_user'))
        action = activity.with_user(self.accountant).action_open_document()     # the link of the activity
        self.assertEqual((action['res_model'], action['res_id']), ('omni.shopee.wallet.sync.state', state.id))
        opened = self.env[action['res_model']].with_user(self.accountant).browse(action['res_id'])
        form = etree.fromstring(opened.get_view(view_type='form')['arch'])
        fields = set(form.xpath('//field/@name')) & set(opened._fields)
        self.assertTrue(opened.read(sorted(fields)))
        self.assertTrue(opened.display_name)
        self.assertTrue(form.xpath('//chatter'))
        # the manager-only buttons are cut out of the accountant's view, not only refused when pressed
        manager_form = etree.fromstring(opened.with_user(self.manager).get_view(view_type='form')['arch'])
        for name in ('action_open_accept_break', 'action_reset_opening'):
            self.assertFalse(form.xpath(f'//button[@name="{name}"]'), f'{name} must be hidden from an accountant')
            self.assertTrue(manager_form.xpath(f'//button[@name="{name}"]'), f'{name} missing for the manager')
        # SA7-L5: reading the record is enough to leave a note on it (`_mail_post_access = 'read'`)
        self.assertEqual(type(opened)._mail_post_access, 'read')
        message = opened.message_post(body='Seen by accounting.')
        self.assertEqual((message.model, message.res_id), ('omni.shopee.wallet.sync.state', state.id))
        with self.assertRaises(AccessError):
            opened.write({'break_count': 1})                         # still read-only for the accountant

    def test_balance_check_opening_gap_visibility_and_filter(self):
        checks = self.env['omni.shopee.wallet.balance.check'].with_user(self.accountant)
        listing = etree.fromstring(checks.get_view(view_type='list')['arch'])
        gap_col = listing.xpath('//field[@name="opening_gap"]')
        self.assertEqual(len(gap_col), 1)
        self.assertEqual(gap_col[0].get('optional'), 'show')
        self.assertEqual(gap_col[0].get('decoration-warning'), 'opening_gap != 0')
        search = etree.fromstring(checks.get_view(view_type='search')['arch'])
        gap_filter = search.xpath('//filter[@name="has_opening_gap"]')
        self.assertEqual(len(gap_filter), 1)
        domain = safe_eval(gap_filter[0].get('domain'))
        self.assertEqual(domain, [('opening_gap', '!=', 0)])
        checks.search(domain)
