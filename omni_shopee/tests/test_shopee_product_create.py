# License OPL-1 or later (https://www.odoo.com/documentation/user/14.0/legal/licenses/licenses.html#odoo-apps).
# pylint: disable=protected-access,no-member,duplicate-code,too-many-public-methods
# pylint: disable=too-many-lines,too-many-arguments,too-many-positional-arguments
# pylint: disable=unused-argument,import-error,no-name-in-module,missing-module-docstring
# pylint: disable=missing-class-docstring,missing-function-docstring,too-many-locals
# pylint: disable=broad-exception-caught,too-many-statements
"""Tests for Shopee product creation, variant attributes, order auto-create, and concurrency."""

import base64
from io import BytesIO
from pathlib import Path
import runpy
import socket
import unicodedata
from unittest.mock import Mock, patch

import psycopg2
import psycopg2.errors
import requests
from urllib3 import connection as urllib3_connection

from odoo import api, fields
from odoo.exceptions import AccessError, UserError, ValidationError
from odoo.sql_db import db_connect
from odoo.tests.common import BaseCase, TransactionCase
from odoo.tools import mute_logger
from odoo.addons.omni_core.tests.common import create_store_without_default_products
from odoo.addons.queue_job.exception import RetryableJobError
from odoo.addons.queue_job.job import Job

from odoo.addons.omni_core.exceptions import OmniProductNotFound
from ..product_code import (
    build_attribute_code,
    build_attribute_value_code,
    normalize_tiers,
)
from ..shopee_api import ProductType, ShopeeAPIClient
from .product_fixtures import SIMPLE_ITEM, TINY_PNG_B64, VARIANT_ITEM, VARIANT_MODELS


SIMPLE_ITEM_ID = str(SIMPLE_ITEM['item_id'])
VARIANT_ITEM_ID = str(VARIANT_ITEM['item_id'])


_PUBLIC_IMAGE_ADDRESS = [(socket.AF_INET, socket.SOCK_STREAM, 0, '', ('1.1.1.1', 443))]


class TestShopeeProductCodes(BaseCase):

    def test_attribute_codes_use_nfc_strip_and_casefold(self):
        self.assertEqual(build_attribute_code(' Dung Ti\u0301ch '), 'shopee-attr-dung tích')
        self.assertEqual(
            build_attribute_value_code(' Dung Ti\u0301ch', 'Straße '), 'shopee-attr-value-dung tích-strasse',
        )

    def test_normalize_tiers_keeps_options_and_images(self):
        tiers = normalize_tiers(VARIANT_MODELS['tier_variation'])
        self.assertEqual([t['name'] for t in tiers], ['Mau sac', 'Size'])
        self.assertEqual(tiers[0]['options'], ['Do', 'Den'])
        self.assertEqual(tiers[0]['option_images'],
                         ['https://cf.shopee.vn/file/red', 'https://cf.shopee.vn/file/black'])
        self.assertEqual(tiers[1]['option_images'], ['', ''])

    def test_normalize_tiers_placeholders_for_blank_names(self):
        tiers = normalize_tiers([{'name': ' ', 'option_list': [{'option': ''}, {'option': 'B'}]}])
        self.assertEqual(tiers[0]['name'], 'Tier 1')
        self.assertEqual(tiers[0]['options'], ['Option 1', 'B'])

    def test_normalize_tiers_empty(self):
        self.assertEqual(normalize_tiers(None), [])


class TestShopeeItemBuilder(TransactionCase):

    def setUp(self):
        super().setUp()
        self.integration = self.env['omni.store'].create({
            'name': 'Builder',
            'channel': 'shopee',
            'state': 'active',
            'shopee_shop_id': '123456',
        })
        self.adapter = self.integration.adapter

    def test_simple_item(self):
        tmpl = self.adapter._shopee_build_item(SIMPLE_ITEM, None)
        self.assertEqual(tmpl['id'], '5001')
        self.assertEqual(tmpl['sku'], 'KD-01')
        self.assertEqual(tmpl['external_reference'], 'KD-01')
        self.assertEqual(tmpl['price'], 150000.0)
        self.assertEqual(tmpl['weight'], 0.25)
        self.assertTrue(tmpl['is_storable'])
        self.assertEqual(tmpl['variants'], [])
        self.assertEqual(tmpl['_attributes'], [])
        self.assertEqual(tmpl['_variants_count'], 0)
        self.assertEqual(tmpl['_shopee_image_urls'], SIMPLE_ITEM['image']['image_url_list'])

    def test_variant_item(self):
        tmpl = self.adapter._shopee_build_item(VARIANT_ITEM, VARIANT_MODELS)
        self.assertEqual(tmpl['price'], 320000.0)
        self.assertEqual(tmpl['_variants_count'], 2)
        v1, v2 = tmpl['variants']
        self.assertEqual(v1['id'], '3001-9001')
        self.assertEqual(v1['sku'], 'HELMET-RED-L')
        self.assertEqual(v1['price_extra'], 0.0)
        self.assertEqual(v2['price_extra'], 30000.0)
        self.assertEqual(v1['_attribute_value_ids'],
                         ['shopee-attr-value-mau sac-do', 'shopee-attr-value-size-l'])
        self.assertEqual(v1['attribute_value_ids'], v1['_attribute_value_ids'])
        self.assertEqual(v1['_shopee_image_url'], 'https://cf.shopee.vn/file/red')
        self.assertEqual(v2['_shopee_image_url'], 'https://cf.shopee.vn/file/black')
        self.assertEqual(sorted(tmpl['_attributes']), sorted([
            'shopee-attr-value-mau sac-do', 'shopee-attr-value-mau sac-den',
            'shopee-attr-value-size-l', 'shopee-attr-value-size-xl']))

    def test_variant_ids_plain_for_import_path(self):
        tmpl = self.adapter._shopee_build_item(VARIANT_ITEM, VARIANT_MODELS, complex_variant_ids=False)
        self.assertEqual([v['id'] for v in tmpl['variants']], ['9001', '9002'])

    def test_get_product_templates_uses_builder(self):
        with patch.object(ShopeeAPIClient, 'get_item_base_info',
                          return_value={'item_list': [VARIANT_ITEM], 'failure_list': []}), \
                patch.object(ShopeeAPIClient, 'get_model_list', return_value=VARIANT_MODELS):
            data, failed, _errors = self.adapter.get_product_templates(['3001'])
        self.assertEqual(failed, [])
        self.assertEqual(data['3001']['variants'][0]['attribute_value_ids'],
                         ['shopee-attr-value-mau sac-do', 'shopee-attr-value-size-l'])


class TestShopeeProductForImport(TransactionCase):

    def setUp(self):
        super().setUp()
        self.integration = self.env['omni.store'].create({
            'name': 'ForImport',
            'channel': 'shopee',
            'state': 'active',
            'shopee_shop_id': '123456',
        })
        self.adapter = self.integration.adapter

    def _call(self, item, models=None):
        with patch.object(ShopeeAPIClient, 'get_item_base_info',
                          return_value={'item_list': [item], 'failure_list': []}), \
                patch.object(ShopeeAPIClient, 'get_model_list', return_value=models or {}):
            return self.adapter.get_product_for_import(str(item['item_id']))

    def test_simple_item_contract_and_images(self):
        template, variants, bom, images = self._call(SIMPLE_ITEM)
        self.assertNotIn('variants', template)
        self.assertEqual(variants, [])
        self.assertEqual(bom, [])
        self.assertEqual([i.src for i in images], SIMPLE_ITEM['image']['image_url_list'])
        self.assertEqual([i.is_cover for i in images], [True, False])
        self.assertTrue(all(i.ttype == ProductType.PRODUCT_TEMPLATE for i in images))
        self.assertTrue(all(i.template_code == '5001' for i in images))
        self.assertTrue(all(i.store_id == self.integration.id for i in images))

    def test_variant_item_contract_and_variant_images(self):
        _template, variants, __, images = self._call(VARIANT_ITEM, VARIANT_MODELS)
        self.assertEqual([v['id'] for v in variants], ['9001', '9002'])
        variant_images = [i for i in images if i.ttype == ProductType.PRODUCT_PRODUCT]
        self.assertEqual([(i.variant_code, i.src) for i in variant_images], [
            ('9001', 'https://cf.shopee.vn/file/red'), ('9002', 'https://cf.shopee.vn/file/black')])
        self.assertEqual(len({i.code for i in images}), len(images))

    def test_item_not_returned_raises(self):
        with patch.object(ShopeeAPIClient, 'get_item_base_info', return_value={
                'item_list': [], 'failure_list': [{'item_id': 404, 'failed_reason': 'item_deleted'}]}):
            with self.assertRaises(UserError):
                self.adapter.get_product_for_import('404')

    def _mock_image_response(self, *, headers=None, chunks=()):
        response = Mock(spec=requests.Response)
        response.status_code = 200
        response.content = b'png-bytes'
        response.headers = headers or {}
        response.iter_content.return_value = chunks
        resolver = patch.object(socket, 'getaddrinfo', return_value=_PUBLIC_IMAGE_ADDRESS)
        self.addCleanup(resolver.stop)
        resolver.start()
        request = patch.object(requests.Session, 'get')
        self.addCleanup(request.stop)
        mock_get = request.start()
        mock_get.return_value.content = response.content
        mock_get.return_value.__enter__.return_value = response
        return response, mock_get

    def test_get_image_data_ok(self):
        response, mock_get = self._mock_image_response(headers={'Content-Length': '9'},
                                                       chunks=(b'png-', b'bytes'))
        url = 'https://images.example.com/file/a1'
        self.assertEqual(self.adapter.get_image_data(url), base64.b64encode(b'png-bytes'))
        self.assertEqual(mock_get.call_args.args, (url,))
        self.assertTrue(mock_get.call_args.kwargs['stream'])
        self.assertFalse(mock_get.call_args.kwargs['allow_redirects'])
        mock_get.return_value.__exit__.assert_called_once()
        response.iter_content.assert_called_once()

    def test_get_image_data_404_skips(self):
        response, _mock_get = self._mock_image_response()
        response.raise_for_status.side_effect = requests.exceptions.HTTPError('404')
        with self.assertLogs('odoo.addons.omni_shopee.shopee_api', level='WARNING'):
            self.assertFalse(self.adapter.get_image_data('https://images.example.com/file/gone'))
        response.iter_content.assert_not_called()

    def test_get_image_data_timeout_is_transient(self):
        with patch.object(socket, 'getaddrinfo', return_value=_PUBLIC_IMAGE_ADDRESS), \
                patch.object(requests.Session, 'get', side_effect=requests.exceptions.Timeout('slow')):
            job_adapter = self.integration.with_context(job_uuid='img').adapter
            with self.assertRaises(RetryableJobError):
                job_adapter.get_image_data('https://cf.shopee.vn/file/a1')

    def test_get_image_data_rejects_large_content_length(self):
        response, mock_get = self._mock_image_response(headers={'Content-Length': str(50 * 1024 * 1024)})
        self.assertFalse(self.adapter.get_image_data('https://images.example.com/image'))
        response.iter_content.assert_not_called()
        mock_get.return_value.__exit__.assert_called_once()

    def test_get_image_data_stops_streaming_at_limit(self):
        response, mock_get = self._mock_image_response()
        url = 'https://images.example.com/image?token=fake-token'
        chunk = b'x' * (64 * 1024)

        def chunks():
            yield from (chunk for _index in range(80))
            yield b'x'
            self.fail('read continued after the limit')

        for headers in ({}, {'Content-Length': '1'}, {'Content-Length': 'invalid'}):
            with self.subTest(headers=headers):
                response.headers = headers
                response.iter_content.return_value = chunks()
                mock_get.return_value.__exit__.reset_mock()
                with self.assertLogs('odoo.addons.omni_shopee.shopee_api', 'WARNING') as logs:
                    self.assertFalse(self.adapter.get_image_data(url))
                self.assertNotIn('fake-token', '\n'.join(logs.output))
                mock_get.return_value.__exit__.assert_called_once()

    def test_get_image_data_rejects_http(self):
        with patch.object(socket, 'getaddrinfo') as resolve, patch.object(requests.Session, 'get') as mock_get:
            mock_get.return_value.content = b'png-bytes'
            self.assertFalse(self.adapter.get_image_data('http://images.example.com/image'))
            resolve.assert_not_called()
            mock_get.assert_not_called()

    def test_get_image_data_rejects_non_public_addresses(self):
        with patch.object(socket, 'getaddrinfo') as resolve, patch.object(requests.Session, 'get') as mock_get:
            mock_get.return_value.content = b'png-bytes'
            for address in ('10.0.0.1', '127.0.0.1', '169.254.169.254', '::1', '224.0.0.1', '100.64.0.1'):
                with self.subTest(address=address):
                    family = socket.AF_INET6 if ':' in address else socket.AF_INET
                    sockaddr = (address, 443, 0, 0) if family == socket.AF_INET6 else (address, 443)
                    resolve.return_value = [
                        *_PUBLIC_IMAGE_ADDRESS,
                        (family, socket.SOCK_STREAM, 0, '', sockaddr),
                    ]
                    self.assertFalse(self.adapter.get_image_data('https://images.example.com/image'))
                    mock_get.assert_not_called()

    def test_get_image_data_rejects_redirect_without_reading_body(self):
        response = requests.Response()
        response.status_code = 302
        response.url = 'https://localhost/image'
        response.headers['Location'] = '/other-image'
        response.raw = Mock()
        response.raw._original_response = None
        response.raw.stream.return_value = iter((b'ignored',))
        responses = [response, AssertionError('redirect followed')]
        # Odoo permits localhost through its HTTP guard. The adapter still performs no network I/O.
        with patch.object(socket, 'getaddrinfo', return_value=_PUBLIC_IMAGE_ADDRESS), \
                patch.object(requests.adapters.HTTPAdapter, 'send', side_effect=responses) as send:
            self.assertFalse(self.adapter.get_image_data(response.url))
        send.assert_called_once()
        response.raw.stream.assert_not_called()
        response.raw.close.assert_called_once()

    def test_get_image_data_connects_only_to_vetted_addresses_with_original_tls_name(self):
        first_address = _PUBLIC_IMAGE_ADDRESS[0]
        second_address = (socket.AF_INET6, socket.SOCK_STREAM, 0, '', ('2606:4700:4700::1111', 443, 0, 0))
        first_socket = Mock()
        first_socket.connect.side_effect = ConnectionRefusedError
        second_socket = Mock()
        second_socket.makefile.return_value = BytesIO(b'HTTP/1.1 200 OK\r\nContent-Length: 3\r\n\r\npng')
        verified_tls = Mock(socket=second_socket, is_verified=True)
        lookup = [[first_address, second_address], AssertionError('transport must not resolve the hostname again')]
        # Odoo permits localhost through its HTTP guard. Both TCP sockets are mocked.
        with patch.object(socket, 'getaddrinfo', side_effect=lookup) as resolve, \
                patch.object(socket, 'socket', side_effect=[first_socket, second_socket]), \
                patch.object(urllib3_connection, '_ssl_wrap_socket_and_match_hostname',
                             return_value=verified_tls) as wrap_tls:
            self.assertEqual(self.adapter.get_image_data('https://localhost/image'), base64.b64encode(b'png'))
        resolve.assert_called_once()
        first_socket.connect.assert_called_once_with(first_address[4])
        first_socket.close.assert_called_once()
        second_socket.connect.assert_called_once_with(second_address[4])
        self.assertEqual(wrap_tls.call_args.kwargs['server_hostname'], 'localhost')
        self.assertEqual(wrap_tls.call_args.kwargs['cert_reqs'], 'CERT_REQUIRED')
        self.assertIsNot(wrap_tls.call_args.kwargs['assert_hostname'], False)
        self.assertIn(b'Host: localhost\r\n', second_socket.sendall.call_args.args[0])


class TestShopeeVariantAttributes(TransactionCase):

    def setUp(self):
        super().setUp()
        self.integration = self.env['omni.store'].create({
            'name': 'Attrs',
            'channel': 'shopee',
            'state': 'active',
            'shopee_shop_id': '123456',
        })

    def _value(self, code):
        return self.env['product.attribute.value']._omni_from_external(self.integration, code)

    def test_import_page_reuses_case_insensitive_attributes_and_preserves_display_names(self):
        items = [dict(VARIANT_ITEM, item_id=item_id, image={}) for item_id in (3001, 3002)]
        models = [
            {
                'tier_variation': [{'name': tier, 'option_list': [{'option': option}]}],
                'model': [{'model_id': 9001, 'model_sku': f'VOLUME-{index}', 'tier_index': [0]}],
            }
            for index, (tier, option) in enumerate((('Dung tích', 'Lớn'), ('Dung Tích', 'LỚN')))
        ]
        with patch.object(ShopeeAPIClient, 'get_item_base_info', return_value={'item_list': items}), \
                patch.object(ShopeeAPIClient, 'get_model_list', side_effect=models):
            for item_id in (VARIANT_ITEM_ID, '3002'):
                self.integration._shopee_import_products_item_job(item_id)

        templates = [
            self.env['product.template']._omni_from_external(self.integration, code)
            for code in ('3001', '3002')
        ]
        value = self._value('shopee-attr-value-dung tích-lớn')
        self.assertTrue(value)
        self.assertEqual(value.name, 'Lớn')
        self.assertEqual(value.attribute_id.name, 'Dung tích')
        for template in templates:
            self.assertEqual(template.attribute_line_ids.value_ids, value)
        mappings = self.env['omni.external.mapping'].search([
            ('store_id', '=', self.integration.id),
            ('res_model', 'in', ['product.attribute', 'product.attribute.value']),
        ])
        self.assertEqual({mapping.code: mapping.name for mapping in mappings}, {
            'shopee-attr-dung tích': 'Dung tích',
            'shopee-attr-value-dung tích-lớn': 'Lớn',
        })

    def test_upgrade_normalizes_unique_codes_and_reports_collisions(self):
        attribute = self.env['product.attribute'].create({'name': 'Dung tích'})
        values = self.env['product.attribute.value'].create([
            {'attribute_id': attribute.id, 'name': 'Lớn'},
            {'attribute_id': attribute.id, 'name': 'LỚN'},
        ])
        legacy_codes = ('shopee-attr-Dung ti\u0301ch', 'shopee-attr-value-Dung tích-Lớn',
                        'shopee-attr-value-dung tích-lớn')
        mappings = self.env['omni.external.mapping'].create([
            {'store_id': self.integration.id, 'res_model': record._name, 'res_id': record.id,
             'code': code, 'name': record.name}
            for record, code in zip([attribute, *values], legacy_codes)
        ])
        self.env.flush_all()
        path = Path(__file__).resolve().parents[1] / 'migrations' / '20.0.1.0.7' / 'post-normalize-attribute-codes.py'
        migrate = runpy.run_path(str(path))['migrate']
        records = list(zip(mappings[1:].ids, values.ids, values.mapped('name')))
        with self.assertLogs('<run_path>', level='WARNING') as logs:
            migrate(self.env.cr, '20.0.1.0.6')
        self.assertEqual(len(logs.output), 1)
        self.assertIn(f'store_id={self.integration.id} res_model=product.attribute.value', logs.output[0])
        self.assertIn(f'preserved records (mapping_id, res_id, name)={records!r}', logs.output[0])
        mappings.invalidate_recordset(['code'])
        self.assertEqual(mappings.mapped('code'), ['shopee-attr-dung tích', *legacy_codes[1:]])
        self.assertEqual(mappings.mapped('name'), ['Dung tích', 'Lớn', 'LỚN'])

    def test_creates_attributes_values_and_mappings_once(self):
        tiers = normalize_tiers(VARIANT_MODELS['tier_variation'])
        self.integration._shopee_ensure_variant_attributes(tiers)
        self.integration._shopee_ensure_variant_attributes(tiers)
        red = self._value('shopee-attr-value-mau sac-do')
        self.assertEqual(red.name, 'Do')
        self.assertEqual(red.attribute_id.name, 'Mau sac')
        self.assertEqual(red.attribute_id.create_variant, 'always')
        self.assertEqual(self.env['product.attribute'].search_count([('name', '=', 'Mau sac')]), 1)
        self.assertEqual(self.env['product.attribute.value'].search_count(
            [('attribute_id', '=', red.attribute_id.id), ('name', '=', 'Do')]), 1)

    def test_reuses_existing_variant_attribute_not_no_variant(self):
        """Tier names no real database can hold, so the test does not depend on existing attributes."""
        attr_model = self.env['product.attribute']
        existing_size = attr_model.create({'name': 'shopee test size', 'create_variant': 'always'})
        existing_color = attr_model.create({'name': 'Shopee Test Mau', 'create_variant': 'no_variant'})
        self.integration._shopee_ensure_variant_attributes(normalize_tiers([
            {'name': 'Shopee Test Mau', 'option_list': [{'option': 'Do'}]},
            {'name': 'Shopee Test Size', 'option_list': [{'option': 'L'}]},
        ]))
        size_attr = self._value('shopee-attr-value-shopee test size-l').attribute_id
        self.assertEqual(size_attr, existing_size)
        self.assertEqual(attr_model.search_count([('name', '=ilike', 'Shopee Test Size')]), 1)
        self.assertNotEqual(size_attr.create_variant, 'no_variant')
        color_attr = self._value('shopee-attr-value-shopee test mau-do').attribute_id
        self.assertNotEqual(color_attr.create_variant, 'no_variant')
        self.assertNotEqual(color_attr, existing_color)

    def test_wildcard_characters_are_literal(self):
        self.env['product.attribute'].create({'name': '100X Cotton', 'create_variant': 'always'})
        self.integration._shopee_ensure_variant_attributes(
            normalize_tiers([{'name': '100% Cotton', 'option_list': [{'option': 'A_1'}]}]))
        value = self._value('shopee-attr-value-100% cotton-a_1')
        self.assertEqual(value.attribute_id.name, '100% Cotton')
        self.assertEqual(value.name, 'A_1')

    def test_same_option_under_two_tiers_is_two_values(self):
        self.integration._shopee_ensure_variant_attributes(normalize_tiers([
            {'name': 'Size', 'option_list': [{'option': 'L'}]},
            {'name': 'Kich co', 'option_list': [{'option': 'L'}]},
        ]))
        a = self._value('shopee-attr-value-size-l')
        b = self._value('shopee-attr-value-kich co-l')
        self.assertNotEqual(a, b)
        self.assertNotEqual(a.attribute_id, b.attribute_id)

    def test_nfc_nfd_duplicate_tiers_reuse_single_attribute(self):
        nfc_name = unicodedata.normalize('NFC', 'Màu sắc batch test')
        nfd_name = unicodedata.normalize('NFD', 'Màu sắc batch test')
        self.assertNotEqual(nfc_name, nfd_name)
        self.integration._shopee_ensure_variant_attributes(normalize_tiers([
            {'name': nfc_name, 'option_list': [{'option': 'Đỏ'}]},
            {'name': nfd_name, 'option_list': [{'option': 'Xanh'}]},
        ]))
        val_red = self._value(build_attribute_value_code(nfc_name, 'Đỏ'))
        val_blue = self._value(build_attribute_value_code(nfd_name, 'Xanh'))
        self.assertTrue(val_red and val_blue)
        self.assertEqual(val_red.attribute_id, val_blue.attribute_id)
        attr_code = build_attribute_code(nfc_name)
        mapped_attr = self.env['product.attribute']._omni_from_external(self.integration, attr_code)
        self.assertEqual(mapped_attr, val_red.attribute_id)
        self.assertEqual(
            self.env['omni.external.mapping'].search_count([
                ('store_id', '=', self.integration.id),
                ('res_model', '=', 'product.attribute'),
                ('code', '=', attr_code),
            ]),
            1,
        )
        self.assertEqual(
            self.env['product.attribute'].search_count([('name', 'in', [nfc_name, nfd_name])]),
            1,
        )

    def test_existing_case_variant_attribute_and_value_reused_in_batch(self):
        attr_model = self.env['product.attribute']
        val_model = self.env['product.attribute.value']
        existing_attr = attr_model.create({'name': 'Chất liệu batch test', 'create_variant': 'always'})
        existing_val = val_model.create({'attribute_id': existing_attr.id, 'name': 'cotton'})
        mapped_attr = attr_model.create({'name': 'Kiểu dáng batch test', 'create_variant': 'always'})
        mapped_val = val_model.create({'attribute_id': mapped_attr.id, 'name': 'Slim'})
        mapped_attr._omni_create_mapping(
            self.integration, build_attribute_code('Kiểu dáng batch test'), name=mapped_attr.name,
        )
        mapped_val._omni_create_mapping(
            self.integration, build_attribute_value_code('Kiểu dáng batch test', 'Slim'), name=mapped_val.name,
        )

        self.integration._shopee_ensure_variant_attributes(normalize_tiers([
            {'name': 'CHẤT LIỆU BATCH TEST', 'option_list': [{'option': 'Cotton'}, {'option': 'Linen'}]},
            {'name': 'kiểu dáng batch test', 'option_list': [{'option': 'slim'}, {'option': 'Regular'}]},
        ]))

        cotton = self._value(build_attribute_value_code('CHẤT LIỆU BATCH TEST', 'Cotton'))
        linen = self._value(build_attribute_value_code('CHẤT LIỆU BATCH TEST', 'Linen'))
        slim = self._value(build_attribute_value_code('kiểu dáng batch test', 'slim'))
        regular = self._value(build_attribute_value_code('kiểu dáng batch test', 'Regular'))
        self.assertEqual(cotton, existing_val)
        self.assertEqual(cotton.attribute_id, existing_attr)
        self.assertEqual(linen.attribute_id, existing_attr)
        self.assertEqual(slim, mapped_val)
        self.assertEqual(regular.attribute_id, mapped_attr)
        self.assertEqual(val_model.search_count([('attribute_id', '=', existing_attr.id)]), 2)
        self.assertEqual(val_model.search_count([('attribute_id', '=', mapped_attr.id)]), 2)

    def test_import_products_path_has_no_noexternal(self):
        """Spec P10: Import Products on a 2-tier item resolves attributes and external mappings."""
        with patch.object(ShopeeAPIClient, 'get_item_base_info',
                          return_value={'item_list': [VARIANT_ITEM], 'failure_list': []}), \
                patch.object(ShopeeAPIClient, 'get_model_list', return_value=VARIANT_MODELS):
            _ext_tmpls, ext_vars, errors, _failed = self.integration._import_external_product(
                ['3001'], raise_error=False
            )
        self.assertFalse([e for e in errors if 'Cannot find external attribute value' in e], errors)
        self.assertEqual(sorted(ext_vars.mapped('code')), ['3001-9001', '3001-9002'])


class TestShopeeProductCreation(TransactionCase):

    def setUp(self):
        super().setUp()
        self.categ = self.env['product.category'].create({'name': 'Shopee Imports'})
        self.integration = self.env['omni.store'].create({
            'name': 'Create',
            'channel': 'shopee',
            'state': 'active',
            'shopee_shop_id': '123456',
            'shopee_default_categ_id': self.categ.id,
            'auto_create_products': True,
        })

    def _create(self, item, models=None, image_data=TINY_PNG_B64):
        """Run product creation for one item."""
        img_kw = {'side_effect': image_data} if callable(image_data) else {'return_value': image_data}
        with patch.object(ShopeeAPIClient, 'get_item_base_info',
                          return_value={'item_list': [item], 'failure_list': []}), \
                patch.object(ShopeeAPIClient, 'get_model_list', return_value=models or {}), \
                patch.object(ShopeeAPIClient, 'get_image_data', **img_kw):
            item_id = str(item['item_id'])
            code = f"{item_id}-0" if not models else f"{item_id}-{models['model'][0]['model_id']}"
            sku = item.get('item_sku') or (models and models['model'][0].get('model_sku')) or ''
            self.integration._omni_create_product({'product_code': code, 'sku': sku, 'name': item['item_name']})
        return self.env['product.template']._omni_from_external(self.integration, str(item['item_id']))

    def test_simple_item_becomes_product(self):
        template = self._create(SIMPLE_ITEM)
        self.assertEqual(template.name, 'Kem Duong')
        self.assertEqual(template.default_code, 'KD-01')
        self.assertEqual(template.list_price, 150000.0)
        self.assertAlmostEqual(template.weight, 0.25)
        self.assertEqual(template.description_sale, 'Kem duong am')
        self.assertTrue(template.is_storable)
        self.assertEqual(template.categ_id, self.categ)
        self.assertTrue(template.image_1920)

    def test_variant_item_becomes_template_with_variants(self):
        template = self._create(VARIANT_ITEM, VARIANT_MODELS)
        self.assertEqual(
            sorted(name.lower() for name in template.attribute_line_ids.mapped('attribute_id.name')),
            ['mau sac', 'size'])
        red_l = self.env['product.product']._omni_from_external(self.integration, '3001-9001')
        black_xl = self.env['product.product']._omni_from_external(self.integration, '3001-9002')
        self.assertEqual(red_l.product_tmpl_id, template)
        self.assertEqual(red_l.default_code, 'HELMET-RED-L')
        self.assertEqual(sorted(red_l.product_template_attribute_value_ids.mapped('name')), ['Do', 'L'])
        self.assertEqual(black_xl.default_code, 'HELMET-BLACK-XL')
        self.assertEqual(template.list_price, 320000.0)
        self.assertEqual(black_xl.lst_price, 350000.0)
        self.assertEqual(template.categ_id, self.categ)
        self.assertAlmostEqual(template.weight, 0.5)
        self.assertAlmostEqual(red_l.weight, 0.5)
        self.assertAlmostEqual(black_xl.weight, 0.5)
        self.assertTrue(template.image_1920)
        self.assertTrue(red_l.image_variant_1920)
        self.assertTrue(black_xl.image_variant_1920)

    def test_catalog_growth_maps_new_variant_without_extending_mapped_template(self):
        """New Shopee models can join the listing without modifying mapped attribute lines."""
        template = self._create(VARIANT_ITEM, VARIANT_MODELS)
        original_values = template.attribute_line_ids.value_ids
        old_v1 = self.env['product.product']._omni_from_external(self.integration, '3001-9001')
        old_v2 = self.env['product.product']._omni_from_external(self.integration, '3001-9002')
        self.assertTrue(old_v1)
        self.assertTrue(old_v2)

        # Listing gains a 3rd model: Size M, Red
        models_v3 = {
            'tier_variation': [
                {'name': 'Mau sac', 'option_list': [
                    {'option': 'Do', 'image': {'image_url': 'https://cf.shopee.vn/file/red'}},
                    {'option': 'Den', 'image': {'image_url': 'https://cf.shopee.vn/file/black'}},
                ]},
                {'name': 'Size', 'option_list': [{'option': 'L'}, {'option': 'XL'}, {'option': 'M'}]},
            ],
            'model': [
                {'model_id': 9001, 'model_sku': 'HELMET-RED-L', 'tier_index': [0, 0],
                 'price_info': [{'original_price': 320000.0}]},
                {'model_id': 9002, 'model_sku': 'HELMET-BLACK-XL', 'tier_index': [1, 1],
                 'price_info': [{'original_price': 350000.0}]},
                {'model_id': 9003, 'model_sku': 'HELMET-RED-M', 'tier_index': [0, 2],
                 'price_info': [{'original_price': 310000.0}]},
            ],
        }

        with patch.object(ShopeeAPIClient, 'get_item_base_info',
                          return_value={'item_list': [VARIANT_ITEM], 'failure_list': []}), \
                patch.object(ShopeeAPIClient, 'get_model_list', return_value=models_v3), \
                patch.object(ShopeeAPIClient, 'get_image_data', return_value=TINY_PNG_B64):
            created_prod = self.integration._omni_create_product({
                'product_code': '3001-9003',
                'sku': 'HELMET-RED-M',
                'name': 'Mu bao hiem Do M',
            })
            self.integration._shopee_import_products_item_job(VARIANT_ITEM_ID)

        self.assertTrue(created_prod, "New model should be resolved to a product")
        self.assertEqual(created_prod.default_code, 'HELMET-RED-M')
        self.assertEqual(created_prod.lst_price, 310000.0)
        self.assertNotEqual(created_prod.product_tmpl_id, template)
        self.assertEqual(template.attribute_line_ids.value_ids, original_values)
        self.assertEqual(self.env['product.template']._omni_from_external(self.integration, '3001'), template)

        mapping = self.env['omni.external.mapping'].search([
            ('store_id', '=', self.integration.id), ('res_model', '=', 'product.product'), ('code', '=', '3001-9003'),
        ])
        self.assertEqual(mapping.parent_id.res_id, template.id)
        # Mapped via omni external mapping
        mapped_v3 = self.env['product.product']._omni_from_external(self.integration, '3001-9003')
        self.assertEqual(mapped_v3, created_prod)

        # Old variants untouched
        self.assertTrue(old_v1.exists())
        self.assertTrue(old_v2.exists())
        self.assertIn(old_v1.id, template.product_variant_ids.ids)
        self.assertIn(old_v2.id, template.product_variant_ids.ids)

    def test_reimport_item_leaves_attachment_count_unchanged_and_no_second_image_get(self):
        """Importing the same item twice leaves template attachment count unchanged
        and makes no second image GET for template cover or gallery images.
        """
        get_image_calls = []

        def spy_get_image(url):
            get_image_calls.append(url)
            return TINY_PNG_B64

        item_id = str(SIMPLE_ITEM['item_id'])
        with patch.object(ShopeeAPIClient, 'get_item_base_info',
                          return_value={'item_list': [SIMPLE_ITEM], 'failure_list': []}), \
                patch.object(ShopeeAPIClient, 'get_model_list', return_value={}), \
                patch.object(ShopeeAPIClient, 'get_image_data', side_effect=spy_get_image):
            self.integration._import_external_product(item_id)

            tmpl = self.env['product.template']._omni_from_external(self.integration, item_id)
            self.assertTrue(tmpl)
            att_count_first = self.env['ir.attachment'].search_count([
                ('res_model', '=', 'product.template'),
                ('res_id', '=', tmpl.id),
            ])
            first_call_count = len(get_image_calls)
            self.assertGreater(first_call_count, 0)

            # Re-import the exact same item via _import_external_product
            self.integration._import_external_product(item_id)

            att_count_second = self.env['ir.attachment'].search_count([
                ('res_model', '=', 'product.template'),
                ('res_id', '=', tmpl.id),
            ])
            second_call_count = len(get_image_calls)

            self.assertEqual(att_count_second, att_count_first, "Attachment count must not grow on re-import")
            self.assertEqual(second_call_count, first_call_count, "No second image GET should be made on re-import")

    def test_reused_template_keeps_preexisting_variants(self):
        """A reused template keeps every pre-existing variant, even if Shopee lists only a subset."""
        color_attr = self.env['product.attribute'].create({
            'name': 'Color',
            'create_variant': 'always',
        })
        val_red = self.env['product.attribute.value'].create({
            'name': 'Red',
            'attribute_id': color_attr.id,
        })
        val_blue = self.env['product.attribute.value'].create({
            'name': 'Blue',
            'attribute_id': color_attr.id,
        })
        template = self.env['product.template'].create({
            'name': 'Bike Jersey',
            'attribute_line_ids': [
                (0, 0, {'attribute_id': color_attr.id, 'value_ids': [(6, 0, [val_red.id, val_blue.id])]}),
            ],
        })
        variants = template.product_variant_ids
        self.assertEqual(len(variants), 2)
        var_red = variants.filtered(
            lambda v: val_red in v.product_template_attribute_value_ids.product_attribute_value_id
        )
        var_blue = variants.filtered(
            lambda v: val_blue in v.product_template_attribute_value_ids.product_attribute_value_id
        )
        var_red.default_code = 'JERSEY-RED'
        var_blue.default_code = 'JERSEY-BLUE'

        # BLUE variant is used elsewhere
        var_blue._omni_create_mapping(self.integration, code='BLUE_MAPPING', reference='JERSEY-BLUE')

        # Shopee lists ONLY RED
        item_data = {
            'item_id': 7001,
            'item_name': 'Shopee Jersey',
            'item_sku': 'JERSEY-RED',
            'has_model': True,
            'price_info': [{'original_price': 200000.0}],
            'weight': 0.3,
            'image': {'image_url_list': []},
        }
        models_data = {
            'tier_variation': [{'name': 'Color', 'option_list': [{'option': 'Red'}]}],
            'model': [{
                'model_id': 8001,
                'model_sku': 'JERSEY-RED',
                'tier_index': [0],
                'price_info': [{'original_price': 200000.0}],
            }],
        }
        with patch.object(ShopeeAPIClient, 'get_item_base_info',
                          return_value={'item_list': [item_data], 'failure_list': []}), \
                patch.object(ShopeeAPIClient, 'get_model_list', return_value=models_data) as mock_model, \
                patch.object(ShopeeAPIClient, 'get_image_data', return_value=False):
            self.integration._import_external_product(['7001'], raise_error=True)

        mock_model.assert_called_once_with('7001')

        # After import: BLUE still exists, is active, and is mapped!
        self.assertTrue(var_blue.exists())
        self.assertTrue(var_blue.active)
        self.assertEqual(var_blue.product_tmpl_id, template)
        blue_mapping = self.env['omni.external.mapping'].search([
            ('store_id', '=', self.integration.id),
            ('code', '=', 'BLUE_MAPPING'),
        ])
        self.assertEqual(blue_mapping.res_id, var_blue.id)

        # RED was imported and mapped
        red_mapping = self.env['omni.external.mapping'].search([
            ('store_id', '=', self.integration.id),
            ('code', '=', '7001-8001'),
        ])
        self.assertTrue(red_mapping)
        self.assertEqual(red_mapping.res_id, var_red.id)
        self.assertTrue(var_red.exists())
        self.assertTrue(var_red.active)

    def test_import_product_stores_variant_images_and_weight(self):
        """Verify that importing a product stores variant images and weight on template and variants."""
        with patch.object(ShopeeAPIClient, 'get_item_base_info',
                          return_value={'item_list': [VARIANT_ITEM], 'failure_list': []}), \
                patch.object(ShopeeAPIClient, 'get_model_list', return_value=VARIANT_MODELS), \
                patch.object(ShopeeAPIClient, 'get_image_data', return_value=TINY_PNG_B64):
            self.integration._import_external_product(['3001'], raise_error=True)

        template = self.env['product.template']._omni_from_external(self.integration, '3001')
        self.assertTrue(template)
        self.assertAlmostEqual(template.weight, 0.5)
        self.assertTrue(template.image_1920)

        v_red = self.env['product.product']._omni_from_external(self.integration, '3001-9001')
        self.assertTrue(v_red)
        self.assertAlmostEqual(v_red.weight, 0.5)
        self.assertTrue(v_red.image_variant_1920)

    def test_existing_sku_is_mapped_not_duplicated(self):
        existing = self.env['product.product'].create({'name': 'Kem co san', 'default_code': 'KD-01'})
        template = self._create(SIMPLE_ITEM)
        self.assertEqual(template, existing.product_tmpl_id)
        self.assertEqual(self.env['product.product'].search_count([('default_code', '=', 'KD-01')]), 1)

    def _import_variant_page_with_shared_simple_sku(self, old_product):
        item = {**VARIANT_ITEM, 'image': {'image_url_list': []}}
        models = {
            'tier_variation': [{'name': 'Volume', 'option_list': [
                {'option': 'Small'}, {'option': 'Medium'}, {'option': 'Large'},
            ]}],
            'model': [
                {'model_id': 9001, 'model_sku': old_product.default_code, 'tier_index': [0]},
                {'model_id': 9002, 'model_sku': 'FIXTURE-VOLUME-MEDIUM', 'tier_index': [1]},
                {'model_id': 9003, 'model_sku': 'FIXTURE-VOLUME-LARGE', 'tier_index': [2]},
            ],
        }
        with patch.object(ShopeeAPIClient, 'get_item_base_info', return_value={'item_list': [item]}), \
                patch.object(ShopeeAPIClient, 'get_model_list', return_value=models), \
                patch.object(ShopeeAPIClient, 'get_image_data', return_value=False):
            self.integration._shopee_import_products_item_job(VARIANT_ITEM_ID)

    def test_variant_page_maps_remaining_models_when_one_sku_is_already_mapped(self):
        simple = self._create(SIMPLE_ITEM).product_variant_id
        self._import_variant_page_with_shared_simple_sku(simple)
        template = self.env['product.template']._omni_from_external(self.integration, '3001')
        self.assertTrue(template.attribute_line_ids)
        for code, sku in (('3001-9002', 'FIXTURE-VOLUME-MEDIUM'), ('3001-9003', 'FIXTURE-VOLUME-LARGE')):
            product = self.env['product.product']._omni_from_external(self.integration, code)
            self.assertEqual(product.product_tmpl_id, template)
            self.assertEqual(product.default_code, sku)

    def test_variant_page_preserves_mapped_simple_product_without_duplicate_sku(self):
        old_template = self._create(SIMPLE_ITEM)
        old_product = old_template.product_variant_id
        sku = old_product.default_code
        self._import_variant_page_with_shared_simple_sku(old_product)
        self._import_variant_page_with_shared_simple_sku(old_product)
        products = self.env['product.product']
        self.assertEqual(products._omni_from_external(self.integration, '5001-0'), old_product)
        self.assertEqual(products._omni_from_external(self.integration, '3001-9001'), old_product)
        self.assertTrue(old_product.active)
        self.assertTrue(old_template.active)
        self.assertFalse(old_template.attribute_line_ids)
        self.assertEqual(products.with_context(active_test=False).search([('default_code', '=', sku)]), old_product)

    def test_shared_two_tier_combination_leaves_no_local_product(self):
        other_store = self.integration.copy({'name': 'Other fixture shop', 'shopee_shop_id': '234567'})
        product = self.env['product.product'].create({'name': 'Shared helmet', 'default_code': 'HELMET-RED-L'})
        product._omni_create_mapping(other_store, code='FIXTURE-SIMPLE-0', reference=product.default_code)
        models = {**VARIANT_MODELS, 'model': [
            VARIANT_MODELS['model'][0],
            dict(VARIANT_MODELS['model'][1], model_sku='HELMET-BLACK-L', tier_index=[1, 0]),
            dict(VARIANT_MODELS['model'][0], model_id=9003, model_sku='HELMET-RED-XL', tier_index=[0, 1]),
        ]}
        template = self._create(VARIANT_ITEM, models)
        self.assertEqual(set(template.product_variant_ids.mapped('default_code')), {'HELMET-BLACK-L', 'HELMET-RED-XL'})
        self.assertEqual(self.env['product.product']._omni_from_external(self.integration, '3001-9001'), product)
        self.assertTrue(product.active)
        self.assertFalse(product.product_tmpl_id.attribute_line_ids)

    def test_simple_listing_reuses_variant_from_existing_multi_variant_listing(self):
        template = self._create(VARIANT_ITEM, VARIANT_MODELS)
        products = self.env['product.product']
        variant = products._omni_from_external(self.integration, '3001-9002')
        simple = {**SIMPLE_ITEM, 'item_sku': variant.default_code}
        self.assertEqual(self._create(simple), template)
        self.assertEqual(products._omni_from_external(self.integration, '5001-0'), variant)
        self.assertEqual(products._omni_from_external(self.integration, '3001-9002'), variant)
        self.assertEqual(len(template.attribute_line_ids), 2)

    def test_reimport_does_not_duplicate(self):
        first = self._create(VARIANT_ITEM, VARIANT_MODELS)
        second = self._create(VARIANT_ITEM, VARIANT_MODELS)
        self.assertEqual(first, second)
        self.assertEqual(len(first.product_variant_ids), 2)
        self.assertEqual(len(first.attribute_line_ids), 2)

    def test_model_without_sku_fails_cleanly(self):
        models = {**VARIANT_MODELS, 'model': [dict(VARIANT_MODELS['model'][0], model_sku='')]}
        with self.assertRaisesRegex(ValidationError, 'missing the external reference'):
            self._create(VARIANT_ITEM, models)
        self.assertFalse(
            self.env['product.product']._omni_from_external(self.integration, '3001-9001', raise_error=False)
        )

    def test_existing_category_kept_on_update(self):
        template = self._create(SIMPLE_ITEM)
        other = self.env['product.category'].create({'name': 'Manual'})
        template.categ_id = other
        self._create(SIMPLE_ITEM)
        self.assertEqual(template.categ_id, other)

    def test_existing_product_matched_sku_keeps_is_storable(self):
        """Spec 4.2.11: Existing product matched by SKU keeps its own is_storable flag."""
        existing = self.env['product.product'].create({
            'name': 'Existing Non-Storable',
            'default_code': 'KD-01',
            'is_storable': False,
        })
        self.assertFalse(existing.is_storable)
        template = self._create(SIMPLE_ITEM)
        self.assertEqual(template, existing.product_tmpl_id)
        self.assertFalse(existing.is_storable)

    def test_variant_multiple_attributes_lst_price(self):
        """Spec 4.2.11: Variants with 2+ attributes have lst_price correctly reflecting model price."""
        template = self._create(VARIANT_ITEM, VARIANT_MODELS)
        red_l = self.env['product.product']._omni_from_external(self.integration, '3001-9001')
        black_xl = self.env['product.product']._omni_from_external(self.integration, '3001-9002')
        self.assertEqual(template.list_price, 320000.0)
        self.assertEqual(red_l.omni_variant_extra_price, 0.0)
        self.assertEqual(red_l.lst_price, 320000.0)
        self.assertEqual(black_xl.omni_variant_extra_price, 30000.0)
        self.assertEqual(black_xl.lst_price, 350000.0)


class TestShopeeOrderLineAutoCreate(TransactionCase):

    def setUp(self):
        super().setUp()
        self.fallback = self.env['product.product'].create({'name': 'Fallback', 'default_code': 'FB'})
        self.integration = self.env['omni.store'].create({
            'name': 'OrderAuto',
            'channel': 'shopee',
            'state': 'active',
            'shopee_shop_id': '123456',
            'fallback_product_id': self.fallback.id,
            'auto_create_products': True,
        })

    def _line(self, code, sku, item, models=None, base_info=None):
        with patch.object(ShopeeAPIClient, 'get_item_base_info',
                          return_value=base_info or {'item_list': [item], 'failure_list': []}), \
                patch.object(ShopeeAPIClient, 'get_model_list', return_value=models or {}), \
                patch.object(ShopeeAPIClient, 'get_image_data', return_value=False):
            return self.integration._try_get_odoo_product({'product_id': code, 'reference': sku, 'name': 'x'})

    def test_unknown_variant_is_created_not_fallback(self):
        product = self._line('3001-9002', 'HELMET-BLACK-XL', VARIANT_ITEM, VARIANT_MODELS)
        self.assertNotEqual(product, self.fallback)
        self.assertEqual(product.default_code, 'HELMET-BLACK-XL')

    def test_unknown_simple_item_is_created_by_sync_user(self):
        sync_user = self.env.ref('omni_core.user_omni_sync')
        self.integration = self.integration.with_user(sync_user)
        self.assertFalse(self.integration.env.su)
        with self.assertLogs('odoo.addons.omni_shopee.models.omni_store_product', level='INFO') as logs:
            product = self._line('5001-0', 'KD-01', SIMPLE_ITEM)
        self.assertEqual(product.default_code, 'KD-01')
        self.assertEqual(product.company_id, self.integration.company_id)
        self.assertEqual(product.product_tmpl_id.create_uid, sync_user)
        self.assertFalse(product.env.su)
        self.assertIn(
            f'Shopee sync user {sync_user.id} created product template {product.product_tmpl_id.id} '
            f'with elevated permissions for store {self.integration.id}, company {self.integration.company_id.id}',
            '\n'.join(logs.output),
        )

    def test_unknown_variant_item_is_created_by_sync_user_with_images(self):
        sync_user = self.env.ref('omni_core.user_omni_sync')
        store = self.integration.with_user(sync_user)
        self.assertFalse(store.env.su)
        with patch.object(ShopeeAPIClient, 'get_item_base_info',
                          return_value={'item_list': [VARIANT_ITEM], 'failure_list': []}), \
                patch.object(ShopeeAPIClient, 'get_model_list', return_value=VARIANT_MODELS), \
                patch.object(ShopeeAPIClient, 'get_image_data', return_value=TINY_PNG_B64):
            product = store._try_get_odoo_product({
                'product_id': '3001-9002',
                'reference': 'HELMET-BLACK-XL',
                'name': 'x',
            })
        template = product.product_tmpl_id
        red_l = self.env['product.product']._omni_from_external(store, '3001-9001')
        self.assertEqual(product.default_code, 'HELMET-BLACK-XL')
        self.assertEqual(template.company_id, store.company_id)
        self.assertEqual(template.create_uid, sync_user)
        self.assertFalse(product.env.su)
        self.assertTrue(template.image_1920)
        self.assertTrue(red_l.image_variant_1920)
        self.assertTrue(product.image_variant_1920)

    def test_sync_user_cannot_auto_create_when_disabled(self):
        self.integration.auto_create_products = False
        store = self.integration.with_user(self.env.ref('omni_core.user_omni_sync'))
        with self.assertRaises(AccessError):
            store._shopee_create_import_template({'name': 'Disabled Catalog Item'}, 'DISABLED')

    def test_sync_user_cannot_auto_create_in_unassigned_company(self):
        company = self.env['res.company'].create({'name': 'Unassigned Catalog Company'})
        store = self.env['omni.store'].with_company(company).create({
            'name': 'Unassigned Store',
            'channel': 'shopee',
            'company_id': company.id,
            'auto_create_products': True,
        }).with_context(allowed_company_ids=[self.integration.company_id.id])
        with self.assertRaises(AccessError):
            store.with_user(self.env.ref('omni_core.user_omni_sync'))._shopee_create_import_template(
                {'name': 'Unassigned Catalog Item'}, 'UNASSIGNED',
            )

    def test_unknown_simple_item_is_created(self):
        product = self._line('5001-0', 'KD-01', SIMPLE_ITEM)
        self.assertNotEqual(product, self.fallback)
        self.assertEqual(product.default_code, 'KD-01')

    def test_item_gone_on_shopee_raises_not_found(self):
        with self.assertLogs('odoo.addons.omni_shopee.models.omni_store_product', level='WARNING'):
            with self.assertRaises(OmniProductNotFound):
                self._line('404-0', 'GONE', SIMPLE_ITEM, base_info={
                    'item_list': [], 'failure_list': [{'item_id': 404, 'failed_reason': 'item_deleted'}]})

    def test_flag_off_keeps_sku_then_raises_not_found(self):
        self.integration.auto_create_products = False
        existing = self.env['product.product'].create({'name': 'Kem co san', 'default_code': 'KD-01'})
        self.assertEqual(self._line('5001-0', 'KD-01', SIMPLE_ITEM), existing)
        with self.assertRaisesRegex(OmniProductNotFound, 'NO-MATCH'):
            self._line('5002-0', 'NO-MATCH', SIMPLE_ITEM)

    def test_blank_model_sku_raises_not_found_instead_of_failing_order(self):
        models = {**VARIANT_MODELS, 'model': [dict(VARIANT_MODELS['model'][0], model_sku='')]}
        with self.assertLogs('odoo.addons.omni_shopee.models.omni_store_product', level='WARNING'):
            with self.assertRaisesRegex(OmniProductNotFound, 'missing the external reference'):
                self._line('3001-9001', '', VARIANT_ITEM, models)

    def test_duplicate_sku_across_listings_raises_readable_reason(self):
        parent_map = self.env['omni.external.mapping'].create({
            'store_id': self.integration.id,
            'res_model': 'product.template',
            'res_id': 1,
            'code': '7777',
            'name': 'Other listing',
        })
        self.env['omni.external.mapping'].create({
            'store_id': self.integration.id,
            'res_model': 'product.product',
            'res_id': 2,
            'code': '7777-1',
            'name': 'Other model',
            'reference': 'HELMET-BLACK-XL',
            'parent_id': parent_map.id,
        })
        with self.assertLogs('odoo.addons.omni_shopee.models.omni_store_product', level='WARNING'):
            with self.assertRaises(OmniProductNotFound) as cm:
                self._line('3001-9001', 'HELMET-RED-L', VARIANT_ITEM, VARIANT_MODELS)
        message = str(cm.exception)
        self.assertIn('HELMET-BLACK-XL', message)
        self.assertIn('another Shopee listing', message)
        self.assertNotIn('\n', message)
        mapping_model = self.env['omni.external.mapping']
        self.assertFalse(mapping_model.search([('store_id', '=', self.integration.id), ('code', '=like', '3001-%')]))
        self.assertFalse(mapping_model.search([('store_id', '=', self.integration.id), ('code', '=', '3001')]))

    def test_ambiguous_sku_shared_by_two_products_creates_no_mapping(self):
        """When two active products share a SKU, core resolver finds no unique product and creates no mapping."""
        self.integration.auto_create_products = False
        self.env['product.product'].create({'name': 'Helmet A', 'default_code': 'SHARED-SKU'})
        self.env['product.product'].create({'name': 'Helmet B', 'default_code': 'SHARED-SKU'})

        self.assertIsNone(self.integration._omni_find_product('9999-1', 'SHARED-SKU'))

        line_prod = self.integration._omni_get_line_product({
            'product_code': '9999-1',
            'sku': 'SHARED-SKU',
            'name': 'Shared Product',
        })
        self.assertEqual(line_prod, self.fallback)
        self.assertFalse(self.env['omni.external.mapping'].search([
            ('store_id', '=', self.integration.id),
            ('code', '=', '9999-1'),
        ]))


class TestShopeeOrderLineFallbackNote(TransactionCase):

    def setUp(self):
        super().setUp()
        self.fallback = self.env['product.product'].create({'name': 'Fallback', 'default_code': 'FB'})
        self.integration = self.env['omni.store'].create({
            'name': 'OrderNote',
            'channel': 'shopee',
            'state': 'active',
            'shopee_shop_id': '123456',
            'fallback_product_id': self.fallback.id,
            'auto_create_products': True,
        })
        partner = self.env['res.partner'].create({'name': 'Shopee Buyer'})
        self.order = self.env['sale.order'].create({
            'partner_id': partner.id,
            'omni_store_id': self.integration.id,
        })

    def _line_data(self, line_id, code, sku):
        return {
            'id': line_id, 'product_code': code, 'sku': sku, 'reference': sku, 'product_id': code,
            'name': 'Mu Bao Hiem', 'taxes': [], 'price_unit': 10.0, 'qty': 1,
        }

    def test_fallback_line_keeps_sku_name_and_chatter_note(self):
        models = {**VARIANT_MODELS, 'model': [dict(VARIANT_MODELS['model'][0], model_sku='')]}
        data = self._line_data('L1', '3001-9001', 'SKU-X')
        with patch.object(ShopeeAPIClient, 'get_item_base_info',
                          return_value={'item_list': [VARIANT_ITEM], 'failure_list': []}), \
                patch.object(ShopeeAPIClient, 'get_model_list', return_value=models), \
                patch.object(ShopeeAPIClient, 'get_image_data', return_value=False):
            with self.assertLogs('odoo.addons.omni_shopee.models.omni_store_product', level='WARNING'):
                vals = self.integration._omni_prepare_order_line_vals(data, {})
                # the same item showing up again must not duplicate the warning
                self.integration._omni_prepare_order_line_vals(data, {})
        self.assertEqual(vals['product_id'], self.fallback.id)
        self.assertIn('[SKU-X] Mu Bao Hiem', vals['name'])

        before = len(self.order.message_ids)
        self.integration._omni_post_create_order(self.order, {})
        notes = self.order.message_ids[:len(self.order.message_ids) - before]
        self.assertEqual(len(notes), 1)
        body = notes.body
        for text in ('SKU-X', 'Mu Bao Hiem', '3001-9001', 'missing the external reference', 'fallback'):
            self.assertIn(text, body)
        self.assertEqual(body.count('<li>'), 1)

    def test_no_note_when_every_product_is_found(self):
        existing = self.env['product.product'].create({'name': 'Known', 'default_code': 'KNOWN'})
        vals = self.integration._omni_prepare_order_line_vals(self._line_data('L2', '1-1', 'KNOWN'), {})
        self.assertEqual(vals['product_id'], existing.id)
        before = len(self.order.message_ids)
        self.integration._omni_post_create_order(self.order, {})
        self.assertEqual(len(self.order.message_ids), before)


UNIQ_CODE_MESSAGE = (
    'Duplicate value detected during import of External Product Template.\n\n'
    'Technical details: duplicate key value violates unique constraint '
    '"omni_external_mapping_code_uniq"\n'
    'DETAIL:  Key (store_id, res_model, code)=(1, product.template, 3001) already exists.\n'
)


class TestShopeeProductCreateConcurrency(TransactionCase):

    def setUp(self):
        super().setUp()
        self.fallback = self.env['product.product'].create({'name': 'Fallback', 'default_code': 'FB'})
        self.integration = self.env['omni.store'].create({
            'name': 'OrderRace',
            'channel': 'shopee',
            'state': 'active',
            'shopee_shop_id': '123456',
            'fallback_product_id': self.fallback.id,
            'auto_create_products': True,
        })

    def _line(self, integration, code='3001-9001', sku='HELMET-RED-L'):
        with patch.object(ShopeeAPIClient, 'get_item_base_info',
                          return_value={'item_list': [VARIANT_ITEM], 'failure_list': []}), \
                patch.object(ShopeeAPIClient, 'get_model_list', return_value=VARIANT_MODELS), \
                patch.object(ShopeeAPIClient, 'get_image_data', return_value=False):
            return integration._try_get_odoo_product({'product_id': code, 'reference': sku, 'name': 'x'})

    def _assert_nothing_created(self):
        self.assertFalse(self.env['omni.external.mapping'].search([
            ('store_id', '=', self.integration.id), ('code', '=', '3001')]))
        self.assertFalse(self.env['product.product'].search([('default_code', '=', 'HELMET-RED-L')]))

    def _other_transaction(self):
        return db_connect(self.env.cr.dbname).cursor()

    def test_concurrent_create_only_matches_our_mapping_constraint(self):
        self.assertTrue(self.integration._shopee_is_concurrent_create_error(
            UserError('duplicate key violates omni_external_mapping_code_uniq')))
        self.assertFalse(self.integration._shopee_is_concurrent_create_error(
            UserError('duplicate key violates integration_product_external_uniq_code')))

    def test_item_being_created_by_another_job_retries(self):
        other = self._other_transaction()
        try:
            other.execute('SELECT pg_advisory_xact_lock(%s, hashtext(%s))',
                          self.integration._shopee_product_create_lock_key('3001'))
            job_rec = self.integration.with_delay(
                channel="root.shopee", identity_key="race-advisory-page"
            )._shopee_import_products_item_job(VARIANT_ITEM_ID)
            job = Job.load(self.env, job_rec.uuid)
            with self.assertRaises(RetryableJobError):
                job.perform()
            with self.assertLogs('odoo.addons.omni_shopee.models.omni_store_product', level='WARNING') as cm:
                with self.assertRaises(UserError):
                    self._line(self.integration)
            self.assertTrue(any('cannot create product 3001-9001, using the fallback' in log for log in cm.output))
        finally:
            other.rollback()
            other.close()
        self._assert_nothing_created()

    def test_lock_released_creates_the_product(self):
        other = self._other_transaction()
        try:
            other.execute('SELECT pg_advisory_xact_lock(%s, hashtext(%s))',
                          self.integration._shopee_product_create_lock_key('3001'))
        finally:
            other.rollback()
            other.close()
        product = self._line(self.integration)
        self.assertEqual(product.default_code, 'HELMET-RED-L')

    def test_external_updated_by_a_committed_job_retries(self):
        self.env['omni.external.mapping'].create({
            'store_id': self.integration.id,
            'res_model': 'product.template',
            'res_id': 1,
            'code': '3001',
            'name': 'Helmet',
        })
        cursor_cls = type(self.env.cr)
        original_execute = cursor_cls.execute

        def execute(cr, query, *args, **kwargs):
            if 'FOR UPDATE NOWAIT' in str(query):
                raise psycopg2.errors.SerializationFailure('could not serialize access due to concurrent update')
            return original_execute(cr, query, *args, **kwargs)

        with patch.object(cursor_cls, 'execute', autospec=True, side_effect=execute):
            job_rec = self.integration.with_delay(
                channel="root.shopee", identity_key="serial-fail-page"
            )._shopee_import_products_item_job(VARIANT_ITEM_ID)
            job = Job.load(self.env, job_rec.uuid)
            with self.assertRaises(RetryableJobError):
                job.perform()
            with self.assertLogs('odoo.addons.omni_shopee.models.omni_store_product', level='WARNING') as cm:
                with self.assertRaises(UserError):
                    self._line(self.integration)
            self.assertTrue(any('cannot create product 3001-9001, using the fallback' in log for log in cm.output))
        self.assertFalse(self.env['product.product'].search([('default_code', '=', 'HELMET-RED-L')]))

    def test_catalog_page_job_locked_row_retries_with_fresh_channel_data(self):
        """Real row lock from a second session on catalog page path; commits mapping and retries in fresh cursor."""
        init_cr = self.env.registry.cursor()
        created_store_id = None
        created_mapping_id = None
        created_tmpl_id = None
        try:
            init_env = api.Environment(init_cr, self.env.uid, self.env.context)
            store = create_store_without_default_products(init_env, {
                'name': 'Locked Row Store',
                'channel': 'shopee',
                'state': 'active',
                'shopee_shop_id': '888888',
                'auto_create_products': True,
            })
            created_store_id = store.id
            tmpl = init_env['product.template'].create({
                'name': 'Shopee Helmet V1',
                'list_price': 100000.0,
            })
            created_tmpl_id = tmpl.id
            mapping = init_env['omni.external.mapping'].create({
                'store_id': store.id,
                'res_model': 'product.template',
                'res_id': tmpl.id,
                'code': '3001',
            })
            created_mapping_id = mapping.id
            job_rec = store.with_delay(
                channel="root.shopee", identity_key="lock-test-page"
            )._shopee_import_products_item_job(VARIANT_ITEM_ID)
            job_uuid = job_rec.uuid if hasattr(job_rec, 'uuid') else str(job_rec)
            init_cr.commit()
        finally:
            init_cr.close()

        def cleanup_committed():
            cleanup_cr = self.env.registry.cursor()
            try:
                cleanup_env = api.Environment(cleanup_cr, self.env.uid, self.env.context)
                if created_store_id:
                    cleanup_env['queue.job'].search([('identity_key', '=', 'lock-test-page')]).unlink()
                    cleanup_env['omni.external.mapping'].search([('store_id', '=', created_store_id)]).unlink()
                    store_rec = cleanup_env['omni.store'].browse(created_store_id)
                    if store_rec.exists():
                        store_rec.unlink()
                if created_tmpl_id:
                    tmpl_rec = cleanup_env['product.template'].browse(created_tmpl_id)
                    if tmpl_rec.exists():
                        tmpl_rec.unlink()
                cleanup_cr.commit()
            finally:
                cleanup_cr.close()

        self.addCleanup(cleanup_committed)

        # Hold row lock in other session
        other = self._other_transaction()
        try:
            other.execute('SELECT id, store_id, code FROM omni_external_mapping WHERE id = %s FOR UPDATE',
                          (created_mapping_id,))
            row = other.fetchone()
            self.assertTrue(row, 'Committed external mapping must exist')

            job_cr = self.env.registry.cursor()
            try:
                job_env = api.Environment(job_cr, self.env.uid, self.env.context)
                job = Job.load(job_env, job_uuid)
                v1_item = dict(SIMPLE_ITEM, item_id=3001, item_name='Shopee Helmet V1')
                with patch.object(ShopeeAPIClient, 'get_item_base_info',
                                  return_value={'item_list': [v1_item], 'failure_list': []}), \
                        patch.object(ShopeeAPIClient, 'get_model_list', return_value={}), \
                        patch.object(ShopeeAPIClient, 'get_image_data', return_value=False):
                    with self.assertRaises(RetryableJobError):
                        job.perform()
            finally:
                job_cr.close()
        finally:
            other.rollback()
            other.close()

        # Retry with updated channel response in fresh transaction
        v2_item = dict(
            SIMPLE_ITEM,
            item_id=3001,
            item_name='Shopee Helmet V2 Updated',
            price_info=[{'original_price': 500000.0}],
        )
        retry_cr = self.env.registry.cursor()
        try:
            retry_env = api.Environment(retry_cr, self.env.uid, self.env.context)
            retry_job = Job.load(retry_env, job_uuid)
            with patch.object(ShopeeAPIClient, 'get_item_base_info',
                              return_value={'item_list': [v2_item], 'failure_list': []}), \
                    patch.object(ShopeeAPIClient, 'get_model_list', return_value={}), \
                    patch.object(ShopeeAPIClient, 'get_image_data', return_value=False):
                retry_job.perform()
            retry_cr.commit()

            mapping = retry_env['omni.external.mapping'].browse(created_mapping_id)
            tmpl = retry_env['product.template'].browse(mapping.res_id)
            self.assertEqual(tmpl.name, 'Shopee Helmet V2 Updated')
            self.assertEqual(tmpl.list_price, 500000.0)

            mappings = retry_env['omni.external.mapping'].search([
                ('store_id', '=', created_store_id),
                ('code', '=', '3001'),
            ])
            self.assertEqual(len(mappings), 1)
        finally:
            retry_cr.close()

    def test_order_creation_hook_locked_row_retries_with_fresh_channel_data(self):
        """Real row lock from a second session on order creation hook;
        commits input record and retries in fresh cursor.
        """
        init_cr = self.env.registry.cursor()
        created_store_id = None
        created_mapping_id = None
        created_input_id = None
        created_ship_id = None
        created_diff_id = None
        try:
            init_env = api.Environment(init_cr, self.env.uid, self.env.context)
            shipping_prod = init_env['product.product'].create({'name': 'Shipping', 'default_code': 'SHIP'})
            created_ship_id = shipping_prod.id
            diff_prod = init_env['product.product'].create({'name': 'Diff', 'default_code': 'DIFF'})
            created_diff_id = diff_prod.id
            store = create_store_without_default_products(init_env, {
                'name': 'Locked Hook Store',
                'channel': 'shopee',
                'state': 'active',
                'shopee_shop_id': '777777',
                'auto_create_products': True,
                'shipping_product_id': shipping_prod.id,
                'fallback_product_id': diff_prod.id,
                'positive_price_difference_product_id': diff_prod.id,
                'negative_price_difference_product_id': diff_prod.id,
            })
            created_store_id = store.id
            tmpl = init_env['product.template'].create({
                'name': 'Initial Helmet Template',
                'list_price': 200000.0,
            })
            created_tmpl_id = tmpl.id
            mapping = init_env['omni.external.mapping'].create({
                'store_id': store.id,
                'res_model': 'product.template',
                'res_id': tmpl.id,
                'code': '3001',
            })
            created_mapping_id = mapping.id
            contract = {
                'order_sn': 'ORDER_LOCK_TEST_SN',
                'order_status': 'READY_TO_SHIP',
                'currency': store.company_id.currency_id.name,
                'buyer_username': 'Buyer One',
                'payment_method': 'Shopee',
                'item_list': [{
                    'item_id': 3001,
                    'model_id': 0,
                    'item_name': 'Shopee Helmet',
                    'item_sku': 'HELMET-NEW-3001',
                    'model_quantity_purchased': 1,
                    'model_original_price': 200000.0,
                    'model_discounted_price': 200000.0,
                }],
                'total_amount': 200000.0,
            }
            input_rec = init_env['omni.input.record'].create({
                'store_id': store.id,
                'name': 'ORDER_LOCK_TEST_SN',
                'raw_data': contract,
                'update_required': False,
            })
            created_input_id = input_rec.id
            job_rec = input_rec.process()
            job_uuid = job_rec.uuid if hasattr(job_rec, 'uuid') else str(job_rec)
            init_cr.commit()
        finally:
            init_cr.close()

        def cleanup_committed_hook():
            cleanup_cr = self.env.registry.cursor()
            try:
                cleanup_env = api.Environment(cleanup_cr, self.env.uid, self.env.context)
                if created_input_id:
                    rec = cleanup_env['omni.input.record'].browse(created_input_id)
                    if rec.exists():
                        if rec.order_id:
                            rec.order_id.unlink()
                        rec.unlink()
                if created_store_id:
                    cleanup_env['queue.job'].search([
                        ('identity_key', '=', f'omni-create-order-{created_input_id}')
                    ]).unlink()
                    cleanup_env['omni.external.mapping'].search([('store_id', '=', created_store_id)]).unlink()
                    store_rec = cleanup_env['omni.store'].browse(created_store_id)
                    if store_rec.exists():
                        store_rec.unlink()
                if created_tmpl_id:
                    tmpl_rec = cleanup_env['product.template'].browse(created_tmpl_id)
                    if tmpl_rec.exists():
                        tmpl_rec.unlink()
                if created_ship_id:
                    cleanup_env['delivery.carrier'].search([('product_id', '=', created_ship_id)]).unlink()
                    ship_rec = cleanup_env['product.product'].browse(created_ship_id)
                    if ship_rec.exists():
                        ship_rec.unlink()
                if created_diff_id:
                    diff_rec = cleanup_env['product.product'].browse(created_diff_id)
                    if diff_rec.exists():
                        diff_rec.unlink()
                cleanup_cr.commit()
            finally:
                cleanup_cr.close()

        self.addCleanup(cleanup_committed_hook)

        other = self._other_transaction()
        try:
            other.execute('SELECT id, store_id, code FROM omni_external_mapping WHERE id = %s FOR UPDATE',
                          (created_mapping_id,))
            row = other.fetchone()
            self.assertTrue(row)

            job_cr = self.env.registry.cursor()
            try:
                job_env = api.Environment(job_cr, self.env.uid, self.env.context)
                job = Job.load(job_env, job_uuid)
                v1_item = dict(SIMPLE_ITEM, item_id=3001, item_name='Shopee Helmet V1', item_sku='HELMET-NEW-3001')
                with patch.object(ShopeeAPIClient, 'get_item_base_info',
                                  return_value={'item_list': [v1_item], 'failure_list': []}), \
                        patch.object(ShopeeAPIClient, 'get_model_list', return_value={}), \
                        patch.object(ShopeeAPIClient, 'get_image_data', return_value=False):
                    with self.assertRaises(RetryableJobError):
                        job.perform()
            finally:
                job_cr.close()
        finally:
            other.rollback()
            other.close()

        # Retry with updated channel response in fresh transaction
        v2_item = dict(
            SIMPLE_ITEM,
            item_id=3001,
            item_name='Shopee Helmet Hook Updated',
            item_sku='HELMET-NEW-3001',
            price_info=[{'original_price': 200000.0}],
        )
        retry_cr = self.env.registry.cursor()
        try:
            retry_env = api.Environment(retry_cr, self.env.uid, self.env.context)
            retry_job = Job.load(retry_env, job_uuid)
            with patch.object(ShopeeAPIClient, 'get_item_base_info',
                              return_value={'item_list': [v2_item], 'failure_list': []}), \
                    patch.object(ShopeeAPIClient, 'get_model_list', return_value={}), \
                    patch.object(ShopeeAPIClient, 'get_image_data', return_value=False):
                retry_job.perform()
            retry_cr.commit()

            input_rec_retry = retry_env['omni.input.record'].browse(created_input_id)
            self.assertTrue(input_rec_retry.order_id, 'Sale order must be created after retry')

            mappings = retry_env['omni.external.mapping'].search([
                ('store_id', '=', created_store_id),
                ('code', '=', '3001-0'),
            ])
            self.assertEqual(len(mappings), 1)

            prod = input_rec_retry.order_id.order_line.mapped('product_id').filtered(lambda p: p.id == mappings.res_id)
            self.assertTrue(prod)
            self.assertEqual(prod.default_code, 'HELMET-NEW-3001')
            self.assertEqual(prod.name, 'Shopee Helmet Hook Updated')
            self.assertEqual(prod.list_price, 200000.0)
        finally:
            retry_cr.close()

    def test_existing_template_fetches_and_maps_newly_requested_model(self):
        """When template and model 9001 are mapped, requesting 9002 fetches channel and returns 9002 variant."""
        with patch.object(ShopeeAPIClient, 'get_item_base_info',
                          return_value={'item_list': [VARIANT_ITEM], 'failure_list': []}), \
                patch.object(ShopeeAPIClient, 'get_model_list', return_value=VARIANT_MODELS), \
                patch.object(ShopeeAPIClient, 'get_image_data', return_value=False):
            self.integration._import_external_product(['3001'], raise_error=True)

        # Unlink 9002 mapping to simulate 9001 mapped but 9002 unmapped
        map_9002 = self.env['omni.external.mapping'].search([
            ('store_id', '=', self.integration.id),
            ('code', '=', '3001-9002'),
        ])
        self.assertTrue(map_9002)
        map_9002.unlink()

        map_9001 = self.env['omni.external.mapping'].search([
            ('store_id', '=', self.integration.id),
            ('code', '=', '3001-9001'),
        ])
        self.assertTrue(map_9001)

        line_data = {
            'product_code': '3001-9002',
            'reference': 'HELMET-BLACK-XL',
            'name': 'Shopee Helmet Black XL',
        }
        with patch.object(ShopeeAPIClient, 'get_item_base_info',
                          return_value={'item_list': [VARIANT_ITEM], 'failure_list': []}) as mock_base, \
                patch.object(ShopeeAPIClient, 'get_model_list', return_value=VARIANT_MODELS) as mock_models, \
                patch.object(ShopeeAPIClient, 'get_image_data', return_value=False):
            product = self.integration._omni_create_product(line_data)

        mock_base.assert_called_once_with(['3001'])
        mock_models.assert_called_once_with('3001')

        self.assertTrue(product)
        self.assertEqual(product.default_code, 'HELMET-BLACK-XL')
        self.assertNotEqual(product.id, map_9001.res_id)

        new_map_9002 = self.env['omni.external.mapping'].search([
            ('store_id', '=', self.integration.id),
            ('code', '=', '3001-9002'),
        ])
        self.assertTrue(new_map_9002)
        self.assertEqual(new_map_9002.res_id, product.id)

    def test_page_import_two_listings_share_one_physical_product(self):
        """TC-106-02: two catalog listings reuse the same Odoo variant and template."""
        attribute = self.env["product.attribute"].create({"name": "Fixture colour"})
        values = self.env["product.attribute.value"].create([
            {"name": "Blue", "attribute_id": attribute.id},
            {"name": "Red", "attribute_id": attribute.id},
        ])
        template = self.env["product.template"].create({
            "name": "Shared listing template",
            "attribute_line_ids": [fields.Command.create({
                "attribute_id": attribute.id, "value_ids": [fields.Command.set(values.ids)],
            })],
        })
        product = (template.product_variant_ids - template.product_variant_id).ensure_one()
        product.default_code = "42551"
        with patch.object(ShopeeAPIClient, "get_product_for_import", return_value=(
            {"name": "Fixture listing", "sku": "42551"}, [], [], [],
        )):
            self.integration._shopee_import_products_item_job("101")
            self.integration._shopee_import_products_item_job("102")
            self.integration._shopee_import_products_item_job("102")

        mapping_model = self.env["omni.external.mapping"]
        for listing in ("101", "102"):
            parent = mapping_model.search([
                ("store_id", "=", self.integration.id), ("res_model", "=", "product.template"),
                ("code", "=", listing),
            ])
            variant = mapping_model.search([
                ("store_id", "=", self.integration.id), ("res_model", "=", "product.product"),
                ("code", "=", f"{listing}-0"),
            ])
            self.assertEqual(parent.res_id, product.product_tmpl_id.id)
            self.assertEqual(variant.res_id, product.id)
            self.assertEqual(variant.reference, "42551")
            self.assertEqual(variant.parent_id, parent)
        self.assertFalse(template.product_variant_id.default_code)

    def test_page_job_get_product_for_import_retryable_propagates(self):
        """When get_product_for_import raises RetryableJobError inside an item job, retry metadata is preserved."""
        with patch.object(ShopeeAPIClient, 'get_product_for_import',
                          side_effect=RetryableJobError('Shopee rate limit exceeded', seconds=150)):
            job_record = self.integration.with_delay(
                channel="root.shopee", identity_key="test-import-retry-page"
            )._shopee_import_products_item_job(SIMPLE_ITEM_ID)
            job = Job.load(self.env, job_record.uuid)
            with self.assertRaises(RetryableJobError) as ctx:
                job.perform()
            self.assertEqual(ctx.exception.seconds, 150)
            self.assertIn('Shopee rate limit exceeded', str(ctx.exception))

    def test_real_page_job_image_timeout_never_leaks_token(self):
        """Verify fake token in image download timeout is not leaked into job exception text or logs."""
        fake_token = "SECRET_TOKEN_DO_NOT_LEAK_TIMEOUT_9988"
        timeout_err = requests.exceptions.Timeout(f"https://shopee.example.com/img?token={fake_token}")
        with patch.object(ShopeeAPIClient, 'get_item_base_info',
                          return_value={'item_list': [SIMPLE_ITEM], 'failure_list': []}), \
                patch.object(ShopeeAPIClient, 'get_model_list', return_value={}), \
                patch.object(socket, 'getaddrinfo', return_value=_PUBLIC_IMAGE_ADDRESS), \
                patch.object(requests.Session, 'get', side_effect=timeout_err):
            job_record = self.integration.with_delay(
                channel="root.shopee", identity_key="test-image-timeout-leak"
            )._shopee_import_products_item_job(SIMPLE_ITEM_ID)
            job = Job.load(self.env, job_record.uuid)
            with self.assertLogs('odoo.addons.omni_shopee', level='INFO') as cm:
                with self.assertRaises(RetryableJobError) as ctx:
                    job.perform()
            self.assertNotIn(fake_token, str(ctx.exception))
            full_log = "\n".join(cm.output)
            self.assertNotIn(fake_token, full_log)

    def test_real_page_job_image_connection_error_never_leaks_token(self):
        """Verify fake token in image download connection error is not leaked into job exception text or logs."""
        fake_token = "SECRET_TOKEN_DO_NOT_LEAK_CONN_7766"
        conn_err = requests.exceptions.ConnectionError(f"Failed to connect to url with token {fake_token}")
        with patch.object(ShopeeAPIClient, 'get_item_base_info',
                          return_value={'item_list': [SIMPLE_ITEM], 'failure_list': []}), \
                patch.object(ShopeeAPIClient, 'get_model_list', return_value={}), \
                patch.object(socket, 'getaddrinfo', return_value=_PUBLIC_IMAGE_ADDRESS), \
                patch.object(requests.Session, 'get', side_effect=conn_err):
            job_record = self.integration.with_delay(
                channel="root.shopee", identity_key="test-image-conn-leak"
            )._shopee_import_products_item_job(SIMPLE_ITEM_ID)
            job = Job.load(self.env, job_record.uuid)
            with self.assertLogs('odoo.addons.omni_shopee', level='INFO') as cm:
                with self.assertRaises(RetryableJobError) as ctx:
                    job.perform()
            self.assertNotIn(fake_token, str(ctx.exception))
            full_log = "\n".join(cm.output)
            self.assertNotIn(fake_token, full_log)

    def test_page_job_image_retryable_error_propagates(self):
        """When image download raises RetryableJobError inside an item job, the item job raises it."""
        with patch.object(ShopeeAPIClient, 'get_item_base_info',
                          return_value={'item_list': [SIMPLE_ITEM], 'failure_list': []}), \
                patch.object(ShopeeAPIClient, 'get_model_list', return_value={}), \
                patch.object(ShopeeAPIClient, 'get_image_data',
                             side_effect=RetryableJobError('Image download transient')):
            job_record = self.integration.with_delay(
                channel="root.shopee", identity_key="test-image-retry-page"
            )._shopee_import_products_item_job(SIMPLE_ITEM_ID)
            job = Job.load(self.env, job_record.uuid)
            with self.assertRaises(RetryableJobError):
                job.perform()

    def test_fake_secret_in_failure_reason_not_in_exception_or_logs(self):
        """Verify fake token in Shopee failure_list is never leaked into exception text or captured logs."""
        fake_token = "SECRET_TOKEN_DO_NOT_LEAK_998877"
        failure_item = {'item_id': 9999, 'failed_reason': f"Access refused with token {fake_token}"}
        with patch.object(ShopeeAPIClient, 'get_item_base_info',
                          return_value={'item_list': [], 'failure_list': [failure_item]}):
            with self.assertRaises(UserError) as ctx:
                self.integration._import_external_product(['9999'], raise_error=True)
            self.assertNotIn(fake_token, str(ctx.exception))

    def test_fake_secret_in_image_exception_not_logged(self):
        """Verify fake token in image download exception is not logged."""
        fake_token = "SECRET_IMAGE_TOKEN_112233"
        with patch.object(ShopeeAPIClient, 'get_item_base_info',
                          return_value={'item_list': [SIMPLE_ITEM], 'failure_list': []}), \
                patch.object(ShopeeAPIClient, 'get_model_list', return_value={}), \
                patch.object(ShopeeAPIClient, 'get_image_data',
                             side_effect=requests.exceptions.HTTPError(f"HTTP 404 Token: {fake_token}")):
            with self.assertLogs('odoo.addons.omni_shopee', level='INFO') as cm:
                self.integration._import_external_product(['5001'], raise_error=True)
            full_log = "\n".join(cm.output)
            self.assertNotIn(fake_token, full_log)

    def test_resolved_lines_take_no_lock(self):
        self.env['product.product'].create({'name': 'Known', 'default_code': 'HELMET-RED-L'})
        with patch.object(type(self.integration), '_shopee_lock_product_creation') as lock:
            product = self._line(self.integration)
        self.assertEqual(product.default_code, 'HELMET-RED-L')
        lock.assert_not_called()

    def test_duplicate_external_code_is_retried_in_job(self):
        unique_err = psycopg2.errors.UniqueViolation(
            "duplicate key value violates unique constraint omni_external_mapping_code_uniq"
        )
        with patch.object(ShopeeAPIClient, 'get_item_base_info',
                          return_value={'item_list': [dict(SIMPLE_ITEM, item_id=3001)], 'failure_list': []}), \
                patch.object(ShopeeAPIClient, 'get_model_list', return_value={}), \
                patch.object(ShopeeAPIClient, 'get_image_data', return_value=False), \
                patch.object(type(self.env['omni.external.mapping']), 'create', side_effect=unique_err) as mock_create:
            job_rec = self.integration.with_delay(
                channel="root.shopee", identity_key="uniq-test-page"
            )._shopee_import_products_item_job(VARIANT_ITEM_ID)
            job = Job.load(self.env, job_rec.uuid)
            with self.assertRaises(RetryableJobError):
                job.perform()
            mock_create.assert_called()

    def test_catalog_import_retries_only_the_listing_with_a_mapping_conflict(self):
        good_id, retry_id = '101', '102'
        mapping_model = self.env['omni.external.mapping']
        create_mapping = type(mapping_model).create

        def create_with_conflict(records, vals):
            if vals['code'] == f'{retry_id}-0':
                raise psycopg2.errors.UniqueViolation(UNIQ_CODE_MESSAGE)
            return create_mapping(records, vals)

        items = [
            dict(SIMPLE_ITEM, item_id=int(item_id), item_sku=f'FIXTURE-{item_id}', image={})
            for item_id in (good_id, retry_id)
        ]
        jobs = self.env['queue.job']
        identity = f'omni-shopee-import-products-{self.integration.id}'
        with patch.object(ShopeeAPIClient, 'get_product_template_ids', return_value=[good_id, retry_id]), \
                patch.object(ShopeeAPIClient, 'get_item_base_info', return_value={'item_list': items}), \
                patch.object(type(mapping_model), 'create', create_with_conflict):
            self.integration.action_shopee_import_products()
            parent = jobs.search([('identity_key', '=', identity)])
            Job.load(self.env, parent.uuid).perform()

            children = jobs.search([('identity_key', '=like', f'{identity}-%')])
            self.assertEqual(len(children), 2, 'Each listing must have its own queue job')
            good_job = children.filtered(lambda job: job.identity_key == f'{identity}-item-{good_id}')
            retry_job = children.filtered(lambda job: job.identity_key == f'{identity}-item-{retry_id}')
            with self.env.cr.savepoint():
                Job.load(self.env, good_job.uuid).perform()
            with self.assertRaises(RetryableJobError), self.env.cr.savepoint():
                Job.load(self.env, retry_job.uuid).perform()

        templates = self.env['product.template']
        products = self.env['product.product']
        self.assertTrue(templates._omni_from_external(self.integration, good_id))
        self.assertTrue(products._omni_from_external(self.integration, f'{good_id}-0'))
        self.assertFalse(templates._omni_from_external(self.integration, retry_id))
        self.assertFalse(products._omni_from_external(self.integration, f'{retry_id}-0'))

    @mute_logger('odoo.sql_db')
    def test_real_page_job_not_null_violation_propagates_unchanged(self):
        """Permanent NotNullViolation in an item job propagates unchanged, not converted to RetryableJobError."""
        orig_create = type(self.env['product.template']).create

        def failing_create(records, vals_list):
            self.env.cr.execute("INSERT INTO product_template (name) VALUES (NULL)")
            return orig_create(records, vals_list)

        with patch.object(ShopeeAPIClient, 'get_item_base_info',
                          return_value={'item_list': [dict(SIMPLE_ITEM, item_id=3002)], 'failure_list': []}), \
                patch.object(ShopeeAPIClient, 'get_model_list', return_value={}), \
                patch.object(ShopeeAPIClient, 'get_image_data', return_value=False), \
                patch.object(type(self.env['product.template']), 'create', failing_create):
            job_rec = self.integration.with_delay(
                channel="root.shopee", identity_key="not-null-test-page"
            )._shopee_import_products_item_job('3002')
            job = Job.load(self.env, job_rec.uuid)
            with self.assertRaises(psycopg2.errors.NotNullViolation):
                job.perform()

    def test_duplicate_external_reference_keeps_fallback(self):
        message = UNIQ_CODE_MESSAGE.replace('code_uniq', 'reference_uniq')
        with patch.object(type(self.integration), '_import_external_product',
                          side_effect=ValidationError(message)):
            with self.assertLogs('odoo.addons.omni_shopee.models.omni_store_product', level='WARNING'):
                with self.assertRaises(OmniProductNotFound):
                    self._line(self.integration)

    def test_parallel_mapping_of_an_existing_sku_is_retried(self):
        self.env['product.product'].create({'name': 'Existing', 'default_code': 'HELMET-RED-L'})
        error = psycopg2.errors.UniqueViolation(UNIQ_CODE_MESSAGE)
        with patch.object(ShopeeAPIClient, 'get_item_base_info',
                          return_value={'item_list': [dict(SIMPLE_ITEM, item_id=3001)], 'failure_list': []}), \
                patch.object(ShopeeAPIClient, 'get_model_list', return_value={}), \
                patch.object(ShopeeAPIClient, 'get_image_data', return_value=False), \
                patch.object(type(self.env['product.product']), '_omni_create_mapping', side_effect=error):
            job_rec = self.integration.with_delay(
                channel="root.shopee", identity_key="parallel-mapping-sku-retry"
            )._shopee_import_products_item_job(VARIANT_ITEM_ID)
            job = Job.load(self.env, job_rec.uuid)
            with self.assertRaises(RetryableJobError):
                job.perform()
            with self.assertRaises(UserError):
                self._line(self.integration)

    def test_queued_catalog_page_dispatches_listing_jobs(self):
        store = self.integration
        identity = f'omni-shopee-import-products-{store.id}'
        page = store.with_delay(
            channel="root.shopee", identity_key=f'{identity}-page-1',
        )._shopee_import_products_page_job(1, ['101', '102'])
        with patch.object(type(store), '_import_external_product') as import_product:
            Job.load(self.env, page.uuid).perform()
        import_product.assert_not_called()

        jobs = self.env['queue.job'].search([('identity_key', '=like', f'{identity}-item-%')])
        self.assertCountEqual(jobs.mapped('identity_key'), [f'{identity}-item-101', f'{identity}-item-102'])

    def test_action_import_products_double_click_single_job(self):
        """Verify clicking import products twice only enqueues a single job due to identity key."""
        self.integration.action_shopee_import_products()
        self.integration.action_shopee_import_products()
        jobs = self.env['queue.job'].search([
            ('identity_key', '=', f'omni-shopee-import-products-{self.integration.id}'),
        ])
        self.assertEqual(len(jobs), 1)

    def test_action_shopee_import_products_manager_only(self):
        """action_shopee_import_products requires manager rights; plain omni user gets AccessError."""
        omni_user = self.env['res.users'].create({
            'name': 'Plain Omni User',
            'login': 'plain_omni_user_product',
            'email': 'plain_omni@example.com',
            'company_id': self.integration.company_id.id,
            'company_ids': [(6, 0, [self.integration.company_id.id])],
            'group_ids': [(6, 0, [
                self.env.ref('base.group_user').id,
                self.env.ref('omni_core.group_omni_user').id,
            ])],
        })
        omni_manager = self.env['res.users'].create({
            'name': 'Omni Manager',
            'login': 'omni_manager_product',
            'email': 'omni_manager@example.com',
            'company_id': self.integration.company_id.id,
            'company_ids': [(6, 0, [self.integration.company_id.id])],
            'group_ids': [(6, 0, [
                self.env.ref('base.group_user').id,
                self.env.ref('omni_core.group_omni_manager').id,
            ])],
        })
        with self.assertRaises(AccessError):
            self.integration.with_user(omni_user).action_shopee_import_products()

        res = self.integration.with_user(omni_manager).action_shopee_import_products()
        self.assertEqual(res.get('tag'), 'display_notification')

    def test_omni_manager_imports_products_without_direct_product_create_group(self):
        user = self.env['res.users'].create({
            'name': 'Shopee Import Administrator',
            'login': 'shopee_import_administrator',
            'company_id': self.integration.company_id.id,
            'company_ids': [(6, 0, [self.integration.company_id.id])],
            'group_ids': [(6, 0, [
                self.env.ref(xmlid).id for xmlid in (
                    'omni_core.group_omni_manager',
                    'sales_team.group_sale_manager',
                    'stock.group_stock_manager',
                )
            ])],
        })
        self.assertNotIn(self.env.ref('product.group_product_manager'), user.group_ids)
        with patch.object(ShopeeAPIClient, 'get_product_template_ids', return_value=['5001', '3001']), \
                patch.object(ShopeeAPIClient, 'get_item_base_info',
                             return_value={'item_list': [SIMPLE_ITEM, VARIANT_ITEM]}), \
                patch.object(ShopeeAPIClient, 'get_model_list', return_value=VARIANT_MODELS), \
                patch.object(ShopeeAPIClient, 'get_image_data', return_value=False):
            store = self.integration.with_user(user)
            store.action_shopee_import_products()
            jobs = self.env['queue.job']
            identity = f'omni-shopee-import-products-{store.id}'
            for key in (identity, f'{identity}-item-{SIMPLE_ITEM_ID}', f'{identity}-item-{VARIANT_ITEM_ID}'):
                job = jobs.search([('identity_key', '=', key)])
                self.assertEqual(job.user_id, user)
                Job.load(self.env, job.uuid).perform()

        variants = self.env['product.product'].with_user(user)
        for code in ('5001-0', '3001-9001', '3001-9002'):
            self.assertEqual(variants._omni_from_external(store, code).create_uid, user)
