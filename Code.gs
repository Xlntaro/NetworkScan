/** Set API_KEY and SPREADSHEET_ID in Project Settings > Script Properties. */
function doPost(e) {
  const reply = (body) => ContentService.createTextOutput(JSON.stringify(body))
    .setMimeType(ContentService.MimeType.JSON);
  try {
    const data = JSON.parse(e.postData.contents);
    const props = PropertiesService.getScriptProperties();
    const key = props.getProperty('API_KEY');
    if (!key || data.api_key !== key) {
      console.error('Authorization failed: API_KEY is missing or does not match.');
      return reply({ok: false, error: 'authorization_failed'});
    }
    if (!/^[0-9a-f]{8}-[0-9a-f]{4}-4[0-9a-f]{3}-[89ab][0-9a-f]{3}-[0-9a-f]{12}$/i.test(data.id) ||
        !['ONLINE', 'OFFLINE', 'RECOVERED'].includes(data.status) ||
        typeof data.time !== 'string' || !/^\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d\+00:00$/.test(data.time) ||
        typeof data.target !== 'string' || !/^[A-Za-z0-9][A-Za-z0-9.:-]{0,252}$/.test(data.target) ||
        !['Network is reachable', 'Ping failed', 'Network is reachable again'].includes(data.message)) {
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
      const last = sheet.getLastRow();
      const ids = last > 1 ? sheet.getRange(2, 1, last - 1, 1).getValues() : [];
      if (!ids.some(row => row[0] === data.id)) {
        sheet.appendRow([data.id, data.time, data.status, data.target, data.message]);
        SpreadsheetApp.flush();
      }
    } finally {
      lock.releaseLock();
    }
    return reply({ok: true, id: data.id});
  } catch (error) {
    console.error('Request failed: ' + error.message);
    return reply({ok: false, error: 'server_error'});
  }
}
