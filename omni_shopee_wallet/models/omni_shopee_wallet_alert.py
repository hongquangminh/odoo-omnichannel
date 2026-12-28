# License OPL-1 (https://www.odoo.com/documentation/user/14.0/legal/licenses/licenses.html#odoo-apps).
# pylint: disable=abstract-method,protected-access
"""Record-level alerts of the Shopee wallet: one open activity per record and key, on a record accountants read."""
import logging

from odoo import models
from odoo.exceptions import AccessError

_logger = logging.getLogger(__name__)

TODO_ACTIVITY = 'mail.mail_activity_data_todo'


class OmniShopeeWalletAlert(models.AbstractModel):
    """Alert helper placed on wallet transactions and sync states instead of on the store.

    Accountants cannot read stores, so an alert on the store would never reach them. The key
    (``omni_alert_key``) identifies an alert whatever the language of its summary.
    """

    _name = 'omni.shopee.wallet.alert'
    _description = 'Shopee Wallet Alert'

    def _check_target(self, record):
        """The actor's own rights on the target: its company is allowed and it can be read."""
        record.ensure_one()
        # sudo: reading only the company of a record the actor may not be allowed to see, to refuse it clearly.
        if record.sudo().company_id not in self.env.companies:
            raise AccessError(self.env._('The record belongs to a company you are not allowed to use.'))
        record.check_access('read')

    def _candidates(self, record):
        """Users in the order of the decision table: store alert users, order salesperson, store salesperson."""
        # sudo: accountants cannot read stores; only the people to notify are read, after the company check.
        store = record.sudo().store_id
        # sudo: accountants may lack read access on sale.order; read only the salesperson to notify.
        order = record.sudo().order_id if 'order_id' in record._fields else self.env['sale.order']
        ordered = [*store.alert_user_ids, *order.user_id, store.user_id]
        return self.env['res.users'].browse([user.id for user in ordered if user.active])

    def _alert_user_valid(self, user, record):
        """Internal, active, in the company of the record and able to read the record itself."""
        record.ensure_one()
        # sudo: read record company_id before checking recipient company/read access.
        company = record.sudo().company_id
        if not user or user.share or not user.active or company not in user.company_ids:
            return False
        # The company is pinned so a cron running with several companies still judges the record's own one.
        return record.with_user(user).with_context(allowed_company_ids=[company.id]).has_access('read')

    def _alert_user(self, record):
        """The one user to notify: the first valid candidate, else a valid accounting manager, else nobody."""
        record.ensure_one()
        for user in self._candidates(record):
            if self._alert_user_valid(user, record):
                return user
        managers = self.env.ref('account.group_account_manager').all_user_ids
        for user in managers.filtered(lambda manager: manager.active and not manager.share):
            if self._alert_user_valid(user, record):
                return user
        return self.env['res.users']

    def _open_activities(self, record, key, archived=False):
        """Open activities of exactly this record and key; ``archived`` also finds the ones marked Done."""
        # sudo: search only; Odoo 20 shows an activity to its creator and assignee, not to the other accountants.
        activities = self.env['mail.activity'].sudo()
        if archived:
            activities = activities.with_context(active_test=False)
        return activities.search([
            ('res_model', '=', record._name), ('res_id', '=', record.id), ('omni_alert_key', '=', key)])

    def _notify(self, record, key, summary, note, once=False):
        """Open the alert, or reassign the open one when its assignee can no longer read the record.

        When ``once`` is true, an alert already marked Done is not created again."""
        self._check_target(record)
        existing = self._open_activities(record, key)
        if not existing and once and self._open_activities(record, key, archived=True):
            return self.env['mail.activity']
        if existing:
            if not self._alert_user_valid(existing[:1].user_id, record):
                user = self._alert_user(record)
                if user:
                    # sudo: the actor may be neither the creator nor the assignee of the activity (Odoo 20).
                    existing.sudo().user_id = user
            return existing[:1]
        user = self._alert_user(record)
        if not user:
            _logger.warning(
                'Shopee wallet alert %s on %s %s: no valid recipient; configure the alert users of the store',
                key, record._name, record.id)
            return self.env['mail.activity']
        # sudo: the actor may read the record but not write it; the record and its company were checked above.
        return record.sudo().activity_schedule(
            TODO_ACTIVITY, summary=summary, note=note, user_id=user.id, omni_alert_key=key)

    def _resolve(self, record, key, feedback=False):
        """Complete the open alert of this key on this record, whoever created it or holds it."""
        self._check_target(record)
        activities = self._open_activities(record, key)
        if activities:
            # sudo: only the creator or the assignee may edit an activity in Odoo 20; the target was checked above.
            activities.sudo().action_feedback(feedback=feedback)
