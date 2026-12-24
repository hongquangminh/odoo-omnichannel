# B6 / issue #13: uniform webhook authentication response

On 2026-11-16, Minh Hong approved fixing issue #13 per the brief Max passed to TC:
the webhook always authenticates and returns a uniform 401 so that `store_id`/`shop_id` cannot be probed.
This decision replaces the stop condition and the 404/400/401 contract in the earlier B6 record.
Implementation branch: `fix/13-webhook-uniform-401`, based on `71490ab`.

## New contract

Both POST routes `/omni/shopee/webhook/<int:store_id>` and `/omni/shopee/webhook`
limit the body to **1 MiB (1,048,576 bytes)** using Odoo 20's `max_content_length`.
A body over the limit returns **413 before HMAC/JSON/dispatch**, identical for the app route, an existing store and an unknown store.
A body exactly at the limit is still processed under the authentication contract. For a body within the limit, both routes
use the same `401` response, the body `{"error": "Unauthorized"}` and the same controller-generated headers for:

- A store that does not exist or is not Shopee; an event push with an unknown, missing or mismatched shop.
- An Authorization header that is missing, empty, non-ASCII, malformed, or has an invalid HMAC.
- A store with no push key and no fallback partner key either.
- An HMAC valid for store A's key but a payload belonging to store B, which uses a different key.

Event pushes require a valid signature and a matching `shop_id`. Both routes also acknowledge signed Verify messages without dispatch when `shop_id` is absent, `code` is the integer zero and `data.verify_info` is a nonblank string.
An inactive store still returns 200 but does not dispatch; ignored topics/codes keep their behavior.
A structurally malformed JSON gets 400 only after a valid HMAC.

#142 update: every authentication failure returns a uniform 401. Throttling returns 429 with
`Retry-After`. The throttling decision does not depend on the client-declared `shop_id` or
on the signature result. The post-authentication limit uses the shop identity from the authenticated store.
See the [operations guide](DEPLOY_WEBHOOK_OPS.md#rate-limits-in-odoo-66-142).
Issue #26 / F3: a body that is not valid UTF-8 also gets a uniform 401, even when the HMAC is correct over the raw bytes.
The requirement that event data be an object, and topic control, are not loosened.

## Order and security limits

1. Apply the flood limit per IP and DB before reading the body or looking up a store.
2. Check Authorization and compute the HMAC over the raw body before parsing JSON.
3. The store route checks only the key of the specified store. A store that is missing, on the wrong channel or has no key
   still computes the HMAC and calls `hmac.compare_digest` with a dummy key. The dummy key cannot authenticate a request.
4. The app route tries the HMAC against every Shopee store without stopping early, and keeps only the stores with
   a valid key. If there are no stores, it still checks a dummy HMAC.
5. After the HMAC, parse the JSON, bind the shop to the authenticated store, then check the shop's quota
   before dispatch. Stores sharing an app key are still bound by `shop_id`.
6. On rejection, keep the shop payload, signature and key out of the log, and keep sender-supplied identifiers
   out of the response.

The current candidate URLs and the public URL behind the reverse proxy are still supported. Every candidate URL
is compared, with no early exit when a correct signature is found. This reduces differences in HMAC computation time and
does not guarantee that the whole request runs in constant time: ORM/cache/database and the number of stores still have an effect.
The app route still walks every store, but the per-request cache computes the HMAC/compare only once
per key/URL pair and builds `url.encode('utf-8') + b'|' + raw_body` once per URL,
even when several stores share a key. The body always keeps the exact bytes from `request.httprequest.get_data()` when signing;
it is not decoded and re-encoded. Strict UTF-8 is checked only after a valid HMAC, at most once per app authentication pass,
before the JSON parser; an encoding error writes no payload/exception to the log. The cache is cleared in `finally` and is not reused
across requests or when the payload/signature changes. There is no early exit after the first matching key/URL pair.
HTTP headers added by Odoo/Werkzeug (time, new session cookie) may vary independently of the authentication result.

## Tests and changes to the old contract

`test_11_app_route_missing_or_unknown_shop_id` and `test_unknown_shop_id_returns_401`
replace the 400/404 expectations with 401 per the decision above; the other expectations are kept.
The new tests check the full controller body/headers, real HTTP, no parsing before the HMAC,
a dummy HMAC is not accepted, shops with different or shared keys, and no data leaks through the log.
The negative tests were run before fixing the controller and the whole module's tests were run after the fix on a fresh DB.
The actual test count, lint evidence and the before/after matrix are in the issue #13 handover report.

## Additions after the SA review — F1/F2/F6

- F1: use the native `max_content_length=1024 * 1024` limit on both routes; do not write a custom parser/limit in place of Odoo.
  The HTTP test checks that a Content-Length of 1 MiB + 1 byte returns 413, with a stable body/headers for the app route, an existing store and an unknown store,
  even with no Authorization. The body-reader test passes bytes that really exceed the limit; both check that
  no HMAC/parser/dispatch is called and no job is created. Do not keep sending the body after an early rejection response,
  to avoid the legitimate TCP reset caused by the server not having read the whole body.
  The boundary test confirms that a 1 MiB body with a valid HMAC is still accepted.
- F2: reuse the result per key/URL pair within the request scope; the test counts HMAC/compare calls and checks that
  the same bytes object is reused for each URL. Keep the channel authentication hook and check every pair, with no early exit.
- F6: an app signature cannot be used for a store and vice versa; store A's signature cannot be used for store B
  even with a shared key, and the payload has a shop matching the receiving store (so the 401 result proves the URL binding).
- F3 (issue #26): sign the raw bytes directly, keeping the `|` separator and the candidate URLs.
  The HTTP test confirms that literal UTF-8 Vietnamese still authenticates and dispatches on both app and store routes;
  invalid UTF-8 bytes return the same 401/body/headers as a wrong signature, whether signed correctly over the raw bytes or over the old decode-replace version,
  with no parser/dispatch call, no job created and no decode error written to the log.
  The HMAC test checks that two bodies that differ in bytes but are equal after decode-replace produce different messages/signatures;
  a signature over the decode-replace version no longer matches. Keep the dummy HMAC, the check of every key/URL, the cache and the 1 MiB limit.

## Accepted risks

- No replay protection on the same route: a limit of the current Shopee protocol; processing relies on the idempotency
  of the existing handlers/jobs. A cross-route replay is rejected because the URL is part of the signed data.
- Timing is not constant because of ORM/cache/database: timing differences can reveal that a `store_id` exists.
  A dummy HMAC only reduces the difference and does not remove this side channel.
- After the body limit, the app route still costs O(number of stores); the hashing part depends on the number of distinct keys/URLs.
  There is no app rate limit yet. DevOps needs to set nginx `limit_req` and `client_max_body_size 1m`; the infrastructure change is outside this PR.
- Each environment uses its own push key. Behind a trusted reverse proxy, enable `proxy_mode` and configure the public URL correctly.
  This is deployment guidance; the PR does not change environment configuration by itself. Sample configuration and checklist: [DEPLOY_WEBHOOK_OPS.md](DEPLOY_WEBHOOK_OPS.md) (#27).
- F3 was handled in issue #26 as described above; a valid UTF-8 payload keeps its previous signature.

## Skipped, not checked, remaining risks

No rate limit, replay protection or business configuration change was added.
Issue #26 only changes the data passed to core's signature hook from text to raw bytes.
Real load, timing differences over the network and real Shopee calls were not measured.
No claim is made of absolute resistance to timing probing; the app route costs time proportional to the total number of stores.
The #13 branch was allowed to push into PR #24 after testing; no merge/deploy. QA/SA must confirm the additions before release.
