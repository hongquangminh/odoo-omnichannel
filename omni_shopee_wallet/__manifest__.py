# License OPL-1 (https://www.odoo.com/documentation/user/14.0/legal/licenses/licenses.html#odoo-apps).
# pylint: disable=missing-module-docstring,manifest-superfluous-key
{  # noqa: B018
    'name': 'Omnichannel Shopee Wallet',
    'version': '20.0.1.0.0',
    'category': 'Accounting',
    'summary': 'Synchronize and reconcile Shopee wallet transactions',
    'author': 'Minh Hong',
    'license': 'OPL-1',
    'depends': ['omni_shopee_payment'],
    'data': [
        'security/ir.access.csv',
        'wizard/omni_shopee_wallet_reason_wizard_views.xml',
        'data/queue_job_data.xml',
        'data/ir_cron.xml',
        'views/omni_store_views.xml',
        'views/omni_shopee_wallet_transaction_views.xml',
        'views/omni_shopee_wallet_balance_check_views.xml',
        'views/omni_shopee_wallet_sync_state_views.xml',
        'views/menus.xml',
    ],
}
