# License OPL-1 or later (https://www.odoo.com/documentation/user/14.0/legal/licenses/licenses.html#odoo-apps).
"""Shopee warehouse mapping and inventory export."""

from collections import Counter, defaultdict
from collections.abc import Iterator

from .. import const
from ..exceptions import ShopeeAPIError, format_safe_error, is_transient_error, reraise_if_transient
from ..product_code import split_product_code
from . import _logger
from ._pinned_image import _is_promotion_rejection

_INVENTORY_OUTCOME_RANK = {'delivered': 0, 'refused': 1, 'failed': 2}


def _stock_model_id(value):
    """Return a valid non-negative Shopee model ID (zero allowed), else None."""
    if isinstance(value, str) and value.isascii() and value.isdecimal() and len(value) <= 19:
        value = int(value)
    if isinstance(value, int) and not isinstance(value, bool) and value >= 0:
        return value
    return None


def _stock_result_entries(entries):
    """Yield stock results keyed by a valid Shopee model ID (including zero)."""
    if not isinstance(entries, list):
        return
    for entry in entries:
        model_id = _stock_model_id(entry.get('model_id')) if isinstance(entry, dict) else None
        if model_id is not None:
            yield model_id, entry


def _classify_stock_update_response(response, model_codes):
    """Map update_stock response entries to (codes, status, reason) tuples per model."""
    if not isinstance(response, dict):
        response = {}
    failure_entries = response.get('failure_list', response.get('failure_stock'))
    failed_models = {}
    unattributed_failure = bool(failure_entries) and not isinstance(failure_entries, list)
    for fail_entry in (failure_entries if isinstance(failure_entries, list) else []):
        f_mid = _stock_model_id(
            fail_entry.get('model_id') if isinstance(fail_entry, dict) else None,
        )
        if f_mid is None or f_mid not in model_codes:
            unattributed_failure = True
            continue
        f_reason = (
            fail_entry.get('failed_reason')
            or fail_entry.get('failure_reason')
            or ''
        )
        if isinstance(f_reason, str) and _is_promotion_rejection(f_reason):
            status, reason = 'refused', 'promotion_reserved_stock'
        else:
            status, reason = 'failed', 'stock_update_failed'
        current = failed_models.get(f_mid)
        if current is None or _INVENTORY_OUTCOME_RANK[status] > _INVENTORY_OUTCOME_RANK[current[0]]:
            failed_models[f_mid] = (status, reason)
    confirmed_models = {
        model_id for model_id, _ in _stock_result_entries(
            response.get('success_list', response.get('success_stock')),
        )
    }
    results = []
    for m_id, codes in model_codes.items():
        if unattributed_failure:
            status, reason = 'failed', 'stock_update_failed'
        elif m_id in failed_models:
            status, reason = failed_models[m_id]
        elif m_id in confirmed_models:
            status, reason = 'delivered', ''
        else:
            status, reason = 'failed', 'stock_update_unconfirmed'
        results.append((codes, status, reason))
    return results


class InventoryMixin:
    """Shopee warehouse mapping and inventory export."""

    def get_warehouse_detail(self):
        """Fetch the warehouse details for the shop."""
        return self._shopee_request('get_warehouse_detail', method='GET')

    def update_stock(self, item_id, stock_list, *, replay_on_auth=True, token_nowait=False):
        """Send updated variant stock levels for an item."""
        body = {
            'item_id': int(item_id),
            'stock_list': stock_list,
        }
        return self._shopee_request(
            'update_stock', method='POST', body=body,
            replay_on_auth=replay_on_auth, token_nowait=token_nowait,
        )

    def get_locations(self):
        """Convert Shopee warehouse information into adapter locations."""
        _logger.info('Shopee "%s": get_locations()', self._store_name)
        try:
            res = self.get_warehouse_detail()
            wh_list = res.get('warehouse_list') or []
            if wh_list:
                return [
                    {
                        'id': str(w.get('location_id') or w.get('warehouse_id')),
                        'name': w.get('warehouse_name') or 'Warehouse',
                    }
                    for w in wh_list
                ]
        except Exception as ex:  # pylint: disable=broad-exception-caught
            reraise_if_transient(self._bound_env(), ex)
            _logger.warning(
                'Shopee "%s": get_locations failed (%s), falling back to default warehouse.',
                self._store_name, format_safe_error(ex),
            )

        return [{
            'id': const.DEFAULT_LOCATION_ID,
            'name': 'Shopee Default Warehouse',
        }]

    def _prepare_inventory_export(self, inventory):
        """Validate external codes and group stock entries by Shopee item_id."""
        items_data = defaultdict(list)
        ordered_codes = []
        local_results = []
        code_parts = {}

        for external_code, data_list in inventory.items():
            try:
                item_id, model_id = split_product_code(external_code)
            except (ValueError, TypeError) as ex:
                _logger.error(
                    'Shopee "%s": invalid external_code "%s": %s',
                    self._store_name, external_code, ex,
                )
                local_results.append((external_code, 'refused', 'invalid_external_code'))
                continue

            stock_list = []
            for item_data in data_list:
                stock_entry = {
                    'model_id': model_id,
                    'normal_stock': max(0, int(item_data.get('qty', 0.0) or 0.0)),
                }
                if item_data.get('external_location_id') and str(
                    item_data['external_location_id']
                ) != const.DEFAULT_LOCATION_ID:
                    stock_entry['location_id'] = str(item_data['external_location_id'])
                stock_list.append(stock_entry)

            if not stock_list:
                local_results.append((external_code, 'failed', 'no_stock_data'))
                continue
            ordered_codes.append(external_code)
            code_parts[external_code] = len(stock_list)
            items_data[item_id].extend((entry, external_code) for entry in stock_list)

        return items_data, ordered_codes, local_results, code_parts

    def _classify_stock_update_error(self, item_id, ex):
        """Log a ShopeeAPIError from update_stock and return (should_stop, status, reason)."""
        if _is_promotion_rejection(ex.error_message):
            req_info = f' (request_id: {ex.request_id})' if ex.request_id else ''
            _logger.warning(
                'Shopee "%s": item %s stock update restricted by active promotion (%s%s). Skipping.',
                self._store_name, item_id, ex.error_code, req_info,
            )
            return False, 'refused', 'promotion_reserved_stock'
        if is_transient_error(ex):
            _logger.warning(
                'Shopee "%s": inventory export stopped on item %s: %s',
                self._store_name, item_id, type(ex).__name__,
            )
            return True, 'failed', type(ex).__name__
        reason = str(ex)
        _logger.error(
            'Shopee "%s": failed to update stock for item %s: %s',
            self._store_name, item_id, reason,
        )
        return False, 'failed', reason

    # pylint: disable-next=too-many-locals
    def iter_export_inventory(self, inventory: dict) -> Iterator[list[tuple[str, str, str]]]:
        """Push stock one request at a time and yield the final outcome of finished codes.

        Every step sends at most one update_stock request and then yields the codes whose
        every part is answered. Locally refused codes are yielded first without a request.
        A transient error fails the codes still pending and ends the generator, never raising;
        the generator then returns True so the caller can rest the shop, otherwise it returns False.
        """
        _logger.info('Shopee "%s": iter_export_inventory() for %d items', self._store_name, len(inventory))
        if not inventory:
            return False

        items_data, ordered_codes, local_results, code_parts = self._prepare_inventory_export(inventory)
        if local_results:
            yield local_results
        if not ordered_codes:
            return False

        outcomes = {}
        remaining = dict(code_parts)
        reported = set()

        def resolve(codes, part_counts, status, reason):
            for code in codes:
                current = outcomes.get(code)
                if current is None or _INVENTORY_OUTCOME_RANK[status] > _INVENTORY_OUTCOME_RANK[current[0]]:
                    outcomes[code] = (status, reason)
                remaining[code] -= part_counts[code]

        def drain():
            batch = []
            for code in ordered_codes:
                if code in reported or remaining[code] > 0:
                    continue
                status, reason = outcomes.get(code, ('failed', 'no_stock_data'))
                batch.append((code, status, reason))
                reported.add(code)
            return batch

        def fail_pending(reason):
            for code in ordered_codes:
                if code in reported:
                    continue
                outcomes[code] = ('failed', reason)
                remaining[code] = 0
            return drain()

        for item_id, stock_data in items_data.items():
            for start in range(0, len(stock_data), const.STOCK_CHUNK_SIZE):
                chunk = stock_data[start:start + const.STOCK_CHUNK_SIZE]
                part_counts = Counter(code for _, code in chunk)
                model_codes = defaultdict(set)
                for entry, code in chunk:
                    model_codes[entry['model_id']].add(code)
                try:
                    response = self.update_stock(
                        item_id,
                        [entry for entry, _ in chunk],
                        replay_on_auth=False,
                        token_nowait=True,
                    )
                except ShopeeAPIError as ex:
                    should_stop, status, reason = self._classify_stock_update_error(item_id, ex)
                    if should_stop:
                        yield fail_pending(reason)
                        return True
                    for codes in model_codes.values():
                        resolve(codes, part_counts, status, reason)
                except Exception as ex:  # pylint: disable=broad-except
                    _logger.warning(
                        'Shopee "%s": inventory export stopped on item %s: %s',
                        self._store_name, item_id, type(ex).__name__,
                    )
                    yield fail_pending(type(ex).__name__)
                    return True
                else:
                    for codes, status, reason in _classify_stock_update_response(response, model_codes):
                        resolve(codes, part_counts, status, reason)
                yield drain()
        return False
