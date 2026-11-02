"""Minimal Shopee Open Platform v2 client. No Odoo imports, so it can be tested alone."""
import hashlib
import hmac
import time
from urllib.parse import urlencode

import requests

HOSTS = {
    'live': 'https://partner.shopeemobile.com',
    'test': 'https://partner.test-stable.shopeemobile.com',
}


class ShopeeError(Exception):
    pass


def sign(partner_key, *parts):
    base = ''.join(str(p) for p in parts)
    return hmac.new(partner_key.encode(), base.encode(), hashlib.sha256).hexdigest()


class ShopeeClient:
    def __init__(self, partner_id, partner_key, env='live', shop_id=None, access_token=None, timeout=30):
        self.partner_id = int(partner_id)
        self.partner_key = partner_key
        self.host = HOSTS[env]
        self.shop_id = shop_id and int(shop_id)
        self.access_token = access_token
        self.timeout = timeout

    def _common_params(self, path, shop=True, timestamp=None):
        ts = timestamp or int(time.time())
        params = {'partner_id': self.partner_id, 'timestamp': ts}
        if shop:
            params.update(access_token=self.access_token, shop_id=self.shop_id)
            params['sign'] = sign(self.partner_key, self.partner_id, path, ts, self.access_token, self.shop_id)
        else:
            params['sign'] = sign(self.partner_key, self.partner_id, path, ts)
        return params

    def auth_url(self, redirect):
        path = '/api/v2/shop/auth_partner'
        params = self._common_params(path, shop=False)
        params['redirect'] = redirect
        return f'{self.host}{path}?{urlencode(params)}'

    def call(self, method, path, params=None, body=None, shop=True):
        query = self._common_params(path, shop=shop)
        query.update(params or {})
        resp = requests.request(method, self.host + path, params=query, json=body, timeout=self.timeout)
        try:
            data = resp.json()
        except ValueError:
            resp.raise_for_status()
            raise ShopeeError(f'{path}: non-JSON response')
        if data.get('error'):
            raise ShopeeError(f"{path}: {data['error']} {data.get('message', '')}".strip())
        resp.raise_for_status()
        # Auth endpoints answer at top level, the rest under "response".
        return data.get('response', data)

    # ---- Auth ----

    def get_token(self, code, shop_id):
        return self.call('POST', '/api/v2/auth/token/get', shop=False,
                         body={'code': code, 'shop_id': int(shop_id), 'partner_id': self.partner_id})

    def refresh_token(self, refresh_token, shop_id):
        return self.call('POST', '/api/v2/auth/access_token/get', shop=False,
                         body={'refresh_token': refresh_token, 'shop_id': int(shop_id), 'partner_id': self.partner_id})

    # ---- Orders ----

    def iter_order_sns(self, time_from, time_to):
        """Order numbers updated in [time_from, time_to]; Shopee caps the window at 15 days."""
        cursor = ''
        while True:
            res = self.call('GET', '/api/v2/order/get_order_list', params={
                'time_range_field': 'update_time', 'time_from': int(time_from), 'time_to': int(time_to),
                'page_size': 100, 'cursor': cursor,
            })
            for order in res.get('order_list', []):
                yield order['order_sn']
            if not res.get('more'):
                return
            cursor = res['next_cursor']

    def get_order_details(self, order_sns):
        orders = []
        for i in range(0, len(order_sns), 50):
            res = self.call('GET', '/api/v2/order/get_order_detail', params={
                'order_sn_list': ','.join(order_sns[i:i + 50]),
                'response_optional_fields': 'item_list,total_amount,buyer_username,note',
            })
            orders += res.get('order_list', [])
        return orders

    # ---- Products ----

    def iter_item_ids(self):
        offset = 0
        while True:
            res = self.call('GET', '/api/v2/product/get_item_list', params={
                'offset': offset, 'page_size': 100, 'item_status': 'NORMAL'})
            for item in res.get('item', []):
                yield item['item_id']
            if not res.get('has_next_page'):
                return
            offset = res['next_offset']

    def get_items(self, item_ids):
        items = []
        for i in range(0, len(item_ids), 50):
            res = self.call('GET', '/api/v2/product/get_item_base_info', params={
                'item_id_list': ','.join(str(x) for x in item_ids[i:i + 50])})
            items += res.get('item_list', [])
        return items

    def get_models(self, item_id):
        return self.call('GET', '/api/v2/product/get_model_list', params={'item_id': item_id}).get('model', [])

    def update_stock(self, item_id, stock_by_model):
        """stock_by_model: {model_id (0 for items without variants): qty}"""
        return self.call('POST', '/api/v2/product/update_stock', body={
            'item_id': int(item_id),
            'stock_list': [{'model_id': int(m), 'seller_stock': [{'stock': int(q)}]} for m, q in stock_by_model.items()],
        })
