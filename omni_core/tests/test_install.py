"""Smoke tests: omni_core installs with its declared dependencies."""
from odoo.tests.common import TransactionCase, tagged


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
