Omnichannel Shopee Profit and Loss Report
=========================================

SQL view report (``omni.shopee.pnl.report``) showing profit and loss per Shopee store, period and sold order (plus wallet entries without a linked order) in company currency.

Scope and conventions
---------------------

- **Revenue basis:** ex-VAT (untaxed subtotals) minus seller discounts and returns.
- **Period date:** posted invoice date, falling back to order date in the store timezone (``shop_tz``) when no posted invoice exists.
- **Marketplace fees:** taken from Shopee escrow (VAT-inclusive as deducted by Shopee).
- **Missing data flags:** ``unsettled_escrow`` marks orders without a settled escrow yet; ``missing_cogs`` marks orders without a valued stock move.
- **Wallet rows:** wallet entries without a sold order appear with ``source='wallet'`` so they still count toward store profit.

Dashboard vs P&L reconciliation example
---------------------------------------

The **Sales Overview Dashboard** (``omni_core``) and the **Shopee P&L Report** (``omni_shopee_report``) intentionally use different bases:

- **Sales Overview Dashboard:** gross order totals (VAT-inclusive ``amount_total``), grouped and FX-converted in the **user's timezone** (``env.tz``).
- **Shopee P&L Report:** ex-VAT revenue, period-dated in the **store timezone** (``shop_tz``) or invoice date, net of returns, marketplace fees and COGS.

Example (single domestic order with 10% VAT, ``shop_tz = Asia/Ho_Chi_Minh``, user ``env.tz = UTC``):

- Order placed ``2026-12-01 18:00 UTC`` (``2026-12-02 01:00`` in ``shop_tz``).
- Goods ex-VAT: ``100,000`` VND; VAT 10%: ``10,000`` VND; ``amount_total``: ``110,000`` VND.
- Escrow fees: ``15,000`` VND; COGS: ``60,000`` VND.
- **Dashboard** shows ``110,000`` VND on **2026-12-01** (VAT-inclusive, ``env.tz``).
- **P&L** shows ``100,000`` VND revenue, ``-15,000`` VND fees, ``-60,000`` VND COGS = ``25,000`` VND profit on **2026-12-02** (ex-VAT, ``shop_tz``).
