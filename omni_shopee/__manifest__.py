# License OPL-1 or later (https://www.odoo.com/documentation/user/14.0/legal/licenses/licenses.html#odoo-apps).
# pylint: disable=missing-module-docstring,pointless-statement,duplicate-code
{
    "name": "Omnichannel Shopee",
    "summary": "Shopee marketplace integration for omnichannel",
    "version": "20.0.1.0.10",
    "category": "Sales",
    "author": "Minh Hong",
    "license": "OPL-1",
    "depends": [
        "omni_core",
    ],
    "data": [
        "security/ir.access.csv",
        "data/queue_job_data.xml",
        "data/mail_activity_type.xml",
        "data/ir_cron.xml",
        "wizard/omni_shopee_auth_wizard_views.xml",
        "wizard/omni_shopee_paste_token_views.xml",
        "wizard/omni_shopee_dense_window_resolve_views.xml",
        "wizard/omni_shopee_order_skipped_confirm_views.xml",
        "views/omni_shopee_import_hold_views.xml",
        "views/omni_shopee_order_skipped_views.xml",
        "views/omni_store_views.xml",
        "views/sale_order_views.xml",
        "views/account_move_views.xml",
        "views/stock_picking_views.xml",
    ],
}
