// Optional integration check. test_bridge.py provides the disposable XDG profile.
const { chromium } = require('playwright');
const { spawn } = require('node:child_process');
const { once } = require('node:events');
const { createInterface } = require('node:readline');
const assert = require('node:assert/strict');

async function check() {
  assert.ok(process.env.XDG_DATA_HOME && process.env.MUIO_TEST_APPIMAGE === '1');
  const app = spawn('dist/MUIO-5.7-x86_64.AppImage', ['--remote-debugging-port=0']);
  const exited = once(app, 'exit');
  const timeout = setTimeout(() => app.kill(), 45000);
  let page;
  try {
    const ready = new Promise(resolve => {
      createInterface({ input: app.stdout }).on('line', line => {
        if (line.startsWith('MUIO ready:')) resolve();
      });
    });
    const address = new Promise(resolve => {
      createInterface({ input: app.stderr }).on('line', line => {
        const url = line.match(/DevTools listening on (ws:\/\/.*)/);
        if (url) resolve(url[1]);
      });
    });
    const [url] = await Promise.race([Promise.all([address, ready]), exited.then(() => {
      throw new Error('AppImage exited before startup');
    })]);
    const browser = await chromium.connectOverCDP(url);
    page = browser.contexts()[0].pages()[0];
    page.setDefaultTimeout(15000);
    // The edit icons are identical. data-ps identifies their model.
    await page.locator('#cases .editPS[data-ps="New Study"]').click();
    // AddCase renders the form before fetching its configuration and catalogs.
    await page.waitForFunction(() => document.querySelector('#osy-casename')?.value === 'New Study');
    assert.equal(await page.getByPlaceholder('Model name', { exact: true }).inputValue(), 'New Study');
    assert.equal(await page.locator('#osy-desc').inputValue(), 'Test study');
    console.log('AppImage opened the published model and displayed its edited description');
  } finally {
    if (page && !page.isClosed()) await page.close();
    else if (app.exitCode === null) app.kill();
    const [status] = await exited;
    clearTimeout(timeout);
    assert.equal(status, 0);
  }
}

check().catch(error => { console.error(error); process.exitCode = 1; });
