#!/usr/bin/env python3
"""Export the Modbus TCP meter register tables of the firmware for the trace viewer.

Usage: ./generate_meters_modbus_tcp_registers.py [path to esp32-firmware]

Writes meters_modbus_tcp_registers.json. Run this again if register tables were
added or changed in software/src/modules/meters_modbus_tcp of esp32-firmware.
"""

import csv
import importlib
import json
import os
import re
import sys

OUTPUT_PATH = os.path.join(os.path.dirname(os.path.abspath(__file__)), 'meters_modbus_tcp_registers.json')


def read_enum(path):
    """Return {name: value} for a firmware .enum file."""
    result = {}
    value = 0
    with open(path, encoding='utf-8') as f:
        for line in f:
            line = re.split(r'#|//', line)[0].strip()
            if not line:
                continue
            name, _, explicit = (part.strip() for part in line.partition('='))
            if explicit:
                value = int(explicit, 0)
            result[name] = value
            value += 1
    return result


def read_value_ids(path):
    """Return {name: (id, English label, German label, unit)}."""
    result = {}
    with open(path, newline='', encoding='utf-8') as f:
        for row in csv.DictReader(f):
            if not row['id']:
                continue
            parts = [row[key] for key in ('measurand', 'submeasurand', 'phase', 'direction', 'kind')]
            name = ''.join(part for part in parts if not part.startswith('*')).replace(' ', '')
            labels = [f"{row['display_name_' + lang]} {row['display_name_' + lang + '_muted']}".strip()
                      for lang in ('en', 'de')]
            result[name] = (int(row['id']), *labels, row['unit'])
    return result


def load_specs(module_dir):
    with open(os.path.join(module_dir, 'prepare.py'), encoding='utf-8') as f:
        names = re.search(r'^modules = \[(.*?)\]', f.read(), re.DOTALL | re.MULTILINE)[1].replace(',', ' ').split()

    sys.dont_write_bytecode = True
    sys.path.insert(0, module_dir)
    specs = [spec for name in names for spec in importlib.import_module(name).specs]
    by_name = {spec['name']: spec for spec in specs}
    return [{**by_name[spec['clone']], **spec} if 'clone' in spec else spec for spec in specs]


def convert_value(value, value_ids):
    """Return [address, type, name, unit, value ID, offset, scale factor, drop sign, usage].

    The address and type are None for values calculated by the firmware. The usage is
    0: value, 1: only read to avoid a gap between values, 2: not read by the firmware
    """
    value_id = value['value_id']
    start_number = value.get('start_number')
    if value.get('calculate') or 'START_NUMBER_VIRTUAL' == start_number:
        address = None
    elif start_number is not None:
        address = start_number - 1
    else:
        address = value['start_address']
        if address == 'START_ADDRESS_VIRTUAL':
            address = None

    # The name contains the unit of the raw register value, e.g. [0.1 kWh]
    bracket = re.search(r'\s*\[(?:\d+(?:\.\d+)?)?\s*([^\]]*)\]', value['name'])
    name = value['name'].replace(bracket[0], '') if bracket else value['name']
    unit = value_ids[value_id][3] if value_id in value_ids else bracket[1] if bracket else ''

    scale_factor = value.get('scale_factor', 1.0)
    if isinstance(scale_factor, str):
        # C++ expression, e.g. 1.0f / 3600000.0f
        numerator, _, denominator = scale_factor.replace('f', '').partition('/')
        scale_factor = float(numerator) / float(denominator or 1)

    return [address, value['value_type'].lower() if address is not None else None, name, unit,
            value_id if value_id in value_ids else None,
            value.get('offset', 0.0), scale_factor, value.get('drop_sign', False),
            {'VALUE_ID_GAP_FILLER': 1, 'VALUE_ID_GAP_FILLER_UNCONFIRMED': 2, 'VALUE_ID_DEBUG': 2}.get(value_id, 0)]


def format_json(data, indent=''):
    """Return data as JSON with one line per register to get readable diffs."""
    inner = indent + ' '
    if isinstance(data, dict):
        lines = [f'{inner}{json.dumps(str(key), ensure_ascii=False)}: {format_json(value, inner)}'
                 for key, value in data.items()]
        return '{\n' + ',\n'.join(lines) + f'\n{indent}}}'
    if isinstance(data, list) and any(isinstance(value, (dict, list)) for value in data):
        return '[\n' + ',\n'.join(inner + format_json(value, inner) for value in data) + f'\n{indent}]'
    return json.dumps(data, ensure_ascii=False)


def main():
    firmware = sys.argv[1] if len(sys.argv) > 1 else os.path.join(os.path.dirname(OUTPUT_PATH), '..', 'esp32-firmware')
    modules_dir = os.path.join(os.path.abspath(firmware), 'software', 'src', 'modules')
    module_dir = os.path.join(modules_dir, 'meters_modbus_tcp')
    value_ids = read_value_ids(os.path.join(modules_dir, 'meters', 'meter_value_id.csv'))
    table_ids = read_enum(os.path.join(module_dir, 'Meter Modbus TCP Table ID.uint8.enum'))
    variant_ids = read_enum(os.path.join(module_dir, 'Meter Modbus TCP Variant ID.uint16.enum'))
    tables = {}

    for spec in load_specs(module_dir):
        for variant in spec.get('variants', [None]):
            table = spec['table_id'].format(variant=variant)
            if table not in table_ids:
                # Hardware revisions share one table ID, e.g. Fox ESS H3 Pro V1/V2
                table = re.sub(r' V\d+\b', '', table)

            virtual_meter = spec.get('virtual_meter')
            if isinstance(virtual_meter, dict):
                virtual_meter = virtual_meter.get(variant)
            if virtual_meter is not None:
                virtual_meter = read_enum(os.path.join(module_dir, f'{table} Virtual Meter.uint8.enum'))[virtual_meter]

            values = [convert_value(value, value_ids) for value in spec['values']
                      if variant in value.get('variants', [variant])]
            tables.setdefault(str(table_ids[table]), {'name': table, 'specs': []})['specs'].append({
                'variant_id': variant_ids[spec['name'].format(variant=variant)],
                'virtual_meter': virtual_meter,
                # Start of the list reported by the firmware in meters/<slot>/value_ids
                'value_ids': [value_ids[value[4]][0] for value in values if value[4] is not None],
                'values': values,
            })

    with open(OUTPUT_PATH, 'w', encoding='utf-8') as f:
        f.write(format_json({
            'value_ids': {id_: labels for id_, *labels in value_ids.values()},
            'tables': tables,
        }) + '\n')

    print(f'{len(tables)} tables, {sum(len(spec["values"]) for table in tables.values() for spec in table["specs"])} values')


if __name__ == '__main__':
    main()
