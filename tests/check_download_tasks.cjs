const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const vm = require('node:vm');
const calls = [];
const timers = [];
const cards = ['addon', 'mod'].map(kind => ({ dataset: {kind, name:'Shared'}, querySelector: () => null }));
const ctx = vm.createContext({
  api: {
    increase_download_count: async () => true,
    download_addon: async (...args) => { calls.push(['addon', ...args]); return true; },
    download_mod: async (...args) => { calls.push(['mod', ...args]); return true; },
    cancel_download: async (...args) => { calls.push(['cancel', ...args]); return true; },
  },
  CSS: { escape: s => s },
  document: { querySelector: () => null, querySelectorAll: () => cards, addEventListener() {} },
  PROJECT_ICON: 'placeholder',
  toastTop() {}, toast() {}, addLog() {},
  setTimeout: fn => timers.push(fn),
});
const evalJS = s => vm.runInContext(s, ctx);
for (const file of ['features/downloads', 'core/bridge']) {
  ctx.window = ctx;
  evalJS(fs.readFileSync(path.join(__dirname, '../web/app/js', file + '.js'), 'utf8'));
}
evalJS('renderDownloadDrawer = updateFabVisibility = maybeCloseDrawer = toggleDrawer = () => {}; markCardInstalled = card => card.installed = true;');
evalJS("startDownloadItem('addon', {name:'Shared', url:'fixture', local_dir:'custom'}); startDownloadItem('mod', {name:'Shared', url:'fixture'});");
assert.deepEqual(calls.map(c => c[0]), ['addon', 'mod']);
const addon = calls[0][4], mod = calls[1][4];
const send = (event, kind, attempt, extras) => ctx.__onEvent(event, {task:'Shared', download_kind:kind, download_id:attempt, ...extras});
const states = () => JSON.parse(evalJS('JSON.stringify(downloadTasks.map(t => t.status))'));
assert.equal(calls[0][3], 'custom');
send('progress', 'addon', addon, {percent:100});
assert.deepEqual(states(), ['downloading', 'waiting']);
assert.equal(cards[0].installed, undefined);
send('failed', 'addon', addon, {text:'extraction failed'});
send('progress', 'addon', addon, {percent:100});
assert.deepEqual(states(), ['error', 'waiting']);
timers.splice(0).forEach(fn => fn());
assert.equal(cards[0].installed, undefined);
send('completed', 'mod', mod);
assert.deepEqual(states(), ['error', 'done']);
assert.equal(cards[0].installed, undefined);
assert.equal(cards[1].installed, true);
evalJS("startDownloadItem('addon', {name:'Shared', url:'fixture'});");
const retry = calls[2][4];
assert.notEqual(retry, addon);
send('failed', 'addon', addon, {text:'stale'});
assert.equal(evalJS("downloadTasks.find(t => t.kind === 'addon').status"), 'waiting');
evalJS("cancelDownload(downloadTasks.find(t => t.kind === 'addon').id)");
assert.deepEqual(calls[3], ['cancel', 'addon', 'Shared', retry]);
send('cancelled', 'addon', retry);
assert.equal(evalJS("downloadTasks.some(t => t.kind === 'addon')"), false);
evalJS("var skin = startSkinDownload({name:'Shared',id:'skin-a'});");
evalJS("var otherSkin = startSkinDownload({name:'Shared',id:'skin-b'});");
send('progress', 'skin', evalJS('skin.id'), {percent:100, skin_id:'skin-a'});
assert.equal(evalJS('skin.status'), 'downloading');
assert.equal(evalJS('otherSkin.status'), 'waiting');
evalJS("endSkinDownload(skin, false, 'invalid config');");
assert.equal(evalJS('skin.status'), 'error');
evalJS("endSkinDownload(otherSkin, true);");
assert.equal(evalJS('otherSkin.status'), 'done');
assert.equal(evalJS("downloadedSeen.has('skin:Shared')"), false);
console.log('Download regression passed');


