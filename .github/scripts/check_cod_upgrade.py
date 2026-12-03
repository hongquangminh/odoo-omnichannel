"""Check the COD-01 upgrade of the database seeded by seed_cod_upgrade.py, via odoo shell on the new code."""
env = globals()["env"]
SaleOrder = env["sale.order"].sudo()
Transaction = env["omni.shopee.wallet.transaction"].sudo()


def state(order_sn):
    mapping = env["omni.external.mapping"].search([("res_model", "=", "sale.order"), ("code", "=", order_sn)])
    assert len(mapping) == 1, order_sn
    order = SaleOrder.browse(mapping.res_id)
    return order.omni_payment_type, order.omni_cod_status


expected = {
    "UPG-COD-RELEASED": ("cod", "released"),
    "UPG-COD-WAITING": ("cod", "waiting_release"),
    "UPG-COD-VI": ("cod", "waiting_release"),
    "UPG-COD-FAILED": ("cod", "failed_loss"),
    "UPG-COD-LATE": ("cod", "failed_loss"),
    "UPG-COD-DRAFT": ("cod", False),
    "UPG-COD-CANCELLED": ("cod", "cancelled"),
    "UPG-ONLINE-PAY": ("online", False),
    "UPG-ONLINE-CARD": ("online", False),
    "UPG-UNKNOWN": ("unknown", False),
    "UPG-UNKNOWN-EMPTY": ("unknown", False),
    "UPG-ONLINE-FSF": ("online", False),
    "UPG-OTHER-STORE": (False, False),
}
actual = {order_sn: state(order_sn) for order_sn in expected}
assert actual == expected, actual

# the raw label is untouched; orders outside Shopee and not omnichannel are not classified
assert SaleOrder.search([("omni_payment_method", "=", "Cash on Delivery"), ("omni_payment_type", "=", "cod")])
assert not SaleOrder.search([("omni_store_id", "=", False), ("omni_payment_type", "!=", False)])

# the escrow follows its order
escrow = env["omni.shopee.escrow"].sudo().search([("order_sn", "=", "UPG-COD-RELEASED")])
assert (escrow.omni_payment_type, escrow.omni_cod_status) == ("cod", "released"), escrow

# a fee booked before its order was known is linked to the order, the others keep theirs
late = Transaction.search([("transaction_id", "=", "COD-UPG-FSF-2")])
assert late.order_id.name and late.ref_order_sn == "UPG-COD-LATE", late.order_id
assert Transaction.search([("transaction_id", "=", "COD-UPG-FSF-1")]).order_id
assert Transaction.search_count([("transaction_type", "=", "FSF_COST_PASSING_DEDUCT"), ("order_id", "=", False)]) == 0

# history raises no alert
assert not env["mail.activity"].sudo().search([("omni_alert_key", "=", "cod_fsf_failed_delivery")])

versions = {module.name: module.latest_version for module in env["ir.module.module"].search([
    ("name", "in", ["omni_core", "omni_shopee_payment", "omni_shopee_wallet"]), ("state", "=", "installed")])}
assert set(versions) == {"omni_core", "omni_shopee_payment", "omni_shopee_wallet"}, versions
print("COD-01 upgrade check passed:", versions)
