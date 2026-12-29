# License OPL-1 or later (https://www.odoo.com/documentation/user/14.0/legal/licenses/licenses.html#odoo-apps).
"""Build a web read specification from the fields in a role's resolved view."""
from xml.etree.ElementTree import fromstring


def view_arch_and_specification(model, view_id, view_type):
    """Return the resolved arch and its read spec, including inline x2many views."""
    arch = fromstring(model.get_view(view_id, view_type)['arch'])
    return arch, _field_specification(model, arch)


def _view_fields(node):
    for child in node:
        if child.tag == 'field':
            yield child
        else:
            yield from _view_fields(child)


def _field_specification(model, arch):
    nodes = list(_view_fields(arch))
    fields = model.fields_get([node.get('name') for node in nodes], ['type', 'relation'])
    specification = {}
    for node in nodes:
        name = node.get('name')
        item = specification.setdefault(name, {})
        field = fields.get(name, {})
        if field.get('type') == 'many2one':
            item['fields'] = {'display_name': {}}
        elif field.get('type') in ('one2many', 'many2many'):
            related = model.env[field['relation']]
            for subview in node:
                if subview.tag in ('list', 'kanban', 'form'):
                    item.setdefault('fields', {}).update(_field_specification(related, subview))
    return specification
