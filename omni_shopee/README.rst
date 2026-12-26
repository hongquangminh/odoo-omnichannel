Omnichannel Shopee
==================

Shopee marketplace connector built on ``omni_core`` for Odoo 20 Community (also runs on Enterprise without depending on ``sale_shopee``).

Scope
-----

- OAuth connection, token refresh and debug-only token paste wizard (requires explicit data-sharing agreement).
- Order import (webhooks and polling), skipped-order review and dense-window recovery holds.
- Product sync, shipping/tracking updates and event-driven inventory push via ``omni_core``.

Coexistence with Enterprise ``sale_shopee``
-------------------------------------------

Installing alongside ``sale_shopee`` causes no model/field errors because core extension fields use the ``omni_`` prefix. However, **never let ``sale_shopee`` and ``omni_shopee`` sync the same shop at the same time**.

``omni_shopee`` blocks activating a store if the optional model ``shopee.shop`` has a record with the same ``shop_identifier`` and ``active=True``, regardless of company or Shopee status. Archive the shop in ``sale_shopee`` before activating ``omni_shopee``.

**Limitation:** The block runs only when the ``omni_shopee`` configuration changes. Re-enabling a shop on the ``sale_shopee`` side afterwards, pre-existing conflicting records, or simultaneous activation in both connectors are not blocked automatically.

Webhooks, queues and crons
--------------------------

- Store-level and app-level webhooks cap bodies at 1 MiB (``413``), verify HMAC before parsing JSON, and return ``401`` on auth failures. Deployment details: ``docs/DEPLOY_WEBHOOK_OPS.md`` and ``docs/WEBHOOK_REVIEW_B6.md``.
- Polled status updates are enqueued on ``root.shopee`` without customer PII in ``queue.job`` arguments and ordered by ``update_time`` under the sale-order row lock.
- Periodic order-import crons start as ``omni_core.user_omni_sync`` (``base.main_company`` only); grant additional companies explicitly before enabling multi-company import.
