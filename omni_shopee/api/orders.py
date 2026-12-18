# License OPL-1 or later (https://www.odoo.com/documentation/user/14.0/legal/licenses/licenses.html#odoo-apps).
"""Shopee order discovery, import, and parsing."""

from datetime import datetime, timezone
import time

from odoo.exceptions import UserError
from odoo.tools import LazyTranslate

from .. import const
from .. import order_sweep
from ..exceptions import DenseWindowError, ShopeeResponseFormatError, raise_transient_error
from ..order_parser import ShopeeOrderParser
from ..ship_cutoff import creation_epoch

_SECONDS_PER_DAY = 24 * 60 * 60

_lt = LazyTranslate(__name__, default_lang='en_US')


class OrdersMixin:
    """Shopee order discovery, import, and parsing."""

    # pylint: disable-next=too-many-arguments,too-many-positional-arguments
    def _fetch_order_list(
        self, time_from, time_to, cursor='', page_size=const.ORDER_LIST_PAGE_SIZE,
        time_range_field='update_time', order_status=None
    ):
        params = {
            'time_range_field': time_range_field,
            'time_from': int(time_from),
            'time_to': int(time_to),
            'page_size': page_size,
            'cursor': cursor or '',
        }
        if order_status:
            params['order_status'] = order_status
        operation = 'get_order_list'
        res = self._shopee_request(operation, method='GET', params=params, strict_envelope=True)
        if not isinstance(res, dict):
            raise ShopeeResponseFormatError(operation, 'response')
        if not isinstance(res.get('more'), bool):
            raise ShopeeResponseFormatError(operation, 'more')
        order_list = res.get('order_list')
        if not isinstance(order_list, list) or any(not isinstance(row, dict) for row in order_list):
            raise ShopeeResponseFormatError(operation, 'order_list')
        order_sn_list = [row.get('order_sn') for row in order_list]
        if any(not isinstance(sn, str) or not sn.strip() for sn in order_sn_list):
            raise ShopeeResponseFormatError(operation, 'order_sn')
        return order_sn_list, res.get('next_cursor') or '', res['more']

    def sweep_order_sns_step(self, state, time_range_field='update_time', order_status=None):
        """Read the next part of a resumable order search."""
        lo, hi = order_sweep.window(state)
        sns, more = self._fetch_whole_window(lo, hi, time_range_field=time_range_field, order_status=order_status)
        if more:
            narrowed = order_sweep.after_overflow(state, lo)
            if narrowed is None:
                raise DenseWindowError(lo, hi, order_status, env=self._bound_env())
            return None, narrowed
        return sns, order_sweep.after_complete(state, lo, len(sns))

    def list_order_sns(self, time_from, time_to, time_range_field='update_time', order_status=None):
        """Collect order identifiers within the requested time range."""
        found, calls = {}, 0
        if int(time_from) > int(time_to):
            return [], 0
        state = order_sweep.first_state('', time_from, time_to)
        while state is not None:
            sns, state = self.sweep_order_sns_step(state, time_range_field, order_status)
            calls += 1
            if sns:
                found.update(dict.fromkeys(sns))
        return list(found), calls

    def _fetch_order_details(self, order_sn_list):
        if not order_sn_list:
            return []
        batch_size = const.ORDER_DETAIL_BATCH_SIZE
        batches = [order_sn_list[i:i + batch_size] for i in range(0, len(order_sn_list), batch_size)]
        details = []
        for batch in batches:
            params = {
                'order_sn_list': ','.join(batch),
                'response_optional_fields': const.ORDER_OPTIONAL_FIELDS,
            }
            operation = 'get_order_detail'
            res = self._shopee_request(operation, method='GET', params=params, strict_envelope=True)
            rows = res.get('order_list') if isinstance(res, dict) else None
            if not isinstance(rows, list):
                raise ShopeeResponseFormatError(operation, 'order_list')
            if any(not isinstance(row, dict) or row.get('order_sn') not in batch for row in rows):
                raise ShopeeResponseFormatError(operation, 'order_sn')
            details.extend(rows)
        return details

    def _fetch_whole_window(self, lo, hi, time_range_field='update_time', order_status=None):
        sns, _cursor, more = self._fetch_order_list(
            lo, hi, cursor='', time_range_field=time_range_field, order_status=order_status
        )
        return list(dict.fromkeys(sns)), more

    def _split_by_status(self, lo, hi):
        sns, dense = {}, []
        for status in const.ORDER_LIST_FILTER_STATUSES:
            found, more = self._fetch_whole_window(lo, hi, order_status=status)
            if more:
                dense.append(status)
            else:
                sns.update(dict.fromkeys(found))
        return list(sns), dense

    def _details_or_retry(self, sns):
        by_sn = {d['order_sn']: d for d in self._fetch_order_details(sns) if d.get('order_sn')}
        missing = [sn for sn in sns if sn not in by_sn]
        if missing:
            by_sn.update({d['order_sn']: d for d in self._fetch_order_details(missing) if d.get('order_sn')})
            missing = [sn for sn in sns if sn not in by_sn]
        if missing:
            sample_str = ', '.join(missing[:5])
            raise_transient_error(
                self._bound_env(),
                self._translate(_lt(
                    'Shopee did not return the detail of %(value)s orders (%(sample_str)s); the import run '
                    'stops and keeps its resume date.',
                    value=len(missing),
                    sample_str=sample_str,
                )),
                seconds=300,
            )
        return by_sn

    def _orders_data_for(self, sns, t0):
        by_sn = self._details_or_retry(sns) if sns else {}
        rows = (self.store._shopee_lookup_skipped_rows(sns)  # pylint: disable=protected-access
                if getattr(self.store, 'orders_cut_off_datetime', False) else None)
        orders_data = []
        for sn in sns:
            detail = by_sn[sn]
            if int(detail.get('update_time') or 0) > t0:
                continue
            if detail.get('order_status') not in const.ORDER_STATUSES_TO_SYNC:
                continue
            orders_data.append(self.order_data_from_detail(detail, t0, skipped_rows=rows))
        return orders_data

    # pylint: disable-next=too-many-branches
    def receive_orders(self, page_token=None):
        """Fetch the next page for the current order import run."""
        self._run_end = None
        self._run_held = False
        store = self.store
        if not store or not hasattr(store, '_shopee_import_claim_page'):
            return [], None

        # pylint: disable-next=protected-access
        state = store._shopee_import_claim_page(page_token)
        if state.seq == 1 and state.t0 - state.time_from > const.ORDER_LIST_MAX_DAYS_RANGE * _SECONDS_PER_DAY:
            if hasattr(store, '_shopee_import_log'):
                # pylint: disable-next=protected-access
                store._shopee_import_log(
                    'run.backlog',
                    f'resume date is {(state.t0 - state.time_from) // _SECONDS_PER_DAY} days old; sweeping '
                    f'[{state.time_from}, {state.t0}] in windows of at most {const.ORDER_LIST_MAX_DAYS_RANGE} days',
                    level='warning',
                )
        if state.is_terminal:
            env = self._bound_env()
            if not env or 'omni.shopee.import.hold' not in env:
                raise UserError(
                    self._translate(_lt(
                        'Import state is terminal with holds, but omni.shopee.import.hold model is not '
                        'available.'
                    ))
                )
            # pylint: disable-next=protected-access
            hold = env['omni.shopee.import.hold']._shopee_for_run(store, state)
            # pylint: disable-next=protected-access
            hold._shopee_mark_held()
            # pylint: disable-next=protected-access
            store._shopee_import_finish_page(None)
            self._run_held = True
            return [], page_token
        if state.time_from > state.t0:
            # pylint: disable-next=protected-access
            store._shopee_import_finish_page(None)
            self._run_end = state.t0
            return [], None
        lo, hi = order_sweep.window(state)
        sns, more = self._fetch_whole_window(lo, hi)
        if more:
            narrowed = order_sweep.after_overflow(state, lo)
            if narrowed is not None:
                # pylint: disable-next=protected-access
                store._shopee_import_finish_page(narrowed)
                return [], order_sweep.encode(narrowed)
            sns, dense = self._split_by_status(lo, hi)
            if dense:
                env = self._bound_env()
                if not env or 'omni.shopee.import.hold' not in env:
                    raise UserError(
                        self._translate(_lt(
                            'Dense window [%(lo)s, %(hi)s] has overflowing statuses %(dense)s, but '
                            'omni.shopee.import.hold model is not available.',
                            lo=lo,
                            hi=hi,
                            dense=dense,
                        ))
                    )
                # pylint: disable-next=protected-access
                hold = env['omni.shopee.import.hold']._shopee_for_run(store, state)
                for status in dense:
                    # pylint: disable-next=protected-access
                    hold._shopee_add_line(lo, hi, status)
        orders_data = self._orders_data_for(sns, state.t0)
        nxt = order_sweep.after_complete(state, lo, len(sns))
        if nxt is None:
            env = self._bound_env()
            if (
                env
                and 'omni.shopee.import.hold' in env
                and env['omni.shopee.import.hold'].sudo().search_count([
                    ('store_id', '=', store.id), ('run_id', '=', state.run_id)
                ])
            ):
                nxt = order_sweep.terminal(state)
        # pylint: disable-next=protected-access
        store._shopee_import_finish_page(nxt)
        if nxt is None:
            self._run_end = state.t0
        return orders_data, (order_sweep.encode(nxt) if nxt else None)

    def receive_order(self, order_id):
        """Fetch one order with its available escrow data."""
        details = self._fetch_order_details([str(order_id)])
        if not details:
            return {}
        return self.order_data_from_detail(details[0], None)

    def parse_order(self, raw: dict) -> dict:
        """Convert Shopee order details into the Omnichannel order contract."""
        data = raw
        if hasattr(raw, 'raw_data'):
            data = raw.raw_data
        elif isinstance(raw, dict) and 'data' in raw and isinstance(raw['data'], dict):
            data = raw['data']
        if getattr(self.store, 'orders_cut_off_datetime', False) and not creation_epoch(data):
            # The import gate may let an operator approve an unknown timestamp after review.
            data = dict(data, create_time=False)
        parser = ShopeeOrderParser(data, settings=self._settings, env=self._bound_env())
        return parser.parse()

    def get_order_detail(self, order_sn):
        """Fetch the detail payload for one Shopee order."""
        details = self._fetch_order_details([str(order_sn)])
        return details[0] if details else {}

    def run_end_datetime(self):
        """Return the end of the active import window."""
        if self._run_end is None:
            return None
        return datetime.fromtimestamp(
            self._run_end - const.ORDER_LIST_RUN_END_MARGIN,
            tz=timezone.utc
        ).replace(tzinfo=None)

    def run_is_held(self):
        """Return whether the active window is held for review."""
        return self._run_held

    def _has_unchanged_input_record(self, order_sn, order_status):
        """Return True if an input record already exists for ``order_sn`` with the same status."""
        env = self._bound_env()
        store_id = getattr(self.store, 'id', False)
        if not env or not store_id or not order_sn:
            return False
        existing = env['omni.input.record'].search([
            ('store_id', '=', store_id),
            ('name', '=', str(order_sn)),
        ], limit=1)
        if not existing:
            return False
        old_status = (existing._to_dict() or {}).get('order_status')
        return not order_status or order_status == old_status

    def order_data_from_detail(self, detail, t0, *, skipped_rows=None):
        """Prepare an order for import from its detail and escrow data."""
        sn = detail.get('order_sn')
        cutoff = getattr(self.store, 'orders_cut_off_datetime', False)
        if (
            not self._has_unchanged_input_record(sn, detail.get('order_status'))
            and (
                not cutoff
                or not self.store._shopee_cutover_gate(  # pylint: disable=protected-access
                    detail, sn, rows=skipped_rows, log_skip=False
                )
            )
        ):
            self._attach_order_escrow(detail, sn)
        update_ts = detail.get('update_time') or t0 or int(time.time())
        create_ts = creation_epoch(detail) if cutoff else detail.get('create_time')
        create_ts = create_ts or update_ts
        return {
            'id': sn,
            'data': detail,
            'updated_at': datetime.fromtimestamp(update_ts, tz=timezone.utc).strftime('%Y-%m-%d %H:%M:%S'),
            'created_at': datetime.fromtimestamp(create_ts, tz=timezone.utc).strftime('%Y-%m-%d %H:%M:%S'),
        }
