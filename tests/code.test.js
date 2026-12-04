const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const { test } = require('node:test');
const vm = require('node:vm');

const source = fs.readFileSync(path.join(__dirname, '..', 'Code.gs'), 'utf8');
const online = {
  id: '11111111-1111-4111-8111-111111111111',
  time: '2026-12-04T12:00:00+00:00',
  status: 'ONLINE',
  target: '1.1.1.1',
  message: 'Network is reachable'
};
const boot = {
  ...online,
  id: '22222222-2222-4222-8222-222222222222',
  time: '',
  status: 'POWER_ON',
  message: 'Board booted [unsynced clock, uptime=0s]'
};

function webApp() {
  const rows = [];
  let capacity = 2;
  const context = vm.createContext({
    console: { error() {} },
    ContentService: {
      MimeType: { JSON: 'json' },
      createTextOutput: text => ({ setMimeType: () => text })
    },
    PropertiesService: {
      getScriptProperties: () => ({ getProperty: key => ({ API_KEY: 'test-key', SPREADSHEET_ID: 'test-sheet' })[key] })
    },
    LockService: { getScriptLock: () => ({ waitLock() {}, releaseLock() {} }) },
    SpreadsheetApp: {
      flush() {},
      openById: () => ({
        getSheetByName: () => ({
          getLastRow: () => rows.length + 1,
          getMaxRows: () => capacity,
          insertRowsAfter: (row, count) => { assert.equal(row, capacity); capacity += count; },
          getRange: (start, column, count, width) => ({
            getValues: () => rows.slice(start - 2, start - 2 + count).map(row => [row[0]]),
            setValues: values => {
              assert.equal(start, rows.length + 2);
              assert.equal(column, 1);
              assert.equal(width, 5);
              assert.equal(values.length, count);
              assert.ok(start + count - 1 <= capacity);
              rows.push(...JSON.parse(JSON.stringify(values)));
            }
          })
        })
      })
    }
  });
  vm.runInContext(source, context);
  return {
    rows,
    post: body => JSON.parse(context.doPost({ postData: { contents: JSON.stringify({ api_key: 'test-key', ...body }) } }))
  };
}

test('acknowledges each event and leaves a retry free of duplicate rows', () => {
  const { post, rows } = webApp();
  const expected = { ok: true, ids: [online.id, boot.id] };
  assert.deepEqual(post({ events: [online, boot] }), expected);
  assert.deepEqual(post({ events: [online, boot] }), expected);
  assert.deepEqual(rows.map(row => row.slice(0, 3)), [[online.id, online.time, 'ONLINE'], [boot.id, '', 'POWER_ON']]);
});

test('accepts the old single-event request and rejects a batch with an invalid event', () => {
  const { post, rows } = webApp();
  assert.deepEqual(post({ events: [online, { ...boot, message: 'Board booted' }] }),
    { ok: false, error: 'invalid_event' });
  assert.deepEqual(rows, []);
  assert.deepEqual(post(online), { ok: true, id: online.id });
  assert.equal(rows.length, 1);
});
