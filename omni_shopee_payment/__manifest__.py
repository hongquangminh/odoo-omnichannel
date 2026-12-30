# License OPL-1 or later (https://www.odoo.com/documentation/user/14.0/legal/licenses/licenses.html#odoo-apps).
# pylint: disable=missing-module-docstring
{
    "name": "Omnichannel Shopee Payments",
    "summary": "Shopee escrow normalization and accounting configuration",
    "version": "20.0.1.3.0",
    "category": "Accounting",
    "author": "Minh Hong",
    "license": "OPL-1",
    "depends": ["omni_shopee_return", "account"],
    "data": ["security/ir.access.csv", "data/queue_job_data.xml",
             "data/mail_activity_type.xml", "data/ir_cron.xml", "views/omni_store_views.xml",
             "wizard/omni_shopee_escrow_reason_wizard_views.xml",
             "wizard/omni_shopee_escrow_recover_wizard_views.xml",
             "views/omni_shopee_escrow_views.xml", "views/sale_order_views.xml", "views/menus.xml"],
}
