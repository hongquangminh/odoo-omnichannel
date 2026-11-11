# License OPL-1 or later (https://www.odoo.com/documentation/user/14.0/legal/licenses/licenses.html#odoo-apps).
# pylint: disable=protected-access,abstract-method,no-member,duplicate-code
# pylint: disable=too-many-locals,too-many-branches,too-many-statements,too-many-return-statements
# pylint: disable=too-many-nested-blocks
# pylint: disable=broad-exception-caught,cell-var-from-loop,consider-merging-classes-inherited
# pylint: disable=no-name-in-module,import-error,try-except-raise
"""Shopee product import, mapping, and stock synchronization."""

import logging
import re
from markupsafe import Markup

import psycopg2.errors

from odoo import api, fields, models
from odoo.exceptions import UserError, ValidationError
from odoo.tools.sql import escape_like_value

from odoo.addons.omni_core.exceptions import OmniProductNotFound
from odoo.addons.queue_job.exception import RetryableJobError

from .. import const
from ..exceptions import raise_transient_error, reraise_if_transient
from ..product_code import (
    build_attribute_code,
    build_attribute_value_code,
    build_product_code,
    normalize_tiers,
    split_product_code,
)
from ..shopee_api import ProductType

_logger = logging.getLogger(__name__)


class OmniStore(models.Model):
    """Extend omni.store with Shopee product import and creation logic."""

    _inherit = 'omni.store'

    shopee_default_categ_id = fields.Many2one(
        'product.category',
        string='Shopee Default Category',
        help='Default category assigned to newly created Shopee products.',
    )

    def _shopee_ensure_variant_attributes(self, tier_variations):
        """Create/map external attributes and values for one item's tiers; shared by name across items."""
        self.ensure_one()
        if not tier_variations:
            return

        # Handle raw Shopee tier variation format or normalized dicts
        if isinstance(tier_variations, list) and tier_variations and 'option_list' in tier_variations[0]:
            tier_variations = normalize_tiers(tier_variations)

        attr_model = self.env['product.attribute']
        val_model = self.env['product.attribute.value']

        for tier in tier_variations:
            tier_name = (tier.get('name') or '').strip()
            if not tier_name:
                continue
            attr_code = build_attribute_code(tier_name)
            attribute = attr_model._omni_from_external(self, attr_code)
            if not attribute:
                attribute = attr_model.search([
                    ('name', '=ilike', escape_like_value(tier_name)),
                    ('create_variant', '!=', 'no_variant'),
                ], limit=1)
                if not attribute:
                    attribute = attr_model.create({
                        'name': tier_name,
                        'create_variant': 'always',
                    })
                attribute._omni_create_mapping(self, attr_code, name=tier_name)

            options = tier.get('options') or []
            for option in options:
                opt_name = (
                    option.get('option') if isinstance(option, dict) else option or ''
                ).strip()
                if not opt_name:
                    continue
                val_code = build_attribute_value_code(tier_name, opt_name)
                val = val_model._omni_from_external(self, val_code)
                if val:
                    continue
                val = val_model.search([
                    ('attribute_id', '=', attribute.id),
                    ('name', '=ilike', escape_like_value(opt_name)),
                ], limit=1)
                if not val:
                    val = val_model.create({
                        'attribute_id': attribute.id,
                        'name': opt_name,
                    })
                val._omni_create_mapping(self, val_code, name=opt_name)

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
        return bool(re.search(r'\b(omni_external_mapping_code_uniq|integration_\w+_external_uniq_code)\b', combined))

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

    def _omni_create_order_from_input(self, record):
        """Scope fallback product warnings strictly to a single order build."""
        if self.channel == 'shopee':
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

    def _omni_reference_conflict_message(self, model: str, reference: str, parent_code: str) -> str:
        """Shopee-specific SKU conflict message."""
        if self.channel == 'shopee':
            del model, parent_code
            return self.env._(
                "Product with SKU '%(reference)s' is already mapped to another Shopee listing.",
                reference=reference,
            )
        return super()._omni_reference_conflict_message(model, reference, parent_code)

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

    def _import_external_product(self, template_ids, target_code=None, try_to_map=True, raise_error=False):
        """Import Shopee products and variants using adapter.get_product_for_import contract."""
        self.ensure_one()
        del try_to_map
        if isinstance(template_ids, (str, int)):
            template_ids = [template_ids]
        template_ids = [str(x) for x in template_ids]

        ext_templates = self.env['omni.external.mapping']
        ext_variants = self.env['omni.external.mapping']
        failed_ids = []
        errors = []

        adapter = self._omni_get_adapter()

        for template_code in template_ids:
            template_code = str(template_code)

            # Common creation locking path
            self._shopee_lock_product_creation(template_code)

            # If target_code is given and already mapped by another concurrent transaction, return early
            if target_code:
                p = self.env['product.product']._omni_from_external(self, target_code)
                if p:
                    tmpl_mapping = self.env['omni.external.mapping'].search([
                        ('store_id', '=', self.id),
                        ('res_model', '=', 'product.template'),
                        ('code', '=', template_code),
                    ], limit=1)
                    if tmpl_mapping:
                        ext_templates |= tmpl_mapping
                        ext_variants |= self.env['omni.external.mapping'].search([
                            ('store_id', '=', self.id),
                            ('code', '=', target_code),
                        ])
                        continue

            self.env.cr.flush()
            try:
                with self.env.cr.savepoint():
                    try:
                        template_data, variants_list, _boms, external_images = adapter.get_product_for_import(
                            template_code
                        )
                    except Exception as fetch_ex:
                        if isinstance(fetch_ex, RetryableJobError):
                            raise fetch_ex
                        self._omni_reraise_if_transient(fetch_ex)
                        reraise_if_transient(self.env, fetch_ex)
                        raise

                    tmpl_sku = (
                        template_data.get('sku') or template_data.get('external_reference') or ''
                    ).strip()

                    # 1. Validate SKUs and check reference conflicts
                    if variants_list:
                        for var in variants_list:
                            var_sku = (var.get('sku') or var.get('external_reference') or '').strip()
                            if not var_sku:
                                raise ValidationError(
                                    self.env._('missing the external reference for model %s', var.get('id'))
                                )
                            self._omni_check_reference_conflict(
                                'product.product', var_sku, parent_code=template_code
                            )
                    elif tmpl_sku:
                        self._omni_check_reference_conflict(
                            'product.product', tmpl_sku, parent_code=template_code
                        )

                    # 2. Provision attributes
                    tiers = template_data.get('_shopee_tier_variations') or template_data.get('tier_variation')
                    if tiers:
                        self._shopee_ensure_variant_attributes(tiers)

                    # 3. Find or Create template
                    template = self.env['product.template']._omni_from_external(self, template_code)
                    if not template:
                        if variants_list:
                            for var in variants_list:
                                v_sku = (var.get('sku') or var.get('external_reference') or '').strip()
                                if v_sku:
                                    var_id_str = str(var['id'])
                                    v_code = (
                                        var_id_str
                                        if var_id_str.startswith(f"{template_code}-")
                                        else build_product_code(template_code, var['id'])
                                    )
                                    matched_p = self._omni_find_product(v_code, v_sku)
                                    if matched_p:
                                        template = matched_p.product_tmpl_id
                                        break
                        elif tmpl_sku:
                            matched_p = self._omni_find_product(f"{template_code}-0", tmpl_sku)
                            if matched_p:
                                template = matched_p.product_tmpl_id

                    is_new_template = not bool(template)
                    pre_existing_variant_ids = set(template.product_variant_ids.ids) if template else set()

                    variant_map = {}
                    if variants_list:
                        attr_values_by_attr = {}
                        for var in variants_list:
                            for val_code in var.get('_attribute_value_ids', []):
                                val = self.env['product.attribute.value']._omni_from_external(self, val_code)
                                if val:
                                    attr_values_by_attr.setdefault(
                                        val.attribute_id, self.env['product.attribute.value']
                                    )
                                    attr_values_by_attr[val.attribute_id] |= val

                        attribute_lines = [
                            (0, 0, {
                                'attribute_id': attr.id,
                                'value_ids': [(6, 0, values.ids)],
                            })
                            for attr, values in attr_values_by_attr.items()
                        ]

                        if is_new_template:
                            tmpl_vals = {
                                'name': template_data.get('name') or '',
                                'list_price': float(template_data.get('price') or 0.0),
                                'weight': float(template_data.get('weight') or 0.0),
                                'description_sale': template_data.get('description') or False,
                                'is_storable': True,
                                'attribute_line_ids': attribute_lines,
                            }
                            if self.company_id:
                                tmpl_vals['company_id'] = self.company_id.id
                            if self.shopee_default_categ_id:
                                tmpl_vals['categ_id'] = self.shopee_default_categ_id.id
                            template = self.env['product.template'].create(tmpl_vals)
                        else:
                            if not template.attribute_line_ids and attribute_lines:
                                template.write({'attribute_line_ids': attribute_lines})
                            elif template.attribute_line_ids and attr_values_by_attr:
                                for attr, values in attr_values_by_attr.items():
                                    existing_line = template.attribute_line_ids.filtered(
                                        lambda line: line.attribute_id == attr
                                    )
                                    if existing_line:
                                        missing_vals = values - existing_line.value_ids
                                        if missing_vals:
                                            existing_line.write({
                                                'value_ids': [fields.Command.link(v.id) for v in missing_vals]
                                            })
                                    else:
                                        template.write({
                                            'attribute_line_ids': [fields.Command.create({
                                                'attribute_id': attr.id,
                                                'value_ids': [fields.Command.set(values.ids)],
                                            })],
                                        })
                            write_vals = {
                                'weight': float(template_data.get('weight') or template.weight or 0.0),
                            }
                            if template_data.get('name'):
                                write_vals['name'] = template_data['name']
                            if template_data.get('price'):
                                write_vals['list_price'] = float(template_data['price'])
                            template.write(write_vals)

                        for var in variants_list:
                            expected_val_ids = set()
                            for val_code in var.get('_attribute_value_ids', []):
                                val = self.env['product.attribute.value']._omni_from_external(self, val_code)
                                if val:
                                    expected_val_ids.add(val.id)

                            matched_var = None
                            for p in template.product_variant_ids:
                                p_val_ids = {
                                    ptav.product_attribute_value_id.id
                                    for ptav in p.product_template_attribute_value_ids
                                }
                                if p_val_ids == expected_val_ids:
                                    matched_var = p
                                    break

                            if not matched_var:
                                var_sku = (var.get('sku') or var.get('external_reference') or '').strip()
                                if var_sku:
                                    matched_var = template.product_variant_ids.filtered(
                                        lambda p: p.default_code == var_sku
                                    )[:1]

                            if matched_var:
                                var_sku = (var.get('sku') or var.get('external_reference') or '').strip()
                                model_price = float(var.get('price') or 0.0)
                                extra_price = model_price - template.list_price
                                var_weight = float(var.get('weight') or template_data.get('weight') or 0.0)
                                matched_var.write({
                                    'default_code': var_sku,
                                    'omni_variant_extra_price': extra_price,
                                    'weight': var_weight,
                                })
                                v_id_str = str(var['id'])
                                v_code = (
                                    v_id_str
                                    if v_id_str.startswith(f"{template_code}-")
                                    else build_product_code(template_code, var['id'])
                                )
                                variant_map[v_id_str] = matched_var
                                variant_map[v_code] = matched_var

                        # Unlink ONLY newly created unused combinations (preserve pre-existing variants)
                        unused_variants = template.product_variant_ids.filtered(
                            lambda p: p not in variant_map.values() and p.id not in pre_existing_variant_ids
                        )
                        if unused_variants:
                            unused_variants.unlink()

                    else:
                        if is_new_template:
                            tmpl_vals = {
                                'name': template_data.get('name') or '',
                                'default_code': tmpl_sku or False,
                                'list_price': float(template_data.get('price') or 0.0),
                                'weight': float(template_data.get('weight') or 0.0),
                                'description_sale': template_data.get('description') or False,
                                'is_storable': True,
                            }
                            if self.company_id:
                                tmpl_vals['company_id'] = self.company_id.id
                            if self.shopee_default_categ_id:
                                tmpl_vals['categ_id'] = self.shopee_default_categ_id.id
                            template = self.env['product.template'].create(tmpl_vals)
                        else:
                            if tmpl_sku and not template.default_code:
                                template.default_code = tmpl_sku
                            if (
                                tmpl_sku
                                and template.product_variant_id
                                and not template.product_variant_id.default_code
                            ):
                                template.product_variant_id.default_code = tmpl_sku
                            write_vals = {
                                'weight': float(template_data.get('weight') or template.weight or 0.0),
                            }
                            if template_data.get('name'):
                                write_vals['name'] = template_data['name']
                            if template_data.get('price'):
                                write_vals['list_price'] = float(template_data['price'])
                            template.write(write_vals)
                            if template.product_variant_id:
                                template.product_variant_id.write({
                                    'weight': float(template_data.get('weight') or template.weight or 0.0),
                                })

                    # 4. Images: template cover & variant cover images
                    for img in external_images or []:
                        if img.ttype == ProductType.PRODUCT_TEMPLATE:
                            if not (img.is_cover and not template.image_1920):
                                continue
                            try:
                                img_b64 = adapter.get_image_data(img.src)
                            except RetryableJobError:
                                raise
                            except (psycopg2.errors.SerializationFailure, psycopg2.errors.LockNotAvailable):
                                raise
                            except Exception as img_err:
                                if isinstance(img_err, RetryableJobError):
                                    raise img_err
                                self._omni_reraise_if_transient(img_err)
                                reraise_if_transient(self.env, img_err)
                                _logger.info(
                                    'Shopee "%s": image not downloadable for template %s',
                                    self.name, template_code,
                                )
                                img_b64 = False

                            if img_b64:
                                b64_str = (
                                    img_b64.decode('ascii') if isinstance(img_b64, bytes) else str(img_b64)
                                )
                                template.image_1920 = b64_str

                        elif img.ttype == ProductType.PRODUCT_PRODUCT:
                            v_id = str(getattr(img, 'variant_code', ''))
                            p = variant_map.get(v_id)
                            if p and not p.image_variant_1920:
                                try:
                                    img_b64 = adapter.get_image_data(img.src)
                                except RetryableJobError:
                                    raise
                                except (psycopg2.errors.SerializationFailure, psycopg2.errors.LockNotAvailable):
                                    raise
                                except Exception as img_err:
                                    if isinstance(img_err, RetryableJobError):
                                        raise img_err
                                    self._omni_reraise_if_transient(img_err)
                                    reraise_if_transient(self.env, img_err)
                                    _logger.info(
                                        'Shopee "%s": image not downloadable for variant %s',
                                        self.name, v_id,
                                    )
                                    img_b64 = False

                                if img_b64:
                                    b64_str = (
                                        img_b64.decode('ascii') if isinstance(img_b64, bytes) else str(img_b64)
                                    )
                                    p.image_variant_1920 = b64_str

                    # 5. Template mapping
                    tmpl_sku = (
                        template.default_code
                        or (template.product_variant_id and template.product_variant_id.default_code)
                        or False
                    )
                    tmpl_mapping = template._omni_create_mapping(
                        self,
                        code=template_code,
                        name=template.name,
                        reference=tmpl_sku,
                    )
                    ext_templates |= tmpl_mapping

                    # 6. Variant mappings
                    if variants_list:
                        for var in variants_list:
                            v_id_str = str(var['id'])
                            v_code = (
                                v_id_str
                                if v_id_str.startswith(f"{template_code}-")
                                else build_product_code(template_code, var['id'])
                            )
                            p = variant_map.get(v_code) or variant_map.get(v_id_str)
                            if not p:
                                v_sku = (var.get('sku') or var.get('external_reference') or '').strip()
                                if v_sku:
                                    p = template.product_variant_ids.filtered(lambda x: x.default_code == v_sku)[:1]
                            if p:
                                v_mapping = p._omni_create_mapping(
                                    self,
                                    code=v_code,
                                    name=p.display_name,
                                    reference=p.default_code,
                                    parent=tmpl_mapping,
                                )
                                ext_variants |= v_mapping
                    else:
                        v_code = f"{template_code}-0"
                        simple_prod = template.product_variant_id or template.product_variant_ids[:1]
                        if simple_prod:
                            v_mapping = simple_prod._omni_create_mapping(
                                self,
                                code=v_code,
                                name=simple_prod.display_name,
                                reference=simple_prod.default_code,
                                parent=tmpl_mapping,
                            )
                            ext_variants |= v_mapping

            except Exception as ex:
                if isinstance(ex, RetryableJobError):
                    raise ex
                self._omni_reraise_if_transient(ex)
                reraise_if_transient(self.env, ex)
                if isinstance(ex, (
                    psycopg2.errors.SerializationFailure,
                    psycopg2.errors.LockNotAvailable,
                    psycopg2.errors.DeadlockDetected,
                )):
                    raise
                if isinstance(ex, psycopg2.errors.UniqueViolation):
                    if self.env.context.get('job_uuid'):
                        raise RetryableJobError(str(ex)) from ex
                    raise
                if isinstance(ex, psycopg2.IntegrityError):
                    raise
                failed_ids.append(template_code)
                errors.append(template_code)
                if raise_error:
                    raise

        if errors and raise_error:
            raise UserError(self.env._(
                "Shopee items could not be imported: %(items)s",
                items=", ".join(failed_ids),
            ))

        return ext_templates, ext_variants, errors, list(set(failed_ids))

    def action_shopee_import_products(self):
        """Enqueue background job to import products from Shopee."""
        self.ensure_one()
        self.check_access('write')
        identity = f"omni-shopee-import-products-{self.id}"
        self.with_company(self.company_id).with_delay(
            channel="root.shopee",
            identity_key=identity,
        )._shopee_import_products_job()
        return {
            'type': 'ir.actions.client',
            'tag': 'display_notification',
            'params': {
                'title': self.env._('Product Import Enqueued'),
                'message': self.env._('Shopee product import job has been enqueued.'),
                'type': 'success',
                'sticky': False,
            },
        }

    def _shopee_import_products_job(self):
        """Parent job: fetch template IDs from Shopee and fan out to page jobs."""
        self.ensure_one()
        adapter = self._omni_get_adapter()
        template_ids = adapter.get_product_template_ids()
        if not template_ids:
            return
        page_size = const.ITEM_CHUNK_SIZE
        for page_no, i in enumerate(range(0, len(template_ids), page_size), start=1):
            chunk = template_ids[i:i + page_size]
            identity = f"omni-shopee-import-products-{self.id}-page-{page_no}"
            self.with_company(self.company_id).with_delay(
                channel="root.shopee",
                identity_key=identity,
            )._shopee_import_products_page_job(page_no, chunk)

    def _shopee_import_products_page_job(self, page_no, chunk):
        """Page job: import one chunk of product templates."""
        del page_no
        self.ensure_one()
        self._import_external_product(chunk, try_to_map=True, raise_error=True)
