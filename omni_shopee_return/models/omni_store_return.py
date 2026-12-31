# License OPL-1 or later (https://www.odoo.com/documentation/user/14.0/legal/licenses/licenses.html#odoo-apps).
# pylint: disable=consider-merging-classes-inherited
# pylint: disable=abstract-method,no-member,protected-access,too-many-locals,too-many-branches,too-many-statements
# pylint: disable=too-many-return-statements
# pylint: disable=import-error,no-name-in-module
"""Shopee return processing ported from XEDAP R/models/sale_integration.py at 7c945c2."""
import logging
import time

from markupsafe import Markup
from psycopg2 import IntegrityError
import psycopg2.errors

from odoo import api, fields, models
from odoo.exceptions import UserError, ValidationError

from odoo.addons.omni_shopee import const
from odoo.addons.omni_shopee.api.returns import validate_return_detail
from odoo.addons.omni_shopee.const import SHOPEE_RETURN_CREATABLE_STATUSES
from odoo.addons.omni_shopee.exceptions import ShopeeResponseFormatError, raise_transient_error

_logger = logging.getLogger(__name__)
SHOPEE_RETURN_FINAL_STATUSES = ('REFUND_PAID', 'CLOSED')
SHOPEE_RETURN_ORIGIN_WAIT_SECONDS = 300
SHOPEE_RETURN_ORIGIN_MAX_WAITS = 12


class OmniStore(models.Model):
    """Process return requests against existing original orders."""

    _inherit = 'omni.store'

    shopee_webhook_return = fields.Boolean(string='Return Webhook', default=True)

    shopee_auto_confirm_returns = fields.Boolean(
        string='Auto-Confirm Returns', default=False,
        help='Automatically confirm return sale orders if valid.',
    )
    shopee_return_dest_location_id = fields.Many2one(
        'stock.location', string='Return Destination Location', check_company=True,
        domain=[('usage', '=', 'internal')],
        help='Where returned goods are received, for warehouses with one-step delivery (ship_only).',
    )

    def _shopee_get_return_reason(self, detail):
        """Map Shopee return reason to omni.return.reason dynamically."""
        self.ensure_one()
        reason = (detail or {}).get('reason')
        if not reason:
            return self.env['omni.return.reason']
        code = 'SHOPEE_' + str(reason).upper()
        # Shared reason lookup is allowed by spec 4.5; never elevate the store or job.
        reason_sudo = self.env['omni.return.reason'].sudo().with_context(active_test=False).search(
            [('code', '=', code)], limit=1
        )
        if not reason_sudo:
            try:
                with self.env.cr.savepoint():
                    # Only shared reason creation requires elevation, never the store or job.
                    reason_sudo = self.env['omni.return.reason'].sudo().create({
                        'name': str(reason),
                        'code': code,
                    })
            except psycopg2.errors.UniqueViolation:
                raise_transient_error(
                    self.env,
                    self.env._('Concurrent return reason creation; retry in 10 seconds.'),
                    seconds=10,
                )
        # Drop reason-only elevation before returning to the ordinary order/job flow.
        return reason_sudo.sudo(False)

    @staticmethod
    def _shopee_return_tracking_vals(detail):
        return {
            'omni_shopee_return_refund_type': (detail or {}).get('return_refund_type') or False,
            'omni_shopee_reverse_logistics_status': (detail or {}).get('reverse_logistics_status') or False,
        }

    @staticmethod
    def _shopee_return_items(detail):
        if 'item' not in detail and 'items' not in detail:
            return None
        items = detail.get('item') or detail.get('items')
        return items if isinstance(items, list) else []

    def _shopee_update_return_order(self, existing, detail, status, solution, refund_amount):
        """Update existing Return SO fields, status, and cancellation."""
        origin = existing.omni_return_origin_id
        if not origin or origin._omni_to_external(self) != detail['order_sn'].strip():
            raise ShopeeResponseFormatError('get_return_detail', 'order_sn')
        old_status = existing.omni_shopee_return_status
        was_refund_paid = existing.omni_shopee_refund_paid
        # Sparse status updates must not erase evidence that goods are expected.
        write_vals = {
            key: value.strip() for key, value in self._shopee_return_tracking_vals(detail).items()
            if isinstance(value, str) and value.strip()
        }
        if solution:
            write_vals['omni_shopee_return_solution'] = solution
        if refund_amount is not None:
            write_vals['omni_shopee_refund_amount'] = refund_amount
            write_vals['omni_shopee_refund_amount_missing'] = False
        if write_vals:
            existing._shopee_with_return_data().write(write_vals)
        existing._shopee_set_return_status(status, refund_amount)
        items = self._shopee_return_items(detail)
        if items is not None:
            self._shopee_sync_return_quantities(existing, items)
        if status != 'CANCELLED':
            self._shopee_reprice_draft_return(existing)

        return_sn = existing.omni_shopee_return_sn
        if status == 'CANCELLED':
            self._shopee_safe_cancel(existing, str(return_sn))
            return existing

        if status == 'REFUND_PAID' and not was_refund_paid:
            if refund_amount is None and existing.omni_shopee_refund_amount_missing:
                body = self.env._('Shopee confirmed the refund (amount not provided).')
            else:
                disp_amount = refund_amount if refund_amount is not None else existing.omni_shopee_refund_amount
                body = self.env._(
                    'Shopee confirmed the refund: %(amount)s %(currency)s',
                    amount=disp_amount, currency=existing.currency_id.name,
                )
            existing.message_post(
                body=body,
                message_type='notification',
                subtype_xmlid='mail.mt_comment',
            )
        elif status == 'CLOSED' and old_status != 'CLOSED' and not was_refund_paid:
            existing.message_post(
                body=self.env._('Shopee closed return request %s without reporting a refund.', return_sn),
                message_type='notification',
                subtype_xmlid='mail.mt_comment',
            )
        if status in SHOPEE_RETURN_FINAL_STATUSES:
            self._shopee_check_refund_amount_mismatch(existing, refund_amount)
        self._shopee_after_return_sync(existing)
        return existing

    def _shopee_sync_return_quantities(self, order, items):
        lines_by_product = order.order_line.filtered(lambda line: not line.display_type).grouped('product_id')
        origin = order.omni_return_origin_id
        origin_lines = origin.order_line.filtered(lambda line: not line.display_type)
        quantities = self._shopee_return_item_quantities(origin_lines, items)
        if any(len(lines.product_uom_id) != 1 for lines in lines_by_product.values()):
            quantities = None
        current = {product: -sum(lines.mapped('product_uom_qty')) for product, lines in lines_by_product.items()}
        if quantities == current:
            return

        if order.state == 'draft' and quantities is not None and quantities.keys() == current.keys():
            updates = self._shopee_draft_return_qty_commands(
                origin, origin_lines, lines_by_product, quantities, current,
            )
            if updates is not None:
                # As on creation, the draft records the request and confirmation enforces the returnable limit.
                order.write({'order_line': updates})
                return

        alert_key = f'shopee_return_quantity_mismatch:{order.omni_shopee_return_sn}'
        if not self.env['mail.activity'].with_context(active_test=False).search_count([
            ('res_model', '=', order._name), ('res_id', '=', order.id), ('omni_alert_key', '=', alert_key),
        ]):
            order.activity_schedule(
                'mail.mail_activity_data_todo',
                summary=self.env._('Review Shopee return quantities'),
                user_id=order.user_id.id or self.env.user.id,
                omni_alert_key=alert_key,
            )

    def _shopee_after_return_sync(self, return_so):
        """Extension point after a Shopee return order was created or updated (no-op here)."""
        del return_so

    def _shopee_cancel_messages(self, order, reference):
        if order.omni_is_return:
            return {
                'blocked_body': Markup(self.env._(
                    '⚠️ <b>WARNING FROM SHOPEE:</b> Shopee cancelled the return request (Code: <code>%s</code>), '
                    'but the return receipt is already DONE. Urgently check and handle the package!'
                )) % reference,
                'blocked_note': self.env._(
                    'Shopee cancelled return request %s but the warehouse has already received the goods. Check '
                    'urgently!', reference,
                ),
                'blocked_summary': self.env._('Shopee Return Cancellation: %s', reference),
                'blocked_invoice_body': Markup(self.env._(
                    '⚠️ <b>WARNING FROM SHOPEE:</b> Shopee cancelled the return request (Code: <code>%s</code>), '
                    'but a credit note is already POSTED. Accounting must check and reverse the credit note!'
                )) % reference,
                'blocked_invoice_note': self.env._(
                    'Shopee cancelled return request %s but a credit note is already posted. Check and reverse the '
                    'credit note with accounting.', reference,
                ),
                'cancelled_body': Markup(self.env._(
                    "ℹ️ The return order and receipt have been automatically CANCELLED following Shopee's "
                    'cancellation notice (Code: <code>%s</code>).'
                )) % reference,
            }
        return super()._shopee_cancel_messages(order, reference)

    def _shopee_process_return(self, return_sn=None, origin_wait=0, detail=None):
        """Process Shopee return event. ``detail``: get_return_detail answer already fetched by the caller (replay),
        so that processing and the caller's conclusion read the same data."""
        self.ensure_one()
        self.check_access('read')
        self = self.with_company(self.company_id)  # pylint: disable=self-cls-assignment
        if not return_sn:
            _logger.warning("Shopee: empty return_sn received")
            return None

        try:
            if detail is None:
                detail = self.adapter.get_return_detail(return_sn)
            else:
                validate_return_detail(detail, return_sn)

            ordersn = detail['order_sn'].strip()
            status = detail.get('status')
            raw_solution = detail.get('return_solution')
            solution = self._shopee_normalize_return_solution(raw_solution)
            refund_amount = self._shopee_normalize_refund_amount(detail.get('refund_amount'))

            existing = self.env['sale.order'].search([
                ('omni_shopee_return_sn', '=', str(return_sn)),
                ('company_id', '=', self.company_id.id),
            ], limit=1)
            if existing:
                return self._shopee_update_return_order(existing, detail, status, solution, refund_amount)

            if status == 'CANCELLED':
                _logger.info("Shopee return %s: status is CANCELLED but no return order exists, skipping", return_sn)
                return None

            if status not in SHOPEE_RETURN_CREATABLE_STATUSES:
                _logger.info("Shopee return %s: status %s is not creatable, skipping", return_sn, status)
                return None

            origin = self._shopee_resolve_return_origin(return_sn, ordersn, origin_wait)
            if not origin:
                return None

            items = self._shopee_return_items(detail) or []
            matched_lines, unmatched = self._shopee_match_return_items(return_sn, origin, items)
            if not matched_lines:
                return None

            return_so, created = self._shopee_create_return_order(return_sn, origin, detail, matched_lines)
            if not created:
                return return_so

            self._shopee_finalize_return_order(return_so, return_sn, detail, unmatched)
            self._shopee_after_return_sync(return_so)
            return return_so

        except Exception as ex:  # pylint: disable=broad-exception-caught
            self._omni_reraise_if_transient(ex)
            raise

    def _shopee_resolve_return_origin(self, return_sn, ordersn, origin_wait):
        """Return phase lookup: resolve the original order of a Shopee return.

        Returns ``None`` when the return must be skipped or held until the origin order exists."""
        origin = self.env['sale.order']._omni_from_external(self, ordersn, raise_error=False)
        if not origin:
            if self._shopee_hold_return_for_skipped_origin(return_sn, ordersn):
                return None
            order_data = self.adapter.get_order_detail(ordersn)
            outcome, _record, reason = self._omni_import_order_if_eligible(
                ordersn, order_data.get('order_status'), order_detail=order_data)
            if reason in ('before_cutover', 'unknown_create_time'):
                self._shopee_hold_return_for_skipped_origin(return_sn, ordersn)
            if outcome in ('existing', 'queued'):
                self._shopee_wait_for_return_origin(return_sn, ordersn, origin_wait)
            else:
                _logger.info("Shopee return origin import rejected: %s", reason)
            return None

        if origin.state == 'cancel':
            _logger.info(
                "Shopee return %s: origin order %s is cancelled, skipping return creation", return_sn, origin.name
            )
            return None
        return origin

    def _shopee_match_return_items(self, return_sn, origin, items):
        """Return phase matching: allocate the requested items on the origin order lines.

        Posts a warning on the origin order when none of the items match; returns
        ``(matched_lines, unmatched)``."""
        matched_lines = {}
        unmatched = []
        origin_lines = origin.order_line.filtered(lambda line: not line.display_type)

        for item in items:
            quantity = self._shopee_return_item_quantity(item)
            matching_lines = quantity and self._shopee_match_return_item(origin_lines, item)
            if matching_lines and len(matching_lines.product_id) == 1:
                # shortcut: allocate same-product units in line order; match item prices for finer refunds.
                spread = self._shopee_spread_return_qty(matching_lines, quantity, matched_lines)
                for line, qty in spread.items():
                    matched_lines[line] = matched_lines.get(line, 0) + qty
            else:
                unmatched.append(item)

        if not matched_lines:
            summary = self.env._('Shopee Cancellation/Return Mismatch: %s', return_sn)
            alert_key = f'shopee_return_mismatch:{return_sn}'
            existing_activity = self.env['mail.activity'].with_context(active_test=False).search_count([
                ('res_model', '=', origin._name),
                ('res_id', '=', origin.id),
                ('omni_alert_key', '=', alert_key),
            ])
            if not existing_activity:
                origin.message_post(
                    body=Markup(self.env._(
                        '⚠️ <b>WARNING FROM SHOPEE:</b> Received a return request (Code: <code>%s</code>), '
                        'but none of its items match the order details.'
                    )) % return_sn,
                    message_type='notification',
                    subtype_xmlid='mail.mt_comment',
                )
                origin.activity_schedule(
                    'mail.mail_activity_data_todo',
                    summary=summary,
                    note=self.env._('Check Shopee return request with unmatched items: %s', return_sn),
                    user_id=origin.user_id.id or self.env.user.id,
                    omni_alert_key=alert_key,
                )
        return matched_lines, unmatched

    def _shopee_create_return_order(self, return_sn, origin, detail, matched_lines):
        """Return phase creation: build and create the return order from the matched lines.

        Returns ``(return_so, created)``; ``created`` is ``False`` when a concurrently created return order was
        recovered and updated instead."""
        status = detail.get('status')
        solution = self._shopee_normalize_return_solution(detail.get('return_solution'))
        refund_amount = self._shopee_normalize_refund_amount(detail.get('refund_amount'))
        reason_sudo = self._shopee_get_return_reason(detail)
        net_prices = self._shopee_return_net_unit_prices(origin)
        vals = {
            'omni_is_return': True,
            'omni_return_origin_id': origin.id,
            'company_id': origin.company_id.id,
            'partner_id': origin.partner_id.id,
            'partner_shipping_id': origin.partner_shipping_id.id,
            'partner_invoice_id': origin.partner_invoice_id.id,
            'currency_id': origin.currency_id.id,
            'pricelist_id': origin.pricelist_id.id,
            'warehouse_id': origin.warehouse_id.id,
            'team_id': origin.team_id.id,
            'user_id': origin.user_id.id,
            'omni_return_reason_id': reason_sudo.id if reason_sudo else False,
            'omni_shopee_return_dest_location_id': self.shopee_return_dest_location_id.id or False,
            'omni_shopee_return_sn': str(return_sn),
            'omni_shopee_return_solution': solution or 'REFUND_ONLY',
            'omni_shopee_refund_amount': refund_amount if refund_amount is not None else 0.0,
            'omni_shopee_refund_amount_missing': refund_amount is None,
            **self._shopee_return_tracking_vals(detail),
            'omni_store_id': False,
            'order_line': [
                (0, 0, {
                    'omni_origin_line_id': line.id,
                    'product_id': line.product_id.id,
                    'product_uom_id': line.product_uom_id.id,
                    'product_uom_qty': -qty,
                    'price_unit': net_prices.get(line, line.price_unit),
                    'discount': 0.0 if line in net_prices else line.discount,
                    'tax_ids': [(6, 0, line.tax_ids.ids)],
                })
                for line, qty in matched_lines.items()
            ],
        }
        try:
            with self.env.cr.savepoint():
                return_so = self.env['sale.order']._shopee_with_return_data().create(vals)
                return_so = return_so.with_env(self.env)  # the grant ends with the creation
                return_so._shopee_set_return_status(status, refund_amount)
        except (IntegrityError, ValidationError) as ex:
            existing = self.env['sale.order'].search([
                ('omni_shopee_return_sn', '=', str(return_sn)),
                ('company_id', '=', self.company_id.id),
            ], limit=1)
            if existing:
                _logger.info("Shopee return %s: concurrent creation detected, recovered via savepoint", return_sn)
                return self._shopee_update_return_order(existing, detail, status, solution, refund_amount), False
            if isinstance(ex, IntegrityError):
                raise_transient_error(
                    self.env,
                    self.env._(
                        'Shopee return request %s: concurrent order creation detected; will retry in a new '
                        'transaction.', return_sn,
                    ),
                    seconds=10,
                )
            raise

        text_reason = detail.get('text_reason') or detail.get('reason') or ''
        tracking_number = (
            detail.get('tracking_number')
            or (detail.get('return_shipment') or {}).get('tracking_number')
            or ''
        )
        chatter_body = Markup(self.env._(
            'Return order created from Shopee (Request code: <code>%(sn)s</code>).<br/>• Reason: '
            '%(reason)s<br/>• Return tracking number: %(tracking)s'
        )) % {
            'sn': return_sn,
            'reason': text_reason or self.env._('None'),
            'tracking': tracking_number or self.env._('None'),
        }
        if refund_amount is not None:
            # An unknown amount is left out rather than shown as "Expected refund: 0".
            chatter_body += Markup(self.env._('<br/>• Expected refund: %(amount)s %(currency)s')) % {
                'amount': refund_amount,
                'currency': return_so.currency_id.name,
            }
        return_so.message_post(body=chatter_body)
        origin.message_post(
            body=Markup(self.env._(
                'Created return order <a href=# data-oe-model=sale.order data-oe-id=%(id)d>%(name)s</a> for '
                'the Shopee return request (Code: <code>%(sn)s</code>).'
            )) % {'id': return_so.id, 'name': return_so.name, 'sn': return_sn}
        )
        if status in SHOPEE_RETURN_FINAL_STATUSES:
            self._shopee_check_refund_amount_mismatch(return_so, refund_amount)
        return return_so, True

    def _shopee_finalize_return_order(self, return_so, return_sn, detail, unmatched):
        """Return phase finalization: auto-confirm when eligible, otherwise schedule the manual handling activity."""
        status = detail.get('status')
        solution = self._shopee_normalize_return_solution(detail.get('return_solution'))
        auto_confirm = False
        skip_reason = ""

        if self.shopee_auto_confirm_returns:
            if solution != 'RETURN_AND_REFUND':
                skip_reason = self.env._('The REFUND_ONLY solution does not create stock transfers and '
                                         'requires manual handling.')
            elif status in SHOPEE_RETURN_FINAL_STATUSES:
                skip_reason = self.env._(
                    'Status %s is a terminal Shopee status; keeping the order in draft.', status,
                )
            elif status not in ('ACCEPTED', 'PROCESSING'):
                skip_reason = self.env._('Status %s is not eligible for automatic confirmation.', status)
            elif unmatched:
                skip_reason = self.env._('Some return request items are unmatched.')
            else:
                return_lines = return_so.order_line.filtered(
                    lambda line: not line.display_type and line.product_id.type != 'service'
                )
                try:
                    return_lines._omni_validate_return_quantity_limit()
                    auto_confirm = True
                except ValidationError as e:
                    skip_reason = self.env._('Return quantity validation failed: %s', str(e))
        else:
            skip_reason = self.env._('Automatic return order confirmation is disabled in the integration '
                                     'settings.')

        if auto_confirm:
            try:
                with self.env.cr.savepoint():
                    return_so.action_confirm()
            except Exception as ex:  # pylint: disable=broad-exception-caught
                self._omni_reraise_if_transient(ex)
                _logger.warning("Shopee return auto-confirm failed; kept in draft (%s).", type(ex).__name__)
                error = str(ex) if isinstance(ex, UserError) else type(ex).__name__
                return_so._omni_auto_confirm_failed_activity(return_sn, error)
        else:
            if unmatched:
                note = self.env._('Draft return order needs review (some items are unmatched): %s', skip_reason)
            else:
                note = self.env._('Draft return order needs manual handling: %s', skip_reason)

            return_so.activity_schedule(
                'mail.mail_activity_data_todo',
                summary=self.env._('Process Shopee Return: %s', return_sn),
                note=note,
                user_id=return_so.user_id.id or self.env.user.id
            )

    @api.model
    def _cron_shopee_sync_returns(self, hours_back=168):
        if not self._omni_cron_user_is_safe(
                'omni_shopee_return.ir_cron_shopee_sync_returns, '
                'omni_shopee_return.ir_cron_shopee_sync_returns_daily'):
            return False
        integrations = self.search([('channel', '=', 'shopee'), ('state', '=', 'active')])
        for integration in integrations:
            try:
                with self.env.cr.savepoint():
                    integration.with_company(integration.company_id)._shopee_sync_returns(hours_back=hours_back)
            except Exception as ex:  # pylint: disable=broad-exception-caught
                # The next cron retries this shop; preserve other shops' queued work.
                _logger.warning("Shopee return sync failed for store %s (%s).", integration.id, type(ex).__name__)
                integration._shopee_return_cron_handle_error(ex)
            else:
                integration._shopee_return_cron_reset_failures()
        return None

    def _shopee_return_cron_fail_key(self):
        return f'omni_shopee_return.cron_fail_count.{self.id}'

    def _shopee_return_cron_reset_failures(self):
        """Clear the consecutive return-cron failure counter after a clean run (#147)."""
        # sudo: technical cron failure counter stored in ir.config_parameter per store.
        param = self.env['ir.config_parameter'].sudo().search([('key', '=', self._shopee_return_cron_fail_key())],
                                                              limit=1)
        if param:
            param.unlink()

    def _shopee_return_cron_handle_error(self, ex):
        """Record deduplicated auth or repeated-failure alerts outside the rolled-back savepoint (#147)."""
        self.ensure_one()
        if self._shopee_is_auth_error(ex):
            self._shopee_warn_auth_error(ex)
            return
        # sudo: technical cron failure counter stored in ir.config_parameter per store.
        icp = self.env['ir.config_parameter'].sudo()
        key = self._shopee_return_cron_fail_key()
        param = icp.search([('key', '=', key)], limit=1)
        raw = (param.value or '') if param else ''
        count = (int(raw) if raw.isdecimal() else 0) + 1
        if param:
            param.write({'value': str(count)})
        else:
            icp.create({'key': key, 'value': str(count)})
        if count >= 3:
            self._omni_alert(
                summary=self.env._('Shopee return sync failed repeatedly'),
                note=self.env._(
                    'Shopee return sync failed %(count)s times in a row (%(err)s).',
                    count=count,
                    err=type(ex).__name__,
                ),
                key='shopee_return_sync_error',
            )

    def _shopee_sync_returns(self, hours_back=168, start_page=0, update_time_from=None, update_time_to=None):
        """Reconcile Shopee returns; past the page cap, a follow-up job continues over the same time window."""
        self.ensure_one()
        self.check_access('read')
        self = self.with_company(self.company_id)  # pylint: disable=self-cls-assignment
        update_time_to = int(time.time() if update_time_to is None else update_time_to)
        update_time_from = int(update_time_to - int(hours_back * 3600) if update_time_from is None
                               else update_time_from)
        page_no = max(int(start_page or 0), 0)
        more = True
        max_pages = const.RETURN_LIST_MAX_PAGES
        end_page = page_no + max_pages
        while more and page_no < end_page:
            returns_data, more = self.adapter.get_return_list(
                page_no=page_no,
                page_size=const.RETURN_LIST_PAGE_SIZE,
                update_time_from=update_time_from,
                update_time_to=update_time_to,
            )
            if more and not returns_data:
                _logger.warning("Shopee return sync for store %s: page %s is empty but more=True, stopping.",
                                self.id, page_no)
                return
            for item in returns_data:
                return_sn = item.get('return_sn')
                if not return_sn:
                    continue
                self.with_company(self.company_id).with_delay(
                    identity_key=f'shopee_return:{self.id}:{return_sn}',
                    description=f'{self.name}: Shopee Process Return {return_sn}',
                    channel='root.shopee',
                )._shopee_process_return(return_sn=return_sn)
            page_no += 1
        if more:
            self.sudo(False).with_company(self.company_id).with_delay(
                identity_key=f'shopee_return_sync:{self.id}:{update_time_from}:{update_time_to}:{page_no}',
                description=f'{self.name}: Shopee Return reconcile (from page {page_no})',
                channel='root.shopee',
            )._shopee_sync_returns(
                start_page=page_no, update_time_from=update_time_from, update_time_to=update_time_to)
