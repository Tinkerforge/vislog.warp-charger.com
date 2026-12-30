"""Tests for the meters_mbtcp trace viewer using synthetic traces of all firmware formats.

Run from the repository root: python -m unittest tests.test_meters_modbus_tcp_trace
"""

import unittest

from meters_modbus_tcp_trace import (connect_results, decode_registers, load_register_tables,
                                     parse_meters_modbus_tcp_trace, register_count, request_layout)
from tests.test_input_formats import main, snapshot_fixture, UUID


# Sungrow hybrid inverter: output type detection, then the 3P4L inverter table
CONFIG = [6, {'display_name': 'Inverter', 'table': [2, {'virtual_meter': 1, 'device_address': 1}]}]

TRACE_2_13 = '''2026-06-01 10:00:00,100
m0 t2 c15 sl1
m0 t2 i0 u16 a5001:1389 r1 v1
2026-06-01 10:00:01,100
m0 t2 i0 u32le a5003:138b r1000,0 v1000
m0 t2 i1 s16 a5007:138f r253 v253
m0 t2 i9 s32le a13033:32e9 r64036,65535 v-1500
2026-06-01 10:00:02,100
m0 t2 i0 a5003:138b c5 e263
m0 t2 d6 sl1'''

TRACE_2_14 = '''2026-06-01 10:00:00,100
m0 c15 sl1
m0 a5001 c1
0001
m0 i0 a5001 o0 u16 1
2026-06-01 10:00:01,100
m0 a5003 c5
03e800000000000000fd
m0 i0 a5003 o0 u32le 1000
m0 i1 a5005 o2 gf
m0 i2 a5007 o4 s16 253
m0 a13033 c2
fa24ffff
m0 i9 a13033 o0 s32le -1500
2026-06-01 10:00:02,100
m0 a5003 c5 e263
m0 d6 sl1'''

TRACE_NEW = '''2026-06-01 10:00:00,100
m0 c15 sl1
m0 a5001 c1 x0001
2026-06-01 10:00:01,100
m0 a5003 c5 x03e800000000000000fd
m0 a13033 c2 xfa24ffff
2026-06-01 10:00:02,100
m0 a5003 c5 e263
m0 d6 sl1'''


def report(firmware='2.15.0+12345678', config=CONFIG, slot=0):
    return {'info/version': {'firmware': firmware}, 'info/name': {'type': 'warp3'},
            f'meters/{slot}/config': config}


def parse(trace, report_json=None, lang='en'):
    return parse_meters_modbus_tcp_trace(trace, report() if report_json is None else report_json, lang)


def values(column):
    return [value for _, value in column['points']]


class MetersModbusTCPTraceTests(unittest.TestCase):
    def test_all_formats_give_the_same_result(self):
        for firmware, trace in (('2.12.0', TRACE_2_13), ('2.14.0', TRACE_2_14), ('2.16.0', TRACE_NEW)):
            with self.subTest(firmware=firmware):
                result = parse(trace, report(firmware))
                self.assertEqual(result['unknown_lines'], 0)
                self.assertEqual(result['meters'], [{'slot': 0, 'name': '#0 Inverter', 'table': 'Sungrow Hybrid Inverter'}])
                self.assertEqual(
                    [(c['address'], c['type'], c['name'], c['registers'], c['raw'], c['last'], c['unit'], c['count'])
                     for c in sorted(result['columns'], key=lambda c: c['address'])],
                    [(5001, 'u16', 'Output Type', '0001', '1', '1', '', 1),
                     (5003, 'u32le', 'Total Output Energy', '03e80000', '1000', '100', 'kWh', 1),
                     (5007, 's16', 'Inside Temperature', '00fd', '253', '25.3', '°C', 1),
                     (13033, 's32le', 'Total Active Power', 'fa24ffff', '-1500', '1500', 'W', 1)])
                self.assertEqual([c['address'] for c in result['columns'] if c['default']], [13033])
                self.assertEqual(
                    [(e['time'], e['kind'], e['result'], e['level'], e['address'], e['count']) for e in result['events']],
                    [('2026-06-01 10:00:00,100', 'connect', 'Connected (15)', 'Primary', None, None),
                     ('2026-06-01 10:00:02,100', 'read_error', 'Timeout (263)', '', 5003, 5),
                     ('2026-06-01 10:00:02,100', 'disconnect', 'DisconnectedByPeer (6)', 'Primary', None, None)])

    def test_oldest_format(self):
        result = parse('2025-02-06 10:00:00,000  m0 t2 i0 u32le a5003 r1000,0 v1000\n'
                       '2025-02-06 10:00:03,000  m0 t2 i0 u32le a5003 r2000,0 v2000\n'
                       '2025-02-06 10:00:04,000  m0 t2 i1 e263 a5007', report('2.7.0'))
        self.assertEqual(result['columns'][0]['points'], [[0, 100], [3000, 200]])
        self.assertEqual(result['events'][0]['address'], 5007)
        self.assertEqual(result['unknown_lines'], 0)

    def test_table_variant_is_selected_by_all_requests(self):
        # Single and three phase inverters use the same request for current and power, but phase
        # B and C are only a gap filler for the single phase one. The voltages are read differently
        for voltages, expected in (('m0 a5018 c1 x08fc', [13030, 13033]),
                                   ('m0 a5018 c3 x08fc08fd08fe', [13030, 13031, 13032, 13033])):
            result = parse(f'{voltages}\nm0 a13030 c5 x000a0014001efa24ffff')
            self.assertEqual([c['address'] for c in result['columns'] if c['address'] > 13000], expected)

    def test_table_variant_is_selected_by_report(self):
        trace = 'm0 a13030 c5 x000a0014001efa24ffff'
        specs = {len(spec['value_ids']): spec for spec in load_register_tables()['tables']['2']['specs']
                 if spec['virtual_meter'] is None}
        phases = {}
        for spec in specs.values():
            by_state = parse(trace, {**report(), 'meters/0/state': {'variant': spec['variant_id']}})
            by_value_ids = parse(trace, {**report(), 'meters/0/state': None, 'meters/0/value_ids': spec['value_ids'] + [453]})
            self.assertEqual(by_state['columns'], by_value_ids['columns'])
            phases[spec['variant_id']] = len(by_state['columns'])
        self.assertIn(2, phases.values())
        self.assertIn(4, phases.values())
        # Unknown, not selected and unexpected content
        for state in ({'variant': 255}, {'variant': 0}, {}, None, 5):
            self.assertEqual(parse(trace, {**report(), 'meters/0/state': state, 'meters/0/value_ids': [1, 2]}), parse(trace))

    def test_detection_request_is_decoded_after_selection(self):
        # Deye hybrid inverter battery, the device type is read before the variant is selected
        config = [6, {'table': [6, {'virtual_meter': 3}]}]
        for scale_factor, voltage in ((0.01, '5.2'), (0.1, '52')):
            variant_id = next(spec['variant_id'] for spec in load_register_tables()['tables']['6']['specs']
                              for value in spec['values'] if value[0] == 587 and value[6] == scale_factor)
            result = parse('m0 a0 c1 x0005\nm0 a587 c1 x0208',
                           {**report(config=config), 'meters/0/state': {'variant': variant_id}})
            self.assertEqual([(c['address'], bool(c['name']), c['last'], c['unit'])
                              for c in sorted(result['columns'], key=lambda c: c['address'])],
                             [(0, True, '5', ''), (587, True, voltage, 'V')])

    def test_variant_ids_are_unique(self):
        variant_ids = [spec['variant_id'] for table in load_register_tables()['tables'].values() for spec in table['specs']]
        self.assertEqual(len(variant_ids), len(set(variant_ids)))

    def test_requests_of_all_register_tables(self):
        for table in load_register_tables()['tables'].values():
            for spec in table['specs']:
                rows = [(value[0], value[1], value[8]) for value in spec['values']]
                for index, (address, value_type, usage) in enumerate(rows):
                    if address is not None and usage == 0:
                        layout = request_layout(rows, address, register_count(value_type))
                        self.assertEqual(layout[0][1], address)

    def test_unknown_requests(self):
        # Contains known registers, but the firmware doesn't read them like this
        result = parse('m0 a5002 c4 x000003e800000000')
        self.assertEqual([(c['address'], c['type'], c['last']) for c in result['columns']], [(5003, 'u32le', '100')])
        # Nothing is known
        result = parse('m0 a60000 c2 x0001ffff')
        self.assertEqual([(c['address'], c['type'], c['name'], c['raw']) for c in result['columns']],
                         [(60000, 'u16', '', '1'), (60001, 'u16', '', '65535')])

    def test_decode_registers(self):
        for value_type, registers, expected in (
                ('u16', 'ffff', '65535'), ('s16', 'ffff', '-1'),
                ('u32be', '00010002', '65538'), ('u32le', '00020001', '65538'),
                ('s32be', 'fffffffe', '-2'), ('s32le', 'fffeffff', '-2'),
                ('f32be', '3fc00000', '1.5'), ('f32le', '00003fc0', '1.5'), ('f32be', '7fc00000', 'nan'),
                ('u64be', 'ffffffffffffffff', '18446744073709551615'), ('u64le', '0001000000000000', '1'),
                ('s64be', 'fffffffffffffffe', '-2'), ('s64le', 'fffeffffffffffff', '-2'),
                ('f64be', '3ff8000000000000', '1.5'), ('f64le', '0000000000003ff8', '1.5')):
            with self.subTest(value_type=value_type):
                self.assertEqual(decode_registers(registers, value_type), expected)

    def test_errors_are_not_mistaken_for_registers(self):
        result = parse('m0 a5001 c1 e2\nm0 a5001 c1 e263\nm0 a5001 c1 xe263')
        self.assertEqual([(e['kind'], e['result'], e['address'], e['count']) for e in result['events']],
                         [('read_error', 'ModbusIllegalDataAddress (2)', 5001, 1), ('read_error', 'Timeout (263)', 5001, 1)])
        self.assertEqual([c['raw'] for c in result['columns']], [str(0xe263)])

    def test_calculated_values(self):
        result = parse('m1 a5031 c1\n0005\nm1 i3 a5031 o0 u16 5\nm1 i4 v 12.500000')
        self.assertEqual([(c['index'], c['address'], c['last']) for c in result['columns']],
                         [(3, 5031, '5'), (4, None, '12.5')])
        self.assertEqual(result['columns'][1]['key'], 'm1i4v5031u16')

    def test_calculated_value_is_named_by_preceding_register(self):
        for table_id, table in load_register_tables()['tables'].items():
            for spec in table['specs']:
                values = [value for value in spec['values'] if value[8] == 0]
                for previous, value in zip(values, values[1:]):
                    if previous[0] is None or value[0] is not None:
                        continue
                    config = [6, {'display_name': '', 'table': [int(table_id), {'virtual_meter': spec['virtual_meter']}]}]
                    size = int(previous[1][1:3]) // 4
                    result = parse(f'm0 a{previous[0]} c{size // 4}\n{"0" * size}\n'
                                   f'm0 i7 a{previous[0]} o0 {previous[1]} 0\nm0 i8 v 12.5',
                                   report(config=config))
                    column = result['columns'][1]
                    self.assertEqual(column['last'], '12.5')
                    self.assertIn(column['name'], [v[2] for s in table['specs'] for v in s['values'] if v[0] is None])

    def test_custom_registers(self):
        config = [6, {'display_name': 'Custom', 'table': [1, {'register_address_mode': 1, 'registers': [
            {'rtype': 0, 'addr': 101, 'vtype': 58, 'off': 1.0, 'scale': 10.0, 'id': 74},
            {'rtype': 0, 'addr': 200, 'vtype': 1, 'off': 0.0, 'scale': 1.0, 'id': 1}]}]}]
        result = parse('m0 a100 c2 x00004040\nm0 a500 c1 x0001', report(config=config), 'de')
        self.assertEqual((result['columns'][0]['name'], result['columns'][0]['last'], result['columns'][0]['unit']),
                         ('Wirkleistung (Bezug minus Einspeisung) Σ L1, L2, L3', '40', 'W'))
        # Doesn't match the configuration
        self.assertEqual((result['columns'][1]['name'], result['columns'][1]['last']), ('', '1'))

    def test_variant_dependent_scaling_is_not_guessed(self):
        # Deye hybrid inverters use the same address with different scale factors
        config = [6, {'display_name': '', 'table': [6, {'virtual_meter': 3}]}]
        column = parse('m0 a590 c1 x0064', report(config=config))['columns'][0]
        self.assertTrue(column['name'])
        self.assertEqual((column['last'], column['unit']), ('100', ''))

    def test_unknown_meter(self):
        for report_json in ({}, {'meters/0/config': None}, {'meters/0/config': [0, None]}, report(config=[6, {}]),
                            report(config=[6, {'table': [250, {}]}])):
            column = parse('m0 a1 c1 x0005', report_json)['columns'][0]
            self.assertEqual((column['name'], column['last'], column['default']), ('', '5', True))

    def test_missing_values_and_gaps(self):
        config = [6, {'table': [1, {'register_address_mode': 0, 'registers': [
            {'rtype': 0, 'addr': 1, 'vtype': 26, 'off': 0.0, 'scale': 1.0, 'id': 1}]}]}]
        # 1.5, nan, -FLT_MAX, 2.5, -inf
        result = parse('m0 a1 c2 x3fc00000\nm0 d1 sl1\nm0 c14 sl1\nm0 c15 sl1\nm0 a1 c2 x7fc00000\n'
                       'm0 a1 c2 xff7fffff\nm0 a1 c2 x40200000\nm0 a1 c2 xff800000', report(config=config))
        column = result['columns'][0]
        self.assertEqual(values(column), [1.5, None, None, None, 2.5, None])
        self.assertEqual((column['count'], column['min'], column['max'], column['last']), (5, '1.5', '2.5', '—'))
        self.assertEqual([event['kind'] for event in result['events']], ['disconnect', 'connect_failed', 'connect'])

    def test_times(self):
        line = 'm0 a1 c1 x0005\n'
        # Lines before the first timestamp, clock set, clock moved backwards, pause
        result = parse(line + '12,000\n' + line * 2 + '         13,500\n' + line
                       + '2026-06-01 23:59:59,500\n' + line + '2026-06-01 22:00:00,000\n' + line
                       + '2026-06-02 22:00:00,000\n' + line)
        self.assertEqual([x for x, _ in result['columns'][0]['points']],
                         [0, 1000, 1500, 2500, 3500, 4500, 4500 + 86400000])
        self.assertEqual(result['timestamps'][:2], [[1000, '12,000'], [2500, '13,500']])

    def test_unknown_lines(self):
        result = parse('garbage\nm0 a1 c2\n0001\nm0 a1 c2 x0001\nm0 a1 c1 x0001 0002\nm0 a1 c1 x0001')
        self.assertEqual(result['unknown_lines'], 4)
        self.assertEqual(result['columns'][0]['count'], 1)
        self.assertIsNone(parse('garbage'))
        self.assertIsNone(parse('2026-06-01 10:00:00,100'))

    def test_connect_result_numbering(self):
        def number(firmware, device='warp3'):
            return connect_results({'info/version': {'firmware': firmware}, 'info/name': {'type': device}}).index('Connected')

        self.assertEqual([number(v) for v in ('2.8.14+693f0000', '2.13.2', '2.13.3', '2.15.0')], [15, 16, 15, 15])
        self.assertEqual([number(v, 'seb') for v in ('1.7.0', '1.8.0', '1.8.3', '1.9.0')], [15, 16, 15, 15])
        self.assertEqual(connect_results({}).index('Timeout'), 14)

    def test_viewer(self):
        snapshot = snapshot_fixture('mbtcp')
        snapshot['report_json'].update(report(config=[6, {**CONFIG[1], 'display_name': '<b>Inverter</b>'}]))
        for lang in ('de', 'en'):
            for trace, parsed in ((TRACE_NEW, True), ('garbage', False)):
                snapshot['trace_log'] = f'__begin_meters_mbtcp__\n{trace}\n__end_meters_mbtcp__'
                with main.app.test_request_context(f'/{lang}/{UUID}'):
                    data = main.prepare_report(snapshot, lang)
                    data.update(has_embedded_reports=False, snapshot='standalone')
                    html = main.render_template('report.html', data=data, t=main.get_translations(lang), lang=lang)
                self.assertEqual('id="mbtcp-chart"' in html, parsed)
                self.assertEqual('Total Active Power</td>' in html, parsed)
                self.assertIn('id="trace-meters_mbtcp-text"', html)
                self.assertNotIn('<b>Inverter</b>', html)


if __name__ == '__main__':
    unittest.main()
