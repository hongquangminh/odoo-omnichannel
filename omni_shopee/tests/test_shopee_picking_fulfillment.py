# License OPL-1 or later (https://www.odoo.com/documentation/user/14.0/legal/licenses/licenses.html#odoo-apps).
# pylint: disable=protected-access,no-member,too-many-public-methods,too-many-lines
# pylint: disable=too-many-statements,too-many-locals,missing-module-docstring
# pylint: disable=missing-class-docstring,missing-function-docstring,import-error,no-name-in-module
from unittest.mock import MagicMock, patch

from lxml.etree import fromstring

from odoo.exceptions import AccessError, UserError
from odoo.fields import Command
from odoo.tests.common import TransactionCase, new_test_user
from odoo.addons.queue_job.exception import RetryableJobError
from odoo.addons.omni_shopee.shopee_api import ShopeeAPIClient


class TestShopeePickingFulfillment(TransactionCase):

    def setUp(self):
        super().setUp()
        self.store = self.env['omni.store'].create({
            'name': 'Shopee Store Fulfillment',
            'channel': 'shopee',
            'shopee_handover_mode': 'auto',
            'shopee_shop_id': 'shop_fulfill_01',
        })
        self.integration = self.store  # Compatibility alias
        self.partner = self.env['res.partner'].create({'name': 'Test Shopee Customer'})
        self.order = self.env['sale.order'].create({
            'name': 'SO-SHOPEE-TEST-001',
            'partner_id': self.partner.id,
            'omni_store_id': self.store.id,
            'omni_shopee_fulfillment_type': 'fbm',
        })
        self.order._omni_create_mapping(
            self.store,
            '240921ORDER001',
            name=self.order.name,
        )
        self.picking = self.env['stock.picking'].create({
            'picking_type_id': self.env.ref('stock.picking_type_out').id,
            'location_id': self.env.ref('stock.stock_location_stock').id,
            'location_dest_id': self.env.ref('stock.stock_location_customers').id,
            'sale_id': self.order.id,
        })
        for status_code in ('SHIPPED', 'READY_TO_SHIP', 'COMPLETED'):
            state = self.env['omni.order.state'].search([
                ('store_id', '=', self.store.id),
                ('code', '=', status_code),
            ], limit=1)
            if not state:
                self.env['omni.order.state'].create({
                    'name': status_code,
                    'code': status_code,
                    'store_id': self.store.id,
                })

    def test_sale_integration_export_tracking_reverse_write(self):
        mock_adapter = MagicMock()
        mock_adapter.export_tracking.return_value = [{'tracking': 'SPX_REVERSE_123', 'carrier': 'SPX'}]

        with patch.object(type(self.store), '_omni_get_adapter', return_value=mock_adapter):
            self.assertFalse(self.picking.carrier_tracking_ref)
            res = self.store._shopee_export_tracking(self.picking)
            self.assertTrue(res)
            self.assertEqual(self.picking.carrier_tracking_ref, 'SPX_REVERSE_123')

    def test_tracking_webhook_replaces_automatic_tracking_and_invalidates_awb(self):
        order_ref = self.order._omni_to_external(self.store)
        self.assertEqual(self.picking.picking_type_code, 'outgoing')
        self.assertNotIn(self.picking.state, ('done', 'cancel'))
        self.store._shopee_process_tracking_webhook(order_ref, 'TRK-OLD')
        self.assertEqual(self.order.omni_shopee_tracking_ref, 'TRK-OLD')
        self.assertEqual(self.picking.carrier_tracking_ref, 'TRK-OLD')
        attachment = self.env['ir.attachment'].create({
            'name': 'awb-old.pdf',
            'raw': b'%PDF-1.4 old label',
            'res_model': 'stock.picking',
            'res_id': self.picking.id,
            'mimetype': 'application/pdf',
            'company_id': self.picking.company_id.id,
        })
        self.picking.write({
            'omni_shopee_awb_attachment_id': attachment.id,
            'omni_shopee_label_status': 'stored',
        })

        self.store._shopee_process_tracking_webhook(order_ref, 'TRK-NEW')

        self.assertEqual(self.order.omni_shopee_tracking_ref, 'TRK-NEW')
        with self.subTest(field='carrier_tracking_ref'):
            self.assertEqual(self.picking.carrier_tracking_ref, 'TRK-NEW')
        with self.subTest(field='cached AWB'):
            self.assertFalse(self.picking.omni_shopee_awb_attachment_id)
            self.assertNotEqual(self.picking.omni_shopee_label_status, 'stored')

    def test_tracking_webhook_preserves_manual_and_closed_delivery_tracking(self):
        order_ref = self.order._omni_to_external(self.store)
        product = self.env['product.product'].create({'name': 'Tracking test product', 'is_storable': True})
        order_line = self.env['sale.order.line'].create({
            'order_id': self.order.id,
            'product_id': product.id,
            'product_uom_qty': 2,
        })
        done_picking = self.picking.copy({'sale_id': self.order.id})
        cancelled_picking = self.picking.copy({'sale_id': self.order.id})
        for picking in done_picking | cancelled_picking:
            self.env['stock.move'].create({
                'picking_id': picking.id,
                'company_id': picking.company_id.id,
                'product_id': product.id,
                'product_uom_qty': 1,
                'uom_id': product.uom_id.id,
                'location_id': picking.location_id.id,
                'location_dest_id': picking.location_dest_id.id,
                'sale_line_id': order_line.id,
            })
        self.store._shopee_process_tracking_webhook(order_ref, 'TRK-OLD')
        self.assertEqual(self.order.picking_ids, self.picking | done_picking | cancelled_picking)
        for picking in self.order.picking_ids:
            self.assertEqual(picking.carrier_tracking_ref, 'TRK-OLD')

        self.picking.carrier_tracking_ref = 'TRK-MANUAL'
        done_picking.action_confirm()
        done_picking.move_ids.write({'quantity': 1, 'picked': True})
        done_picking.button_validate()
        cancelled_picking.action_cancel()
        self.assertEqual(done_picking.state, 'done')
        self.assertEqual(cancelled_picking.state, 'cancel')

        self.store._shopee_process_tracking_webhook(order_ref, 'TRK-NEW')

        self.assertEqual(self.order.omni_shopee_tracking_ref, 'TRK-NEW')
        self.assertEqual(self.picking.carrier_tracking_ref, 'TRK-MANUAL')
        self.assertEqual(done_picking.carrier_tracking_ref, 'TRK-OLD')
        self.assertEqual(cancelled_picking.carrier_tracking_ref, 'TRK-OLD')

    def test_shopee_export_tracking_invalid_order_count_raises_user_error(self):
        empty_pickings = self.env['stock.picking']
        with self.assertRaises(UserError):
            self.store._shopee_export_tracking(empty_pickings)

    def test_fbs_tracking_sync_on_shipped_order_update(self):
        mock_adapter = MagicMock()
        mock_adapter.get_tracking_number.return_value = {'tracking_number': 'FBS_TRK_AUTO_999'}

        with patch.object(type(self.store), '_omni_get_adapter', return_value=mock_adapter):
            self.order.omni_shopee_fulfillment_type = 'fbs'
            self.assertFalse(self.picking.carrier_tracking_ref)

            # Trigger update with SHIPPED status via _omni_set_status
            self.order._omni_set_status('SHIPPED')
            self.assertEqual(self.order.omni_shopee_tracking_ref, 'FBS_TRK_AUTO_999')
            self.assertEqual(self.picking.carrier_tracking_ref, 'FBS_TRK_AUTO_999')

    def test_fbs_tracking_sync_preserves_retryable_job_error(self):
        mock_adapter = MagicMock()
        mock_adapter.get_tracking_number.side_effect = RetryableJobError("Connection timeout", seconds=60)

        with patch.object(type(self.store), '_omni_get_adapter', return_value=mock_adapter):
            self.order.omni_shopee_fulfillment_type = 'fbs'
            with self.assertRaises(RetryableJobError):
                self.order._shopee_sync_fbs_tracking()

    def test_fbs_tracking_sync_empty_tracking_does_not_block(self):
        mock_adapter = MagicMock()
        mock_adapter.get_tracking_number.return_value = {}
        with patch.object(type(self.store), '_omni_get_adapter', return_value=mock_adapter):
            self.order.omni_shopee_fulfillment_type = 'fbs'
            res = self.order._shopee_sync_fbs_tracking()
            self.assertFalse(res)
            self.assertFalse(self.order.omni_shopee_tracking_ref)

    def test_fbs_tracking_sync_skips_when_cached(self):
        mock_adapter = MagicMock()
        self.order.write({'omni_shopee_fulfillment_type': 'fbs', 'omni_shopee_tracking_ref': 'CACHED'})
        with patch.object(type(self.store), '_omni_get_adapter', return_value=mock_adapter):
            res = self.order._shopee_sync_fbs_tracking()
        self.assertEqual(res, 'CACHED')
        mock_adapter.get_tracking_number.assert_not_called()
        self.assertEqual(self.picking.carrier_tracking_ref, 'CACHED')

    def test_fbs_tracking_sync_does_not_run_before_shipped(self):
        mock_adapter = MagicMock()
        self.order.omni_shopee_fulfillment_type = 'fbs'

        with patch.object(type(self.store), '_omni_get_adapter', return_value=mock_adapter):
            self.order._omni_set_status('READY_TO_SHIP')

        mock_adapter.get_tracking_number.assert_not_called()

    def test_fbs_initial_import_hook_caches_tracking_before_picking_creation(self):
        mock_adapter = MagicMock()
        mock_adapter.get_tracking_number.return_value = {'tracking_number': 'FBS_INITIAL_001'}
        self.order.omni_shopee_fulfillment_type = 'fbs'

        with patch.object(type(self.store), '_omni_get_adapter', return_value=mock_adapter):
            self.store._omni_post_create_order(self.order, {
                'status': 'SHIPPED',
                'shopee_fulfillment_type': 'fbs',
            })

        self.assertEqual(self.order.omni_shopee_tracking_ref, 'FBS_INITIAL_001')

    def test_fbs_initial_import_completed_status(self):
        mock_adapter = MagicMock()
        mock_adapter.get_tracking_number.return_value = {'tracking_number': 'FBS_INITIAL_COMPLETED_001'}
        self.order.omni_shopee_fulfillment_type = 'fbs'

        with patch.object(type(self.store), '_omni_get_adapter', return_value=mock_adapter):
            self.store._omni_post_create_order(self.order, {
                'status': 'COMPLETED',
                'shopee_fulfillment_type': 'fbs',
            })

        self.assertEqual(self.order.omni_shopee_tracking_ref, 'FBS_INITIAL_COMPLETED_001')

    def test_fbs_jump_straight_to_completed(self):
        mock_adapter = MagicMock()
        mock_adapter.get_tracking_number.return_value = {'tracking_number': 'FBS_JUMP_COMPLETED_001'}

        with patch.object(type(self.store), '_omni_get_adapter', return_value=mock_adapter):
            self.order.omni_shopee_fulfillment_type = 'fbs'
            self.assertFalse(self.picking.carrier_tracking_ref)

            self.order._omni_set_status('COMPLETED')
            self.assertEqual(self.order.omni_shopee_tracking_ref, 'FBS_JUMP_COMPLETED_001')
            self.assertEqual(self.picking.carrier_tracking_ref, 'FBS_JUMP_COMPLETED_001')

    def test_fbs_tracking_sync_fills_done_delivery_on_status_workflow(self):
        mock_adapter = MagicMock()
        mock_adapter.get_tracking_number.return_value = {'tracking_number': 'FBS_SHIPPED_DONE_TRK_01'}

        self.order.omni_shopee_fulfillment_type = 'fbs'
        self.picking.state = 'done'
        self.assertFalse(self.picking.carrier_tracking_ref)

        with patch.object(type(self.store), '_omni_get_adapter', return_value=mock_adapter):
            self.order._omni_set_status('SHIPPED')

        self.assertEqual(self.order.omni_shopee_tracking_ref, 'FBS_SHIPPED_DONE_TRK_01')
        self.assertEqual(self.picking.carrier_tracking_ref, 'FBS_SHIPPED_DONE_TRK_01')

    def test_fbs_tracking_sync_fills_done_delivery_on_direct_completed(self):
        mock_adapter = MagicMock()
        mock_adapter.get_tracking_number.return_value = {'tracking_number': 'FBS_COMPLETED_DONE_TRK_01'}

        self.order.omni_shopee_fulfillment_type = 'fbs'
        self.picking.state = 'done'
        self.assertFalse(self.picking.carrier_tracking_ref)

        with patch.object(type(self.store), '_omni_get_adapter', return_value=mock_adapter):
            self.order._omni_set_status('COMPLETED')

        self.assertEqual(self.order.omni_shopee_tracking_ref, 'FBS_COMPLETED_DONE_TRK_01')
        self.assertEqual(self.picking.carrier_tracking_ref, 'FBS_COMPLETED_DONE_TRK_01')

    def test_fbs_tracking_propagates_to_picking_on_order_confirmation(self):
        product = self.env['product.product'].create({
            'name': 'FBS Stock Item',
            'is_storable': True,
        })
        order = self.env['sale.order'].create({
            'name': 'SO-SHOPEE-FBS-CONFIRM',
            'partner_id': self.partner.id,
            'omni_store_id': self.store.id,
            'omni_shopee_fulfillment_type': 'fbs',
            'omni_shopee_tracking_ref': 'FBS_CONFIRM_TRK_001',
            'order_line': [Command.create({
                'product_id': product.id,
                'product_uom_qty': 1.0,
                'price_unit': 150000.0,
            })],
        })
        order.action_confirm()
        self.assertTrue(order.picking_ids)
        delivery = order.picking_ids.filtered(lambda p: p.picking_type_code != 'incoming')
        self.assertTrue(delivery)
        self.assertEqual(delivery.carrier_tracking_ref, 'FBS_CONFIRM_TRK_001')

    def test_is_shopee_picking_compute(self):
        self.assertTrue(self.picking.omni_shopee_is_picking)

        non_shopee_order = self.env['sale.order'].create({
            'name': 'SO-NON-SHOPEE',
            'partner_id': self.partner.id,
        })
        non_shopee_picking = self.env['stock.picking'].create({
            'picking_type_id': self.env.ref('stock.picking_type_out').id,
            'location_id': self.env.ref('stock.stock_location_stock').id,
            'location_dest_id': self.env.ref('stock.stock_location_customers').id,
            'sale_id': non_shopee_order.id,
        })
        self.assertFalse(non_shopee_picking.omni_shopee_is_picking)

        stock_user = new_test_user(self.env, login='shopee-stock-only', groups='stock.group_stock_user')
        with self.assertRaises(AccessError):
            self.store.with_user(stock_user).read(['channel'])

        self.env.invalidate_all()
        field = 'omni_shopee_is_picking'
        self.assertTrue(self.picking.with_user(stock_user).read([field])[0][field])
        self.assertFalse(non_shopee_picking.with_user(stock_user).read([field])[0][field])

    def test_stock_picking_create_auto_propagates_shopee_tracking_ref(self):
        self.order.omni_shopee_fulfillment_type = 'fbs'
        self.order.omni_shopee_tracking_ref = 'AUTO_PROPAGATED_TRK'

        new_picking = self.env['stock.picking'].create({
            'picking_type_id': self.env.ref('stock.picking_type_out').id,
            'location_id': self.env.ref('stock.stock_location_stock').id,
            'location_dest_id': self.env.ref('stock.stock_location_customers').id,
            'sale_id': self.order.id,
        })
        self.assertEqual(new_picking.carrier_tracking_ref, 'AUTO_PROPAGATED_TRK')

    def _return_receipt(self):
        """A receipt of goods coming back for the order (e.g. made with the stock return wizard)."""
        return self.env['stock.picking'].create({
            'picking_type_id': self.env.ref('stock.picking_type_in').id,
            'location_id': self.env.ref('stock.stock_location_customers').id,
            'location_dest_id': self.env.ref('stock.stock_location_stock').id,
            'sale_id': self.order.id,
        })

    def test_return_receipt_does_not_take_the_delivery_tracking(self):
        self.order.omni_shopee_tracking_ref = 'OUT_TRK_1'
        receipt = self._return_receipt()
        self.assertFalse(receipt.carrier_tracking_ref)

    def _internal_picking(self):
        """Internal transfer for 2-step / 3-step delivery flows (e.g. Pick -> Ship)."""
        return self.env['stock.picking'].create({
            'picking_type_id': self.env.ref('stock.picking_type_internal').id,
            'location_id': self.env.ref('stock.stock_location_stock').id,
            'location_dest_id': self.env.ref('stock.stock_location_output').id,
            'sale_id': self.order.id,
        })

    def test_internal_picking_does_not_take_the_delivery_tracking(self):
        self.order.omni_shopee_tracking_ref = 'OUT_TRK_INTERNAL_TEST'
        internal_picking = self._internal_picking()
        self.assertFalse(internal_picking.carrier_tracking_ref)

    def test_tracking_push_skips_return_receipts(self):
        receipt = self._return_receipt()
        self.store._shopee_process_tracking_webhook('240921ORDER001', 'PUSH_TRK_1')
        self.assertEqual(self.picking.carrier_tracking_ref, 'PUSH_TRK_1')
        self.assertFalse(receipt.carrier_tracking_ref)

    def test_fbs_tracking_sync_skips_return_receipts(self):
        receipt = self._return_receipt()
        mock_adapter = MagicMock()
        mock_adapter.get_tracking_number.return_value = {'tracking_number': 'FBS_TRK_2'}
        with patch.object(type(self.store), '_omni_get_adapter', return_value=mock_adapter):
            self.order._shopee_sync_fbs_tracking()
        self.assertEqual(self.picking.carrier_tracking_ref, 'FBS_TRK_2')
        self.assertFalse(receipt.carrier_tracking_ref)

    def test_shipping_confirmations_and_outgoing_guard(self):
        view = self.env.ref('stock.view_picking_form')
        arch = fromstring(self.picking.get_view(view.id, 'form')['arch'])
        ship, = arch.xpath('/form/header/button[@name="action_shopee_ship_order"]')
        self.assertIn("picking_type_code != 'outgoing'", ship.get('invisible'))
        self.assertEqual(ship.get('confirm'),
                         'Arrange shipment with Shopee and request a tracking number for this delivery?')
        regenerate, = arch.xpath('/form/header/button[@name="action_shopee_regenerate_awb"]')
        self.assertEqual(regenerate.get('confirm'), 'Delete the cached AWB label and request a new one from Shopee?')

    def test_ship_order_requires_picking_write_access(self):
        reader = new_test_user(
            self.env, login='shipment-reader',
            groups='omni_core.group_omni_user,sales_team.group_sale_salesman_all_leads,stock.group_stock_user',
        )
        self.picking.state = 'assigned'
        self.env['ir.access'].create({
            'name': 'Read-only test picking',
            'model_id': self.env.ref('stock.model_stock_picking').id,
            'operation': 'u',
            'domain': repr([('id', '!=', self.picking.id)]),
        })
        picking = self.picking.with_user(reader)
        self.assertTrue(picking.has_access('read'))
        self.assertTrue(self.store.with_user(reader).has_access('read'))
        self.assertFalse(picking.has_access('write'))
        with patch.object(type(self.store), '_omni_get_adapter') as get_adapter:
            with self.assertRaises(AccessError):
                picking.action_shopee_ship_order()
            get_adapter.assert_not_called()

    def test_ship_order_rejects_non_outgoing_pickings(self):
        for picking in (self._internal_picking(), self._return_receipt()):
            with self.subTest(picking_type=picking.picking_type_code):
                picking.state = 'assigned'
                with patch.object(type(self.store), '_omni_get_adapter') as get_adapter:
                    with self.assertRaisesRegex(UserError, 'outgoing deliveries'):
                        picking.action_shopee_ship_order()
                    get_adapter.assert_not_called()

    def test_action_shopee_ship_order_server_side_validation(self):
        # Fails when picking is draft
        self.picking.state = 'draft'
        with self.assertRaises(UserError):
            self.picking.action_shopee_ship_order()

        # Fails on FBS orders
        self.picking.state = 'assigned'
        self.order.omni_shopee_fulfillment_type = 'fbs'
        with self.assertRaises(UserError):
            self.picking.action_shopee_ship_order()

        # Succeeds when assigned on FBM order
        self.order.omni_shopee_fulfillment_type = 'fbm'

        def fake_export(store, pickings):
            del store
            for p in pickings:
                p.carrier_tracking_ref = 'MOCK_ASSIGNED'
            return True

        with patch.object(
            type(self.store), '_shopee_export_tracking', autospec=True, side_effect=fake_export
        ) as mock_exp:
            self.picking.carrier_tracking_ref = False
            res = self.picking.action_shopee_ship_order()
            self.assertEqual(res['type'], 'ir.actions.client')
            self.assertEqual(res['tag'], 'display_notification')
            self.assertEqual(self.picking.carrier_tracking_ref, 'MOCK_ASSIGNED')
            mock_exp.assert_called_once_with(self.store, self.picking)

        # Succeeds when done on FBM order
        self.picking.state = 'done'
        self.picking.carrier_tracking_ref = False

        def fake_export_done(store, pickings):
            del store
            for p in pickings:
                p.carrier_tracking_ref = 'MOCK_DONE'
            return True

        with patch.object(
            type(self.store), '_shopee_export_tracking', autospec=True, side_effect=fake_export_done
        ) as mock_exp:
            res = self.picking.action_shopee_ship_order()
            self.assertEqual(res['type'], 'ir.actions.client')
            self.assertEqual(self.picking.carrier_tracking_ref, 'MOCK_DONE')
            mock_exp.assert_called_once_with(self.store, self.picking)

    def test_action_shopee_print_awb_lifecycle_and_caching(self):
        mock_adapter = MagicMock()
        mock_adapter.create_shipping_document.return_value = {'result_list': [{'status': 'READY'}]}
        mock_adapter.get_shipping_document_result.return_value = {'result_list': [{'status': 'READY'}]}
        mock_adapter.download_shipping_document.return_value = b'%PDF-1.4 test awb'

        with patch.object(type(self.store), '_omni_get_adapter', return_value=mock_adapter), \
                patch('time.sleep') as mock_sleep:
            self.picking.carrier_tracking_ref = 'SPX_AWB_TRK'

            # First print: executes pipeline, creates attachment named Shopee_AWB_<order_sn>.pdf, status stored
            res1 = self.picking.action_shopee_print_awb()
            self.assertEqual(self.picking.omni_shopee_label_status, 'stored')
            self.assertTrue(self.picking.omni_shopee_awb_attachment_id)
            self.assertEqual(self.picking.omni_shopee_awb_attachment_id.name, 'Shopee_AWB_240921ORDER001.pdf')
            self.assertEqual(res1['type'], 'ir.actions.act_url')
            mock_sleep.assert_not_called()
            mock_adapter.get_shipping_document_result.assert_called_once()

            # Second print: cache hit! Zero API calls executed
            mock_adapter.download_shipping_document.reset_mock()
            res2 = self.picking.action_shopee_print_awb()
            self.assertEqual(res2['type'], 'ir.actions.act_url')
            mock_adapter.download_shipping_document.assert_not_called()
            mock_sleep.assert_not_called()

    def test_action_shopee_print_awb_processing_timeout_and_resume(self):
        mock_adapter = MagicMock()
        mock_adapter.create_shipping_document.return_value = {'result_list': [{'status': 'PROCESSING'}]}
        mock_adapter.get_shipping_document_result.return_value = {'result_list': [{'status': 'PROCESSING'}]}

        with patch.object(type(self.store), '_omni_get_adapter', return_value=mock_adapter), \
                patch('time.sleep') as mock_sleep:
            self.picking.carrier_tracking_ref = 'SPX_AWB_TRK'

            # Initial call: one status check, stays PROCESSING, warning notification (no sleep)
            res = self.picking.action_shopee_print_awb()
            self.assertEqual(self.picking.omni_shopee_label_status, 'processing')
            self.assertEqual(res['type'], 'ir.actions.client')
            self.assertEqual(res['tag'], 'display_notification')
            mock_sleep.assert_not_called()
            mock_adapter.get_shipping_document_result.assert_called_once()

            # Resume call: when status becomes READY, it downloads without calling create_shipping_document again
            mock_adapter.create_shipping_document.reset_mock()
            mock_adapter.get_shipping_document_result.reset_mock()
            mock_adapter.get_shipping_document_result.return_value = {'result_list': [{'status': 'READY'}]}
            mock_adapter.download_shipping_document.return_value = b'%PDF-1.4 test awb'

            res_resume = self.picking.action_shopee_print_awb()
            self.assertEqual(self.picking.omni_shopee_label_status, 'stored')
            self.assertEqual(res_resume['type'], 'ir.actions.act_url')
            mock_adapter.create_shipping_document.assert_not_called()
            mock_sleep.assert_not_called()
            mock_adapter.get_shipping_document_result.assert_called_once()

    def test_action_shopee_print_awb_resume_from_ready_state(self):
        mock_adapter = MagicMock()
        mock_adapter.download_shipping_document.return_value = b'%PDF-1.4 ready test'

        with patch.object(type(self.store), '_omni_get_adapter', return_value=mock_adapter):
            self.picking.carrier_tracking_ref = 'SPX_AWB_TRK'
            self.picking.omni_shopee_label_status = 'ready'

            res = self.picking.action_shopee_print_awb()
            self.assertEqual(self.picking.omni_shopee_label_status, 'stored')
            self.assertEqual(res['type'], 'ir.actions.act_url')
            mock_adapter.create_shipping_document.assert_not_called()
            mock_adapter.get_shipping_document_result.assert_not_called()
            mock_adapter.download_shipping_document.assert_called_once()

    def test_action_shopee_print_awb_failed_persists_status_without_rollback(self):
        mock_adapter = MagicMock()
        mock_adapter.create_shipping_document.return_value = {
            'result_list': [{'fail_error': 'error_invalid', 'fail_message': 'Address invalid'}]
        }

        with patch.object(type(self.store), '_omni_get_adapter', return_value=mock_adapter):
            self.picking.carrier_tracking_ref = 'SPX_AWB_TRK'
            res = self.picking.action_shopee_print_awb()

            self.assertEqual(self.picking.omni_shopee_label_status, 'failed')
            self.assertEqual(res['type'], 'ir.actions.client')
            self.assertEqual(res['tag'], 'display_notification')
            self.assertEqual(res['params']['type'], 'danger')

    def test_action_shopee_regenerate_awb(self):
        mock_adapter = MagicMock()
        mock_adapter.create_shipping_document.return_value = {'result_list': [{'status': 'READY'}]}
        mock_adapter.get_shipping_document_result.return_value = {'result_list': [{'status': 'READY'}]}
        mock_adapter.download_shipping_document.return_value = b'%PDF-1.4 regenerated awb'

        with patch.object(type(self.store), '_omni_get_adapter', return_value=mock_adapter):
            self.picking.carrier_tracking_ref = 'SPX_AWB_TRK'
            old_attachment = self.env['ir.attachment'].create({
                'name': 'Shopee_AWB_old.pdf',
                'raw': b'%PDF-1.4 old',
                'res_model': 'stock.picking',
                'res_id': self.picking.id,
                'mimetype': 'application/pdf',
                'company_id': self.picking.company_id.id,
            })
            self.picking.omni_shopee_awb_attachment_id = old_attachment.id
            self.picking.omni_shopee_label_status = 'stored'

            res = self.picking.action_shopee_regenerate_awb()
            self.assertFalse(old_attachment.exists())
            self.assertTrue(self.picking.omni_shopee_awb_attachment_id)
            self.assertNotEqual(self.picking.omni_shopee_awb_attachment_id.id, old_attachment.id)
            self.assertEqual(self.picking.omni_shopee_label_status, 'stored')
            self.assertEqual(res['type'], 'ir.actions.act_url')
            mock_adapter.create_shipping_document.assert_called_once()
            mock_adapter.download_shipping_document.assert_called_once()

    def test_shopee_api_client_export_tracking_signature_locked(self):
        """Test calling the real ShopeeAPIClient.export_tracking with fake _shopee_request."""
        client = ShopeeAPIClient({
            'partner_id': '123456',
            'partner_key': 'FAKE_KEY',
            'shop_id': '789012',
            'access_token': 'FAKE_TOKEN',
        })

        def fake_shopee_request(action, method='GET', params=None, body=None):
            del method, params, body
            if action == 'get_tracking_number':
                return {'tracking_number': 'REAL_CLIENT_TRK_01'}
            return {}

        with patch.object(client, '_shopee_request', side_effect=fake_shopee_request):
            result = client.export_tracking(
                '240921ORDER001',
                [{'carrier': 'SPX Express'}],
                shopee_fulfillment_type='fbm',
                shopee_handover_mode='auto',
            )
            self.assertEqual(result, [{'tracking': 'REAL_CLIENT_TRK_01', 'carrier': 'SPX Express'}])

    def test_shopee_awb_company_isolation(self):
        """AWB label attachments must be company-scoped and isolated across companies."""
        mock_adapter = MagicMock()
        mock_adapter.create_shipping_document.return_value = {'result_list': [{'status': 'READY'}]}
        mock_adapter.get_shipping_document_result.return_value = {'result_list': [{'status': 'READY'}]}
        mock_adapter.download_shipping_document.return_value = b'%PDF-1.4 test awb'

        with patch.object(type(self.store), '_omni_get_adapter', return_value=mock_adapter):
            self.picking.carrier_tracking_ref = 'SPX_AWB_TRK'
            self.picking.action_shopee_print_awb()
            attachment = self.picking.omni_shopee_awb_attachment_id
            self.assertTrue(attachment)
            self.assertEqual(attachment.company_id, self.picking.company_id)

            company_b = self.env['res.company'].create({'name': 'Company B Fulfillment'})
            user_b = self.env['res.users'].create({
                'name': 'User Company B',
                'login': 'user_co_b_fulfill',
                'company_id': company_b.id,
                'company_ids': [(6, 0, [company_b.id])],
            })
            env_b = self.env(user=user_b, context=dict(self.env.context, allowed_company_ids=[company_b.id]))
            results = env_b['ir.attachment'].search([('id', '=', attachment.id)])
            self.assertNotIn(attachment.id, results.ids)
            with self.assertRaises(AccessError):
                env_b['ir.attachment'].browse(attachment.id).read()
