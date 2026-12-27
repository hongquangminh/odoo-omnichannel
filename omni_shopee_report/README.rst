Shopee Profit and Loss Report — Odoo 20
========================================

Read-only, real-time profit and loss report per Shopee store, period, and order,
backed by the PostgreSQL view ``omni.shopee.pnl.report``. Depends on
``omni_shopee_payment``, ``omni_shopee_return``, and ``omni_shopee_wallet``.
There is **no cron** and no background job.

Anti-double-counting rules
--------------------------

From ``REPORT_QUERY`` in ``models/omni_shopee_pnl_report.py``:

* Escrow fee lines are the only source of marketplace fees (never the monthly
  fee invoice).
* Returns come from return orders only (never escrow ``seller_return_refund`` or
  the wallet claw-back).
* The wallet contributes only ``T_FSF``, positive adjustment (``T_ADJ_CENTER``),
  and return compensation (``T_RETURN_COMP``) — never ``ESCROW_VERIFIED_*``,
  ``WITHDRAWAL_*``, rows before the opening date, or non-manual skips.
* ``omni.shopee.escrow.cost_of_goods_sold`` is Shopee's goods value, not the
  stock cost, and is never read.

Unlinked wallet rows share the view's integer ``id`` space with sold orders via
``WALLET_ROW_OFFSET = 2 ** 30`` (see tracking issue #313 for scale monitoring).

Dashboard and report reconciliation example
-------------------------------------------

The **Sales Overview Dashboard** (``omni_core``) and this report use different bases on
purpose, so their totals are not expected to match:

* The dashboard sums ``amount_total`` (VAT included) by order date in the
  **user's time zone**.
* This report uses revenue without VAT, dated by the posted invoice, or by the
  order date in the **store time zone** (``shop_tz``) while no invoice is posted.
  It then deducts returns, marketplace fees, and COGS.

Example: one delivered order with 10% VAT. Its invoice is posted with the date 2026-12-02,
then its escrow is settled. ``shop_tz`` is ``Asia/Ho_Chi_Minh`` and the user's time zone
is UTC.

* Order date: 2026-12-01 18:00 UTC, which is 2026-12-02 01:00 in the store.
* Goods without VAT 100,000 VND + VAT 10,000 VND = ``amount_total`` 110,000 VND.
* Escrow fees: 15,000 VND. COGS: 60,000 VND.
* The dashboard shows 110,000 VND on **2026-12-01**.
* This report shows net revenue of 100,000 VND and net profit of
  100,000 - 15,000 - 60,000 = 25,000 VND on **2026-12-02**.
* Before the invoice is posted, the escrow cannot be settled. This report then deducts
  no escrow fees and shows a net profit of 100,000 - 60,000 = 40,000 VND.

Menus and permissions
---------------------

From ``security/security.xml``, ``security/ir.access.csv``, and
``views/menus.xml``:

* Group ``omni_shopee_report.group_omni_report_user`` (*Profit and Loss Report*):
  read-only access to ``omni.shopee.pnl.report``, restricted to allowed
  companies (``[('company_id', 'in', company_ids)]``). It deliberately does
  **not** imply ``omni_core.group_omni_user``.
* ``account.group_account_manager`` implies
  ``omni_shopee_report.group_omni_report_user``, so accounting managers can read
  the report without being granted store access.
* Menu entries (same action, both for ``omni_shopee_report.group_omni_report_user``):

  * **Omnichannel → Finance → Profit and Loss by Store**
  * **Accounting → Reporting → Shopee Profit and Loss**

License
-------

OPL-1; Odoo 20 module author: Minh Hong.
