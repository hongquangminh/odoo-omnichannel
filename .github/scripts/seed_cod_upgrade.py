"""Seed a database as it was before COD-01 (payment type and COD status did not exist) via odoo shell.

Run with the addons of the commit before COD-01. Everything is created through the ORM of that code, so the
rows look like the ones a production database holds. Names are made up; nothing here is real data.
"""
from odoo.fields import Command

env = globals()["env"]
company = env.company
shopee = env["omni.store"].create({"name": "COD upgrade Shopee", "channel": "shopee", "state": "draft"})
other = env["omni.store"].create({"name": "COD upgrade other", "channel": "none", "state": "draft"})
partner = env["res.partner"].create({"name": "COD upgrade customer"})
product = env["product.product"].create({"name": "COD upgrade product", "type": "service", "list_price": 100})


def order(store, order_sn, label, confirm=True, cancel=False):
    sale = env["sale.order"].create({
        "partner_id": partner.id, "company_id": company.id, "omni_store_id": store.id,
        "omni_payment_method": label,
        "order_line": [Command.create({"product_id": product.id, "product_uom_qty": 1, "price_unit": 100})],
    })
    if confirm:
        sale.action_confirm()
    if cancel:
        sale._action_cancel()
    sale._omni_create_mapping(store, order_sn)
    return sale


def fee(order_sn, serial, order_id=False):
    """A failed-delivery fee already booked by the wallet; ``order_id`` empty: booked before its order existed."""
    return env["omni.shopee.wallet.transaction"].create({
        "store_id": shopee.id, "transaction_id": f"COD-UPG-FSF-{serial}", "sequence_key": f"{serial:020d}",
        "create_time": "2026-11-20 03:00:00", "local_date": "2026-11-20",
        "transaction_type": "FSF_COST_PASSING_DEDUCT", "currency_id": company.currency_id.id, "amount": -10,
        "state": "booked", "ref_order_sn": order_sn, "order_id": order_id,
    })


released = order(shopee, "UPG-COD-RELEASED", "Cash on Delivery")
env["omni.shopee.escrow"].create({"store_id": shopee.id, "order_sn": "UPG-COD-RELEASED",
                                  "order_id": released.id, "state": "posted"})
order(shopee, "UPG-COD-WAITING", "COD")
order(shopee, "UPG-COD-VI", "  cash   ON delivery ")
failed = order(shopee, "UPG-COD-FAILED", "Cash on Delivery")
fee("UPG-COD-FAILED", 1, failed.id)
late = order(shopee, "UPG-COD-LATE", "Cash on Delivery")  # synchronized after its fee: the fee names no order
fee("UPG-COD-LATE", 2)
order(shopee, "UPG-COD-DRAFT", "Cash on Delivery", confirm=False)
order(shopee, "UPG-COD-CANCELLED", "Cash on Delivery", cancel=True)
order(shopee, "UPG-ONLINE-PAY", "ShopeePay")
order(shopee, "UPG-ONLINE-CARD", "Credit / Debit Card")
order(shopee, "UPG-UNKNOWN", "Shopee")
order(shopee, "UPG-UNKNOWN-EMPTY", False)
online_fee = order(shopee, "UPG-ONLINE-FSF", "ShopeePay")
fee("UPG-ONLINE-FSF", 3, online_fee.id)
order(other, "UPG-OTHER-STORE", "Cash on Delivery")  # not a Shopee order: left alone
env["sale.order"].create({"partner_id": partner.id, "company_id": company.id})  # not an omnichannel order
env.cr.commit()
