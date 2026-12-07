# pylint: disable=protected-access
"""Smoke tests: omni_core installs with its declared dependencies."""
from odoo.addons.mail.tools.discuss import Store
from odoo.tests.common import TransactionCase, tagged
from odoo.tools.json import json_default


@tagged('post_install', '-at_install')
class TestOmniCoreInstall(TransactionCase):
    """omni_core and queue_job are installed together."""

    def test_omni_core_installed(self):
        """The module itself reaches the installed state."""
        module = self.env['ir.module.module'].search([('name', '=', 'omni_core')])
        self.assertEqual(module.state, 'installed')

    def test_queue_job_available(self):
        """OCA queue_job's model is registered."""
        self.assertIn('queue.job', self.env)

    def test_store_name_change_persists_tracking_values(self):
        """Store chatter and relational audit rows work with only omni_core requested."""
        store = self.env['omni.store'].create({'name': 'Original store', 'channel': 'none'})
        self.env.cr.precommit.run()
        store.write({'name': 'Renamed store'})
        self.env.cr.precommit.run()
        messages = self.env['mail.message'].search([
            ('model', '=', 'omni.store'), ('res_id', '=', store.id), ('message_type', '=', 'tracking'),
        ])
        self.assertEqual(len(messages), 1)
        self.assertIn('Original store', messages.body)
        self.assertIn('Renamed store', messages.body)
        tracking = self.env['mail.tracking.value'].search([
            ('mail_message_id.model', '=', 'omni.store'),
            ('mail_message_id.res_id', '=', store.id),
            ('field_id.name', '=', 'name'),
        ])
        self.assertEqual(len(tracking), 1)
        self.assertEqual(tracking.old_value_char, 'Original store')
        self.assertEqual(tracking.new_value_char, 'Renamed store')

    def test_channel_account_chatter_ignores_channel_partner_id(self):
        """Load form and chatter with unset and populated channel partner IDs."""
        accounts = self.env['omni.channel.account']
        view_id = self.env.ref('omni_core.view_channel_account_form').id
        form = accounts.get_views([(view_id, 'form')])['views']['form']
        self.assertIn('<chatter', form['arch'])
        for partner_id in (False, 'test-channel-app'):
            with self.subTest(partner_id=partner_id):
                account = accounts.create({'name': 'Test channel account', 'partner_id': partner_id})
                self.assertEqual(account._message_get_suggested_recipients(), [])
                store = Store()
                store.add(
                    account, '_store_thread_fields', as_thread=True,
                    fields_params={
                        'request_list': ['contact_fields', 'suggestedRecipients'],
                        'chatter_fields': True,
                    },
                )
                thread, = json_default(store)['mail.thread']
                self.assertEqual(thread['suggestedRecipients'], [])
                self.assertEqual(thread['partner_fields'], [])
                self.assertNotIn('partner_id', accounts._mail_get_partner_fields())
                self.assertNotIn('partner_id', accounts._mail_get_partner_fields(introspect_fields=True))
