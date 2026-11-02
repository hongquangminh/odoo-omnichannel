from odoo import http
from odoo.http import request


class ShopeeAuthController(http.Controller):

    @http.route('/omni_shopee/auth/<int:channel_id>', type='http', auth='user')
    def shopee_auth_callback(self, channel_id, code=None, shop_id=None, **kw):
        if not request.env.user.has_group('base.group_system'):
            raise request.not_found()
        channel = request.env['omni.channel'].browse(channel_id).exists()
        if not (channel and channel.channel_type == 'shopee' and code and shop_id):
            raise request.not_found()
        res = channel._shopee_client(with_token=False).get_token(code, shop_id)
        channel._shopee_save_token(res, shop_id=shop_id)
        return request.redirect(f'/odoo/action-omni_channel_base.omni_channel_action/{channel.id}')
