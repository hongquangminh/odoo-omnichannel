Shopee Escrow & Credit Notes — Odoo 20
======================================

Reconcile released Shopee funds against original invoices, credit notes and fees;
each order has one ``omni.shopee.escrow``. Depends on ``omni_shopee_return`` and
``account``. Tests never call the real API.

Required deployment checklist
-----------------------------

.. note::
   Steps 1–3 are adapted from ``integration_shopee_payment/README.rst`` (P/),
   **Operator Deployment & Setup Checklist**, at XEDAP commit ``7c945c2``.
   Legacy Orders Review is not ported because slice 2 has no migration/backfill.
   Steps 4–6 are new guidance for cron permissions and slice 2 deployment.

1. Create a **Shopee Wallet** bank journal. Before running slice 2 escrow,
   set the journal's Incoming Payments and Outgoing Payments accounts
   (``payment_account_id`` on each payment method) to the journal's default
   account (``1122`` in the Vietnamese deployment) so that slice 3B can reconcile
   the posted payments from the same start date. Configure the Shopee vendor,
   a **Shopee Provisional Payable** account of type ``liability_payable`` with
   reconciliation enabled, and an adjustment expense account. Separate fixed,
   service, transaction, AMS, shipping, return shipping and other fee accounts
   are optional; missing fee accounts fall back to the provisional payable.
   Account codes are not hard-coded.

2. In the store's order states, enable ``create_invoice`` / ``validate_invoice``
   as appropriate at ``SHIPPED`` (or ``TO_CONFIRM_RECEIVE``), and configure the
   invoice journal. **Do not add payment-registration flags to order states.**
   Slice 2 does not port XEDAP's ``register_payment`` / ``apply_advance_payment``
   constraints because those flags do not exist; automatic payments only go
   through escrow.

3. Under Store → Shopee → **Shopee Payment Settings**, select the journal,
   partner, fee/provisional accounts, adjustment account and
   ``shopee_escrow_start_date``. ``shop_tz`` must be correct: the start checkpoint
   is midnight on the shop date; payment and credit note dates also use the shop
   timezone, not the cron user's timezone. Check ``shopee_payment_tolerance``
   (default 1.0), ``shopee_escrow_wait_days`` (7 days) and
   ``shopee_auto_credit_note``. The two optional income accounts for goods kept
   by the customer (``shopee_return_allowance_account_id``) and goods actually
   received back (``shopee_return_goods_account_id``) must be different and
   belong to the same company; leave empty to retain the product income account.
   Do not enable ``shopee_escrow_sync_enabled`` until the steps below are complete.

4. **Before enabling escrow or return synchronization, assign a dedicated
   regular cron user other than OdooBot / uid=1.** Assign all three groups:
   ``omni_core.group_omni_user``, ``sales_team.group_sale_salesman_all_leads``
   (implies ``sales_team.group_sale_salesman`` and avoids *Personal Order Lines*
   ``AccessError`` on orders owned by other salesmen) and
   ``account.group_account_user``. Allowed companies must contain every company
   whose stores need processing. Ownership and sales team rules must let the
   user read and process all relevant original and return orders, not only their
   own. In Scheduled Actions, assign all three ``user_id`` fields to this user:

   * ``omni_shopee_payment.ir_cron_shopee_escrow`` — hourly.
   * ``omni_shopee_return.ir_cron_shopee_sync_returns`` — hourly, scanning 3 hours.
   * ``omni_shopee_return.ir_cron_shopee_sync_returns_daily`` — daily, scanning 7 days.

   Both cron entry points stop immediately and log exactly one ERROR per run
   when ``env.su=True``, including uid=1 and elevated regular users. They do not
   search stores, call APIs, write data or enqueue jobs. ``sudo(False)`` cannot
   disable uid=1's superuser privileges. XML ``noupdate="1"`` does not change
   ``user_id`` during an upgrade; check and reassign it on the actual database.
   XML does not automatically create any users or permissions.

5. **Before upgrading**, stop the relevant cron/workers and review all old
   pending Shopee ``queue.job`` records with stored ``su=True`` recordsets,
   including at least ``_shopee_sync_escrow``, ``_shopee_post_from_backlog``,
   ``_shopee_credit_note_safely``, ``_shopee_process_return`` and every job they
   create. Do not limit the review to a commit or only ``shopee_escrow:*``
   identities; that would miss backlog, credit note and return flows. Changing
   ``ir.cron.user_id`` does not fix stored job permissions. Keep evidence,
   cancel/clean those jobs through the operating procedure, and let an authorized
   regular user enqueue them again or reconcile manually. Never replay jobs
   carrying ``su=True`` directly. Only enable ``shopee_escrow_sync_enabled`` and
   return synchronization after checking the user, companies, new job permissions
   and queue configuration in step 6.

6. Configure the queue and sufficient workers in ``odoo.conf``::

      [queue_job]
      channels = root:4,root.shopee:2

   The escrow cron runs hourly: A discovers releases; B retries ``ready`` escrow;
   C catches up on credit notes; D checks returns after settlement. Stage C scans
   return orders with ``create_date`` in the **last 90 days** only; older returns
   need a manual credit note. Stage C also catches up when a warehouse user
   completes a receipt without Invoicing permissions, or a trigger encounters
   a busy lock.

Release discovery uses windows up to 14 days with a 24-hour overlap. If over
10,000 orders/hour cannot be split further, ``EscrowListingIncomplete`` is raised;
the checkpoint does not advance over the incomplete slice. Earlier complete
slices remain saved. Monitor warnings and resolve the blocked range before
continuing; never advance the cursor over a range that has not been fully scanned.

States and manual handling
--------------------------

.. note::
   Condensed from P/README.rst, **Escrow Lifecycle & States** and
   **Manual Actions & Safety Guards**, at ``7c945c2``; model names use ``omni.*``.

* ``pending``: not released; ``ready``: released, awaiting documents/refund evidence.
  After the configured wait or a difference beyond tolerance, it becomes ``to_review``.
* ``posted``: a payment with fees was created, or reconciliation only when the total
  is zero. Final figures and history are frozen; refund evidence updates separately
  without changing old entries. Fee lines link to ``move_line_id`` for slice 3.
* ``skipped``: original order missing or handled manually. **Retry** returns
  ``to_review`` to automatic processing; **Mark as Handled Manually** needs a reason.
* Only accounting managers may **Cancel Settlement** or **Reopen**. Cancellation
  removes only reconciliations belonging to that settlement; it refuses if the
  payment was reconciled with other documents or original reconciliations were
  removed manually. A reason and history are always recorded.
* **Return After Settlement** follows late credit notes still open; closing the
  credit note clears the flag/activity, and removing reconciliation may set it
  again. Accountants must review multiple post-release claw-backs together with
  the slice 3 wallet flow.
* Figures, links, states and fee lines are written only by the Shopee sync, the
  settlement and the buttons above, before settlement too: nobody can edit or
  create them directly. The review reason and the return-after-settlement flag
  stay editable. Reason windows open only for the user who created them.

Permissions and differences from XEDAP
--------------------------------------

**Omnichannel → Finance → Settle Escrow** and
**Accounting → Shopee Marketplace** are for accountants. Accountants
do not need Omnichannel permissions to process escrow; the internal helper only
reads accounting settings after checking the company, without granting access to
the store or its secrets. **Fetch Escrow** on sale orders requires both Omnichannel
and Accounting, plus read access to the store (approved behavior change). Salesmen
read escrow within their company but cannot read ``raw_data`` through the ORM;
raw figures on the form are restricted to accounting managers. Linked orders must
belong to the escrow company.

Scope and provenance
--------------------

OPL-1; Odoo 20 module author: Minh Hong. New content: cron user, old job cleanup,
discovery limits, permissions and menu paths. The source instruction to grant
Integration Manager to accountants is not ported. Wallet reconciliation, monthly
fee invoices, migration/backfill and a manual non-Shopee return wizard are outside
slice 2.
