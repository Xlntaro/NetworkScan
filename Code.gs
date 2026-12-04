/** Set API_KEY and SPREADSHEET_ID in Project Settings > Script Properties. */
function validEvent(event) {
  if (!event || typeof event.id !== 'string' || typeof event.message !== 'string' ||
      typeof event.status !== 'string') return false;
  const suffix = / \[unsynced clock(?:, uptime=\d+s)?\]$/;
  const message = event.message.replace(suffix, '');
  const messages = {
    ONLINE: ['Network is reachable'],
    OFFLINE: ['Ping failed'],
    RECOVERED: ['Network is reachable again'],
    POWER_ON: ['Board booted', 'Power restored'],
    POWER_OFF: ['Last seen before restart', 'Last alive before power loss']
  };
  const allowed = Object.prototype.hasOwnProperty.call(messages, event.status) ? messages[event.status] : [];
  return /^[0-9a-f]{8}-[0-9a-f]{4}-4[0-9a-f]{3}-[89ab][0-9a-f]{3}-[0-9a-f]{12}$/i.test(event.id) &&
    typeof event.time === 'string' &&
    (/^\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d\+00:00$/.test(event.time) ||
     (event.time === '' && suffix.test(event.message))) &&
    typeof event.target === 'string' && /^[A-Za-z0-9][A-Za-z0-9.:-]{0,252}$/.test(event.target) &&
    allowed.includes(message);
}

function doPost(e) {
  const reply = (body) => ContentService.createTextOutput(JSON.stringify(body))
    .setMimeType(ContentService.MimeType.JSON);
  try {
    if (!e || !e.postData) return reply({ok: false, error: 'invalid_event'});
    const data = JSON.parse(e.postData.contents);
    const props = PropertiesService.getScriptProperties();
    const key = props.getProperty('API_KEY');
    if (!key || data.api_key !== key) {
      console.error('Authorization failed: API_KEY is missing or does not match.');
      return reply({ok: false, error: 'authorization_failed'});
    }
    const isBatch = Object.prototype.hasOwnProperty.call(data, 'events');
    const events = isBatch ? data.events : [data];
    if (!Array.isArray(events) || events.length < 1 || events.length > 100 || !events.every(validEvent)) {
      console.error('Invalid event: check that the deployed Apps Script matches the local Code.gs.');
      return reply({ok: false, error: 'invalid_event'});
    }
    const lock = LockService.getScriptLock();
    lock.waitLock(20000);
    try {
      const spreadsheetId = props.getProperty('SPREADSHEET_ID');
      if (!spreadsheetId) return reply({ok: false, error: 'spreadsheet_id_missing'});
      let spreadsheet;
      try {
        spreadsheet = SpreadsheetApp.openById(spreadsheetId);
      } catch (error) {
        console.error('Could not open spreadsheet: ' + error.message);
        return reply({ok: false, error: 'spreadsheet_open_failed'});
      }
      const sheet = spreadsheet.getSheetByName('NetworkLog');
      if (!sheet) return reply({ok: false, error: 'sheet_missing'});
      const last = Math.max(sheet.getLastRow(), 1);
      const existing = last > 1 ? sheet.getRange(2, 1, last - 1, 1).getValues() : [];
      const seen = new Set(existing.map(row => row[0]));
      const rows = [];
      for (const event of events) {
        if (seen.has(event.id)) continue;
        rows.push([event.id, event.time, event.status, event.target, event.message]);
        seen.add(event.id);
      }
      if (rows.length) {
        const maxRows = sheet.getMaxRows();
        if (last + rows.length > maxRows) sheet.insertRowsAfter(maxRows, last + rows.length - maxRows);
        sheet.getRange(last + 1, 1, rows.length, 5).setValues(rows);
        SpreadsheetApp.flush();
      }
    } finally {
      lock.releaseLock();
    }
    return reply(isBatch ? {ok: true, ids: events.map(event => event.id)} : {ok: true, id: data.id});
  } catch (error) {
    console.error('Request failed: ' + error.message);
    return reply({ok: false, error: 'server_error'});
  }
}
