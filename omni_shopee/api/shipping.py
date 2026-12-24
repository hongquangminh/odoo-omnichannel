# License OPL-1 or later (https://www.odoo.com/documentation/user/14.0/legal/licenses/licenses.html#odoo-apps).
"""Shopee shipping, tracking, and shipping documents."""

import time

from odoo.exceptions import UserError
from odoo.tools import LazyTranslate

from ..exceptions import ShopeeAPIError, raise_transient_error

_lt = LazyTranslate(__name__, default_lang='en_US')

SHIP_ORDER_ALREADY_SHIPPED_CODES = frozenset({'package_already_shipped'})
SHIP_ORDER_STATUS_CODES = frozenset({'error_order_state', 'ship_order_not_ready_to_ship'})


def _classify_ship_order_error(ex):
    """Map documented Shopee v2.logistics.ship_order errors using base_code (and message for error_param)."""
    base_code = ex.base_code
    msg_lower = (ex.message or '').lower()
    if base_code in SHIP_ORDER_ALREADY_SHIPPED_CODES or (
        base_code == 'error_param' and ('already shipped' in msg_lower or 'has been shipped' in msg_lower)
    ):
        return 'already_shipped'
    if base_code in SHIP_ORDER_STATUS_CODES or (
        base_code == 'error_param' and 'not ready to ship' in msg_lower
    ):
        return 'order_status'
    return None


class ShippingMixin:
    """Shopee shipping, tracking, and shipping documents."""

    def get_shipping_parameter(self, order_sn):
        """Fetch the available shipping parameters for an order."""
        return self._shopee_request('get_shipping_parameter', method='GET', params={'order_sn': str(order_sn)})

    def ship_order(self, order_sn, dropoff=None, pickup=None, non_integrated=None):
        """Submit the requested fulfillment options to Shopee."""
        body = {'order_sn': str(order_sn)}
        if dropoff is not None:
            body['dropoff'] = dropoff
        if pickup is not None:
            body['pickup'] = pickup
        if non_integrated is not None:
            body['non_integrated'] = non_integrated
        return self._shopee_request('ship_order', method='POST', body=body)

    def get_tracking_number(self, order_sn, *, package_number=None, timeout=None):
        """Fetch current tracking for the order or the specified Shopee package."""
        params = {'order_sn': str(order_sn)}
        if package_number:
            params['package_number'] = package_number
        request_kwargs = {'timeout': timeout} if timeout is not None else {}
        return self._shopee_request('get_tracking_number', method='GET', params=params, **request_kwargs)

    def create_shipping_document(self, order_sn, tracking_number):
        """Request generation of the shipping document."""
        body = {
            'order_list': [{'order_sn': str(order_sn), 'tracking_number': str(tracking_number)}],
        }
        return self._shopee_request('create_shipping_document', method='POST', body=body)

    def get_shipping_document_result(self, order_sn):
        """Check the status of the shipping document request."""
        body = {'order_list': [{'order_sn': str(order_sn)}]}
        return self._shopee_request('get_shipping_document_result', method='POST', body=body)

    def download_shipping_document(self, order_sn):
        """Download the generated shipping document."""
        body = {'order_list': [{'order_sn': str(order_sn)}]}
        return self._shopee_request('download_shipping_document', method='POST', body=body, is_file=True)

    def _build_pickup_payload(self, order_sn, pickup_data):
        address_list = pickup_data.get('address_list') or []
        if not address_list:
            raise UserError(self._translate(_lt(
                'Shopee: No pickup address configured for order %(order_sn)s.',
                order_sn=order_sn,
            )))
        selected_addr = address_list[0]
        for addr in address_list:
            if 'default_address' in (addr.get('address_flag') or []):
                selected_addr = addr
                break
        payload = {'address_id': selected_addr['address_id']}
        slots = selected_addr.get('time_slot_list') or []
        if slots:
            payload['pickup_time_id'] = slots[0]['pickup_time_id']
        return payload

    # pylint: disable-next=too-many-locals,too-many-branches,too-many-statements,inconsistent-return-statements
    def export_tracking(self, sale_order_id, tracking_data_list, **kw):
        """Submit fulfillment and retrieve tracking information for the order."""
        order_sn = str(sale_order_id)
        carrier_name = ''
        if tracking_data_list and isinstance(tracking_data_list, list):
            first_data = tracking_data_list[0]
            carrier_name = first_data.get('carrier') or first_data.get('carrier_code') or ''
        if not carrier_name:
            carrier_name = 'Shopee Supported Logistics'

        track_res = self.get_tracking_number(order_sn)
        tracking_number = track_res.get('tracking_number') if isinstance(track_res, dict) else False
        if tracking_number:
            return [{'tracking': tracking_number, 'carrier': carrier_name}]

        fulfillment_type = kw.get('shopee_fulfillment_type') or 'fbm'
        if fulfillment_type != 'fbs':
            params = self.get_shipping_parameter(order_sn) or {}
            info_needed = params.get('info_needed') or []
            mode = kw.get('shopee_handover_mode') or 'auto'

            dropoff_payload = None
            pickup_payload = None

            if mode == 'dropoff':
                if 'dropoff' not in info_needed:
                    raise UserError(self._translate(_lt(
                        'Shopee: Carrier does not support Dropoff for order %(order_sn)s.',
                        order_sn=order_sn,
                    )))
                dropoff_payload = {}
            elif mode == 'pickup':
                if 'pickup' not in info_needed:
                    raise UserError(self._translate(_lt(
                        'Shopee: Carrier does not support Pickup for order %(order_sn)s.',
                        order_sn=order_sn,
                    )))
                pickup_payload = self._build_pickup_payload(order_sn, params.get('pickup') or {})
            else:
                if 'dropoff' in info_needed:
                    dropoff_payload = {}
                elif 'pickup' in info_needed:
                    pickup_payload = self._build_pickup_payload(order_sn, params.get('pickup') or {})
                else:
                    raise UserError(self._translate(_lt(
                        'Shopee: Carrier supports neither dropoff nor pickup for order %(order_sn)s.',
                        order_sn=order_sn,
                    )))

            try:
                self.ship_order(order_sn, dropoff=dropoff_payload, pickup=pickup_payload)
            except ShopeeAPIError as ex:
                error_kind = _classify_ship_order_error(ex)
                if error_kind == 'already_shipped':
                    pass
                elif error_kind == 'order_status':
                    track_check = self.get_tracking_number(order_sn)
                    recovered_trk = track_check.get('tracking_number') if isinstance(track_check, dict) else False
                    if recovered_trk:
                        return [{'tracking': recovered_trk, 'carrier': carrier_name}]
                    order_detail = self.get_order_detail(order_sn)
                    shopee_status = order_detail.get('order_status', 'UNKNOWN')
                    if shopee_status == 'PROCESSED':
                        raise_transient_error(
                            self._bound_env(),
                            self._translate(_lt(
                                'Order %(order_sn)s is PROCESSED on Shopee but tracking number is not available'
                                ' yet. Retrying...',
                                order_sn=order_sn,
                            )),
                            seconds=60,
                        )
                    req_info = f' (request_id: {ex.request_id})' if ex.request_id else ''
                    raise UserError(
                        self._translate(_lt(
                            'Cannot arrange shipment for Shopee order %(order_sn)s. Current Shopee status is '
                            '"%(shopee_status)s" (%(error_code)s)%(req_info)s',
                            order_sn=order_sn,
                            shopee_status=shopee_status,
                            error_code=ex.error_code,
                            req_info=req_info,
                        ))
                    ) from ex
                else:
                    req_info = f' (request_id: {ex.request_id})' if ex.request_id else ''
                    raise UserError(self._translate(_lt(
                        'Shopee ship_order failed (%(error_code)s)%(req_info)s',
                        error_code=ex.error_code,
                        req_info=req_info,
                    ))) from ex

        for _attempt in range(3):
            track_res = self.get_tracking_number(order_sn)
            tracking_number = track_res.get('tracking_number') if isinstance(track_res, dict) else False
            if tracking_number:
                return [{'tracking': tracking_number, 'carrier': carrier_name}]
            time.sleep(1)

        raise_transient_error(
            self._bound_env(),
            self._translate(_lt(
                'Tracking number for order %(order_sn)s has not yet been allocated by carrier. Retrying...',
                order_sn=order_sn,
            )),
            seconds=60,
        )
