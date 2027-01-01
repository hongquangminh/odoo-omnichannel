# License OPL-1 (https://www.odoo.com/documentation/user/14.0/legal/licenses/licenses.html#odoo-apps).
"""Queue historical wallet checks affected by stricter pre-start payment matching."""
from odoo import SUPERUSER_ID, api


def migrate(cr, version):
    """Let the wallet cron rebuild running totals from each store's first affected payment."""
    if version:
        env = api.Environment(cr, SUPERUSER_ID, {})
        env['omni.shopee.wallet.balance.check']._mark_pre_start_payments()
