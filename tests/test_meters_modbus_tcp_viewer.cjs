// Run with: node --test tests/test_meters_modbus_tcp_viewer.cjs
const {test} = require('node:test');
const assert = require('node:assert/strict');
const vm = require('node:vm');
const fs = require('node:fs');

const context = vm.createContext({
    localStorage: {getItem: () => null},
    document: {documentElement: {setAttribute() {}}, readyState: 'loading', addEventListener() {}},
});
vm.runInContext(fs.readFileSync(__dirname + '/../static/vislog.js', 'utf8'), context);
vm.runInContext(`var T = {mbtcp_calculated: 'calculated', mbtcp_unnamed: 'Value'};`, context);
const evaluate = code => vm.runInContext(code, context);

test('times are relative to the last timestamp before them', () => {
    const format = (x, withDate) => evaluate(
        `mbtcpFormatTime([[1000, '2026-06-01 23:59:59,500'], [2000, '2026-06-02 10:00:00,000']], ${x}, ${withDate})`);
    assert.equal(format(0, true), '2026-06-01 23:59:58');
    assert.equal(format(1600, true), '2026-06-02 00:00:00');
    assert.equal(format(2000, false), '10:00:00');
    assert.equal(format(63000, false), '10:01:01');
});

test('times without a synchronized clock are seconds since boot', () => {
    assert.equal(evaluate(`mbtcpFormatTime([[0, '12,250']], 1000, true)`), '13.3 s');
    assert.equal(evaluate('mbtcpFormatTime([], 1500, true)'), '1.5 s');
});

test('labels identify registers and calculated values', () => {
    const label = column => evaluate(`mbtcpColumnLabel(${JSON.stringify(column)})`);
    assert.equal(label({name: 'Power', address: 5030, type: 's32le', unit: 'W'}), 'Power (5030 s32le) [W]');
    assert.equal(label({name: '', address: 1, type: 'u16', unit: ''}), 'Value (1 u16)');
    assert.equal(label({name: 'Sum', address: null, type: null, unit: 'A'}), 'Sum (calculated) [A]');
});
