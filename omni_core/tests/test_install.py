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

    def test_ci_must_fail(self):
        """Temporary: proves CI turns red on a failing assertion."""
        self.assertTrue(False)
