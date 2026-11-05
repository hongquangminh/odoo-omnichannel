# License OPL-1 or later (https://www.odoo.com/documentation/user/14.0/legal/licenses/licenses.html#odoo-apps).
# pylint: disable=protected-access,no-member,duplicate-code,too-many-public-methods,invalid-name
# pylint: disable=too-many-lines,too-many-arguments,too-many-positional-arguments
# pylint: disable=unused-argument,import-error,no-name-in-module,missing-module-docstring
# pylint: disable=missing-class-docstring,missing-function-docstring,too-many-locals,broad-exception-caught
from odoo.tests.common import TransactionCase

from odoo.addons.omni_shopee import const, ship_cutoff

CUT = 1_800_000_000


def detail(status='READY_TO_SHIP', create_time=CUT - 86400, pickup=0, packages=None, **extra):
    d = {
        'order_sn': 'SN', 'order_status': status, 'create_time': create_time,
        'package_list': packages if packages is not None else [{'logistics_status': 'LOGISTICS_READY'}],
        **extra,
    }
    if pickup is not None:
        d['pickup_done_time'] = pickup
    return d


def pkgs(*statuses):
    return [{'package_number': f'P{i}', 'logistics_status': s} for i, s in enumerate(statuses)]


class TestShipCutoffDecide(TransactionCase):

    def assertSkip(self, d, reason, state):
        self.assertEqual(ship_cutoff.decide(d, CUT), ship_cutoff.Decision(False, reason, state))

    def assertKeep(self, d):
        self.assertEqual(ship_cutoff.decide(d, CUT), ship_cutoff.KEEP)

    def test_unshipped_is_kept(self):
        self.assertKeep(detail())
        self.assertKeep(detail(status='PROCESSED', packages=pkgs('LOGISTICS_REQUEST_CREATED')))

    def test_shipped_before_cutoff_is_skipped(self):
        self.assertSkip(detail(status='SHIPPED', pickup=CUT - 3600), 'shipped_before_cutoff', 'auto_legacy')

    def test_boundary_second(self):
        self.assertKeep(detail(status='SHIPPED', pickup=CUT))
        self.assertSkip(detail(status='SHIPPED', pickup=CUT - 1), 'shipped_before_cutoff', 'auto_legacy')

    def test_shipped_after_cutoff_is_kept(self):
        self.assertKeep(detail(status='SHIPPED', pickup=CUT + 60))

    def test_shipped_status_without_pickup_time_is_skipped(self):
        for status in const.SHIPPED_ORDER_STATUSES:
            with self.subTest(status=status):
                self.assertSkip(detail(status=status, pickup=0), 'unknown_ship_time', 'pending_review')

    def test_cancelled(self):
        self.assertKeep(detail(status='CANCELLED', pickup=0))
        # cancelled after the carrier took it (seen 3 times in the 600-order sample): still shipped before
        self.assertSkip(detail(status='CANCELLED', pickup=CUT - 60), 'shipped_before_cutoff', 'auto_legacy')

    def test_malformed_pickup_time_counts_as_zero(self):
        for bad in (None, '1799990000', 'abc', True, -5, [1]):
            with self.subTest(bad=bad):
                self.assertSkip(detail(status='COMPLETED', pickup=bad), 'unknown_ship_time', 'pending_review')
                self.assertKeep(detail(status='READY_TO_SHIP', pickup=bad))
        d = detail(status='COMPLETED')
        del d['pickup_done_time']
        self.assertSkip(d, 'unknown_ship_time', 'pending_review')

    def test_created_after_cutoff_always_kept(self):
        after = CUT + 10
        self.assertKeep(detail(status='SHIPPED', create_time=after, pickup=0))
        self.assertKeep(detail(status='SHIPPED', create_time=after,
                               packages=pkgs('LOGISTICS_PICKUP_DONE', 'LOGISTICS_READY')))
        self.assertKeep(detail(status='SHIPPED', create_time=CUT, pickup=CUT - 5))

    def test_multi_package_with_a_picked_package_is_skipped(self):
        for status in ('READY_TO_SHIP', 'PROCESSED', 'SHIPPED'):
            with self.subTest(status=status):
                self.assertSkip(detail(status=status, packages=pkgs('LOGISTICS_PICKUP_DONE', 'LOGISTICS_READY')),
                                'multi_package', 'pending_review')

    def test_multi_package_not_picked_is_kept(self):
        self.assertKeep(detail(packages=pkgs('LOGISTICS_READY', 'LOGISTICS_REQUEST_CREATED', 'LOGISTICS_INVALID')))
        self.assertKeep(detail(status='CANCELLED', packages=pkgs('LOGISTICS_REQUEST_CANCELED', 'LOGISTICS_INVALID')))

    def test_multi_package_unknown_status_is_skipped(self):
        self.assertSkip(detail(packages=pkgs('LOGISTICS_READY', 'LOGISTICS_SOMETHING_NEW')),
                        'multi_package', 'pending_review')

    def test_multi_package_not_started_is_kept(self):
        # seen in the 14-day dev dry run: Shopee's "not started" package status means nothing was picked up
        self.assertKeep(detail(packages=pkgs('LOGISTICS_NOT_START', 'LOGISTICS_READY')))

    def test_not_started_package_status_is_not_reported_as_unknown(self):
        self.assertEqual(ship_cutoff.unknown_logistics_statuses(
            detail(packages=pkgs('LOGISTICS_NOT_START'))), set())

    def test_unknown_logistics_statuses(self):
        self.assertEqual(ship_cutoff.unknown_logistics_statuses(
            detail(packages=pkgs('LOGISTICS_READY', 'LOGISTICS_X', 'LOGISTICS_PICKUP_DONE'))), {'LOGISTICS_X'})
        self.assertEqual(ship_cutoff.unknown_logistics_statuses(detail(packages=[])), set())
