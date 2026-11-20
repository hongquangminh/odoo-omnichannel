# License OPL-1 (https://www.odoo.com/documentation/user/14.0/legal/licenses/licenses.html#odoo-apps).
# pylint: disable=missing-class-docstring,missing-function-docstring
"""Test the Shopee fee invoice decision table."""

from odoo.tests.common import TransactionCase

from ..settlement_rules import decide_resolution


class TestDecisionTable(TransactionCase):

    def decide(self, variance, per_type, tolerance=10):
        return decide_resolution(variance, per_type, tolerance, self.env.ref('base.VND'))

    def test_row_1_exact(self):
        result = self.decide(0, {'commission': 0, 'service': 0})
        self.assertEqual(result, {'mode': 'auto', 'resolution': 'none', 'choices': ['none'], 'needs_ack': False})

    def test_row_2_within_tolerance_is_automatic(self):
        self.assertEqual(self.decide(5, {'commission': 3, 'service': 2}),
                         {'mode': 'auto', 'resolution': 'rounding', 'choices': ['rounding'], 'needs_ack': False})
        self.assertEqual(self.decide(-10, {'commission': -10}),                   # the tolerance itself is inside
                         {'mode': 'auto', 'resolution': 'rounding', 'choices': ['rounding'], 'needs_ack': False})
        self.assertEqual(self.decide(0, {'commission': 3, 'service': -3})['resolution'], 'none')
        self.assertFalse(self.decide(0, {'commission': 3, 'service': -3})['needs_ack'])

    def test_row_3_small_total_but_a_large_type_needs_acknowledgement(self):
        result = self.decide(5, {'commission': 1000, 'service': -995})            # the worked example of §5.4
        self.assertEqual((result['mode'], result['resolution'], result['needs_ack']), ('auto', 'rounding', True))
        cross = self.decide(0, {'commission': 1000, 'service': -1000})            # cross-type offset hides a gap
        self.assertEqual((cross['resolution'], cross['needs_ack']), ('none', True))

    def test_row_4_large_variance_is_a_choice_in_both_directions(self):
        for variance in (11, -11, 2000000, -2000000):
            with self.subTest(variance=variance):
                result = self.decide(variance, {'commission': variance})
                self.assertEqual((result['mode'], result['resolution'], result['choices']),
                                 ('choose', 'carry_over', ['carry_over', 'write_off']))
                self.assertTrue(result['needs_ack'])                             # its type is off by more than 10
        self.assertTrue(self.decide(11, {'commission': 1011, 'service': -1000})['needs_ack'])
        self.assertFalse(self.decide(11, {'commission': 6, 'service': 5})['needs_ack'])   # types small, total not

    def test_tolerance_is_configurable(self):
        self.assertEqual(self.decide(50, {'commission': 50}, tolerance=100)['resolution'], 'rounding')
        self.assertEqual(self.decide(50, {'commission': 50}, tolerance=0)['mode'], 'choose')
