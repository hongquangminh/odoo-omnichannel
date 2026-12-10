# License OPL-1 or later (https://www.odoo.com/documentation/user/14.0/legal/licenses/licenses.html#odoo-apps).
# pylint: disable=missing-module-docstring
{
    "name": "Omnichannel Core",
    "summary": "Core framework for omnichannel e-commerce integration",
    "version": "20.0.1.2.5",
    "category": "Sales",
    "author": "Minh Hong",
    "license": "OPL-1",
    "depends": [
        "queue_job",
        "sale_stock",
        "stock_delivery",
        "account",
        "mail",
        "mail_tracking",
    ],
    "data": [
        "security/omni_security.xml",
        "data/omni_security_data.xml",
        "security/ir.access.csv",
        "data/ir_cron.xml",
        "views/omni_store_views.xml",
        "views/omni_channel_account_views.xml",
        "views/omni_import_run_views.xml",
        "views/omni_store_location_views.xml",
        "views/omni_input_record_views.xml",
        "views/omni_order_state_views.xml",
        "views/omni_external_mapping_views.xml",
        "views/sale_order_views.xml",
        "views/stock_picking_views.xml",
        "views/omni_analytics_views.xml",
        "views/menus.xml",
    ],
    "assets": {
        "web.assets_backend": [
            "omni_core/static/src/systray/*",
            "omni_core/static/src/scss/omni_store_kanban.scss",
            "omni_core/static/src/dashboard/*",
        ],
    },
    "application": True,
}
