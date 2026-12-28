# License OPL-1 or later (https://www.odoo.com/documentation/user/14.0/legal/licenses/licenses.html#odoo-apps).
# pylint: disable=protected-access,abstract-method,no-member,consider-merging-classes-inherited
# pylint: disable=too-many-locals,too-many-branches,too-many-statements,too-many-return-statements
# pylint: disable=cell-var-from-loop
# pylint: disable=no-name-in-module,import-error
"""Shopee product import, mapping, and stock synchronization."""

import logging

import psycopg2.errors

from odoo import api, fields, models
from odoo.exceptions import AccessError, UserError, ValidationError
from odoo.tools.sql import escape_like_value

from odoo.addons.queue_job.exception import RetryableJobError

from ..exceptions import format_safe_error, reraise_if_transient
from ..product_code import (
    build_attribute_code,
    build_attribute_value_code,
    build_product_code,
    normalize_tiers,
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

        # Pass 1: resolve mapped attributes and batch-lookup unmapped ones by name.
        parsed_tiers = []
        unmapped_attr_names = []
        for tier in tier_variations:
            tier_name = (tier.get('name') or '').strip()
            if not tier_name:
                continue
            attr_code = build_attribute_code(tier_name)
            attribute = attr_model._omni_from_external(self, attr_code)
            parsed_tiers.append((tier_name, attr_code, attribute, tier.get('options') or []))
            if not attribute:
                unmapped_attr_names.append(tier_name)

        attr_candidates = attr_model
        if unmapped_attr_names:
            unique_attr_names = list(dict.fromkeys(unmapped_attr_names))
            name_domain = ['|'] * (len(unique_attr_names) - 1) + [
                ('name', '=ilike', escape_like_value(name)) for name in unique_attr_names
            ]
            attr_candidates = attr_model.search([('create_variant', '!=', 'no_variant'), *name_domain])

        resolved_tiers = []
        attrs_by_code = {}
        for tier_name, attr_code, attribute, options in parsed_tiers:
            if not attribute:
                attribute = attrs_by_code.get(attr_code)
            if not attribute:
                target_lower = tier_name.lower()
                attribute = next(
                    (attr for attr in attr_candidates if (attr.name or '').lower() == target_lower),
                    attr_model,
                )
                if not attribute:
                    attribute = self._shopee_catalog_env()['product.attribute'].create({
                        'name': tier_name,
                        'create_variant': 'always',
                    })
                    attr_candidates |= attribute
                attribute._omni_create_mapping(self, attr_code, name=tier_name)
            attrs_by_code[attr_code] = attribute
            resolved_tiers.append((tier_name, attribute, options))

        # Pass 2: resolve mapped attribute values and batch-lookup unmapped ones.
        unmapped_opts = []
        seen_val_codes = set()
        for tier_name, attribute, options in resolved_tiers:
            for option in options:
                opt_name = (
                    option.get('option') if isinstance(option, dict) else option or ''
                ).strip()
                if not opt_name:
                    continue
                val_code = build_attribute_value_code(tier_name, opt_name)
                if val_code in seen_val_codes or val_model._omni_from_external(self, val_code):
                    continue
                seen_val_codes.add(val_code)
                unmapped_opts.append((attribute, opt_name, val_code))

        val_candidates = val_model
        if unmapped_opts:
            attr_ids = list({attr.id for attr, _, _ in unmapped_opts})
            opt_names = list(dict.fromkeys(opt_name for _, opt_name, _ in unmapped_opts))
            val_domain = ['|'] * (len(opt_names) - 1) + [
                ('name', '=ilike', escape_like_value(name)) for name in opt_names
            ]
            val_candidates = val_model.search([('attribute_id', 'in', attr_ids), *val_domain])

        for attribute, opt_name, val_code in unmapped_opts:
            target_lower = opt_name.lower()
            val = next(
                (
                    cand for cand in val_candidates
                    if cand.attribute_id.id == attribute.id and (cand.name or '').lower() == target_lower
                ),
                val_model,
            )
            if not val:
                val = self._shopee_catalog_env()['product.attribute.value'].create({
                    'attribute_id': attribute.id,
                    'name': opt_name,
                })
                val_candidates |= val
            val._omni_create_mapping(self, val_code, name=opt_name)

    def _shopee_can_extend_attributes(self, template):
        """Protect active variants mapped by any store from Odoo variant regeneration."""
        # sudo: inspect mappings across all stores/companies so extending attributes never breaks another store.
        return not self.env['omni.external.mapping'].sudo().search_count([
            ('res_model', '=', 'product.product'),
            ('res_id', 'in', template.product_variant_ids.filtered('active').ids),
        ], limit=1)

    def _shopee_import_attribute_commands(self, template, variant_details, shared_variants):
        values = self.env['product.attribute.value'].union(
            values for code, (_var_id, _sku, values, _var) in variant_details.items()
            if code not in shared_variants
        )
        existing_lines = {line.attribute_id: line for line in template.attribute_line_ids}
        commands = []
        for attribute, attribute_values in values.grouped('attribute_id').items():
            line = existing_lines.get(attribute)
            if not line:
                commands.append(fields.Command.create({
                    'attribute_id': attribute.id,
                    'value_ids': [fields.Command.set(attribute_values.ids)],
                }))
            else:
                missing_values = attribute_values - line.value_ids
                if missing_values:
                    commands.append(fields.Command.update(line.id, {
                        'value_ids': [fields.Command.link(value.id) for value in missing_values],
                    }))
        return commands

    def _shopee_catalog_env(self, sku='', *, creating=False):
        """Env for catalog provisioning. Sync bots are elevated only on readable, opted-in stores."""
        self.ensure_one()
        if not self._omni_is_sync_bot():
            return self.env
        store = self.sudo(False)
        store.check_access('read')
        if creating and not store.auto_create_products:
            raise AccessError(store.env._(
                'Shopee product %(code)s%(sku)s has no matching Odoo product '
                'and automatic product creation is off.',
                code=sku,
                sku='',
            ))
        if store.auto_create_products:
            return store.env(su=True)
        return store.env

    def _shopee_catalog_records(self, records):
        """Rebind catalog records onto the guarded import env."""
        return records.with_env(self._shopee_catalog_env()) if records else records

    @api.private
    def _shopee_create_import_template(self, vals, sku):
        """Allow the sync user to create a template for an accessible, opted-in store."""
        self.ensure_one()
        catalog = self._shopee_catalog_env(sku, creating=True)
        if self._omni_is_sync_bot():
            company_id = self.sudo(False).company_id.id
            vals = dict(vals, company_id=company_id)
            template = catalog['product.template'].create(vals)
            _logger.info(
                'Shopee sync user %s created product template %s with elevated permissions for store %s, company %s',
                self.env.uid, template.id, self.id, company_id,
            )
            return template.with_env(self.sudo(False).env)
        return catalog['product.template'].create(vals)

    def _shopee_fetch_product_for_import(self, adapter, template_code):
        """Fetch product payload from Shopee, validate variant SKUs, and provision attributes."""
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

        # 1. Validate model SKUs before provisioning attributes
        if variants_list:
            for var in variants_list:
                var_sku = (var.get('sku') or var.get('external_reference') or '').strip()
                if not var_sku:
                    raise ValidationError(
                        self.env._('missing the external reference for model %s', var.get('id'))
                    )

        # 2. Provision attributes
        tiers = template_data.get('_shopee_tier_variations') or template_data.get('tier_variation')
        if tiers:
            self._shopee_ensure_variant_attributes(tiers)

        return template_data, variants_list, external_images

    def _shopee_sync_variant_import(self, template_code, template_data, variants_list, template):
        """Create or update a multi-variant template and its variants from Shopee data."""
        template_model = self.env['product.template']
        product_model = self.env['product.product']
        value_model = self.env['product.attribute.value']
        tmpl_sku = (template_data.get('sku') or template_data.get('external_reference') or '').strip()
        variant_details = {}
        mapped_variants = {}
        resolved_variants = {}
        for var in variants_list:
            var_id = str(var['id'])
            code = var_id if var_id.startswith(f'{template_code}-') else build_product_code(
                template_code, var_id,
            )
            sku = (var.get('sku') or var.get('external_reference') or '').strip()
            values = value_model.union(
                value_model._omni_from_external(self, val_code)
                for val_code in var.get('_attribute_value_ids', [])
            )
            variant_details[code] = (var_id, sku, values, var)
            mapped = product_model._omni_from_external(self, code)
            if mapped:
                mapped_variants[code] = mapped
            matched = mapped or self._omni_find_product_lookup(code, sku)
            if matched:
                resolved_variants[code] = matched
                if not template:
                    template = matched.product_tmpl_id

        shared_variants = {
            code: product for code, product in resolved_variants.items()
            if product.product_tmpl_id != template
        }
        attribute_commands = self._shopee_import_attribute_commands(
            template, variant_details, shared_variants,
        )
        reuse_shared_only = False
        if template and attribute_commands and not self._shopee_can_extend_attributes(template):
            # Provision only the models that cannot use an existing stock product.
            shared_variants = resolved_variants
            reuse_shared_only = len(shared_variants) == len(variant_details)
            if not reuse_shared_only:
                template = template_model
            attribute_commands = self._shopee_import_attribute_commands(
                template, variant_details, shared_variants,
            )

        pre_existing_variant_ids = set(template.product_variant_ids.ids)
        if not template:
            tmpl_vals = {
                'name': template_data.get('name') or '',
                'list_price': float(template_data.get('price') or 0.0),
                'weight': float(template_data.get('weight') or 0.0),
                'description_sale': template_data.get('description') or False,
                'is_storable': True,
                'attribute_line_ids': attribute_commands,
            }
            if self.company_id:
                tmpl_vals['company_id'] = self.company_id.id
            if self.shopee_default_categ_id:
                tmpl_vals['categ_id'] = self.shopee_default_categ_id.id
            template = self._shopee_create_import_template(tmpl_vals, tmpl_sku or template_code)
        elif not reuse_shared_only:
            write_vals = {
                'weight': float(template_data.get('weight') or template.weight or 0.0),
            }
            if attribute_commands:
                write_vals['attribute_line_ids'] = attribute_commands
            if template_data.get('name'):
                write_vals['name'] = template_data['name']
            if template_data.get('price'):
                write_vals['list_price'] = float(template_data['price'])
            self._shopee_catalog_records(template).write(write_vals)

        variant_map = {}
        for code, (var_id, sku, expected_values, var) in variant_details.items():
            matched = shared_variants.get(code)
            if not matched:
                matched = mapped_variants.get(code)
                if not matched or matched not in template.product_variant_ids:
                    matched = template.product_variant_ids.filtered(lambda p: p.default_code == sku)
                    if len(matched) != 1:
                        matched = template.product_variant_ids.filtered(
                            lambda p: p.product_template_attribute_value_ids.product_attribute_value_id
                            == expected_values
                        )[:1]
                if matched:
                    model_price = float(var.get('price') or 0.0)
                    self._shopee_catalog_records(matched).write({
                        'default_code': sku,
                        'omni_variant_extra_price': model_price - template.list_price,
                        'weight': float(var.get('weight') or template_data.get('weight') or 0.0),
                    })
            if matched:
                variant_map[var_id] = matched
                variant_map[code] = matched

        # Shopee can omit combinations generated by Odoo's Cartesian product.
        unused_variants = template.product_variant_ids.filtered(
            lambda p: p not in variant_map.values() and p.id not in pre_existing_variant_ids
        )
        if unused_variants:
            self._shopee_catalog_records(unused_variants).unlink()

        return template, variant_details, variant_map, shared_variants, reuse_shared_only

    def _shopee_sync_simple_import(self, template_code, template_data, tmpl_sku, template):
        """Create or update a single-variant (simple) product from Shopee data."""
        simple_product = self.env['product.product']
        if not template and tmpl_sku:
            simple_product = self._omni_find_product_lookup(f"{template_code}-0", tmpl_sku)
            if simple_product:
                template = simple_product.product_tmpl_id
        if not template:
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
            template = self._shopee_create_import_template(tmpl_vals, tmpl_sku or template_code)
        else:
            if not simple_product:
                simple_product = self.env['product.product']._omni_from_external(
                    self, f"{template_code}-0",
                ) & template.product_variant_ids
            if not simple_product and tmpl_sku:
                sku_matches = template.product_variant_ids.filtered(
                    lambda p: p.default_code == tmpl_sku
                )
                if len(sku_matches) == 1:
                    simple_product = sku_matches
            simple_product = simple_product or template.product_variant_id
            if tmpl_sku and simple_product and not simple_product.default_code:
                self._shopee_catalog_records(simple_product).default_code = tmpl_sku
            write_vals = {
                'weight': float(template_data.get('weight') or template.weight or 0.0),
            }
            if template_data.get('name'):
                write_vals['name'] = template_data['name']
            if template_data.get('price'):
                write_vals['list_price'] = float(template_data['price'])
            self._shopee_catalog_records(template).write(write_vals)
            if simple_product:
                self._shopee_catalog_records(simple_product).write({
                    'weight': float(template_data.get('weight') or template.weight or 0.0),
                })
        return template, simple_product

    def _shopee_download_import_image(self, adapter, src, kind, target_id):
        """Download an image from Shopee, re-raising transient/DB errors and returning base64 or False."""
        try:
            img_b64 = adapter.get_image_data(src)
        except RetryableJobError:
            raise
        except (psycopg2.errors.SerializationFailure, psycopg2.errors.LockNotAvailable):
            raise
        except Exception as img_err:  # pylint: disable=broad-exception-caught
            if isinstance(img_err, RetryableJobError):
                raise img_err
            self._omni_reraise_if_transient(img_err)
            reraise_if_transient(self.env, img_err)
            _logger.info(
                'Shopee "%s": image not downloadable for %s %s',
                self.name, kind, target_id,
            )
            return False
        if not img_b64:
            return False
        return img_b64.decode('ascii') if isinstance(img_b64, bytes) else str(img_b64)

    def _shopee_apply_import_images(self, adapter, template, external_images, image_ctx):
        """Download and attach cover images for imported template and variants."""
        template_code = image_ctx['template_code']
        variant_map = image_ctx['variant_map']
        shared_variants = image_ctx['shared_variants']
        reuse_shared_only = image_ctx['reuse_shared_only']
        for img in external_images or []:
            if img.ttype == ProductType.PRODUCT_TEMPLATE:
                if reuse_shared_only or not (img.is_cover and not template.image_1920):
                    continue
                b64_str = self._shopee_download_import_image(adapter, img.src, 'template', template_code)
                if b64_str:
                    self._shopee_catalog_records(template).image_1920 = b64_str
            elif img.ttype == ProductType.PRODUCT_PRODUCT:
                v_id = str(getattr(img, 'variant_code', ''))
                p = variant_map.get(v_id)
                if p and p not in shared_variants.values() and not p.image_variant_1920:
                    b64_str = self._shopee_download_import_image(adapter, img.src, 'variant', v_id)
                    if b64_str:
                        self._shopee_catalog_records(p).image_variant_1920 = b64_str

    def _shopee_create_import_mappings(self, template_code, template, variant_info):
        """Create external mappings for the imported template and its variants."""
        variants_list, variant_details, variant_map, simple_product = variant_info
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
        item_ext_variants = self.env['omni.external.mapping']
        if variants_list:
            for v_code in variant_details:
                p = variant_map.get(v_code)
                if p:
                    item_ext_variants |= p._omni_create_mapping(
                        self,
                        code=v_code,
                        name=p.display_name,
                        reference=p.default_code,
                        parent=tmpl_mapping,
                    )
        else:
            v_code = f"{template_code}-0"
            simple_prod = simple_product or template.product_variant_id or template.product_variant_ids[:1]
            if simple_prod:
                item_ext_variants |= simple_prod._omni_create_mapping(
                    self,
                    code=v_code,
                    name=simple_prod.display_name,
                    reference=simple_prod.default_code,
                    parent=tmpl_mapping,
                )
        return tmpl_mapping, item_ext_variants

    def _shopee_existing_target_mappings(self, template_code, target_code):
        """Return existing (template, variant) mappings when target_code is already mapped."""
        if not target_code or not self.env['product.product']._omni_from_external(self, target_code):
            return None
        mappings = self.env['omni.external.mapping'].search([
            ('store_id', '=', self.id),
            ('code', 'in', [template_code, target_code]),
        ])
        tmpl_mapping = mappings.filtered(
            lambda m: m.res_model == 'product.template' and m.code == template_code
        )[:1]
        if not tmpl_mapping:
            return None
        return tmpl_mapping, mappings.filtered(lambda m: m.code == target_code)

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
            existing_mappings = self._shopee_existing_target_mappings(template_code, target_code)
            if existing_mappings:
                ext_templates |= existing_mappings[0]
                ext_variants |= existing_mappings[1]
                continue

            self.env.cr.flush()
            try:
                with self.env.cr.savepoint():
                    template_data, variants_list, external_images = self._shopee_fetch_product_for_import(
                        adapter, template_code,
                    )
                    tmpl_sku = (
                        template_data.get('sku') or template_data.get('external_reference') or ''
                    ).strip()

                    # 3. Find or create the template and resolve variants before binding codes.
                    mapped_template = template = self.env['product.template']._omni_from_external(
                        self, template_code,
                    )
                    simple_product = self.env['product.product']
                    variant_details = {}
                    variant_map = {}
                    shared_variants = {}
                    reuse_shared_only = False
                    if variants_list:
                        (
                            template, variant_details, variant_map, shared_variants, reuse_shared_only,
                        ) = self._shopee_sync_variant_import(
                            template_code, template_data, variants_list, template,
                        )
                    else:
                        template, simple_product = self._shopee_sync_simple_import(
                            template_code, template_data, tmpl_sku, template,
                        )

                    # 4. Images: template cover & variant cover images
                    self._shopee_apply_import_images(adapter, template, external_images, {
                        'template_code': template_code,
                        'variant_map': variant_map,
                        'shared_variants': shared_variants,
                        'reuse_shared_only': reuse_shared_only,
                    })

                    # Keep the listing parent when new models need a supplemental template.
                    template = mapped_template or template
                    # 5 & 6. Template and variant mappings
                    tmpl_mapping, item_ext_variants = self._shopee_create_import_mappings(
                        template_code,
                        template,
                        (variants_list, variant_details, variant_map, simple_product),
                    )
                    ext_templates |= tmpl_mapping
                    ext_variants |= item_ext_variants

            except Exception as ex:  # pylint: disable=broad-exception-caught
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
                        raise RetryableJobError(format_safe_error(ex)) from None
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
        """Fetch the catalog IDs and enqueue one job per listing."""
        self.ensure_one()
        self._shopee_enqueue_product_imports(self._omni_get_adapter().get_product_template_ids())

    def _shopee_enqueue_product_imports(self, template_ids):
        store = self.with_company(self.company_id)
        for template_id in dict.fromkeys(template_ids):
            store.with_delay(
                channel="root.shopee",
                identity_key=f"omni-shopee-import-products-{self.id}-item-{template_id}",
            )._shopee_import_products_item_job(template_id)

    def _shopee_import_products_page_job(self, page_no, chunk):
        """Dispatch listings from a page job queued before per-listing imports."""
        del page_no
        self.ensure_one()
        self._shopee_enqueue_product_imports(chunk)

    def _shopee_import_products_item_job(self, template_id):
        """Import one listing, including all its variants, in one job."""
        self._import_external_product(template_id, try_to_map=True, raise_error=True)
