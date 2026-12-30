"""Parse meters_mbtcp traces: register values read from Modbus TCP meters.

Three formats exist, see meters_modbus_tcp in esp32-firmware:

- Until 2.13: one line per value including its registers
    m0 t2 i5 u32le a13009:32d1 r500,0 v500
- 2.14 and 2.15: request, registers as hex and one line per value
    m0 a13009 c2
    01f40000
    m0 i5 a13009 o0 u32le 500
- Since then: one line per request. The values are not logged anymore, they are
  decoded here using the register table of the meter
    m0 a13009 c2 x01f40000

m: meter slot, t: table ID, i: value index, a: register address, c: register
count (or connect result, if it directly follows the slot), o: register offset,
x: registers as hex, v: value calculated by the firmware, d: disconnect reason,
e: read error.
"""

import datetime
import json
import math
import os
import re
import struct

METER_CLASS_MODBUS_TCP = 6
TABLE_ID_CUSTOM = 1
REGISTER_ADDRESS_MODE_NUMBER = 1

# See generate_meters_modbus_tcp_registers.py
USAGE_VALUE = 0
USAGE_GAP_FILLER = 1
USAGE_NOT_READ = 2

VALUE_TYPES = {
    1: 'u16', 9: 's16',
    2: 'u32be', 34: 'u32le', 10: 's32be', 42: 's32le', 26: 'f32be', 58: 'f32le',
    4: 'u64be', 36: 'u64le', 12: 's64be', 44: 's64le', 28: 'f64be', 60: 'f64le',
}

# 273 and 274 are missing, because their meaning changed and they are not relevant for reading
READ_ERRORS = {
    1: 'ModbusIllegalFunction', 2: 'ModbusIllegalDataAddress', 3: 'ModbusIllegalDataValue',
    4: 'ModbusServerDeviceFailure', 5: 'ModbusAcknowledge', 6: 'ModbusServerDeviceBusy',
    8: 'ModbusMemoryParityError', 10: 'ModbusGatewayPathUnavailable',
    11: 'ModbusGatewayTargetDeviceFailedToRespond',
    256: 'InvalidArgument', 257: 'Aborted', 258: 'NoTransactionAvailable', 259: 'NotConnected',
    260: 'DisconnectedByPeer', 261: 'SendFailed', 262: 'ReceiveFailed', 263: 'Timeout',
    264: 'ResponseFrameShorterThanMinimum', 265: 'ResponseFrameLongerThanMaximum',
    266: 'ResponseUnitIDMismatch', 267: 'ResponseFunctionCodeMismatch',
    268: 'ResponseFunctionCodeNotSupported', 269: 'ResponseByteCountMismatch',
    270: 'ResponseStartAddressMismatch', 271: 'ResponseDataValueMismatch',
    272: 'ResponseDataCountMismatch', 275: 'ResponseFrameLengthMismatch',
    276: 'ResponseExceptionCodeUnknown', 277: 'ResponsePaddingBitsNotZero',
}

DISCONNECT_REASONS = ['Requested', 'Forced', 'SocketSelectFailed', 'SocketReceiveFailed', 'SocketIoctlFailed',
                      'SocketSendFailed', 'DisconnectedByPeer', 'ProtocolError']

CONNECT_RESULTS = ['InvalidArgument', 'NoFreePoolSlot', 'NoFreePoolShare', 'NonReentrant', 'AlreadyConnected',
                   'AbortRequested', 'ResolveFailed', 'InvalidAddressType', 'SocketCreateFailed',
                   'SocketGetFlagsFailed', 'SocketSetFlagsFailed', 'SocketConnectFailed', 'SocketSelectFailed',
                   'SocketGetOptionFailed', 'SocketConnectAsyncFailed', 'Timeout', 'Connected']

SHARE_LEVELS = ['Undefined', 'Primary', 'Secondary']

# The first available value of this list is shown in the chart by default
DEFAULT_VALUE_IDS = [
    'PowerActiveLSumImExDiff', 'PowerDCChaDisDiff', 'PowerDCImExDiff', 'PowerPVSumImExDiff', 'PowerPVSumExport',
    'PowerActiveLSumImport', 'PowerActiveLSumExport', 'PowerDC', 'PowerDCImport', 'PowerDCExport',
]

TIMESTAMP_RE = re.compile(r'\s*(\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2},\d{3}|\d+,\d{3})(?=\s|$)')
SLOT = r'm(?P<slot>\d+)(?: t(?P<table>\d+))?'
VALUE_TYPE = r'[usf](?:16|32|64)(?:be|le)?'

CONNECTION_RE = re.compile(SLOT + r' (?P<kind>[cd])(?P<code>-?\d+)(?: sl(?P<level>\d+))?')
ERROR_RE = re.compile(SLOT + r'(?: i\d+)?(?: a(?P<address>\d+)(?::[0-9a-f]+)?)?(?: c(?P<count>\d+))?'
                      r' e(?P<code>\d+)(?: a(?P<old_address>\d+))?')
VALUE_2_13_RE = re.compile(SLOT + rf' i(?P<index>\d+) (?P<type>{VALUE_TYPE}) a(?P<address>\d+)(?::[0-9a-f]+)?'
                           r' r(?P<registers>\d+(?:,\d+)*) v(?P<value>\S+)')
# The registers are on the next line in 2.14 and 2.15
REQUEST_RE = re.compile(SLOT + r' a(?P<address>\d+) c(?P<count>\d+)(?: x(?P<registers>[0-9a-f]+))?')
VALUE_2_14_RE = re.compile(SLOT + rf' i(?P<index>\d+) a(?P<address>\d+) o(?P<offset>\d+) (?P<type>{VALUE_TYPE}) (?P<value>\S+)')
CALCULATED_VALUE_2_14_RE = re.compile(SLOT + r' i(?P<index>\d+) v (?P<value>\S+)')
# Values without content: calculated values until 2.13, skipped registers in 2.14 and 2.15
EMPTY_VALUE_RE = re.compile(SLOT + r' i\d+ (?:n(?: a\d+(?::[0-9a-f]+)?)?|a\d+ o\d+ gf)')

_register_tables = None


def load_register_tables():
    global _register_tables
    if _register_tables is None:
        path = os.path.join(os.path.dirname(os.path.abspath(__file__)), 'meters_modbus_tcp_registers.json')
        with open(path, encoding='utf-8') as f:
            _register_tables = json.load(f)
    return _register_tables


def connect_results(report_json):
    """Return the connect result names as numbered by the firmware of the report."""
    try:
        version = tuple(int(part) for part in report_json['info/version']['firmware'].split('+')[0].split('-')[0].split('.'))
        smart_energy_broker = report_json['info/name']['type'] == 'seb'
    except (KeyError, TypeError, ValueError, AttributeError):
        version, smart_energy_broker = (math.inf,), False
    if version < ((1, 8, 0) if smart_energy_broker else (2, 13, 0)):
        missing = 'InvalidAddressType'
    elif version < ((1, 8, 3) if smart_energy_broker else (2, 13, 3)):
        missing = None
    else:
        missing = 'NonReentrant'
    return [name for name in CONNECT_RESULTS if name != missing]


def code_name(names, code):
    try:
        name = names[code] if code >= 0 else None
    except (KeyError, IndexError):
        name = None
    return f'{name} ({code})' if name else str(code)


def parse_number(text):
    """Return a finite float or None. SolarEdge reports -FLT_MAX for missing values."""
    try:
        value = float(text)
    except ValueError:
        return None
    return value if math.isfinite(value) and abs(value) < 3.4e38 else None


def register_count(value_type):
    return int(value_type[1:3]) // 16


def decode_registers(registers, value_type):
    """Return the text of the value stored in the given registers (4 hex digits each)."""
    words = [registers[i:i + 4] for i in range(0, len(registers), 4)]
    if value_type.endswith('le'):
        words.reverse()
    data = bytes.fromhex(''.join(words))
    if value_type[0] == 'f':
        return f"{struct.unpack('>f', data)[0]:.7g}" if len(data) == 4 else f"{struct.unpack('>d', data)[0]:.15g}"
    return str(int.from_bytes(data, 'big', signed=value_type[0] == 's'))


def request_layout(table, address, count):
    """Return [(index, address, type), ...] if the firmware reads this table with such a request, or None.

    See the generation of read blocks in prepare.py of meters_modbus_tcp.
    """
    end = address + count
    for start, (start_address, _, start_usage) in enumerate(table):
        if start_address != address or start_usage != USAGE_VALUE:
            continue
        layout = []
        layout_end = adjacent_end = address
        for index in range(start, len(table)):
            value_address, value_type, usage = table[index]
            if value_address is None or usage == USAGE_NOT_READ:
                continue
            is_adjacent = address <= value_address <= adjacent_end
            value_end = value_address + register_count(value_type)
            if usage == USAGE_GAP_FILLER:
                if is_adjacent:
                    adjacent_end = max(adjacent_end, value_end)
                continue
            if not is_adjacent or value_end > end:
                break
            layout.append((index, value_address, value_type))
            layout_end = max(layout_end, value_end)
            adjacent_end = max(adjacent_end, value_end)
        if layout_end == end:
            return layout
    return None


def find_layouts(selected_tables, possible_tables, other_tables, requests):
    """Return {(address, count): [(index, address, type), ...]} for the requests of one meter.

    The tables are lists of (address, type, usage), see split_specs(). If it is not
    known which one was selected then prefer the one that explains most of the
    requests. Other tables are used by the firmware to detect the device.
    """
    layouts = []
    for tables in (selected_tables, possible_tables):
        layouts += sorted(({request: layout for request in requests if (layout := request_layout(table, *request))}
                           for table in tables), key=len, reverse=True)
    result = {}
    for request in requests:
        address, count = request
        result[request] = next((layout[request] for layout in layouts if request in layout), None)
        if result[request]:
            continue
        # The tables were changed since the firmware of the report
        contained = [[(index, value_address, value_type) for index, (value_address, value_type, usage) in enumerate(table)
                      if usage == USAGE_VALUE and value_address is not None and address <= value_address
                      and value_address + register_count(value_type) <= address + count]
                     for table in [*selected_tables, *possible_tables, *other_tables]]
        # Show the plain registers if nothing is known about them
        result[request] = (max(contained, key=len, default=None)
                           or [(register, register, 'u16') for register in range(address, address + count)])
    return result


class Timeline:
    """Map trace lines to milliseconds since the start of the trace.

    The firmware writes a timestamp at most once per second, followed by all
    lines of that second. Lines are spread evenly after their timestamp, so the
    resulting time is up to one second off.
    """

    def __init__(self):
        self.timestamps = [None]
        self.counts = [0]

    def timestamp(self, text):
        self.timestamps.append(text)
        self.counts.append(0)

    def next(self):
        self.counts[-1] += 1
        return len(self.counts) - 1, self.counts[-1] - 1

    def text(self, position):
        return self.timestamps[position[0]]

    @staticmethod
    def _parse(text):
        """Return (is absolute, milliseconds)."""
        seconds, millis = text.split(',')
        if ' ' not in seconds:
            return False, int(seconds) * 1000 + int(millis)
        # Only differences matter, so there is no need to know the timezone
        local = datetime.datetime.fromisoformat(seconds) - datetime.datetime(1970, 1, 1)
        return True, int(local.total_seconds()) * 1000 + int(millis)

    def finish(self):
        """Calculate the start of each second, has to be called before x()."""
        self.starts = [0]
        previous = None
        for text in self.timestamps[1:]:
            current = self._parse(text)
            # Continue one second later if the clock was set in the meantime
            step = current[1] - previous[1] if previous and previous[0] == current[0] else -1
            if step < 0:
                step = 1000
            if previous is None and self.counts[0] == 0:
                step = 0
            self.starts.append(self.starts[-1] + step)
            previous = current

    def x(self, position):
        group, line = position
        span = 1000
        if group + 1 < len(self.starts):
            span = min(span, self.starts[group + 1] - self.starts[group])
        return round(self.starts[group] + span * line / self.counts[group])

    def labels(self):
        return [[start, text] for start, text in zip(self.starts[1:], self.timestamps[1:])]


class Trace:
    """Collect values, events and unknown lines from the trace text."""

    def __init__(self, content, connected_code, get_tables):
        self.timeline = Timeline()
        self.series = {}
        self.events = []
        self.tables = {}
        self.unknown_lines = 0
        self._connected_code = connected_code
        self._get_tables = get_tables
        self._layouts = {}
        self._requests = {}
        self._last_register = {}
        self._block = None
        self._parse(content)
        self.timeline.finish()

    def _add(self, slot, index, address, value_type, registers, value, position):
        if address is None:
            # Calculated values have no address, identify them by the register read before
            key = (slot, index, None, self._last_register.get(slot))
        else:
            key = (slot, index, address, value_type)
            self._last_register[slot] = (address, value_type)
        series = self.series.setdefault(key, {'points': [], 'count': 0})
        series.update(registers=registers, raw=value, count=series['count'] + 1)
        series['points'].append((position, parse_number(value)))

    def _add_request(self, slot, address, count, registers, position):
        if slot not in self._layouts:
            self._layouts[slot] = find_layouts(*self._get_tables(slot), self._requests[slot])
        block = {'registers': registers}
        for index, value_address, value_type in self._layouts[slot][address, count]:
            value_registers = self._registers(block, value_address - address, value_type)
            self._add(slot, index, value_address, value_type, value_registers,
                      decode_registers(value_registers, value_type), position)

    @staticmethod
    def _registers(block, offset, value_type):
        return block['registers'][offset * 4:(offset + register_count(value_type)) * 4]

    def _add_event(self, slot, kind, code, position, **details):
        self.events.append({'slot': slot, 'kind': kind, 'code': code, 'position': position, **details})

    def _interrupt(self, slot, position):
        """Don't connect values across a connection loss."""
        for key, series in self.series.items():
            if key[0] == slot and series['points'][-1][1] is not None:
                series['points'].append((position, None))

    def _parse(self, content):
        for match in re.finditer(r'\bm(\d+)(?: t\d+)? a(\d+) c(\d+) x[0-9a-f]+\s*$', content, re.MULTILINE):
            self._requests.setdefault(int(match[1]), {})[int(match[2]), int(match[3])] = None

        for line in content.splitlines():
            match = TIMESTAMP_RE.match(line)
            if match:
                self.timeline.timestamp(match[1])
                line = line[match.end():]
            line = line.strip()
            if line and not self._parse_line(line):
                self.unknown_lines += 1

    def _parse_line(self, line):
        block, self._block = self._block, None

        if block and block['registers'] is None:
            if re.fullmatch('[0-9a-f]+', line) and len(line) == block['count'] * 4:
                block['registers'] = line
                self._block = block
                return True
            block = None

        match = CALCULATED_VALUE_2_14_RE.fullmatch(line)
        if match:
            slot = int(match['slot'])
            if block and block['slot'] != slot:
                block = None
            self._add(slot, int(match['index']), None, None, '', match['value'],
                      block['position'] if block else self.timeline.next())
            self._block = block
            return True

        match = VALUE_2_14_RE.fullmatch(line)
        if match:
            slot, address, offset = int(match['slot']), int(match['address']), int(match['offset'])
            if block and (block['slot'] != slot or block['address'] + offset != address):
                block = None
            self._add(slot, int(match['index']), address, match['type'],
                      self._registers(block, offset, match['type']) if block else '',
                      match['value'], block['position'] if block else self.timeline.next())
            self._block = block
            return True

        match = REQUEST_RE.fullmatch(line)
        if match:
            slot, address, count = int(match['slot']), int(match['address']), int(match['count'])
            registers = match['registers']
            if registers is None:
                self._block = {'slot': slot, 'address': address, 'count': count,
                               'registers': None, 'position': self.timeline.next()}
            elif len(registers) != count * 4:
                return False
            else:
                self._add_request(slot, address, count, registers, self.timeline.next())
            return True

        match = VALUE_2_13_RE.fullmatch(line)
        if match:
            slot = int(match['slot'])
            self.tables[slot] = int(match['table'] or 0)
            self._add(slot, int(match['index']), int(match['address']), match['type'],
                      ''.join(f'{int(register):04x}' for register in match['registers'].split(',')),
                      match['value'], self.timeline.next())
            return True

        match = EMPTY_VALUE_RE.fullmatch(line)
        if match:
            self._block = block
            return True

        match = CONNECTION_RE.fullmatch(line)
        if match:
            slot, code = int(match['slot']), int(match['code'])
            position = self.timeline.next()
            kind = 'disconnect' if match['kind'] == 'd' else 'connect' if code == self._connected_code else 'connect_failed'
            self._interrupt(slot, position)
            self._add_event(slot, kind, code, position, level=int(match['level']) if match['level'] else None)
            return True

        match = ERROR_RE.fullmatch(line)
        if match:
            address = match['address'] or match['old_address']
            self._add_event(int(match['slot']), 'read_error', int(match['code']), self.timeline.next(),
                            address=int(address) if address else None,
                            count=int(match['count']) if match['count'] else None)
            return True

        return False


def custom_registers(config):
    """Return [(address, type, usage), ...] of a user-defined register table."""
    shift = 1 if config.get('register_address_mode') == REGISTER_ADDRESS_MODE_NUMBER else 0
    result = []
    for register in config.get('registers') or []:
        value_type = VALUE_TYPES.get(register['vtype'])
        result.append((register['addr'] - shift if value_type else None, value_type, USAGE_VALUE))
    return result


def split_specs(table, virtual_meter, variant_id=None, value_ids=None):
    """Return the value lists of a predefined register table: (selected, possible, others).

    The firmware selects some of them depending on the connected device. Newer
    firmwares report the selected one. Otherwise the value IDs of the meter narrow it
    down, but variants that only differ in addresses or scaling have the same ones.
    """
    possible = [spec for spec in table['specs']
                if virtual_meter is None or spec['virtual_meter'] in (None, virtual_meter)]
    selected = [spec for spec in table['specs'] if spec['variant_id'] == variant_id]
    if not selected and value_ids:
        # The firmware appends the IDs of values it combines from others, e.g. averages
        matching = [spec for spec in possible
                    if spec['value_ids'] and value_ids[:len(spec['value_ids'])] == spec['value_ids']]
        length = max((len(spec['value_ids']) for spec in matching), default=0)
        selected = [spec for spec in matching if len(spec['value_ids']) == length]
    return ([spec['values'] for spec in selected],
            [spec['values'] for spec in possible if spec not in selected],
            [spec['values'] for spec in table['specs'] if spec not in selected and spec not in possible])


def describe_custom_registers(keys, config, lang):
    """Return {key: (name, unit, value ID, offset, scale factor, drop sign)} for a user-defined register table."""
    value_ids = load_register_tables()['value_ids']
    registers = custom_registers(config)
    result = {}
    for key in keys:
        _, index, address, value_type = key
        if address is None or index >= len(registers) or registers[index][:2] != (address, value_type):
            continue  # The table was changed after the trace was recorded
        register = config['registers'][index]
        labels = value_ids.get(str(register['id']))
        if labels:
            result[key] = (labels[1 if lang == 'de' else 0], labels[2], None,
                           register['off'], register['scale'], False)
    return result


def describe_registers(keys, selected, possible, other_specs):
    """Return {key: (name, unit, value ID, offset, scale factor, drop sign)} for a predefined register table.

    See split_specs() for the tables. If it is not known which one was selected then
    prefer the ones that contain most of the traced registers. Registers are identified
    by address and type instead of index, because indices differ between firmwares.
    """
    traced = {key[2:] for key in keys if key[2] is not None}

    def score(values):
        return len(traced & {(value[0], value[1]) for value in values})

    candidates_by_priority = []
    for specs in (selected, possible):
        max_score = max(map(score, specs), default=0)
        candidates_by_priority.append([values for values in specs if 0 < score(values) == max_score])
        candidates_by_priority.append([values for values in specs if 0 < score(values) < max_score])
    candidates_by_priority.append(other_specs)

    # The same register can be used for multiple values, e.g. with inverted sign.
    # Several calculated values can follow the same register.
    groups = {}
    for key in sorted(keys, key=lambda key: key[1]):
        groups.setdefault(key[2:], []).append(key)

    def find(values, group, position):
        address, value_type = group
        if address is not None:
            matches = [value for value in values if value[0] == address and value[1] == value_type]
            # Older firmwares also log registers that are not used as value
            matches = [value for value in matches if value[8] == USAGE_VALUE] or matches
            return matches[min(position, len(matches) - 1)] if matches else None
        if value_type is None:
            return None
        values = [value for value in values if value[8] == USAGE_VALUE]
        previous = [i for i, value in enumerate(values) if (value[0], value[1]) == value_type]
        if not previous or previous[-1] + 1 + position >= len(values):
            return None
        value = values[previous[-1] + 1 + position]
        return value if value[0] is None else None

    result = {}
    for group, group_keys in groups.items():
        for position, key in enumerate(group_keys):
            for candidates in candidates_by_priority:
                found = [value for value in (find(values, group, position) for values in candidates) if value]
                if not found:
                    continue
                _, _, name, unit, value_id, offset, scale_factor, drop_sign, _ = found[0]
                if any(value[3:4] + value[5:8] != found[0][3:4] + found[0][5:8] for value in found):
                    # Scaling depends on the device variant, which is not known here
                    unit, offset, scale_factor, drop_sign = '', 0.0, 1.0, False
                if group[0] is None:
                    offset, scale_factor, drop_sign = 0.0, 1.0, False
                result[key] = (name, unit, value_id, offset, scale_factor, drop_sign)
                break
    return result


def convert(value, offset, scale_factor, drop_sign):
    if value is None:
        return None
    if drop_sign:
        value = abs(value)
    # Remove rounding noise, e.g. 3 * 0.1 = 0.30000000000000004. Avoid -0.0.
    return float(f'{(value + offset) * scale_factor:.10g}') + 0.0


def format_value(value):
    return '—' if value is None else f'{value:.10g}'


def meter_config(report_json, slot):
    """Return (display name, table ID, table config) of a Modbus TCP meter."""
    config = report_json.get(f'meters/{slot}/config')
    try:
        if config[0] != METER_CLASS_MODBUS_TCP:
            return '', None, {}
        table = config[1].get('table') or [None, None]
        return config[1].get('display_name') or '', table[0], table[1] or {}
    except (TypeError, IndexError, KeyError, AttributeError):
        return '', None, {}


def meter_specs(report_json, slot, table, table_config):
    """Return the result of split_specs() for a meter."""
    state = report_json.get(f'meters/{slot}/state')
    return split_specs(table, table_config.get('virtual_meter'),
                       state.get('variant') if isinstance(state, dict) else None,
                       report_json.get(f'meters/{slot}/value_ids'))


def configured_tables(report_json, slot):
    """Return the register tables of a meter for find_layouts()."""
    _, table_id, table_config = meter_config(report_json, slot)
    if table_id == TABLE_ID_CUSTOM:
        return [custom_registers(table_config)], [], []
    table = load_register_tables()['tables'].get(str(table_id))
    if not table:
        return [], [], []
    return tuple([[(value[0], value[1], value[8]) for value in values] for values in specs]
                 for specs in meter_specs(report_json, slot, table, table_config))


def parse_meters_modbus_tcp_trace(content, report_json, lang):
    """Return the data for the trace viewer, or None if there is nothing to show.

    - timestamps: [[x, text], ...], x is in milliseconds since the start of the trace
    - meters: [{slot, name, table}, ...]
    - columns: one entry per register or calculated value, points are [x, value or None]
    - events: connects, disconnects and read errors
    - unknown_lines: number of lines that could not be parsed
    """
    results = connect_results(report_json)
    trace = Trace(content, results.index('Connected'), lambda slot: configured_tables(report_json, slot))
    if not trace.series and not trace.events:
        return None

    timeline = trace.timeline
    tables = load_register_tables()['tables']
    meters = []
    columns = []

    for slot in sorted({key[0] for key in trace.series} | {event['slot'] for event in trace.events}):
        display_name, table_id, table_config = meter_config(report_json, slot)
        traced_table_id = trace.tables.get(slot)
        if traced_table_id and traced_table_id != table_id:
            # The meter was changed after the trace was recorded
            display_name, table_id, table_config = '', traced_table_id, {}

        keys = [key for key in trace.series if key[0] == slot]
        table = tables.get(str(table_id))
        if table:
            descriptions = describe_registers(keys, *meter_specs(report_json, slot, table, table_config))
        elif table_id == TABLE_ID_CUSTOM:
            descriptions = describe_custom_registers(keys, table_config, lang)
        else:
            descriptions = {}

        meters.append({
            'slot': slot,
            'name': f'#{slot} {display_name}'.strip(),
            'table': table['name'] if table else 'Custom' if table_id == TABLE_ID_CUSTOM else '',
        })

        slot_columns = []
        for key in sorted(keys, key=lambda key: (key[2] is None and key[3] is None, key[1], key[2] or 0)):
            _, index, address, value_type = key
            name, unit, value_id, *conversion = descriptions.get(key, ('', '', None, 0.0, 1.0, False))
            series = trace.series[key]
            points = [[timeline.x(position), convert(value, *conversion)] for position, value in series['points']]
            values = [value for _, value in points if value is not None]
            if address is None:
                previous = f'{value_type[0]}{value_type[1]}' if value_type else ''
                column_key = f'm{slot}i{index}v{previous}'
            else:
                column_key = f'm{slot}i{index}a{address}{value_type}'
            slot_columns.append({
                'key': column_key,
                'slot': slot,
                'index': index,
                'address': address,
                'type': value_type if address is not None else None,
                'name': name,
                'unit': unit,
                'value_id': value_id,
                'registers': series['registers'],
                'raw': series['raw'],
                'last': format_value(convert(parse_number(series['raw']), *conversion)),
                'min': format_value(min(values, default=None)),
                'max': format_value(max(values, default=None)),
                'count': series['count'],
                'default': False,
                'points': points,
            })

        ranked = [column for column in slot_columns if column['value_id'] in DEFAULT_VALUE_IDS]
        ranked.sort(key=lambda column: DEFAULT_VALUE_IDS.index(column['value_id']))
        ranked += [column for column in slot_columns if column['unit'] == 'W'] + slot_columns
        if ranked:
            ranked[0]['default'] = True
        columns += slot_columns

    events = []
    for event in trace.events:
        names = {'read_error': READ_ERRORS, 'disconnect': DISCONNECT_REASONS}.get(event['kind'], results)
        level = event.get('level')
        events.append({
            'x': timeline.x(event['position']),
            'time': timeline.text(event['position']) or '',
            'slot': event['slot'],
            'kind': event['kind'],
            'result': code_name(names, event['code']),
            'level': SHARE_LEVELS[level] if level is not None and level < len(SHARE_LEVELS) else '',
            'address': event.get('address'),
            'count': event.get('count'),
        })

    return {
        'timestamps': timeline.labels(),
        'meters': meters,
        'columns': columns,
        'events': events,
        'unknown_lines': trace.unknown_lines,
    }
