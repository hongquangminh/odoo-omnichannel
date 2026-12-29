# License OPL-1 or later (https://www.odoo.com/documentation/user/14.0/legal/licenses/licenses.html#odoo-apps).
# pylint: disable=abstract-method,no-member,protected-access,consider-merging-classes-inherited
# pylint: disable=too-many-locals,too-many-branches,too-many-statements
"""Order builder implementation from normalized order dictionary contract."""
from datetime import datetime
import logging
import unicodedata

from dateutil import parser
import pytz

from odoo import models
from odoo.fields import Command
from odoo.tools.float_utils import float_round

from ..exceptions import OmniError, OmniProductNotFound
from .sale_order import OMNI_PAYMENT_TYPES

_logger = logging.getLogger(__name__)


class OmniStore(models.Model):
    """Extend omni.store with normalized order builder logic and hooks."""

    _inherit = "omni.store"

    def _omni_create_product(self, line: dict):
        """Hook for channel modules to auto-create products. Default returns None."""
        self.ensure_one()
        del line

    def _omni_get_line_product(self, line: dict):
        """Resolve Odoo product for an order line item or raise OmniProductNotFound."""
        self.ensure_one()
        code = line.get("product_code") or line.get("id") or ""
        sku = line.get("sku") or ""
        product = self._omni_find_product(code, sku)
        if product:
            return product

        if self.auto_create_products:
            created = self._omni_create_product(line)  # pylint: disable=assignment-from-no-return
            if created:
                return created

        if self.fallback_product_id:
            return self.fallback_product_id

        ref = sku or code or ""
        name = line.get("name") or ""
        raise OmniProductNotFound(
            self.env._(
                "Product not found for line [%(ref)s] %(name)s on store %(store)s, "
                "and no fallback product configured.",
                ref=ref,
                name=name,
                store=self.name,
            )
        )

    def _omni_line_taxes(self, line: dict, data: dict, product=None):
        """Determine taxes for an order line. Hook for channel overrides."""
        self.ensure_one()
        del data
        if product is None:
            product = self._omni_get_line_product(line)
        if product and product.taxes_id:
            return product.taxes_id.filtered(lambda t: not t.company_id or t.company_id == self.company_id)
        return self.env["account.tax"]

    def _omni_discount_taxes(self, disc: dict, data: dict):
        """Determine taxes for an order-level discount line. Hook for channel overrides."""
        self.ensure_one()
        del disc, data
        return self.env["account.tax"]

    def _omni_prepare_order_line_vals(self, line: dict, data: dict) -> dict:
        """Prepare values dictionary for creating a sale.order.line."""
        self.ensure_one()
        raw_qty = line.get("qty")
        qty = float(raw_qty) if raw_qty is not None else 1.0
        if qty <= 0:
            raise OmniError(self.env._("Order line quantity must be greater than zero."))
        product = self._omni_get_line_product(line)
        code = line.get("product_code") or line.get("id") or ""
        sku = line.get("sku") or ""
        ref = sku or code or ""
        raw_name = line.get("name") or product.display_name or ""
        if product == self.fallback_product_id:
            line_name = f"[{ref}] {raw_name}" if ref else raw_name
        else:
            line_name = raw_name

        taxes = self._omni_line_taxes(line, data, product=product)
        return {
            "product_id": product.id,
            "name": line_name,
            "product_uom_qty": qty,
            "price_unit": float(line.get("price_unit") or 0.0),
            "tax_ids": [Command.set(taxes.ids)] if taxes else [Command.clear()],
            "omni_external_id": str(line.get("id") or "") if line.get("id") else False,
        }

    def _omni_get_or_create_carrier(self, carrier_name: str):
        """Look up carriers as the caller and elevate only fixed carrier creation for sync bots."""
        self.ensure_one()
        store = self.sudo(False)
        store.check_access("read")
        original_name = carrier_name.encode("utf-8", errors="ignore").decode().replace("\x00", "")
        normalized = unicodedata.normalize("NFKC", original_name)
        printable = "".join(
            char for char in normalized if char.isspace() or not unicodedata.category(char).startswith("C")
        )
        carrier_name = " ".join(printable.split())[:128].rstrip() or f"Shipping {store.id}"
        company_id = store.company_id.id
        carrier_model = store.env["delivery.carrier"]
        # Match legacy names created before normalization as well.
        carrier = carrier_model.search([
            ("name", "in", [carrier_name, original_name]),
            ("company_id", "in", [company_id, False]),
        ], limit=1)
        if carrier:
            return carrier

        shipping_product = store.shipping_product_id or store.fallback_product_id
        if not shipping_product:
            raise OmniError(
                store.env._(
                    "No shipping product configured on store %(store)s to create carrier %(carrier)s.",
                    store=store.name,
                    carrier=carrier_name,
                )
            )
        vals = {
            "name": carrier_name,
            "delivery_type": "fixed",
            "product_id": shipping_product.id,
            "company_id": company_id,
        }
        if store._omni_is_sync_bot():
            # Discard caller defaults before creating a carrier with elevated privileges.
            carrier = carrier_model.sudo().with_context({}, allowed_company_ids=[company_id]).create(vals)
            _logger.info("Sync user %s created delivery carrier %s for store %s", store.env.uid, carrier.id, store.id)
            return carrier.with_env(store.env)
        return carrier_model.create(vals)

    def _omni_payment_type_from(self, data: dict):
        """The payment type a channel parser classified, or False when absent or not a known value."""
        payment_type = data.get("payment_type")
        if payment_type in dict(OMNI_PAYMENT_TYPES):
            return payment_type
        if payment_type:
            _logger.warning("Order %s: ignoring unknown payment_type %r.", data.get("id"), payment_type)
        return False

    def _omni_prepare_order_vals(self, data: dict) -> dict:
        """Prepare values dictionary for creating sale.order."""
        self.ensure_one()
        customer_info = data.get("customer") or {}
        partner = self.env["res.partner"]._omni_find_or_create_partner(self, customer_info)

        shipping_info = data.get("shipping")
        if shipping_info and shipping_info != customer_info:
            partner_shipping = self.env["res.partner"]._omni_find_or_create_partner(
                self, shipping_info, parent_partner=partner, contact_type="delivery"
            )
        else:
            partner_shipping = partner

        billing_info = data.get("billing")
        if billing_info and billing_info != customer_info:
            if billing_info == shipping_info:
                partner_invoice = partner_shipping
            else:
                partner_invoice = self.env["res.partner"]._omni_find_or_create_partner(
                    self, billing_info, parent_partner=partner, contact_type="invoice"
                )
        else:
            partner_invoice = partner

        ref = str(data.get("ref") or data.get("id") or "")
        vals = {
            "partner_id": partner.id,
            "partner_shipping_id": partner_shipping.id,
            "partner_invoice_id": partner_invoice.id,
            "company_id": self.company_id.id,
            "omni_store_id": self.id,
            "omni_external_ref": ref,
            "client_order_ref": ref,
            "omni_payment_method": str(data.get("payment_method") or "") if data.get("payment_method") else False,
            "omni_payment_type": self._omni_payment_type_from(data),
        }

        if self.warehouse_id:
            vals["warehouse_id"] = self.warehouse_id.id
        if self.team_id:
            vals["team_id"] = self.team_id.id
        if self.user_id:
            vals["user_id"] = self.user_id.id

        date_val = data.get("date_order")
        if date_val:
            if isinstance(date_val, (int, float)):
                try:
                    ts = float(date_val)
                    if ts > 1e11:
                        ts /= 1000.0
                    vals["date_order"] = datetime.fromtimestamp(ts, tz=pytz.UTC).replace(tzinfo=None)
                except (ValueError, OverflowError, OSError):  # pylint: disable=except-pass
                    pass
            elif isinstance(date_val, str):
                try:
                    parsed = parser.parse(date_val)
                    if parsed.tzinfo is not None:
                        parsed = parsed.astimezone(pytz.UTC).replace(tzinfo=None)
                    vals["date_order"] = parsed
                except (ValueError, TypeError):  # pylint: disable=except-pass
                    pass
            elif isinstance(date_val, datetime):
                if date_val.tzinfo is not None:
                    date_val = date_val.astimezone(pytz.UTC).replace(tzinfo=None)
                vals["date_order"] = date_val

        currency_name = data.get("currency")
        if currency_name:
            currency = self.env["res.currency"].search([
                ("name", "=ilike", currency_name),
                ("active", "=", True),
            ], limit=1)
            if not currency:
                raise OmniError(
                    self.env._(
                        "Currency '%(currency)s' not found or inactive on store %(store)s.",
                        currency=currency_name,
                        store=self.name,
                    )
                )
            pricelist = self.env["product.pricelist"].search([
                ("currency_id", "=", currency.id),
                ("company_id", "in", [self.company_id.id, False]),
            ], limit=1)
            if pricelist:
                vals["pricelist_id"] = pricelist.id
            elif currency == self.company_id.currency_id:
                vals["pricelist_id"] = False
            else:
                raise OmniError(
                    self.env._(
                        "No pricelist found for currency '%(currency)s' and company '%(company)s' on store %(store)s.",
                        currency=currency.name,
                        company=self.company_id.name,
                        store=self.name,
                    )
                )

        return vals

    def _omni_create_order_discount_line_vals(self, order, data: dict, lines_vals: list) -> list[dict]:
        """Return create-values of the order-level discount lines (default: one line per discount, one tax).

        Hook for channel overrides. ``lines_vals`` holds the ``Command.create`` tuples of the product and
        per-product discount lines built so far (the order-level discounts are not part of it yet).
        """
        self.ensure_one()
        del order, lines_vals
        result = []
        for disc in data.get("discounts") or []:
            disc_amt = float(disc.get("amount") or 0.0)
            if disc_amt > 0:
                if not self.discount_product_id:
                    raise OmniError(
                        self.env._("Store %(store)s has no discount product configured.", store=self.name)
                    )
                disc_taxes = self._omni_discount_taxes(disc, data)
                result.append({
                    "product_id": self.discount_product_id.id,
                    "name": disc.get("name") or self.discount_product_id.display_name,
                    "product_uom_qty": 1.0,
                    "price_unit": -disc_amt,
                    "tax_ids": [Command.set(disc_taxes.ids)] if disc_taxes else [Command.clear()],
                })
        return result

    def _omni_prepare_price_difference_vals(self, order, diff: float, data: dict) -> dict | None:
        """Return create-values of the line that absorbs ``diff`` (channel total minus order total).

        Return ``None`` when the difference was absorbed some other way and no line must be created.
        Hook for channel overrides.
        """
        self.ensure_one()
        del order, data
        diff_product = (
            self.positive_price_difference_product_id if diff > 0
            else self.negative_price_difference_product_id
        ) or self.fallback_product_id
        if not diff_product:
            msg = (
                self.env._(
                    "Store %(store)s has no positive price difference product configured.",
                    store=self.name,
                )
                if diff > 0 else
                self.env._(
                    "Store %(store)s has no negative price difference product configured.",
                    store=self.name,
                )
            )
            raise OmniError(msg)
        return {
            "product_id": diff_product.id,
            "name": self.env._("Price difference"),
            "product_uom_qty": 1.0,
            "price_unit": diff,
            "tax_ids": [Command.clear()],
        }

    def _omni_post_create_order(self, order, data: dict) -> None:
        """Hook called immediately after order and all lines are created."""
        self.ensure_one()
        del order, data

    def _omni_allow_order_from_input(self, record):
        """Channel hook to validate the raw input after any refresh and before creating a sale order."""
        del record
        return True

    def _omni_create_order_from_input(self, record):
        """Create or update sale.order from raw input record."""
        self.ensure_one()
        store = self.with_company(self.company_id)
        if record.order_id:
            return record.order_id

        adapter = store._omni_get_adapter()
        if record.update_required:
            fresh_data = adapter.receive_order(record.name)
            if not fresh_data:
                raise OmniError(
                    store.env._("Order %(name)s no longer exists on the channel.", name=record.name)
                )
            record._omni_write_channel_data({
                "raw_data": store._omni_unwrap_order_data(fresh_data),
                "update_required": False,
            })

        if not store._omni_allow_order_from_input(record):
            return store.env['sale.order']

        data = adapter.parse_order(record._to_dict())

        order_vals = store._omni_prepare_order_vals(data)
        order_model = store.env["sale.order"]
        assignment = {}
        if store._omni_is_sync_bot():
            # Salespeople can only create their own orders and lines.
            salesperson = order_model.new(order_vals).user_id
            if salesperson and salesperson.id != store.env.uid:
                assignment = {"user_id": salesperson.id}
                if "team_id" in order_vals:
                    assignment["team_id"] = order_vals["team_id"]
                order_vals["user_id"] = store.env.uid
        order = order_model.create(order_vals)

        # Build order product lines and per-product discount lines
        lines_vals = []
        for line in data.get("lines") or []:
            line_vals = store._omni_prepare_order_line_vals(line, data)
            lines_vals.append(Command.create(line_vals))

            disc_amt = float(line.get("discount_amount") or 0.0)
            if disc_amt > 0:
                if not store.discount_product_id:
                    raise OmniError(
                        store.env._("Store %(store)s has no discount product configured.", store=store.name)
                    )
                disc_vals = {
                    "product_id": store.discount_product_id.id,
                    "name": store.env._(
                        "Discount: %s",
                        line_vals.get("name") or store.discount_product_id.display_name,
                    ),
                    "product_uom_qty": 1.0,
                    "price_unit": -disc_amt,
                    "tax_ids": line_vals.get("tax_ids") or [Command.clear()],
                    "omni_external_id": f"{line.get('id')}-discount" if line.get("id") else False,
                }
                lines_vals.append(Command.create(disc_vals))

        # Order-level discounts
        lines_vals += [
            Command.create(vals)
            for vals in store._omni_create_order_discount_line_vals(order, data, lines_vals)
        ]

        if lines_vals:
            order.write({"order_line": lines_vals})

        # Delivery line
        delivery_info = data.get("delivery") or {}
        carrier_name = delivery_info.get("carrier")
        shipping_amt = float(delivery_info.get("amount") or 0.0)
        if carrier_name or shipping_amt > 0:
            carrier = store._omni_get_or_create_carrier(carrier_name or f"{store.name} Shipping")
            order.set_delivery_line(carrier, shipping_amt)

        # Amount total difference correction line
        if "amount_total" in data and data.get("amount_total") is not None:
            expected_total = float(data["amount_total"])
            diff = float_round(
                expected_total - order.amount_total,
                precision_rounding=order.currency_id.rounding,
            )
            if not order.currency_id.is_zero(diff):
                diff_vals = store._omni_prepare_price_difference_vals(order, diff, data)
                if diff_vals:
                    store.env["sale.order.line"].create({"order_id": order.id, **diff_vals})

        # Hook for post creation customizations
        store._omni_post_create_order(order, data)

        # Cancelled orders are created and immediately set to cancelled state
        if data.get("is_cancelled"):
            order._action_cancel()
        elif data.get("status"):
            order._omni_set_status(data["status"], data.get("status_time"))

        # In the exact same job transaction: mapping and input record link
        order._omni_create_mapping(store, code=record.name, name=order.name)
        record._omni_write_channel_data({"order_id": order.id})
        if assignment:
            order.write(assignment)
        return order
