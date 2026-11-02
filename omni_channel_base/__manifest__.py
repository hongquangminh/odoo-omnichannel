{
    'name': 'Omnichannel Base',
    'summary': 'Generic sales channel backend: product bindings, order import, stock push',
    'version': '19.0.1.0.0',
    'category': 'Sales/Sales',
    'author': 'minhhq-a1',
    'license': 'LGPL-3',
    'depends': ['sale_stock'],
    'data': [
        'security/ir.model.access.csv',
        'data/ir_cron.xml',
        'views/omni_channel_views.xml',
        'views/sale_order_views.xml',
    ],
    'installable': True,
}
