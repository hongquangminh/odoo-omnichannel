Shopee Returns & Refunds — Odoo 20
==================================

A return is a ``sale.order`` with ``omni_is_return=True``, negative quantities,
and links to the original order and lines. The module depends on ``omni_shopee``
and ``sale_stock``; the return foundation is new and does not depend on ``a1_sale_return``.

Configuration
-------------

.. note::
   Adapted from ``integration_shopee_return/README.rst`` (R/), section
   **Configuration**, at XEDAP commit ``7c945c2``. Field names, screens and
   webhook paths are adapted to Odoo 20 slice 2.

1. **Before enabling return synchronization**, create a regular cron user other
   than OdooBot / uid=1, with all three groups: ``omni_core.group_omni_user``,
   ``sales_team.group_sale_salesman_all_leads`` (implies
   ``sales_team.group_sale_salesman`` and avoids *Personal Order Lines*
   ``AccessError`` on orders owned by other salesmen) and
   ``account.group_account_user``.
   Allowed companies must include the companies of the stores. Ownership and
   sales team rules must allow processing all relevant original and return orders.
   Assign this user to ``user_id`` in Scheduled Actions:

   * ``omni_shopee_return.ir_cron_shopee_sync_returns`` — hourly, scanning 3 hours.
   * ``omni_shopee_return.ir_cron_shopee_sync_returns_daily`` — daily, scanning 7 days.
   * ``omni_shopee_payment.ir_cron_shopee_escrow`` — hourly, if payment is installed.

   Both cron entry points stop immediately and log one ERROR per run when
   ``env.su=True`` (uid=1 or an elevated regular user), before searching stores,
   calling the API, writing data or enqueueing jobs. XML ``noupdate="1"`` does
   not change ``user_id`` on upgrade; check and assign it on the actual database.
   Before restarting workers or synchronization, complete deployment checklist
   step 5 in the `payment README <../omni_shopee_payment/README.rst>`_: review
   all old pending Shopee ``queue.job`` records whose stored recordsets have
   ``su=True``, including returns and jobs they create. Do not filter only by
   ``shopee_escrow:*`` identity. Changing ``ir.cron.user_id`` does not fix stored
   jobs; keep evidence, cancel/clean them through the operating procedure, then
   let an authorized regular user enqueue them again or reconcile manually.
   When payment is installed, also complete its queue configuration checklist.

2. In the Omnichannel Shopee store, configure:

   * ``shopee_auto_confirm_returns``: automatically confirm valid return orders.
   * ``shopee_return_dest_location_id``: internal return destination belonging to
     the store company and location tree of a warehouse with one-step delivery.
     Multi-step warehouses use the standard receipt route.
   * ``shopee_webhook_return``: receive return request updates.
   * ``shop_tz``: the shop's actual timezone, e.g. ``Asia/Ho_Chi_Minh``.

3. Enable Push Code 29 in Shopee Open Platform, using either URL:

   * ``https://<domain>/omni/shopee/webhook``
   * ``https://<domain>/omni/shopee/webhook/<store_id>``

   Each domain must select exactly one database through ``dbfilter``.
   The signature and Push secret must match the store configuration.

Operations
----------

.. note::
   Adapted from R/README.rst, **Operational Guidelines**, at ``7c945c2``:
   queue, return requests waiting for their original order, and review activities.

Jobs run on ``root.shopee``. Configure ``odoo.conf``::

   [queue_job]
   channels = root:4,root.shopee:2

The hourly cron scans 3 hours; the daily cron rescans 7 days. Order status
``TO_RETURN`` starts a 2-hour reconciliation. Requests missing their original
order are remembered in ``omni.shopee.order.skipped.return`` and replayed when
the original arrives, even outside the 7-day window; monitor the explicit
``pending`` / ``done`` / ``closed`` outcome.

When review is needed, check products, delivered quantities and quantities already
returned before manual confirmation. ``REFUND_ONLY`` orders and requests already
in a terminal status when first imported stay in draft to avoid fictitious stock.
``CLOSED`` alone does not prove a refund; ``omni_shopee_refund_paid`` is set only
after ``REFUND_PAID`` and never cleared. Cancellation after a completed return
receipt does not cancel received stock; it creates an operator warning.

Only the Shopee return sync writes the return number, solution, refund type,
reverse logistics status, refund amount and refund evidence. The return flag,
original order and return reason stay editable for returns entered by hand.

With ``omni_shopee_payment``, warehouse users without Invoicing permissions only
complete the receipt; cron Stage C creates the credit note later without a
permission-error activity. Stage C scans return orders created in the last
90 days only; older returns need a manually created credit note. Before go-live,
complete the cron user, company and old queue.job checklist in
``omni_shopee_payment/README.rst``.

Approved differences from XEDAP
-------------------------------

Payment-registration flags by order status are not ported: slice 2 has no such
flags, and automatic payments go through escrow. **Fetch Escrow** requires both
Omnichannel and Accounting permissions and read access to the store. Accountants
use **Accounting → Shopee Marketplace** without Omnichannel permissions.

License and scope
-----------------

OPL-1; Odoo 20 module author: Minh Hong. Ported content cites its source in each
section; source Dependencies/Authors/Changelog sections are not ported. Migration,
backfill, a manual return wizard for non-Shopee orders, wallet reconciliation and
monthly fee invoices are outside this module's scope.
