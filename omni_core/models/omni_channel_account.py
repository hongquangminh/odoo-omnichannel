# License OPL-1 or later (https://www.odoo.com/documentation/user/14.0/legal/licenses/licenses.html#odoo-apps).
# pylint: disable=abstract-method,no-member,protected-access
"""Shared partner application configuration for omnichannel stores."""

from odoo import api, fields, models
from odoo.exceptions import UserError, ValidationError


class OmniChannelAccount(models.Model):
    """Credentials and environment shared by stores of the same channel and company."""

    _name = 'omni.channel.account'
    _description = 'Channel Account'
    _inherit = ['mail.thread', 'mail.activity.mixin']
    _check_company_auto = True

    name = fields.Char(required=True)
    channel = fields.Selection([('none', 'None')], default='none', required=True)
    partner_id = fields.Char(string='Partner ID')
    partner_key = fields.Char(groups='omni_core.group_omni_manager')
    push_partner_key = fields.Char(groups='omni_core.group_omni_manager')
    api_endpoint = fields.Selection(selection=[], string='API Endpoint')
    company_id = fields.Many2one('res.company', required=True, default=lambda self: self.env.company)
    active = fields.Boolean(default=True, required=True)
    store_ids = fields.One2many('omni.store', 'channel_account_id', string='Stores')
    store_count = fields.Integer(compute='_compute_store_count')

    @api.model
    def _mail_get_partner_fields(self, introspect_fields=False):
        """Exclude the channel's external partner ID from chatter contacts."""
        partner_fields = super()._mail_get_partner_fields(introspect_fields=introspect_fields)
        return [name for name in partner_fields if name != 'partner_id']

    @api.model
    def _get_default_form_view(self):
        # The generated form includes secret fields before a dedicated view is installed.
        arch = super()._get_default_form_view()
        for name in ('partner_key', 'push_partner_key'):
            arch.find(f".//field[@name='{name}']").set('password', 'True')
        return arch

    @api.depends('store_ids')
    def _compute_store_count(self):
        for account in self:
            account.store_count = len(account.store_ids)

    @api.model_create_multi
    def create(self, vals_list):
        labels = dict(self._fields['channel']._description_selection(self.env))
        defaults = self.default_get(['name', 'channel', 'partner_id'])
        for vals in vals_list:
            if not vals.get('name', defaults.get('name')):
                label = labels.get(vals.get('channel', defaults.get('channel')))
                partner_id = vals.get('partner_id', defaults.get('partner_id'))
                vals['name'] = ' - '.join(filter(None, (label, partner_id)))
        return super().create(vals_list)

    @api.constrains('channel', 'api_endpoint')
    def _check_api_endpoint(self):
        for account in self:
            if account.channel == 'none' and not account.api_endpoint:
                continue
            if account.api_endpoint not in account._valid_api_endpoints():
                raise ValidationError(self.env._('Select a valid API endpoint for this channel.'))

    def _valid_api_endpoints(self):
        return ()

    @api.constrains('channel', 'company_id')
    def _check_linked_stores(self):
        # sudo: validate all linked stores across company rules so channel/company mismatches cannot hide.
        self.sudo().store_ids._check_channel_account()

    def _get_partner_key(self):
        self.ensure_one()
        return (self.partner_key or '') if self.active else ''

    def _get_push_partner_key(self):
        self.ensure_one()
        return (self.push_partner_key or self._get_partner_key()) if self.active else ''

    @api.onchange('api_endpoint', 'partner_id')
    def _onchange_connection_credentials(self):
        if self.store_ids:
            return {'warning': {
                'title': self.env._('Store Authorization'),
                'message': self.env._(
                    'Changing API Endpoint or Partner ID will invalidate existing store authorizations.'
                    ' You will need to re-authorize affected stores.'
                ),
            }}
        return None

    def write(self, vals):
        self.check_access('write')
        # sudo: inspect all linked active stores regardless of record rules before allowing archival.
        if 'active' in vals and not vals['active'] and self.sudo().store_ids.filtered_domain([
            ('state', '=', 'active'),
        ]):
            raise UserError(self.env._('Deactivate the linked stores before archiving this channel account.'))
        changed_fields = vals.keys() & {'api_endpoint', 'partner_id'}
        changed_accounts = self.filtered(
            lambda account: any(
                (account[field] or False) != (self._fields[field].convert_to_cache(vals[field], account) or False)
                for field in changed_fields
            )
        )
        result = super().write(vals)
        if changed_accounts:
            changed_accounts.store_ids._reset_channel_account_authorization()
        return result
