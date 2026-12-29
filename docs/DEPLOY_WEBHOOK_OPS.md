# Operating Shopee webhooks: reverse proxy, proxy_mode, push key (issue #27)

This guide prepares the infrastructure side of the risks accepted in
[B6 / #13](WEBHOOK_REVIEW_B6.md). The repo does not change environment configuration
by itself: each environment (staging, prod) must apply and verify the checklist below
before #27 can be closed.

Sample configuration: [`deploy/nginx-omni-shopee.conf`](deploy/nginx-omni-shopee.conf).

## 1. Nginx: rate limit and body size limit

- `limit_req_zone ... zone=omni_shopee_webhook rate=10r/s` (in the `http` block) and
  `limit_req zone=omni_shopee_webhook burst=50 nodelay` only on the two routes
  `/omni/shopee/webhook` and `/omni/shopee/webhook/<store_id>`. Requests over the threshold get `429`
  at nginx, never reach Odoo, and so do not incur the O(number of stores) cost of the app route.
- `client_max_body_size 1m` on these two routes, matching Odoo's 1 MiB `max_content_length`.
  A larger body gets `413` from nginx before it reaches Odoo.
- `10r/s` and `burst=50` are conservative defaults. Shopee sends pushes from one shared pool of IPs
  for every shop, so keying by IP can also block genuine pushes during a peak.
  After 1–2 weeks on staging/prod, check the `429` entries in the log (`grep ' 429 ' access.log | grep omni/shopee`)
  and raise `rate`/`burst` if valid pushes are being blocked. Shopee resends a push when it receives a non-2xx code,
  and the periodic order-import cron still makes up for missed orders.

Verify after applying:

```bash
nginx -t && systemctl reload nginx
# 413 at nginx (1 MiB + 1 byte body)
head -c 1048577 /dev/zero | curl -s -o /dev/null -w '%{http_code}\n' \
  -X POST --data-binary @- https://<host>/omni/shopee/webhook          # expect 413
# uniform 401 when the signature is missing
curl -s -X POST -d '{}' https://<host>/omni/shopee/webhook             # {"error": "Unauthorized"}
# 429 over the threshold (run from a test machine, not a Shopee IP). Send in parallel:
# sending sequentially over the Internet is usually slower than 10 r/s and never reaches the threshold.
seq 1 120 | xargs -P 20 -I{} curl -s -o /dev/null -w '%{http_code}\n' -X POST -d '{}' \
  https://<host>/omni/shopee/webhook | sort | uniq -c                   # a 429 line appears
```

## 2. Odoo: `proxy_mode` and the database manager behind a trusted reverse proxy

For the dedicated Odoo instance in [the cutover plan (#169)](https://github.com/hongquangminh/odoo-omnichannel/issues/169),
replace the `CHANGE_ME` placeholders in `dbfilter` and `db_name` with the new production database name,
and `CHANGE_ME_LONG_RANDOM` with a long random password.
Escape any regex metacharacters in `dbfilter` only.

```ini
[options]
proxy_mode = True
http_interface = 127.0.0.1
dbfilter = ^CHANGE_ME$
db_name = CHANGE_ME
list_db = False
admin_passwd = CHANGE_ME_LONG_RANDOM
```

- Lock the database manager (`/web/database/*`). Odoo enables it by default with the master password `admin`,
  and while that default is in place anyone who can reach the page can set a new master password, then download
  or delete the database without logging in. `list_db = False` turns the manager off, a strong `admin_passwd`
  protects it if it is ever turned on again, and the sample nginx file returns `404` for the path as a second layer.
  Generate the password on the server (for example `openssl rand -base64 32`), keep it in the secret manager, and
  never commit `odoo.conf`. Back up and restore from the server shell instead.

- Before switching the callback, confirm that `dbfilter` selects exactly one database for webhook
  requests and that the queue runner reports ready only for that same database. The HTTP filter
  alone does not limit the runner: without `db_name`, duplicate job UUIDs across databases can stop it.
- Enable `proxy_mode` only when Odoo accepts connections **only** from nginx (bind to localhost or
  a firewall blocks 8069/8072 from outside). Otherwise a client can forge `X-Forwarded-*`.
- Nginx must **set** `X-Forwarded-For $remote_addr` (not append to it) and
  `X-Forwarded-Host`, `X-Forwarded-Proto` as in the sample file.
- Set `web.base.url` to the public URL `https://<host>` and enable `web.base.url.freeze`.
  Shopee's HMAC signs the URL too; Odoo tries the request URL (correct scheme/host thanks to `proxy_mode`)
  and the URL built from `web.base.url`. The Push URL registered on the Shopee Open Platform must match
  one of these two URLs, otherwise every push returns 401.

Verify that the database manager is closed, both through nginx and on Odoo itself:

```bash
curl -s -o /dev/null -w '%{http_code}\n' https://<host>/web/database/manager   # expect 404 from nginx
# on the server: the page may load, but must say that the administrator disabled the database manager
curl -s http://127.0.0.1:8069/web/database/manager | grep -i 'disabled'
```

Verify: send a test push from the Shopee Open Platform (Push Mechanism → Test); the Odoo log
has no 401 for that request, and in Odoo the store has received a raw-data record.

## 3. A separate push key per environment

For a linked Shopee store, an Omnichannel Administrator enters the **Push Partner Key**
on the active **Channel Account → Credentials** (`push_partner_key`), not in the store's
read-only `shopee_push_partner_key` field. If the account's push key is empty, webhook
authentication falls back to that account's Partner Key, not the store's key.

For #169, keep the pilot callback unchanged until cutover. At cutover, enter the live push key
privately on the production account, then switch the callback and select **Verify** in Shopee Console.

Checklist for each environment:

- [ ] Staging uses its own **test/sandbox** Shopee app; prod uses its own **live** app.
      Do not share a partner key or push key between staging and prod.
- [ ] Each Shopee store links to the correct active Channel Account for its environment,
      with **Push Partner Key** set explicitly.
- [ ] The Push URL registered on Shopee for each app points to that environment's own domain.
- [ ] Keys are kept in the team's secret manager (not in the repo, a ticket or chat);
      record the key holder and the date of the most recent rotation.
- [ ] When restoring a prod DB to staging: delete/replace every partner key, push key and
      access/refresh token on staging right after the restore, before enabling any cron.
- [ ] When a key leak is suspected: create a new push key on Shopee, update Odoo, test a push,
      then revoke the old key.

## 4. Criteria for closing #27 in each environment

| Item | Staging | Prod |
|---|---|---|
| `limit_req` on `/omni/shopee/webhook*`, tested to return `429` | ☐ | ☐ |
| `client_max_body_size 1m`, tested to return `413` at nginx | ☐ | ☐ |
| `proxy_mode = True`, Odoo exposes no port to the outside, `web.base.url` correct | ☐ | ☐ |
| `list_db = False`, strong `admin_passwd`, `/web/database/manager` tested to return `404` at nginx | ☐ | ☐ |
| A test push from Shopee through the proxy is accepted (2xx) | ☐ | ☐ |
| A separate push key for the environment, entered on each linked Shopee Channel Account | ☐ | ☐ |

## Rate limits in Odoo (#66, #142)

Four system parameters (`ir.config_parameter`) apply to both routes. The values
are positive integers. If a value is missing or invalid, Odoo uses the default.

| Parameter | Default per 60 seconds | Scope |
|---|---:|---|
| `omni_shopee.webhook_app_rate_limit_per_minute` | 3,000 | Every request admitted to the authentication step of one DB |
| `omni_shopee.webhook_app_rate_limit_per_ip_per_minute` | 1,200 | Requests from one IP before authentication |
| `omni_shopee.webhook_shop_rate_limit_per_minute` | 600 | Authenticated requests for one shop, across both routes |
| `omni_shopee.webhook_failed_auth_threshold_per_ip_per_minute` | 40 | Threshold for logging one failed-authentication alert for one IP |

- Before the HMAC, the flood limit relies on the source IP and the DB total. Every request admitted
  to the authentication step consumes this quota. Over the threshold, Odoo has not yet read the body
  or looked up a store.
- After the HMAC, the shop in the payload is matched against the authenticated store before the quota
  of that store's shop is charged. A verification with no shop uses the IP and DB limits.
- Throttling returns `429` with `Retry-After` set to the seconds left in the window, rounded up.
  The client-declared `shop_id` and whether the signature was right or wrong are not conditions
  for throttling: the post-authentication step uses the identity from the bound store record. Every
  authentication failure still returns `401 {"error": "Unauthorized"}`. The failure counter only raises
  an alert when it reaches the threshold; it does not restrict valid pushes from the same IP.
- The window and counters live in the memory of each worker and DB. Each server has its own
  counters. Parameters are read when a new window starts. The 1 MiB body limit
  still applies independently to both routes.
- When deploying, check the values set on the DB. Old overrides are kept and may
  still set a threshold of 60. Compare `429` at nginx and in Odoo separately, because nginx still applies
  its own `rate`/`burst` configuration and may block a burst before it reaches Odoo.

## Connector signature contract

`_verify_channel_signature(store, raw_body: bytes, signature)` must sign raw bytes,
never decode the body or format its Python representation. For `url|body` HMACs,
use core's `_omni_signing_message(url, raw_body)`; URLs containing `|` are rejected.
Core checks the bytes contract before calling the hook and validates strict UTF-8
only after authentication succeeds. Contract violations fail authentication without
logging body data; controllers return the same generic 401 response.

## Shopee webhook inbox (#142)

`omni_shopee.inbox_enabled` is off by default. After upgrading the module, both routes keep
creating jobs through the direct dispatcher until the flag is turned on. When it is on, a valid push is written
to the inbox before the 200 ACK. Both routes share one unique key per store and event.
A duplicate push that was already received is still ACKed when the backlog is full. A new push gets 503 and `Retry-After`
when the number of pending records visible in the transaction reaches the soft ceiling `pending_hard_limit`. Concurrent requests
can all see a count under the ceiling and briefly push the queue over it.
Validation and rate limiting at the boundary still run before the inbox write.

Code 3 uses the order number, status, update time and `completed_scenario` when present. Code 4
uses the order number, package number, tracking number and update time when present. Code 29 uses the SHA-256 of the
canonical `data` with the prefix `v1h`, because the o20 log stores the `return_sn` already extracted for the
job and the original schema is not confirmed. `updated_values[]` element order is normalized for code 29, so
reordered retries dedupe. This dedupes when retried values are identical, even if the order of object keys
or the envelope metadata changes. Changing the content of `updated_values[]` or the order of array elements
in any other field of `data` can produce a different key.

| `omni_shopee.inbox_*` parameter | Default |
|---|---:|
| `enabled` | Off |
| `batch_size` | 50, capped at 50 |
| `retry_base_seconds`, `retry_max_seconds` | 30, 900 |
| `deferred_retry_seconds` | 900 |
| `max_attempts` | 5 |
| `pending_warn_age_seconds`, `pending_critical_age_seconds` | 300, 900 |
| `pending_warn_count`, `pending_hard_limit` | 5,000, 50,000 |
| `backpressure_retry_seconds` | 300 |
| `failed_alert_age_seconds` | 86,400 |
| `retention_days` | 7 from `done_at` |
| `cleanup_batch_size` | 1,000 |

The inbox cron runs independently of the flag that accepts new pushes. When the backlog grows, the intake path
wakes the cron again after each group of at most 25 waiting records, to cover the case where a
request arrives just as the cron finishes the previous batch. Each event uses a savepoint and
commits the created job together with the done status. `TO_RETURN` moves both status
processing and reconciliation to the worker dispatcher. Only the system group may read the inbox. After a
successful dispatch, the payload is deleted and the key is kept for the retention period. Pending
and failed records keep their payload so operations can handle them. Never write the body, signature or HMAC key
to the log. Monitor OCA job failures separately from failures moving an event from the inbox to the queue.

### Enabling the inbox and rollback

1. Upgrade the module so the ORM creates the schema. Confirm the flag is off and use a separate test DB to check
   HMAC, duplicate pushes, 503 and retry. Do not seed from old jobs.
2. Before enabling `omni_shopee.inbox_enabled`, verify that the returns scheduled action
   `omni_shopee_return.ir_cron_shopee_sync_returns` has a dedicated non-superuser as its `user_id`
   (not OdooBot/uid=1). Check the groups, allowed companies and order access in
   [README → Permissions](../README.md#permissions). Code 29 and code 3 `TO_RETURN` reconciliation
   use this account, not the inbox cron's user. If it is missing or runs as superuser, HTTP 200
   can still leave the event `pending` with `error_type=Deferred`. After correcting the account,
   verify that the next inbox retry reaches `done` and that the return job completes separately.
3. In a low-load window, wait for the old dispatcher's webhook jobs to drain, then turn the flag on. Confirm
   pushes are ACKed, the inbox moves to done, jobs belong to the right store/company and the backlog shrinks.
   Retries of up to three hours for jobs that completed before the cutover may be accepted again.
   Handlers must converge when re-run. A fresh DB has no such old jobs.
4. To roll back, turn the flag off to send new requests back to the old path. Keep the inbox cron and queue
   workers running until pending reaches 0. Handle, or hand over with a receipt, the failed events
   and check the jobs already generated before stopping the inbox cron. Keep the table, unprocessed payloads and
   keys that have not expired. Do not downgrade the schema or change the callback in this step.
