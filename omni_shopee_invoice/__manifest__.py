# License OPL-1 (https://www.odoo.com/documentation/user/14.0/legal/licenses/licenses.html#odoo-apps).
# pylint: disable=missing-module-docstring
{  # noqa: B018
    'name': 'Omnichannel Shopee Fee Invoices',
    'version': '20.0.1.0.0',
    'category': 'Accounting',
    'summary': 'Settle monthly Shopee fee invoices against the provisional payable account',
    'author': 'Minh Hong',
    'license': 'OPL-1',
    'depends': ['omni_shopee_payment'],
    'external_dependencies': {'python': ['lxml', 'openpyxl']},
    'data': [
        'security/ir.access.csv',
        'data/queue_job_data.xml',
        'wizard/omni_shopee_fee_invoice_wizard_views.xml',
        'views/omni_shopee_fee_invoice_item_views.xml',
        'views/omni_shopee_fee_invoice_views.xml',
        'views/omni_store_views.xml',
        'views/menus.xml',
    ],
}
