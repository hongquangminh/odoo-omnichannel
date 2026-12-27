Shopee Connector — Odoo 20
===========================

Shopee marketplace connection, OAuth authorization, order import, webhooks,
shipping updates, product import, and inventory export on top of ``omni_core``.
Depends on ``omni_core``. Tests never call the real Shopee API.

Webhooks
--------

Both Shopee webhook routes (store level and app level) run with ``auth="public"``
and no database parameter in the path: each domain must select exactly one
database via ``dbfilter``.

* Body cap: 1 MiB (larger payloads receive ``413`` before HMAC verification).
* For requests admitted by the rate limiter, invalid store/shop, missing or wrong
  Authorization, wrong HMAC, or mismatched shop all return ``401`` with
  ``{"error": "Unauthorized"}``.
* JSON is parsed only after a valid HMAC, and event pushes must match the
  authenticated store's ``shop_id``. A signed Verify request without ``shop_id``
  (integer code ``0`` and nonblank ``data.verify_info``) is acknowledged without
  dispatch.
* The app-level route checks every Shopee store before reading the shop from JSON
  and reuses HMAC for stores sharing a key/URL; see
  `B6 / issue #13 <../docs/WEBHOOK_REVIEW_B6.md>`_ and
  `webhook operations guide / issue #27 <../docs/DEPLOY_WEBHOOK_OPS.md>`_ for
  nginx, ``proxy_mode``, separate push keys, and rate-limit configuration.

Crons and queue
---------------

Scheduled actions declared in ``omni_shopee/data/ir_cron.xml`` (``noupdate="1"``):

* ``ir_cron_shopee_shop_auth_check`` (daily, active) — checks shop authorization
  expiry on ``omni.store``.
* ``ir_cron_shopee_webhook_inbox`` (every minute, ``base.user_root``) —
  dispatches queued webhook inbox events.
* ``ir_cron_shopee_webhook_inbox_cleanup`` (daily, ``base.user_root``) — cleans
  up processed webhook inbox records.
* ``ir_cron_shopee_webhook_inbox_monitor`` (every minute, ``base.user_root``) —
  monitors the webhook inbox.

Background jobs declared in ``omni_shopee/data/queue_job_data.xml`` run on the
``root.shopee`` channel (``_shopee_process_order_status_webhook``,
``_shopee_process_tracking_webhook``, ``_shopee_import_products_job``,
``_shopee_import_products_page_job``, ``_shopee_import_products_item_job``).

Permissions
-----------

From ``omni_shopee/security/ir.access.csv`` (all business models carry
multi-company rules on ``company_ids``):

* ``omni_core.group_omni_manager``: OAuth and paste-token wizards (paste-token
  is further restricted to its creator), import hold/candidate/dense-window
  resolution, tokens (read), skipped orders (read), skipped-order confirm
  wizard, and tax mapping (CRUD).
* ``omni_core.group_omni_user``: import hold lines (read), skipped orders (read),
  and tax mapping (read).
* ``account.group_account_user``: skipped orders (read) and skipped-order confirm
  wizard.
* ``base.group_system``: ``omni.shopee.webhook.inbox`` (read).

Sync warning with ``sale_shopee``
---------------------------------

Installing alongside ``sale_shopee`` causes no model/field errors because core's
extension fields use the ``omni_`` prefix. However, **never let ``sale_shopee``
and ``omni_shopee`` sync the same shop at the same time**, to avoid data
conflicts and duplicated orders.

``omni_shopee`` blocks activating a store if the optional model ``shopee.shop``
has a record with the same ``shop_identifier`` and ``active=True``, regardless
of company or Shopee ``status``. Archive the shop in ``sale_shopee`` before
activating ``omni_shopee``. The block also applies when creating an active store,
writing ``state`` directly, changing the shop code, or switching the channel of
an active store; no ``sale_shopee`` dependency is added.

**Limitation:** The block checks only when the ``omni_shopee`` side configuration
changes. Re-enabling/creating a shop from ``sale_shopee`` afterwards, an existing
conflict from before the upgrade, or simultaneous activations on both connectors
are not prevented. Administrators must keep exactly one connector active per
shop, including across multiple Odoo databases.

Warning-marker upgrade (#28)
----------------------------

When upgrading ``omni_shopee``, ``omni_shopee_return``, and
``omni_shopee_payment`` to ``20.0.1.0.1``, update all three modules before
running workers/crons again. The upgrade script converts old To-Do activities
into separate activity types for imports holding the watermark, imports needing
technical attention, and escrow accounting errors. Refund-difference warnings keep
their message type and are tagged with ``mail.message.omni_shopee_refund_key``
by currency ID and amount (translated text is display-only).

The script recognizes released English/Vietnamese titles even if ``vi_VN`` is
disabled; it does not change recipients or content or delete existing duplicate
warnings. For chatter, it tags only notifications on Shopee store orders (a
return uses its origin order's store) whose title and amount/currency match a
recognizable old warning. Hand-edited warnings, custom pre-upgrade translations,
and orders whose currency changed need separate review. This is a one-time data
migration; at runtime message titles or content are no longer compared.

License
-------

OPL-1; Odoo 20 module author: Minh Hong.
