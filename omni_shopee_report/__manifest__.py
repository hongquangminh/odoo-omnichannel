# License OPL-1 (https://www.odoo.com/documentation/user/14.0/legal/licenses/licenses.html#odoo-apps).
# pylint: disable=missing-module-docstring,manifest-superfluous-key
{  # noqa: B018
    'name': 'Omnichannel Shopee Profit and Loss Report',
    'version': '20.0.1.0.0',
    'category': 'Accounting',
    'summary': 'Profit and loss of each Shopee store, period and order',
    'author': 'Minh Hong',
    'license': 'OPL-1',
    'depends': ['omni_shopee_payment', 'omni_shopee_return', 'omni_shopee_wallet'],
    'data': [
        'security/security.xml',
        'security/ir.access.csv',
        'views/omni_shopee_pnl_report_views.xml',
        'views/menus.xml',
    ],
}
