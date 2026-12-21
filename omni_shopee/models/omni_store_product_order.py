# License OPL-1 or later (https://www.odoo.com/documentation/user/14.0/legal/licenses/licenses.html#odoo-apps).
# pylint: disable=protected-access,abstract-method,no-member,consider-merging-classes-inherited
# pylint: disable=too-many-locals,too-many-branches,too-many-return-statements
# pylint: disable=no-name-in-module,import-error
"""Shopee order-line product resolution, creation lock, and order hooks."""

import logging
import re
from markupsafe import Markup

import psycopg2.errors

from odoo import api, models
from odoo.exceptions import UserError, ValidationError

from odoo.addons.omni_core.exceptions import OmniProductNotFound

from .. import const, ship_cutoff
from ..exceptions import raise_transient_error
from ..product_code import split_product_code

_logger = logging.getLogger('odoo.addons.omni_shopee.models.omni_store_product')


class OmniStore(models.Model):
    """Extend omni.store with Shopee order-line product resolution and order hooks."""

    _inherit = 'omni.store'

    def _shopee_product_create_lock_key(self, template_code):
        """Advisory lock key (namespace, text) serializing product creation of one Shopee item."""
        return const.PRODUCT_CREATE_LOCK_NAMESPACE, f"{self.id}:{template_code}"

    def _shopee_lock_product_creation(self, template_code):
        """Make sure no other transaction creates this Shopee item's product concurrently."""
        self.ensure_one()
        message = self.env._(
            'Shopee product %(code)s is being created by another job; retry in a moment.',
            code=template_code,
        )
        cr = self.env.cr
        cr.execute(
            'SELECT pg_try_advisory_xact_lock(%s, hashtext(%s))',
            self._shopee_product_create_lock_key(template_code),
        )
        if not cr.fetchone()[0]:
            raise_transient_error(self.env, message, seconds=const.PRODUCT_CREATE_RETRY_SECONDS)

        try:
            with cr.savepoint(flush=False):
                cr.execute(
                    'SELECT id FROM omni_external_mapping '
                    'WHERE store_id = %s AND res_model = %s AND code = %s '
                    'FOR UPDATE NOWAIT',
                    (self.id, 'product.template', str(template_code)),
                    log_exceptions=False,
                )
                row = cr.fetchone()
                if row:
                    cr.execute(
                        "UPDATE omni_external_mapping SET write_date = now() at time zone 'UTC' "
                        "WHERE id = %s",
                        (row[0],),
                        log_exceptions=False,
                    )
        except (psycopg2.errors.LockNotAvailable, psycopg2.errors.SerializationFailure):
            _logger.info(
                'Shopee "%s": product %s is being created concurrently, retrying',
                self.name, template_code,
            )
            raise_transient_error(self.env, message, seconds=const.PRODUCT_CREATE_RETRY_SECONDS)
        self.env['omni.external.mapping'].invalidate_model(['write_date'])

    @api.model
    def _shopee_is_concurrent_create_error(self, error):
        """True when creating externals hit a code another transaction inserted after our snapshot."""
        msg = str(getattr(error, 'args', None) and error.args[0] or error)
        cause = getattr(error, '__cause__', None)
        cause_msg = str(getattr(cause, 'args', None) and cause.args[0] or cause or '')
        combined = f"{msg} {cause_msg}"
        if 'reference_uniq' in combined or 'uniq_reference' in combined:
            return False
        return bool(re.search(r'\bomni_external_mapping_code_uniq\b', combined))

    def _shopee_product_creation_failure_reason(self, error):
        """One readable line explaining why the framework could not create the Shopee item."""
        message = str(getattr(error, 'args', None) and error.args[0] or error)
        cause = getattr(error, '__cause__', None)
        cause_msg = str(getattr(cause, 'args', None) and cause.args[0] or cause or '')
        combined = f"{message} {cause_msg}"
        if (
            'reference_uniq' in combined
            or 'uniq_reference' in combined
            or ('Mapping unique constraint' in message and 'reference:' in message)
        ):
            match = (
                re.search(r'reference\)=\(.*?, (.+?)\) already exists', combined)
                or re.search(r'external_reference\)=\(.*?, (.+?)\) already exists', combined)
                or re.search(r'reference:\s*([^,\)]+)', message)
            )
            sku = f' "{match.group(1).strip()}"' if match else ''
            return self.env._(
                'the model SKU%(sku)s is already used by another Shopee listing; '
                'SKUs must be unique across all Shopee listings.',
                sku=sku,
            )
        lines = [line.strip() for line in message.splitlines() if line.strip()]
        return next((line for line in lines if not line.endswith(':')), lines[0] if lines else message)

    def _shopee_record_product_warning(self, code, reference, name, reason):
        """Record line product failure warning for order chatter note."""
        cr = self.env.cr
        if not hasattr(cr, '_shopee_product_warnings'):
            cr._shopee_product_warnings = {}
        store_warnings = cr._shopee_product_warnings.setdefault(self.id, {})
        store_warnings.setdefault(str(code), {
            'code': str(code),
            'reference': reference or '',
            'name': name or '',
            'reason': str(reason),
        })

    def _try_get_odoo_product(self, product_data, force_create=False):
        """Try to find or create matching Odoo product for Shopee order line."""
        self.ensure_one()
        if self.channel == 'shopee':
            complex_code = str(product_data.get('product_id') or product_data.get('product_code') or '')
            sku = (product_data.get('reference') or product_data.get('sku') or '').strip()

            # 0. Discount Product hook
            if sku == 'SHOPEE_DISCOUNT' or complex_code == 'SHOPEE_DISCOUNT':
                if self.discount_product_id:
                    return self.discount_product_id

            # 1. Use core resolver: checks mapping, or matches uniquely by SKU
            if complex_code:
                try:
                    product = self._omni_find_product(complex_code, sku)
                    if product:
                        return product
                except (psycopg2.IntegrityError, ValidationError) as ex:
                    if self._shopee_is_concurrent_create_error(ex):
                        raise_transient_error(
                            self.env,
                            f'Concurrent mapping creation for SKU {complex_code}: {ex}',
                            seconds=const.PRODUCT_CREATE_RETRY_SECONDS,
                        )
                    raise
            elif sku:
                products = self.env['product.product'].search([
                    ('default_code', '=', sku),
                    ('company_id', 'in', [self.company_id.id, False]),
                ])
                if len(products) == 1:
                    return products

            # 2. Check if product creation is allowed
            if not (force_create or self.auto_create_products):
                ref_desc = f' (SKU "{sku}")' if sku else ''
                raise OmniProductNotFound(self.env._(
                    'Shopee product %(code)s%(sku)s has no matching Odoo product '
                    'and automatic product creation is off.',
                    code=complex_code,
                    sku=ref_desc,
                ))

            # 3. Create product using _omni_create_product
            line = {
                'product_code': complex_code,
                'sku': sku,
                'name': product_data.get('name') or '',
            }
            try:
                product = self._omni_create_product(line)
                if product:
                    return product
            except (ValidationError, UserError) as ex:
                if self._shopee_is_concurrent_create_error(ex):
                    _logger.info('Shopee "%s": product %s was created concurrently, retrying', self.name, complex_code)
                    raise_transient_error(
                        self.env,
                        self.env._(
                            'Shopee product %(code)s was just created by another job; retry in a moment.',
                            code=complex_code,
                        ),
                        seconds=const.PRODUCT_CREATE_RETRY_SECONDS,
                    )
                reason = self._shopee_product_creation_failure_reason(ex)
                _logger.warning('Shopee "%s": cannot create product %s, using the fallback', self.name, complex_code)
                raise OmniProductNotFound(self.env._(
                    'Shopee product %(code)s (SKU "%(sku)s") could not be created in Odoo: %(reason)s',
                    code=complex_code,
                    sku=sku,
                    reason=reason,
                )) from ex

            raise OmniProductNotFound(self.env._(
                'Shopee product %(code)s (SKU "%(sku)s") could not be created in Odoo.',
                code=complex_code,
                sku=sku,
            ))

        if hasattr(super(), '_try_get_odoo_product'):
            return super()._try_get_odoo_product(product_data, force_create=force_create)

        code = product_data.get('product_id') or product_data.get('product_code') or ''
        sku = product_data.get('reference') or product_data.get('sku') or ''
        product = self._omni_find_product(code, sku)
        if product:
            return product
        if self.fallback_product_id:
            return self.fallback_product_id
        raise OmniProductNotFound(self.env._("Product not found."))

    def _omni_get_line_product(self, line: dict):
        """Shopee line product resolver: records warning if fallback product is used."""
        if self.channel != 'shopee':
            return super()._omni_get_line_product(line)

        sku = (line.get('sku') or line.get('reference') or '').strip()
        code = str(line.get('product_code') or line.get('product_id') or line.get('id') or '')

        # Discount Product hook
        if sku == 'SHOPEE_DISCOUNT' or code == 'SHOPEE_DISCOUNT':
            if self.discount_product_id:
                return self.discount_product_id

        try:
            return self._try_get_odoo_product({
                'product_code': code,
                'product_id': code,
                'sku': sku,
                'reference': sku,
                'name': line.get('name') or '',
            })
        except OmniProductNotFound as ex:
            if self.fallback_product_id:
                self._shopee_record_product_warning(
                    code=code,
                    reference=sku,
                    name=line.get('name') or '',
                    reason=self._shopee_product_creation_failure_reason(ex),
                )
                return self.fallback_product_id
            raise

    def _omni_allow_order_from_input(self, record):
        if self.channel == 'shopee' and self.orders_cut_off_datetime:
            if self._shopee_cutover_gate(record._to_dict(), record.name):
                return False
        return super()._omni_allow_order_from_input(record)

    def _omni_create_order_from_input(self, record):
        """Scope fallback product warnings strictly to a single order build."""
        if self.channel == 'shopee':
            if self.orders_cut_off_datetime and record.update_required and not record.order_id:
                raw = record._to_dict()
                if ship_cutoff.creation_epoch(raw) and self._shopee_cutover_gate(raw, record.name):
                    return self.env['sale.order']
            cr = self.env.cr
            if hasattr(cr, '_shopee_product_warnings'):
                cr._shopee_product_warnings.pop(self.id, None)
            try:
                return super()._omni_create_order_from_input(record)
            finally:
                if hasattr(cr, '_shopee_product_warnings'):
                    cr._shopee_product_warnings.pop(self.id, None)
        return super()._omni_create_order_from_input(record)

    def _omni_prepare_order_vals(self, data: dict) -> dict:
        """Prepare order vals with shopee fulfillment type."""
        vals = super()._omni_prepare_order_vals(data)
        if self.channel == 'shopee':
            fulfillment_type = data.get('shopee_fulfillment_type')
            if fulfillment_type:
                vals['omni_shopee_fulfillment_type'] = fulfillment_type
        return vals

    def _omni_post_create_order(self, order, data: dict) -> None:
        """Post chatter warning if any lines used the fallback product."""
        super()._omni_post_create_order(order, data)
        if self.channel != 'shopee':
            return
        cr = self.env.cr
        warnings = getattr(cr, '_shopee_product_warnings', {}).get(self.id, {})
        if not warnings:
            return
        items = Markup('').join(
            Markup('<li>%s</li>') % self.env._(
                'SKU: %(sku)s, name: %(name)s, Shopee code: %(code)s, reason: %(reason)s',
                sku=w['reference'] or '-',
                name=w['name'],
                code=w['code'],
                reason=w['reason'],
            )
            for w in warnings.values()
        )
        order.message_post(body=Markup('%s<ul>%s</ul>') % (
            self.env._(
                'These order lines use the fallback product because no Odoo product could be matched or '
                'created from Shopee. Fix the cause, then replace the product on the line.'
            ),
            items,
        ))
        cr._shopee_product_warnings[self.id] = {}

    def _omni_reference_conflict_message(self, model: str, reference: str, res_id: int) -> str:
        """Shopee-specific SKU conflict message."""
        if self.channel == 'shopee':
            del model, res_id
            return self.env._(
                "Product with SKU '%(reference)s' is already mapped to another Shopee listing.",
                reference=reference,
            )
        return super()._omni_reference_conflict_message(model, reference, res_id)

    def _omni_create_product(self, line: dict):
        """Auto-create Odoo product template, variants, and external mappings for Shopee item."""
        self.ensure_one()
        if self.channel != 'shopee':
            return super()._omni_create_product(line)

        complex_code = str(line.get('product_code') or line.get('product_id') or '')
        item_id, model_id = split_product_code(complex_code)
        if item_id == 0:
            return None

        template_code = str(item_id)
        if complex_code:
            product = self.env['product.product']._omni_from_external(self, complex_code)
            if product:
                return product

        self._import_external_product(template_code, target_code=complex_code, raise_error=True)

        if complex_code:
            product = self.env['product.product']._omni_from_external(self, complex_code)
            if product:
                return product

        sku = (line.get('sku') or line.get('reference') or '').strip()
        if sku:
            product = self._omni_find_product(complex_code, sku)
            if product:
                return product

        # Only for simple products (model_id == 0), if template has a single variant
        if model_id == 0:
            template = self.env['product.template']._omni_from_external(self, template_code)
            if template and len(template.product_variant_ids) <= 1:
                return template.product_variant_id or template.product_variant_ids[:1]

        return None
