# License OPL-1 or later (https://www.odoo.com/documentation/user/14.0/legal/licenses/licenses.html#odoo-apps).
# pylint: disable=abstract-method,no-member,protected-access,consider-merging-classes-inherited
# pylint: disable=too-many-locals
"""One-minute omnichannel inventory dispatcher, payload builder, and alerting."""
import logging
import re
from collections import Counter
from datetime import timedelta

from markupsafe import Markup

from odoo import api, models
from odoo.tools import html2plaintext

from ..exceptions import OmniError
from .omni_store_inventory import (
    INVENTORY_BACKOFF_MAX_MINUTES,
    INVENTORY_BATCH_SIZE,
    INVENTORY_DISPATCH_CURSOR_PARAM,
    INVENTORY_LATE_MINUTES,
    INVENTORY_MIN_BUDGET,
)

_logger = logging.getLogger("odoo.addons.omni_core.models.omni_store_inventory")


class OmniStore(models.Model):
    """Extend omni.store with the one-minute inventory export dispatcher."""

    _inherit = "omni.store"

    @api.model
    def _omni_inventory_eligible_stores(self):
        """Stores that take part in this dispatcher run."""
        return self.search([("state", "=", "active")]).filtered(
            lambda store: store._omni_inventory_eligible()
        )

    @api.model
    def _omni_inventory_due_count(self):
        """Rows due now, so future retries never inflate the work left for the cron."""
        now = self._omni_inventory_now()
        return self.env["omni.inventory.queue"].search_count([
            "|", ("next_attempt_at", "=", False), ("next_attempt_at", "<=", now),
        ])

    @api.model
    def _omni_inventory_drop_all_stale(self):
        """Drop stale rows of every store that holds some, eligible or not."""
        self.env.cr.execute("SELECT DISTINCT store_id FROM omni_inventory_queue")
        stores = self.env["omni.store"].browse([row[0] for row in self.env.cr.fetchall()])
        for store in stores:
            store._omni_inventory_drop_stale()

    def _omni_inventory_drop_stale(self):
        """Delete rows this store can never push (F7); they are not late, they are gone."""
        self.ensure_one()
        queue = self.env["omni.inventory.queue"]
        if not self._omni_inventory_eligible():
            queue.search([("store_id", "=", self.id)]).unlink()
            return
        # Raw SQL below: push pending product, mapping and queue values to the database first.
        self.env.flush_all()
        # One statement finds every stale row, so the cost does not depend on how many rows wait.
        self.env.cr.execute(
            """
            SELECT q.id
            FROM omni_inventory_queue q
            JOIN product_product p ON p.id = q.product_id
            JOIN product_template t ON t.id = p.product_tmpl_id
            WHERE q.store_id = %s
              AND (
                NOT p.active OR NOT t.active
                OR NOT EXISTS (
                    SELECT 1 FROM omni_external_mapping m
                    WHERE m.store_id = q.store_id
                      AND m.res_model = 'product.product'
                      AND m.res_id = q.product_id
                )
              )
            """,
            (self.id,),
        )
        queue.browse([row[0] for row in self.env.cr.fetchall()]).unlink()

    def _omni_inventory_select(self, limit=INVENTORY_BATCH_SIZE, exclude_ids=()):
        """Rows due now for this store: changes first, then the oldest first seen."""
        self.ensure_one()
        now = self._omni_inventory_now()
        domain = [
            ("store_id", "=", self.id),
            "|", ("next_attempt_at", "=", False), ("next_attempt_at", "<=", now),
        ]
        if exclude_ids:
            domain.append(("id", "not in", list(exclude_ids)))
        return self.env["omni.inventory.queue"].search(
            domain, limit=limit, order="priority, first_seen, id",
        )

    @api.private
    def _omni_inventory_clean_env(self):
        """This store under a server-chosen context: only its company, nothing from the caller (F11)."""
        self.ensure_one()
        company = self.company_id
        clean = self.with_env(self.env(context={
            "allowed_company_ids": [company.id],
            "company_id": company.id,
        }))
        return clean.with_company(company)

    def _omni_inventory_isolated_call(self, fn, *args):
        """Run ``fn(*args)`` inside a savepoint; return ``(None, ex)`` on non-transient errors."""
        try:
            with self.env.cr.savepoint():
                return fn(*args), None
        except Exception as ex:  # pylint: disable=broad-exception-caught
            self._omni_reraise_if_transient(ex)
            return None, ex

    def _omni_inventory_batch_codes(self, products):
        """Return ``{product_id: [code, ...]}`` for ``products`` on this store."""
        codes_by_product = {}
        if not products:
            return codes_by_product
        for mapping in self.env["omni.external.mapping"].search_read(
            [
                ("store_id", "=", self.id),
                ("res_model", "=", "product.product"),
                ("res_id", "in", products.ids),
            ],
            ["res_id", "code"],
            order="id",
            load="",
        ):
            codes_by_product.setdefault(mapping["res_id"], []).append(mapping["code"])
        return codes_by_product

    def _omni_inventory_batch_qtys(self, products, store_locs, qty_field):
        """Return ``{store_loc_id: {product_id: qty}}`` for ``products`` across ``store_locs``."""
        qty_by_loc = {}
        if not products:
            return qty_by_loc
        store_locs.validate_disjoint_locations()
        for loc in store_locs:
            loc_qtys = products.with_context(location=loc.location_ids.ids).read([qty_field])
            qty_by_loc[loc.id] = {rec["id"]: float(rec[qty_field] or 0.0) for rec in loc_qtys}
        return qty_by_loc

    def _omni_inventory_row_payload(self, row, store_locs, qty_field, batch_cache):
        """Build ``(revision, codes, payload)`` for one queue row, falling back per product if batch read failed."""
        codes_by_product, qty_by_loc = batch_cache
        revision = row.revision
        product = row.product_id
        if codes_by_product is None:
            codes = self._omni_inventory_batch_codes(product).get(product.id) or []
        else:
            codes = codes_by_product.get(product.id) or []
        if len(codes) > 20:
            _logger.warning(
                "Inventory product %s on store %s has %s external mappings",
                product.id, self.id, len(codes),
            )
        done = set(row.done_codes or ())
        codes = [code for code in codes if code not in done]
        if codes:
            shift = (row.attempts or 0) % len(codes)
            if shift:
                codes = codes[shift:] + codes[:shift]
        payload = None
        if codes:
            tracked = product._omni_is_inventory_tracked()
            # A product that stopped being tracked still owes one zero after a BoM change.
            if tracked or row.bom_changed:
                if tracked and qty_by_loc is None:
                    row_qtys = self._omni_inventory_batch_qtys(product, store_locs, qty_field)
                else:
                    row_qtys = qty_by_loc
                payload = [
                    {
                        "qty": (
                            row_qtys[loc.id].get(product.id, 0.0) if tracked else 0.0
                        ),
                        "external_location_id": loc.external_location_id,
                    }
                    for loc in store_locs
                ]
        return revision, codes, payload

    def _omni_inventory_payload(self, rows):
        """Return ``(data, rows_by_code, revisions)`` for these queue rows."""
        self.ensure_one()
        store_locs = self.location_ids.filtered("location_ids")
        qty_field = self.inventory_qty_field or "free_qty"
        data = {}
        rows_by_code = {}
        revisions = {}
        dropped = self.env["omni.inventory.queue"]
        # Read the queue revision before building the payload so a newer change remains pending.
        rows.invalidate_recordset(["revision", "done_codes"])
        products = rows.product_id
        codes_by_product, _codes_err = self._omni_inventory_isolated_call(
            self._omni_inventory_batch_codes, products,
        )
        qty_by_loc, _qty_err = self._omni_inventory_isolated_call(
            self._omni_inventory_batch_qtys, products, store_locs, qty_field,
        )
        batch_cache = (codes_by_product, qty_by_loc)
        for row in rows:
            result, ex = self._omni_inventory_isolated_call(
                self._omni_inventory_row_payload, row, store_locs, qty_field, batch_cache,
            )
            if ex is not None:
                reason = type(ex).__name__
                _logger.warning("Inventory payload skipped for queue row %s [%s]", row.id, reason)
                self._omni_inventory_defer(row, reason, self._omni_inventory_now())
                continue
            revision, codes, payload = result
            if payload is None:
                dropped |= row
                continue
            for code in codes:
                data[code] = payload
                rows_by_code[code] = row
            revisions[row.id] = revision
        if dropped:
            dropped.unlink()
        return data, rows_by_code, revisions

    def _omni_inventory_commit(self, processed=0, *, remaining=None):
        """Commit on this store's cron environment so `_commit_progress` keeps its cron keys (F4)."""
        return self.env["ir.cron"]._commit_progress(processed, remaining=remaining)

    def _omni_inventory_apply(self, results, session):
        """Apply request outcomes and finish a queue row once every code has an outcome."""
        self.ensure_one()
        now = self._omni_inventory_now()
        late_after = timedelta(minutes=INVENTORY_LATE_MINUTES)
        delivered_late = 0
        max_delivered_delay = 0
        refused = []
        done_by_row = {}
        for code, status, reason in results:
            row = session["rows_by_code"].pop(code, None)
            if not row or not row.exists():
                continue
            row_id = row.id
            if status == "delivered":
                session["delivered"].add(row_id)
                done_by_row.setdefault(row_id, []).append(code)
            elif status == "refused":
                refused.append((code, reason))
                done_by_row.setdefault(row_id, []).append(code)
            elif row_id not in session["failed"]:
                self._omni_inventory_defer(row, reason, now)
                session["failed"].add(row_id)

            session["remaining_codes"][row_id] -= 1
            if session["remaining_codes"][row_id] or row_id in session["failed"]:
                continue
            row.invalidate_recordset(["revision"])
            if row.revision != session["revisions"][row_id]:
                # A newer change was queued after the quantity was read.
                continue
            if row_id in session["delivered"] and row.priority == "change" and now - row.first_seen > late_after:
                delivered_late += 1
                delay_minutes = int((now - row.first_seen).total_seconds() // 60)
                max_delivered_delay = max(max_delivered_delay, delay_minutes)
            row.unlink()
        for row_id, new_done in done_by_row.items():
            row = self.env["omni.inventory.queue"].browse(row_id)
            if not row.exists():
                continue
            row.invalidate_recordset(["revision", "done_codes"])
            if row.revision != session["revisions"][row_id]:
                continue
            row.write({"done_codes": list(dict.fromkeys([*(row.done_codes or ()), *new_done]))})
        if refused:
            self._omni_inventory_alert_refused(refused)
        return delivered_late, max_delivered_delay

    def _omni_inventory_defer(self, row, reason, now):
        """Back off one failing row while preserving its pending stock revision."""
        attempts = row.attempts + 1
        exponent = min(attempts - 1, INVENTORY_BACKOFF_MAX_MINUTES.bit_length())
        delay = min(2 ** exponent, INVENTORY_BACKOFF_MAX_MINUTES)
        row.write({
            "attempts": attempts,
            "last_error": (reason or "")[:250],
            "next_attempt_at": now + timedelta(minutes=delay),
        })

    def _omni_inventory_late_stats(self, delivered_late=0, delivered_delay_minutes=0):
        """Count change rows already past five minutes, with the worst delay and the latest error."""
        self.ensure_one()
        now = self._omni_inventory_now()
        # Aggregated in SQL: this runs per store after every request, so fetching every late row
        # into the ORM would grow with the backlog.
        self.env.flush_all()
        self.env.cr.execute(
            """
            SELECT COUNT(*), MIN(first_seen)
            FROM omni_inventory_queue
            WHERE store_id = %s AND priority = 'change' AND first_seen < %s
            """,
            (self.id, now - timedelta(minutes=INVENTORY_LATE_MINUTES)),
        )
        pending, oldest = self.env.cr.fetchone()
        self.env.cr.execute(
            """
            SELECT last_error
            FROM omni_inventory_queue
            WHERE store_id = %s AND priority = 'change' AND first_seen < %s
              AND last_error IS NOT NULL AND last_error != ''
            ORDER BY pending_since DESC, id DESC
            LIMIT 1
            """,
            (self.id, now - timedelta(minutes=INVENTORY_LATE_MINUTES)),
        )
        row = self.env.cr.fetchone()
        worst = now - oldest if oldest else timedelta(0)
        pending_delay = int(worst.total_seconds() // 60)
        return {
            "pending": pending,
            "delivered": delivered_late,
            "delay_minutes": max(pending_delay, delivered_delay_minutes),
            "last_error": row[0] if row else "",
        }

    def _omni_inventory_alert_late(self, store_stats):
        """Create or refresh this store's single late-push activity; never complete it."""
        self.ensure_one()
        if not store_stats["pending"] and not store_stats["delivered"]:
            return self.env["mail.activity"]
        note = self.env._(
            "%(pending)s product(s) still waiting, %(delivered)s pushed late, worst delay "
            "%(delay)s minute(s).",
            pending=store_stats["pending"],
            delivered=store_stats["delivered"],
            delay=store_stats["delay_minutes"],
        )
        if store_stats["last_error"]:
            note += " " + self.env._("Last error: %(error)s", error=store_stats["last_error"])
        return self._omni_inventory_activity(
            f"omni_inventory_late:{self.id}",
            self.env._("Omnichannel inventory push is late"),
            note,
        )

    def _omni_inventory_alert_refused(self, codes_reasons):
        """Keep one refused-codes activity per store; a refused code stays listed until it is marked done.

        The activity preserves each refusal even after the shared queue row is deleted.
        """
        self.ensure_one()
        key = f"omni_inventory_refused:{self.id}"
        existing = self.activity_ids.filtered(lambda activity: activity.omni_alert_key == key)[:1]
        listed = html2plaintext(existing.note or "") if existing else ""
        fresh = [
            (code, reason) for code, reason in codes_reasons
            if not re.search(rf"(?:^|[\s,]){re.escape(code)}: ", listed)
        ]
        if not fresh:
            return existing
        shown = fresh[:20]
        note = self.env._(
            "%(count)s product code(s) refused: %(codes)s",
            count=len(shown),
            codes=", ".join(f"{code}: {reason}" for code, reason in shown),
        )
        if len(fresh) > len(shown):
            note += " " + self.env._("%(more)s more not listed.", more=len(fresh) - len(shown))
        if existing:
            existing.note = Markup("%s<br/>%s") % (existing.note or "", note)
            return existing
        return self._omni_inventory_activity(
            key,
            self.env._("Omnichannel inventory push was refused"),
            note,
        )

    @api.private
    def _omni_inventory_activity(self, key, summary, note):
        """One open activity per key, updated in place, so repeated runs never pile alerts up."""
        self.ensure_one()
        existing = self.activity_ids.filtered(lambda activity: activity.omni_alert_key == key)[:1]
        if existing:
            if html2plaintext(existing.note or "").strip() != note.strip():
                existing.note = note
            return existing
        return self.activity_schedule(
            act_type_xmlid="mail.mail_activity_data_warning",
            summary=summary,
            note=note,
            user_id=self._omni_alert_user(key).id,
            omni_alert_key=key,
        )

    def _omni_inventory_start_batch(self, session):
        """Select the next batch of unsent rows and build its generator; False when nothing is left."""
        self.ensure_one()
        clean = self._omni_inventory_clean_env()
        while True:
            self._omni_inventory_drop_stale()
            rows = self._omni_inventory_select(exclude_ids=session["sent"])
            if not rows:
                return False
            rows = rows.with_env(clean.env)
            data, rows_by_code, revisions = clean._omni_inventory_payload(rows)
            if data:
                break
            # A batch of only untracked rows is dropped by the payload build; keep selecting so the
            # tracked rows behind it are still pushed this run.
        session["sent"].update(row.id for row in rows_by_code.values())
        session["rows_by_code"] = rows_by_code
        session["revisions"] = revisions
        session["remaining_codes"] = Counter(row.id for row in rows_by_code.values())
        session["delivered"] = set()
        session["failed"] = set()
        try:
            session["generator"] = clean._omni_get_adapter().iter_export_inventory(data)
        except (OmniError, NotImplementedError):
            self._omni_inventory_backoff_adapter(session)
            return False
        return True

    def _omni_inventory_backoff_adapter(self, session):
        """Defer current rows when the store has no compatible inventory adapter."""
        rows = session["rows_by_code"]
        self._omni_inventory_apply(
            [(code, "failed", "no_adapter_configured") for code in rows], session,
        )
        session.update(generator=None, rows_by_code={}, revisions={})

    def _omni_inventory_dispatch_step(self, session):
        """Advance this store by at most one request.

        Returns ``True`` when a request was made, ``False`` when a batch was drained without a
        request, and ``None`` when the store has nothing left this run.
        """
        self.ensure_one()
        if not self._omni_inventory_eligible():
            self._omni_inventory_drop_stale()
            return None
        if session["generator"] is None and not self._omni_inventory_start_batch(session):
            return None
        try:
            results = next(session["generator"])
        except (OmniError, NotImplementedError):
            self._omni_inventory_backoff_adapter(session)
            return None
        except StopIteration as stop:
            session["generator"] = None
            self._omni_inventory_apply([
                (code, "failed", "no_inventory_outcome") for code in session["rows_by_code"]
            ], session)
            # The adapter returns True when a request failed for the whole shop (rate limit, busy
            # token): rest the shop for this run instead of failing the next batch the same way.
            return None if stop.value else False  # pylint: disable=using-constant-test
        late_count, late_delay = self._omni_inventory_apply(results, session)
        session["delivered_late"] += late_count
        session["delivered_late_delay"] = max(
            session.get("delivered_late_delay", 0),
            late_delay,
        )
        return True

    @api.model
    def _omni_inventory_dispatch_cron(self):
        """One-minute dispatcher: ingest the log, then give each eligible shop one request per turn."""
        model = self.env["omni.store"]
        model._omni_inventory_ingest()
        model._omni_inventory_drop_all_stale()
        budget = model._omni_inventory_commit(remaining=model._omni_inventory_due_count())

        stores = model._omni_inventory_eligible_stores()
        sessions = {
            store.id: {
                "store": store,
                "generator": None,
                "sent": set(),
                "rows_by_code": {},
                "revisions": {},
                "delivered_late": 0,
                "delivered_late_delay": 0,
            }
            for store in stores
        }
        # F5: a shop whose every row is deferred is still checked before the first request.
        for store in stores:
            store._omni_inventory_alert_late(store._omni_inventory_late_stats())
        budget = model._omni_inventory_commit(remaining=model._omni_inventory_due_count())

        active = [store.id for store in stores]
        self.env.cr.execute(
            "SELECT value FROM ir_config_parameter WHERE key = %s",
            (INVENTORY_DISPATCH_CURSOR_PARAM,),
        )
        cursor_row = self.env.cr.fetchone()
        raw_cursor = cursor_row[0] if cursor_row else ""
        last_store_id = int(raw_cursor) if raw_cursor and raw_cursor.isdigit() else 0
        if last_store_id and active:
            active = [sid for sid in active if sid > last_store_id] + [sid for sid in active if sid <= last_store_id]
        last_serviced = None
        while active and budget >= INVENTORY_MIN_BUDGET:
            progressed = False
            for store_id in list(active):
                if budget < INVENTORY_MIN_BUDGET:
                    break
                session = sessions[store_id]
                store = session["store"]
                outcome = store._omni_inventory_dispatch_step(session)
                if outcome is None:
                    active.remove(store_id)
                    continue
                progressed = True
                last_serviced = store_id
                if not outcome:
                    continue
                budget = model._omni_inventory_commit(
                    1, remaining=model._omni_inventory_due_count(),
                )
                # F10: a stock change committed during the request becomes a committed queue row.
                model._omni_inventory_ingest()
                budget = model._omni_inventory_commit(
                    remaining=model._omni_inventory_due_count(),
                )
                store._omni_inventory_alert_late(store._omni_inventory_late_stats(
                    session["delivered_late"],
                    session["delivered_late_delay"],
                ))
                budget = model._omni_inventory_commit(
                    remaining=model._omni_inventory_due_count(),
                )
            if not progressed:
                break
        if last_serviced is not None:
            self.env.cr.execute(
                "INSERT INTO ir_config_parameter (key, value, create_uid, write_uid, create_date, write_date) "
                "VALUES (%s, %s, %s, %s, NOW() AT TIME ZONE 'UTC', NOW() AT TIME ZONE 'UTC') "
                "ON CONFLICT (key) DO UPDATE SET value = EXCLUDED.value, "
                "write_uid = EXCLUDED.write_uid, write_date = EXCLUDED.write_date",
                (INVENTORY_DISPATCH_CURSOR_PARAM, str(last_serviced), self.env.uid, self.env.uid),
            )

        # Re-check every store that started this run: one whose rows were all deferred was dropped
        # from `active` on turn one, and it may have crossed five minutes during another store's
        # slow request.
        for store_id in sessions:
            store = sessions[store_id]["store"]
            store._omni_inventory_alert_late(store._omni_inventory_late_stats(
                sessions[store_id]["delivered_late"],
                sessions[store_id]["delivered_late_delay"],
            ))
        model._omni_inventory_commit(remaining=model._omni_inventory_due_count())
