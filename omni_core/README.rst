Omnichannel Core — Odoo 20
==========================

Shared framework for marketplace connectors (stores, webhooks, raw input,
order building, mappings, customers, state processing). This file documents the
**inventory dispatch** introduced by the kit / real-time stock slice; the other
parts are described in the root ``README.md``.

Inventory dispatch (one sender)
-------------------------------

Every inventory push, automatic or manual, goes through one global dispatcher cron,
``omni_core.ir_cron_omni_inventory_dispatch`` (every minute).

* Stock transactions append the product id to ``omni.inventory.change`` with a raw
  SQL insert in a savepoint (the hook on ``stock.quant`` create/write of
  ``quantity`` or ``reserved_quantity``). The hook reads no store and calls no API.
* The dispatcher moves ledger rows into ``omni.inventory.queue`` (one row per store
  and product), takes at most 50 products per store, sends one request per step and
  commits after each request, rotating between stores.
* Failed products back off 1, 2, 4 … up to 15 minutes; refused codes (the marketplace
  rejects them for good) are deleted and reported in one activity per store. That
  activity keeps every refused code listed until the recipient marks it done, because
  the queue row of a refused code no longer exists. The note lists at most 20 new
  codes per refusal and says how many more were not listed. A refused row whose
  product changed again while the request ran is kept, like a delivered one.
* A request that fails for the whole shop (rate limit, busy token) fails the batch
  once and rests that shop until the next run, so the rest of its backlog is not
  failed in the same run.
* Target: a changed quantity reaches the marketplace within **5 minutes**, or the
  store's alert user gets one **late inventory push** activity (key
  ``omni_inventory_late:<store id>``). That activity never completes itself: the
  recipient reads it and marks it done. Refused codes use the key
  ``omni_inventory_refused:<store id>``.

Required configuration
----------------------

* ``max_cron_threads`` must be **at least 2**. The 5-minute target needs a free cron
  thread; if long crons (escrow, order import) hold every thread, pushes are late
  and the late activity is raised as soon as the dispatcher runs again.
* The dispatcher cron is enabled by default.
* **Superuser exception.** The dispatcher cron runs as ``base.user_root`` on purpose.
  This differs from the escrow and return crons of slice 2, which stop when
  ``env.su`` is true (see the root ``README.md``). The dispatcher only reads the
  ledger, queue, mappings and quantities, calls the adapter, writes the queue and
  deletes ledger rows, and writes the alert activities. It writes no order and no
  accounting entry, and the only values that reach it from users are product ids in
  the ledger and store ids in full-sync requests.

What only queues work
---------------------

The hourly per-store cron, the **Export Inventory** button and re-enabling inventory
export on a store no longer send anything. They set
``inventory_full_sync_requested_at``; the dispatcher then queues every mapped
product at low priority. A large store can need several dispatcher runs. Full syncs
never count towards the 5-minute target and never raise the late activity.
The button raises an error when the store cannot export (inactive, export off, or no
location mapped); the hourly cron stays silent in that case.

Exceptions to the 5-minute target
---------------------------------

* ``virtual_available`` (forecast) changes do not go through quants: only the hourly
  full sync pushes them.
* With ``product_expiry``, ``free_qty`` also drops when a lot expires or its removal
  date is edited, which does not go through quants: hourly full sync only.
* A listing refused by the marketplace (for example a promotion restriction): one
  activity, no retry.
* A failure writing the ledger is logged and skipped so the stock transaction
  survives: the hourly full sync repairs it.
* With shared components the total sellable quantity over several kits can exceed
  real stock.
