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

The retry pattern ``{1: 10, 5: 30, 10: 60}`` is set on the **job function**
(``_shopee_invoice_settle``, in ``data/queue_job_data.xml``), while ``max_retries=15`` is passed where the job is queued
(``with_delay``). A job whose store is busy (another invoice of the same store
being settled or cancelled) is deferred and retried by the pattern: 14 deferrals
of 10, 30 and 60 seconds, about 8.2 minutes in all, before it is given up.

Menus and permissions
---------------------

Four menu items, for the accounting group ``account.group_account_user`` and the
accounting manager group ``account.group_account_manager`` (in Odoo 20 the
manager group does not imply the user group, so both are listed on every menu
item):

* **Omnichannel → Operations → Fee Invoices** (the list) and
  **Omnichannel → Operations → Import Fee Invoice**;
* **Accounting → Shopee Escrow → Fee Invoices** and
  **Accounting → Shopee Escrow → Import Fee Invoice** (same actions).

Accountants do not need Omnichannel permissions to import or settle a fee
invoice: the store is chosen through a narrow helper that only lists the Shopee
stores of the allowed companies and returns their id and name. The list, its
filter and its grouping use ``store_name``; the store itself is not opened.

How an invoice moves
--------------------

::

    draft → billed → settling → settled

1. **Import Fee Invoice** reads the XML and the itemised list together and
   creates the invoice in ``draft``. Load or reload the itemised file while the
   invoice is ``draft`` or ``billed``.
2. **Create Draft Bill** (``draft`` → ``billed``) creates the vendor bill. The
   accountant may post it. **Check Bill** compares the bill with the XML invoice
   again (partner, journal, dates, amounts, lines, payable account) and lists the
   problems; use it after editing or posting the bill.
3. **Confirm Settlement** (accounting manager) queues the settlement job and the
   invoice becomes ``settling``; when the job succeeds it becomes ``settled``.
4. **Back to Billed** (manager): only when the job has failed or was cancelled,
   and the bill is still a draft with nothing reconciled or settled. It puts the
   invoice back in ``billed`` so the settlement can be confirmed again.
5. **Cancel Draft Bill** (manager): deletes a draft bill and returns the invoice
   to ``draft``. **Detach Bill** (manager): the bill was posted outside this flow
   and cannot be deleted; the invoice lets go of it (back to ``draft``) and the
   accountants handle the bill with the standard documents.
6. **Cancel Settlement** (manager, on a ``settled`` invoice, with a reason)
   reverses the reconciliations, cancels the refund and variance entries and the
   bill, and returns the invoice to ``draft`` (a new bill can then be created).
   It stops if another document was reconciled with them.

What is checked when the XML is loaded
--------------------------------------

The seller tax ID (``MST``) of the invoice must match the Shopee partner and
the buyer tax ID must match the store company (digits only; both must be set
in Odoo). The same invoice (seller tax ID, form code, series, number) cannot be
imported twice. The import is refused, with a message, when the file is not valid
XML, is larger than 5 MB, has a DOCTYPE or a root other than ``HDon``, has a
missing or unsupported version (``PBan``), is a replacement or adjustment
invoice, is not in VND, has no lines or two lines of the same fee type, has a
line for an unsupported service, an unsupported tax rate or an amount that does
not add up (line sum, tax or total).

Manual entry
------------

An invoice that cannot be imported (a service not supported, XML version
``2.1.1``) is entered by the accountant as an ordinary vendor bill. All of this
is manual work: the module does not post or reconcile such a bill.

When the invoice must still offset the fees that Odoo recorded with the escrow:

* Keep the *Invoice Lines* tab as usual: the expense account (641/642) and the
  input VAT account (1331).
* On the *Journal Items* tab change only the payable line of the Shopee partner,
  from 331 to the **Shopee Provisional Payable Account** (in Vietnamese "TK phải
  trả Shopee tạm tính", the field of the Shopee payment settings of the store;
  it is the same account that this module calls the provisional fee account). The
  entry is then a credit on that account, which is reconciled against the debit
  lines recorded by the escrow of Slice 2.
* Never choose the provisional account on a goods or service line. The expense
  would be missing and the provisional account would be debited twice.

Other cases:

* An invoice of a period before the escrow was switched on has no provisional
  debit in Odoo: keep the payable line on 331, as for any vendor bill.
* An **adjustment (decrease)** invoice is entered as a Vendor Credit Note
  (``in_refund``), never as an ``in_invoice``.
* A **replacement** invoice: when the original invoice is already posted, reverse
  or cancel it first, with *Cancel Settlement* when the original went through the
  automatic flow, or with a Credit Note that reverses the original bill. Only then
  post the replacement, otherwise the expense, the input VAT (1331) and the credit
  on the provisional account are counted twice.

Bill accounting date
--------------------

The bill's accounting date (``accounting_date`` on the fee invoice) defaults to
the invoice issue date (``NLap``). The accountant and the accounting manager can
change it while the invoice is ``draft`` or ``billed`` (it is read-only once the
invoice is ``settling`` or ``settled``). A change is copied to the bill while the
bill is still a draft; once the bill is posted the date cannot be changed. Check
Bill and the settlement require the bill's date to equal the invoice's
accounting date, before and after posting (decision D1).

Replacement, adjustment and unsupported invoices
------------------------------------------------

Replacement and adjustment invoices are refused and must be entered as a
regular vendor bill. The XML version (``PBan``) must be in the confirmed list
(``2.1.0``). Version ``2.1.1`` is refused until its layout is confirmed with
real invoices; enter such an invoice manually.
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
