# License OPL-1 or later (https://www.odoo.com/documentation/user/14.0/legal/licenses/licenses.html#odoo-apps).
# pylint: disable=missing-module-docstring,pointless-statement
{
    "name": "Omnichannel Shopee Returns",
    "summary": "Return order foundation for Shopee",
    "version": "20.0.1.0.2",
    "category": "Sales",
    "author": "Minh Hong",
    "license": "OPL-1",
    "depends": ["omni_shopee", "sale_stock"],
    "data": [
        "security/ir.access.csv",
        "data/ir_cron.xml",
        "data/queue_job_data.xml",
        "data/ir_sequence.xml",
        "views/sale_order_views.xml",
        "views/omni_store_views.xml",
        "views/omni_shopee_order_skipped_return_views.xml",
    ],
}
