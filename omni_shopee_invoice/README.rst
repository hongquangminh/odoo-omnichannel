Shopee Fee Invoices — Odoo 20
=============================

Settle monthly Shopee fee invoices against the provisional payable account:
each order has fee lines on ``omni.shopee.escrow.line`` whose linked journal
items are reconciled against the fee bill, with refunds and variance handled
according to a decision table. Depends on ``omni_shopee_payment``. Tests never
call the real Shopee API.

Configuration
-------------

1. On the store's Shopee page, configure the invoice settings
   (**Shopee Fee Invoice Settings**):

   * ``shopee_invoice_journal_id`` — a ``purchase`` journal for the fee bill.
   * ``shopee_invoice_misc_journal_id`` — a ``general`` journal for the refund
     and variance entries.
   * ``shopee_invoice_account_{commission,service,transaction,ams}_id`` — one
     expense account per fee type.
   * ``shopee_invoice_refund_account_id`` — optional income account for fee
     refunds; when empty the Shopee adjustment account is used.
   * ``shopee_invoice_tax_ids`` — the input VAT taxes to match the invoice
     lines by rate. The e-invoice VAT rate is currently **8%** (assumed valid
     until 31/12/2026); from 1/2027 it may move to 10%. The accountant checks
     the rate on each received invoice and keeps both rates configured.
   * ``shopee_invoice_tolerance`` — rounding tolerance in VND (default 10).

2. The remaining settings come from the Shopee payment configuration of slice
   2: the vendor partner, the provisional payable account (clearing), the
   adjustment account and the wallet journal. The invoice module never reads
   store data under an accountant's rights; it reads only the accounting
   configuration through the payment and invoice settings helpers.

Checks before running
---------------------

The company must use **VND** and ``round_per_line`` tax rounding; the clearing
account must allow reconciliation and be of type ``liability_payable``; the
Shopee partner needs a tax ID. These are checked again before creating the bill
and before the settlement job runs.

There is **no cron**: invoices are imported and settled by hand.

Queue and workers
-----------------

The settlement job runs on the Shopee channel::

    [queue_job]
    channels = root:4,root.shopee:2

The job function carries a retry pattern ``{1: 10, 5: 30, 10: 60}`` with
``max_retries=15``, so many workers contending for one store do not exhaust the
job while another invoice of the same store is being settled or cancelled.

Menus and permissions
---------------------

Four menu items (a list and an import action, each under **Omnichannel →
Operations** and under **Accounting**) are for the accounting group
``account.group_account_user`` and the accounting manager group
``account.group_account_manager`` (in Odoo 20 the manager group does not imply the user group, so both
are listed on every menu item).
Accountants do not need Omnichannel permissions to import or settle a fee
invoice: the store is chosen through a narrow helper that only lists the Shopee
stores of the allowed companies and returns their id and name. The list, its
filter and its grouping use ``store_name``; the store itself is not opened.

Bill accounting date
--------------------

The bill's accounting date defaults to the invoice issue date (``NLap``). R2
(letting the chief accountant override it at a later task) is not implemented.

Replacement, adjustment and unsupported invoices
------------------------------------------------

Replacement and adjustment invoices are refused and must be entered as a
regular vendor bill. The XML version (``PBan``) must be in the confirmed list
(``2.1.0``; the ``2.1.1`` status stays refused until the Task 2 confirmation).
Only VND invoices are supported.

Large monthly invoices
----------------------

The September 2026 invoice has 18,880 itemised rows. Synthetic benchmark (fake
data, one row per item), measured on a clean database with the module alone, on
a 10-core development Mac running Odoo and PostgreSQL in Docker
(Odoo 20, ``--workers=0``), the machine otherwise idle to moderately busy
(load average 8 to 14). Two runs, median shown (spread under 0.5 s):

.. list-table::
   :header-rows: 1

   * - Step
     - Wall time
     - SQL queries
     - Process peak after the step
   * - Import XML invoice
     - 4.5 s
     - 606
     - 600 MB
   * - Import itemised file (18,880 rows, 0.6 MB)
     - 3.2 s
     - 60
     - 605 MB
   * - Recompute expected figures and diagnostics
     - 1.3 s
     - 29
     - 605 MB
   * - Create the bill
     - 0.1 s
     - 115
     - 605 MB
   * - Confirm and run the settlement job
     - 10.8 s
     - 573
     - 620 MB

The memory column is the high-water mark of the whole test process (it also holds
the Odoo registry and the 18,880 fee lines created beforehand; the process used
231 MB before the test started), so it is an upper bound for one worker.

*Spread between runs.* The step counts are fixed (606 and 573 queries), so the
work does not vary; only the wall time does, with how busy the machine is. Six
benchmarks started at once on the same machine and the same PostgreSQL took 8.2 s
for the XML import and 20 to 24 s for the confirm-and-settle step (about 2×). A
QA run on another day measured 17.6 s and 158.8 s for the same two steps. We
could not reproduce that figure (no setup of ours came above 24 s) and the QA log
is not available, so its cause is not established: the likely explanation is a
heavily loaded or swapping host, or a shared database with much more data. Treat
the QA figure as the pessimistic case: at 158.8 s the settlement job is over the
default ``limit_time_real`` of 120 s and about half the 300 s ceiling of the
benchmark. On production hardware set ``limit_time_real`` to 300 s on the
queue-job workers, and measure the first real September invoice before relying
on the 11 s figure. The benchmark is the test class
``TestInvoiceLargeBenchmark``. It is excluded from every normal run and CI; start
it by hand on a separate database::

    odoo -d bench -i omni_shopee_invoice --test-enable \
        --test-tags omni_invoice_bench/omni_shopee_invoice --stop-after-init

It stops (test error) when a step needs more than 300 s or the process more than
2 GB.

There is no XEDAP-style go-live checklist.

Scope and provenance
--------------------

OPL-1; Odoo 20 module author: Minh Hong. Ported from ``integration_shopee_invoice``
at XEDAP commit ``7c945c2``, keeping the settlement behaviour and the 227 source
tests, plus the per-rate tax and the invoice-refusal rules of spec 3.1/3.2.
Wallet reconciliation and the monthly escrow flow are in ``omni_shopee_payment``
(slice 2).
