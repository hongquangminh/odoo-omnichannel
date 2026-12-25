# Omnichannel Normalized Order Contract

## Overview

The Omnichannel Order Contract defines the standard dictionary structure returned by channel adapters
(via `adapter.parse_order(raw_data)`) and consumed by the core order builder
(`omni.store._omni_create_order_from_input`).

This contract abstracts marketplace-specific nuances (Shopee, Lazada, TikTok Shop, etc.) into a consistent,
dictionary format that Odoo standard models (`sale.order`, `sale.order.line`, `res.partner`) can process
deterministically.

---

## Contract Schema

An order dictionary conforming to this contract contains the following keys:

```json
{
  "id": "241104ABC12345",
  "ref": "241104ABC12345",
  "date_order": "2026-11-04 10:30:00",
  "currency": "VND",
  "customer": {
    "id": "buyer_98765",
    "name": "Nguyen Van A",
    "street": "123 Nguyen Trai",
    "street2": null,
    "city": "Quan 1",
    "state": "Ho Chi Minh",
    "country_code": "VN",
    "zip": "70000",
    "phone": null,
    "email": null
  },
  "shipping": {
    "id": "buyer_98765",
    "name": "Nguyen Van A",
    "street": "123 Nguyen Trai",
    "street2": null,
    "city": "Quan 1",
    "state": "Ho Chi Minh",
    "country_code": "VN",
    "zip": "70000",
    "phone": null,
    "email": null
  },
  "billing": {
    "id": "buyer_98765",
    "name": "Nguyen Van A",
    "street": "123 Nguyen Trai",
    "street2": null,
    "city": "Quan 1",
    "state": "Ho Chi Minh",
    "country_code": "VN",
    "zip": "70000",
    "phone": null,
    "email": null
  },
  "lines": [
    {
      "id": "line_001",
      "product_code": "ITEM_1001_MODEL_2001",
      "sku": "BIKE-HELMET-RED",
      "name": "Bicycle Helmet - Red M",
      "qty": 2.0,
      "price_unit": 250000.0,
      "discount_amount": 50000.0
    }
  ],
  "delivery": {
    "carrier": "Shopee Express",
    "amount": 30000.0
  },
  "discounts": [
    {
      "name": "Voucher người bán Shopee",
      "amount": 20000.0
    }
  ],
  "amount_total": 460000.0,
  "payment_method": "ShopeePay",
  "payment_type": "online",
  "status": "READY_TO_SHIP",
  "status_time": "2026-11-04 10:35:00",
  "is_cancelled": false,
  "channel_data": {
    "order_sn": "241104ABC12345",
    "shopee_fulfillment_type": "fbm"
  }
}
```

---

## Field Specifications

### 1. Root Fields

| Field | Type | Required | Description |
|---|---|---|---|
| `id` | `str` | Yes | External unique order identifier (e.g. Shopee `order_sn`). |
| `ref` | `str` | Yes | External order reference displayed to users. Often identical to `id`. |
| `date_order` | `datetime` or `str` | Yes | UTC naive timestamp (or parseable string) when order was placed. |
| `currency` | `str` | Yes | ISO 3-letter currency code (e.g. `"VND"`, `"USD"`). |
| `customer` | `dict` | Yes | Buyer partner information (see Contact Schema below). |
| `shipping` | `dict` | No | Delivery address (see Contact Schema below). |
| `billing` | `dict` | No | Invoicing address (see Contact Schema below). |
| `lines` | `list[dict]` | Yes | List of order line items (see Line Schema below). |
| `delivery` | `dict` | No | Shipping carrier and delivery fee paid by buyer. |
| `discounts` | `list[dict]` | No | Order-level discount lines (e.g. seller-funded vouchers). |
| `amount_total` | `float` | Yes | Target order total for reconciliation after channel adjustments. It can differ from the buyer payment. |
| `payment_method` | `str` | No | Payment method label (e.g. `"COD"`, `"ShopeePay"`). |
| `payment_type` | `str` | No | Classification assigned by the channel parser: `"cod"`, `"online"` or `"unknown"`. Absent or any other value leaves `sale.order.omni_payment_type` empty (not classified). |
| `status` | `str` | Yes | Channel status code (e.g. `"READY_TO_SHIP"`, `"CANCELLED"`). |
| `status_time` | `datetime` or `str` or `None` | No | UTC naive timestamp when external status was updated. |
| `is_cancelled` | `bool` | Yes | `True` if order has been cancelled on the external channel. |
| `channel_data` | `dict` | No | Raw channel-specific attributes for channel overrides. |

### 2. Contact Schema (`customer`, `shipping`, `billing`)

| Field | Type | Description |
|---|---|---|
| `id` | `str` | Unique buyer ID on the external channel (used for `res.partner` mapping). |
| `name` | `str` or `None` | Partner display name. `None` if masked by marketplace. |
| `street` | `str` or `None` | Primary address line. `None` if masked. |
| `street2` | `str` or `None` | Secondary address line. `None` if masked. |
| `city` | `str` or `None` | City or district name. |
| `state` | `str` or `None` | State or province name (resolved against `res.country.state`). |
| `country_code` | `str` or `None` | ISO 2-letter country code (e.g. `"VN"`). |
| `zip` | `str` or `None` | Postal / ZIP code. |
| `phone` | `str` or `None` | Phone number. `None` if masked. |
| `email` | `str` or `None` | Email address. `None` if masked. |

> **Masking Rule**: Any value that is `None` or contains asterisks (e.g. `"****"`, `"+8490****123"`) must NEVER be written to `res.partner`. The core customer builder ignores masked values.

### 3. Line Schema (`lines`)

| Field | Type | Description |
|---|---|---|
| `id` | `str` | External line identifier (stored in `sale.order.line.omni_external_id`). |
| `product_code` | `str` | External product or variation code (e.g. Shopee item_id-model_id). |
| `sku` | `str` | Product SKU (matched against Odoo `product.product.default_code`). |
| `name` | `str` | Product name or variant description. |
| `qty` | `float` | Quantity ordered. |
| `price_unit` | `float` | Original unit price before line discounts. |
| `discount_amount` | `float` | Total line discount. If > 0, books a separate negative line. |

### 4. Delivery Schema (`delivery`)

| Field | Type | Description |
|---|---|---|
| `carrier` | `str` | Delivery carrier name (matched/created in `delivery.carrier`). |
| `amount` | `float` | Shipping fee charged to the buyer. |

### 5. Discounts Schema (`discounts`)

| Field | Type | Description |
|---|---|---|
| `name` | `str` | Discount description (e.g. `"Voucher người bán Shopee"`). |
| `amount` | `float` | Total discount amount (booked as negative line on `discount_product_id`). |

---

## Order Building Invariants

1. **Idempotency**: If `omni.input.record.order_id` is already set, `_omni_create_order_from_input` returns the existing order immediately without re-creating lines or mappings.
2. **Atomic Transaction**: The `sale.order`, its external mapping (`omni.external.mapping`), and `record.order_id` are written in the same database transaction.
3. **Discount Lines**: Line discounts are represented as negative lines using `store.discount_product_id` sharing the parent line's taxes.
4. **Delivery Line**: The shipping fee is recorded using standard Odoo delivery carrier mechanisms (`order.set_delivery_line`).
5. **Amount Total Reconciliation**: the difference between `sale.order.amount_total` and the contract's `amount_total` is prepared by the hook `store._omni_prepare_price_difference_vals(order, diff, data)`.
   - **Default behaviour (core)**: the hook returns a zero-tax line on the store's positive/negative price difference product, falling back to `fallback_product_id`; if none is configured the build fails with `OmniError`. The core hook ignores `price_difference_tolerance`.
   - **Channel override (Shopee with `shopee_multi_tax`)**: when `|diff| <= price_difference_tolerance` and the order has a taxed goods line, the hook adjusts the price of the largest taxed goods line. It books any remaining difference with the default zero-tax line and returns `None` if the adjustment fully reconciles the total. Above the tolerance, the hook uses the default zero-tax line and flags the order for VAT review. If the applicable difference product and fallback are both missing, the hook flags the order for review and returns `None` so the order is kept.
   - Order-level discounts follow the same pattern through `store._omni_create_order_discount_line_vals(order, data, lines_vals)`: the default is one line per discount on `discount_product_id`; a channel may split a discount across tax groups.
6. **Cancellation**: If `is_cancelled=True`, the order is created and immediately cancelled via `order._action_cancel()`, without advancing status workflows.
