# License OPL-1 or later (https://www.odoo.com/documentation/user/14.0/legal/licenses/licenses.html#odoo-apps).
# pylint: disable=duplicate-code
"""Shopee item payloads shared by the product-create tests (shapes from live get_item_base_info/get_model_list)."""

SIMPLE_ITEM = {
    'item_id': 5001,
    'item_name': 'Kem Duong',
    'item_sku': 'KD-01',
    'description': 'Kem duong am',
    'price_info': [{'original_price': 150000.0}],
    'weight': '0.25',
    'has_model': False,
    'image': {'image_url_list': ['https://cf.shopee.vn/file/a1', 'https://cf.shopee.vn/file/a2']},
}

VARIANT_ITEM = {
    'item_id': 3001,
    'item_name': 'Mu Bao Hiem',
    'item_sku': '',
    'description': 'Mu bao hiem',
    'price_info': [{'original_price': 300000.0}],
    'weight': '0.5',
    'has_model': True,
    'image': {'image_url_list': ['https://cf.shopee.vn/file/h1']},
}

VARIANT_MODELS = {
    'tier_variation': [
        {'name': 'Mau sac', 'option_list': [
            {'option': 'Do', 'image': {'image_url': 'https://cf.shopee.vn/file/red'}},
            {'option': 'Den', 'image': {'image_url': 'https://cf.shopee.vn/file/black'}},
        ]},
        {'name': 'Size', 'option_list': [{'option': 'L'}, {'option': 'XL'}]},
    ],
    'model': [
        {'model_id': 9001, 'model_sku': 'HELMET-RED-L', 'tier_index': [0, 0],
         'price_info': [{'original_price': 320000.0}]},
        {'model_id': 9002, 'model_sku': 'HELMET-BLACK-XL', 'tier_index': [1, 1],
         'price_info': [{'original_price': 350000.0}]},
    ],
}

# 1x1 transparent PNG
TINY_PNG_B64 = b'iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mNkYAAAAAYAAjCB0C8AAAAASUVORK5CYII='
