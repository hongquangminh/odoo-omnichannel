# License OPL-1 or later (https://www.odoo.com/documentation/user/14.0/legal/licenses/licenses.html#odoo-apps).
"""Move legacy Shopee application credentials to channel accounts."""

from collections import defaultdict

from odoo import SUPERUSER_ID, api


def migrate(cr, version):
    """Link each legacy store once, retaining distinct key pairs."""
    if not version:
        return
    env = api.Environment(cr, SUPERUSER_ID, {})
    stores = env['omni.store'].search([
        ('channel', '=', 'shopee'),
        ('channel_account_id', '=', False),
        '|', ('shopee_partner_id', '!=', False), ('shopee_partner_key', '!=', False),
    ], order='id')
    groups = defaultdict(lambda: defaultdict(list))
    for store in stores:
        identity = (store.company_id.id, store.shopee_partner_id, store.shopee_endpoint)
        credentials = (store.shopee_partner_key, store.shopee_push_partner_key)
        groups[identity][credentials].append(store.id)

    manager_group = env.ref('omni_core.group_omni_manager')
    accounts = env['omni.channel.account']
    for (company_id, partner_id, endpoint), variants in groups.items():
        for index, ((key, push_key), store_ids) in enumerate(variants.items(), start=1):
            account = accounts.create({
                'channel': 'shopee',
                'company_id': company_id,
                'partner_id': partner_id,
                'partner_key': key,
                'push_partner_key': push_key,
                'api_endpoint': endpoint or 'production_singapore',
            })
            env['omni.store'].browse(store_ids).with_context(tracking_disable=True).write({
                'channel_account_id': account.id,
            })
            if index > 1:
                account.name = f'{account.name} #{index}'
                _warn_about_split(env, account, manager_group)


def _warn_about_split(env, account, manager_group):
    """Record a warning without logging any credential value."""
    env['ir.logging'].create({
        'name': 'omni_shopee.channel_account_migration',
        'type': 'server',
        'dbname': env.cr.dbname,
        'level': 'WARNING',
        'message': f'Shopee credential mismatch created a separate channel account (ID {account.id}).',
        'path': 'omni_shopee/migrations/20.0.1.0.4/post-channel-account.py',
        'func': 'migrate',
        'line': '0',
    })
    assignee = manager_group.all_user_ids.filtered(
        lambda user: user.active and account.company_id in user.company_ids
    )[:1] or env.ref('base.user_admin')
    account.activity_schedule(
        'mail.mail_activity_data_warning',
        user_id=assignee.id,
        summary=env._('Review migrated Shopee credentials'),
        note=env._('Stores with matching partner IDs and endpoints had different keys. Review the separate account.'),
    )
