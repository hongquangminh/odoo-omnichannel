# License OPL-1 or later (https://www.odoo.com/documentation/user/14.0/legal/licenses/licenses.html#odoo-apps).
"""Shopee catalog queries and product import."""

from odoo.exceptions import UserError
from odoo.tools import LazyTranslate

from .. import const
from ..exceptions import ShopeeResponseFormatError, reraise_if_transient
from ..product_code import build_attribute_value_code, build_product_code, normalize_tiers
from . import _logger
from .images import ExternalImage

_lt = LazyTranslate(__name__, default_lang='en_US')


class ProductType:
    """Product type constants for external images."""
    PRODUCT_TEMPLATE = 'template'
    PRODUCT_PRODUCT = 'product'


class CatalogMixin:
    """Shopee catalog queries and product import."""

    def get_category(self):
        """Fetch the category tree."""
        return self._shopee_request('get_category', method='GET')

    def get_categories(self):
        """Convert the Shopee category tree to adapter records."""
        _logger.info('Shopee "%s": get_categories()', self._store_name)
        try:
            res = self.get_category()
            cat_list = res.get('category_list') or []
            results = []
            for cat in cat_list:
                cat_id = str(cat.get('category_id'))
                name = cat.get('display_category_name') or cat.get('original_category_name') or cat_id
                parent_id = cat.get('parent_category_id')
                parent_id_str = str(parent_id) if parent_id and parent_id != 0 else False

                results.append({
                    'id': cat_id,
                    'name': name,
                    'id_parent': parent_id_str,
                    'parent_id': parent_id_str,
                })
            return results
        except Exception as ex:  # pylint: disable=broad-exception-caught
            reraise_if_transient(self._bound_env(), ex)
            _logger.warning('Shopee "%s": failed to fetch categories: %s', self._store_name, ex)
            return []

    def get_item_list(self, offset=0, page_size=const.ITEM_LIST_PAGE_SIZE, item_status_list=None):
        """Fetch a page of item identifiers by listing status."""
        params = {
            'offset': int(offset),
            'page_size': int(page_size),
        }
        if item_status_list:
            if isinstance(item_status_list, (list, tuple)):
                params['item_status'] = [str(s) for s in item_status_list]
            else:
                params['item_status'] = [str(item_status_list)]
        return self._shopee_request('get_item_list', method='GET', params=params)

    def get_item_base_info(self, item_id_list):
        """Fetch the base information for the given item identifiers."""
        if isinstance(item_id_list, (list, tuple)):
            id_str = ','.join(str(x) for x in item_id_list)
        else:
            id_str = str(item_id_list)
        params = {'item_id_list': id_str}
        return self._shopee_request('get_item_base_info', method='GET', params=params)

    def get_model_list(self, item_id):
        """Fetch the variants of a Shopee item."""
        params = {'item_id': int(item_id)}
        return self._shopee_request('get_model_list', method='GET', params=params)

    def get_product_template_ids(self):
        """Yield Shopee item identifiers for catalog import."""
        _logger.info('Shopee "%s": get_product_template_ids()', self._store_name)
        item_ids = []
        offset = 0
        has_next = True

        while has_next:
            res = self.get_item_list(
                offset=offset,
                page_size=const.ITEM_LIST_PAGE_SIZE,
                item_status_list=['NORMAL', 'UNLIST'],
            )
            items = res.get('item') or []
            for itm in items:
                item_id = itm.get('item_id')
                if item_id:
                    item_ids.append(str(item_id))

            has_next = bool(res.get('has_next_page'))
            if has_next:
                next_offset = res.get('next_offset')
                if isinstance(next_offset, bool) or not isinstance(next_offset, int) or next_offset <= offset:
                    raise ShopeeResponseFormatError('get_item_list', 'next_offset')
                offset = next_offset

        return item_ids

    # pylint: disable-next=too-many-locals
    def _shopee_build_item(self, item, model_res=None, complex_variant_ids=True):
        item_id = str(item.get('item_id'))
        item_name = item.get('item_name') or item_id
        item_sku = (item.get('item_sku') or '').strip()
        item_price = float(((item.get('price_info') or [{}])[0]).get('original_price') or 0.0)
        weight = float(item.get('weight') or 0.0)
        image_urls = list((item.get('image') or {}).get('image_url_list') or [])

        tiers = normalize_tiers((model_res or {}).get('tier_variation'))
        models = (model_res or {}).get('model') or []
        model_prices = [
            float(((m.get('price_info') or [{}])[0]).get('original_price') or item_price) for m in models
        ]
        base_price = min(model_prices) if model_prices else item_price

        variants = []
        for model, model_price in zip(models, model_prices, strict=True):
            model_id = str(model.get('model_id'))
            value_codes, option_names, image_url = [], [], ''
            for t_idx, o_idx in enumerate(model.get('tier_index') or []):
                if t_idx >= len(tiers) or o_idx >= len(tiers[t_idx]['options']):
                    continue
                tier = tiers[t_idx]
                option_names.append(tier['options'][o_idx])
                value_codes.append(build_attribute_value_code(tier['name'], tier['options'][o_idx]))
                if t_idx == 0:
                    image_url = tier['option_images'][o_idx]
            sku = (model.get('model_sku') or '').strip()
            variants.append({
                'id': build_product_code(item_id, model_id) if complex_variant_ids else model_id,
                'name': f"{item_name} ({', '.join(option_names)})" if option_names else f'{item_name} ({model_id})',
                'external_reference': sku,
                'sku': sku,
                'barcode': '',
                'ext_product_template_id': item_id,
                'price': model_price,
                'price_extra': model_price - base_price,
                'weight': weight,
                'is_storable': True,
                'attribute_value_ids': value_codes,
                '_attribute_value_ids': value_codes,
                '_shopee_image_url': image_url,
            })

        return {
            'id': item_id,
            'name': item_name,
            'external_reference': item_sku,
            'sku': item_sku,
            'barcode': '',
            'description': item.get('description') or '',
            'category_id': str(item['category_id']) if item.get('category_id') else False,
            'images': [{'url': url} for url in image_urls],
            'weight': weight,
            'dimension': item.get('dimension') or {},
            'price': base_price,
            'is_storable': True,
            'variants': variants,
            '_attributes': [
                build_attribute_value_code(tier['name'], option)
                for tier in tiers for option in tier['options']
            ],
            '_variants_count': len(variants),
            '_shopee_tier_variations': tiers,
            '_shopee_image_urls': image_urls,
        }

    # pylint: disable-next=too-many-locals
    def get_product_templates(self, template_ids, **kw):
        """Build product templates and variants for the given Shopee items."""
        del kw
        _logger.info('Shopee "%s": get_product_templates for %d templates', self._store_name, len(template_ids))
        ext_templates_data = {}
        failed_external_template_ids = []
        errors = []

        if not template_ids:
            return ext_templates_data, failed_external_template_ids, errors

        template_ids = [str(x) for x in template_ids]

        for i in range(0, len(template_ids), const.ITEM_CHUNK_SIZE):
            chunk = template_ids[i:i + const.ITEM_CHUNK_SIZE]
            try:
                res = self.get_item_base_info(chunk)
            except Exception as ex:  # pylint: disable=broad-exception-caught
                reraise_if_transient(self._bound_env(), ex)
                failed_external_template_ids.extend(chunk)
                errors.append(str(ex))
                continue

            for fail_entry in (res.get('failure_list') or []):
                f_id = str(fail_entry.get('item_id'))
                f_reason = fail_entry.get('failed_reason') or 'Unknown Shopee failure'
                failed_external_template_ids.append(f_id)
                errors.append(f'Shopee item {f_id}: {f_reason}')

            for item in (res.get('item_list') or []):
                item_id = str(item.get('item_id'))
                model_res = None
                if item.get('has_model'):
                    try:
                        model_res = self.get_model_list(item_id)
                    except Exception as model_ex:  # pylint: disable=broad-exception-caught
                        reraise_if_transient(self._bound_env(), model_ex)
                        _logger.warning(
                            'Shopee "%s": failed to fetch model list for item %s: %s',
                            self._store_name, item_id, model_ex,
                        )
                        failed_external_template_ids.append(item_id)
                        errors.append(f'Shopee item {item_id}: {model_ex}')
                        continue
                ext_templates_data[item_id] = self._shopee_build_item(item, model_res)

        return ext_templates_data, list(set(failed_external_template_ids)), errors

    def get_product_for_import(self, external_template_id, *args, **kw):
        """Build a single listing and its variants for import."""
        del args, kw
        item_id = str(external_template_id)
        try:
            res = self.get_item_base_info([item_id])
            item = next((x for x in (res.get('item_list') or []) if str(x.get('item_id')) == item_id), None)
            if not item:
                raise UserError(self._translate(_lt(
                    'Shopee item %(item_id)s cannot be imported',
                    item_id=item_id,
                )))
            model_res = self.get_model_list(item_id) if item.get('has_model') else None
        except UserError:
            raise
        except Exception as ex:
            reraise_if_transient(self._bound_env(), ex)
            raise
        template = self._shopee_build_item(item, model_res, complex_variant_ids=False)
        variants = template.pop('variants')
        return template, variants, [], self._shopee_external_images(template, variants)

    def get_product_url(self, external_product_code):
        """Return the seller portal link for a Shopee product."""
        portal = const.SELLER_PORTAL_URLS.get('VN', 'https://banhang.shopee.vn')
        return f'{portal}/portal/product/{external_product_code}'

    def _shopee_external_images(self, template, variants):
        item_id = template['id']
        images = [
            ExternalImage(
                store_id=self.store.id if self.store else False, code=url, name=url.rsplit('/', 1)[-1], src=url,
                is_cover=(idx == 0), template_code=item_id, ttype=ProductType.PRODUCT_TEMPLATE,
            )
            for idx, url in enumerate(template.get('_shopee_image_urls') or [])
        ]
        for variant in (variants or []):
            url = variant.get('_shopee_image_url')
            if url:
                images.append(ExternalImage(
                    store_id=self.store.id if self.store else False, code=f"{variant['id']}:{url}",
                    name=url.rsplit('/', 1)[-1], src=url, is_cover=True, template_code=item_id,
                    variant_code=variant['id'], ttype=ProductType.PRODUCT_PRODUCT,
                ))
        return images
