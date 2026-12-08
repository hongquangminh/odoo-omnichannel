# License OPL-1 or later (https://www.odoo.com/documentation/user/14.0/legal/licenses/licenses.html#odoo-apps).
"""Move legacy root-owned order-import crons to the synchronization user."""
from odoo import api
from odoo.fields import Command
from odoo.orm.utils import SUPERUSER_ID


def migrate(cr, version):
    """Keep custom cron owners and add access to companies with existing stores."""
    if not version:
        return
    env = api.Environment(cr, SUPERUSER_ID, {})
    sync_user = env.ref("omni_core.user_omni_sync")
    stores = env["omni.store"].with_context(active_test=False).search([])
    sync_user.company_ids = [
        Command.link(company.id) for company in stores.company_id - sync_user.company_ids
    ]

    root = env.ref("base.user_root")
    receive_crons = stores.receive_orders_cron_id.filtered(lambda cron: cron.user_id == root)
    if receive_crons:
        receive_crons.write({"user_id": sync_user.id})
        receive_crons.ir_actions_server_id.write({
            "group_ids": [Command.link(env.ref("omni_core.group_omni_user").id)],
        })
