Shopee Wallet Reconciliation — Odoo 20
======================================

Synchronize the Shopee seller wallet of each store, keep a gap-free ledger of its
transactions and book every one of them against the documents of slice 2: escrow
payments, credit notes, wallet entries, withdrawals and, when nothing else fits,
a suspense account for review. Depends on ``omni_shopee_payment``. Tests never
call the real Shopee API.

Configuration
-------------

Everything is set on the store's **Shopee Wallet Settings** section (Store →
Shopee), visible to ``omni_core.group_omni_manager``:

1. ``shopee_wallet_start_date`` (**Reconcile Wallet From**) — the opening date.
   Wallet lines just before it (a three-day window) are read only to anchor the
   balance chain and stay ``pre_start``: they are never booked. Choose a date on
   which the accounting wallet journal is known to be right.
2. **The wallet currency is always VND** (``base.VND``) and is not a setting.
   The wallet journal must be in VND: its own currency, or the company's when
   it has none. Any other currency is reported as missing configuration and
   blocks booking, because it would mis-book the amounts. The company currency
   does not have to be VND.
3. Bank journal, suspense account, optional withdrawal fee account and the
   account per transaction type (``shopee_wallet_account_ids``). Missing items
   never stop the sync: affected transactions go to ``to_review`` with the list
   of what is missing, and the cron logs the number of missing items.
4. **Check legacy payments before enabling** ``shopee_wallet_sync_enabled``. The
   wallet journal is the one of the slice 2 payment settings. If escrow settlement
   already posted payments into it since the start date whose liquidity line is
   not on the journal's default account, the same money could be booked twice:
   enabling the sync is refused and the message gives the count. Choose a start
   date after the configuration change, or point the wallet journal's incoming and
   outgoing payment accounts to its default account, then cancel and repost the
   affected payments. A separate journal entry leaves the original payment
   entries unchanged, so the check still blocks activation. The start date also
   cannot be earlier than the escrow sync start date.

Hourly cron and its user
------------------------

``omni_shopee_wallet.ir_cron_shopee_wallet`` (Scheduled Actions, "Shopee:
reconcile wallet") runs every hour: sync the wallet pages, queue ``new``
transactions, rematch transactions waiting for an escrow, watch withdrawals and
recompute the balance checks.

.. warning::
   **Set the cron's ``user_id`` to a real, regular user** holding
   ``omni_core.group_omni_user``, ``sales_team.group_sale_salesman`` and
   ``account.group_account_user``, with every company to process in its allowed
   companies. ``uid=1`` (``base.user_root``, OdooBot) is always a superuser: the
   cron detects ``env.su=True``, logs one ERROR and stops before searching a
   store, calling the API, writing data or queueing a job (spec 5.2). XML
   ``noupdate="1"`` never changes ``user_id`` on an upgrade; check it on the real
   database. Keep this aligned with the slice 2 setup of
   ``omni_shopee_payment.ir_cron_shopee_escrow`` and the two return crons: use
   the same dedicated user. Queued jobs run as that user, never as a superuser,
   and re-check the permissions before booking.

Workers and queue
-----------------

* ``max_cron_threads`` must be at least **2**, so the wallet cron does not wait
  behind the escrow or return crons (spec S7).
* Jobs go to the Shopee channel::

      [queue_job]
      channels = root:4,root.shopee:2

When the cron is switched off by Odoo, and what to do
-----------------------------------------------------

Every stage of every store runs in its own savepoint. A business, network or
Shopee API error stops that stage only (logged by class name, never by message)
and the next stage and store still run. A **database error** (any
``psycopg2.Error``: serialization failure, deadlock, a deterministic SQL error)
stops the *whole* run and rolls it back, so nothing is half booked or half
posted; the next hour starts again. The only database error handled quietly is a
busy sync-state row (``LockNotAvailable`` on the ``NOWAIT`` lock), which skips
that store's sync step for this run.

Odoo 20 counts every run that ends with an error. It warns the administrator
(``_notify_admin``) once the failures reach 2 and the first one is more than 7
days old, and **deactivates the cron after at least 5 consecutive failures when
the first failure is more than 7 days old** (``MIN_FAILURE_COUNT_BEFORE_DEACTIVATION``
and ``MIN_DELTA_BEFORE_DEACTIVATION`` in ``ir_cron.py``). A success resets the
counter. The wallet module adds no alert of its own for repeated cron failures
(its activities cover chain breaks, a stalled sync, a malformed page and late
withdrawals), so a repeating database error needs a person to read the server
log. To recover:

1. Read the server log around the failing run and find the failing statement,
   the store and the transaction.
2. Fix the cause (data, configuration, a stuck lock or transaction). If one
   transaction keeps failing, move it to ``to_review`` with a reason, or skip it
   by the manual actions below, so the run can complete.
3. Check **Scheduled Actions → Shopee: reconcile wallet** is still active, its
   user is still the real user above, and re-enable it if Odoo switched it off.
   Run it once by hand and confirm the log has no ERROR.

Menus and security groups
-------------------------

Three menu items, each in two places, for ``account.group_account_user`` and
``account.group_account_manager`` (in Odoo 20 the manager group implies
``group_account_invoice`` but not ``group_account_user``, so both are listed on
every menu and on the Shopee Escrow parent menu):

* **Wallet Transactions** and **Wallet Balance Checks** under
  **Omnichannel → Finance**;
* **Wallet Sync** under **Omnichannel → Technical** (administrators, debug mode
  only).

Accountants do **not** need Omnichannel permissions: lists, filters and groups use
the stored ``store_name`` ("Name (#id)", which also tells two stores with one name
apart) and never open the store or its secrets. Record-level activities and
messages are placed on the wallet transaction or the sync state, which
accountants can read, and never on ``omni.store``.

Only an **accounting manager** can run the five manager actions: *Close Credit
Note with Difference*, *Cancel Booking*, *Reopen*, *Accept Chain Break* and
*Reset Opening Balance*. The last two are buttons of the sync state form, so a
manager does not need to read the store. Accountants can retry (in bulk, up to
100 transactions at a time), book to suspense and mark a transaction as handled
manually.

Balance checks: what ``ok`` proves
----------------------------------

A balance check compares, for one day, the change of the wallet ledger with the
change of the Shopee wallet balance. **``ok`` only proves that the cumulative
ledger delta matches the wallet delta.** It does **not** prove that the ledger's
opening balance matches the wallet's opening balance: if the journal started with
a wrong figure, every later day can still read ``ok``. Always read
``opening_gap`` (spec 7.1 F13): it must be zero on the first check after the
opening date and after every reset of the opening balance.

Chain breaks and the audit trail
--------------------------------

Every wallet transaction carries the balance after it. The sync verifies that
each balance equals the previous one plus the amount. A mismatch is a **chain
break**: the sync state records the transaction (``break_tx_ref``) and details,
and after three consecutive sync runs that find a break a ``mail.activity`` keyed by ``omni_alert_key``
is created for the store's alert users (or an accounting manager). The activity
sits on the sync state, so opening its link works for an accountant.

On a re-read, a ``WITHDRAWAL_CREATED`` row that still chains may move from
``PENDING`` to ``COMPLETED`` if all other checked fields, including the fee, match.
The sync updates the source status and payload, logs the change in the chatter
and leaves review and accounting intact. *Break Details* lists other changed
fields and statuses. Complete any existing chain-break activity manually after recovery.

An accounting manager then, from the **sync state form**:

* **Accept Chain Break** — with a mandatory reason; the sync moves on past that
  transaction and the activity is completed with the reason. It is refused when
  the break comes from **stored data that Shopee now returns differently** (the
  sync state shows *Stored Data Differs from Shopee*, ``break_stored_mismatch``,
  and hides the button): the amount or balance of an already stored transaction
  changed, the sync checks that before any balance gap and would stop at the
  same transaction again, so nothing is noted and the alert stays open. Such a
  break clears when Shopee returns the stored values again, when another break
  replaces it, or when the opening balance is reset; an ordinary balance gap,
  even at a stored transaction, can still be accepted. A break recorded before
  the upgrade to 20.0.1.0.1 is *Break Not Classified Yet* (``break_unclassified``)
  and cannot be accepted either, because the old code did not record its kind:
  the next wallet synchronization reads it again, classifies it and clears the
  mark;
* **Reset Opening Balance** — only while nothing is matched or booked and the
  booking history is empty; it deletes all wallet transactions and balance checks
  of the store and clears the opening balance, so the next synchronization reads
  everything again from the start.

Both write the reason and the user into the chatter. Chatter posts of the module
(retry, suspense, manual handling, cancel, reopen, accept break, reset) are
**internal notes** (the default ``mail.mt_note`` subtype); reading a record is
enough to leave a note on it (``_mail_post_access = 'read'``), editing it is not.

Empty wallet page (to confirm before production)
------------------------------------------------

The Shopee wallet API has no documented empty page. The client accepts exactly
``{'transaction_list': [], 'more': False}`` as an empty page; ``{}``, a missing
``more`` (also on a middle page) or a missing ``transaction_list`` is a **format
error**: that slice is dropped, the earlier slices are kept, the checkpoint does
not advance and a format alert is raised. **Before enabling the production cron,
verify one real empty-page response on staging.** If Shopee answers an empty
window with ``{}``, every quiet window would raise a format alert and block the
checkpoint, and the client rule needs a deliberate change.

Credit notes
------------

The wallet module **never creates a credit note**. Credit notes come from slice 2
and the MRP return flow. The wallet only pays or matches an existing credit note
(a Shopee refund added to the wallet), or puts the transaction to ``to_review``
while the credit note does not exist yet (for example, a kit return not fully
received); it is retried when the credit note appears.

Scope and provenance
--------------------

OPL-1; Odoo 20 module author: Minh Hong. Adapted from the wallet module of the
previous Odoo version, with new guidance for the cron user, the queue, the
Odoo 20 cron deactivation threshold and the accounting-only permissions. There
is no version-specific go-live checklist. Wallet reconciliation of a store that
already has settled escrow payments in the same journal requires the legacy
payment check above.
