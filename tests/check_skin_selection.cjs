const fs = require('node:fs');
const vm = require('node:vm');
const assert = require('node:assert/strict');
const path = require('node:path');
const root = path.resolve(__dirname, '..');
const code = (file) => fs.readFileSync(path.join(root, file), 'utf8');
const deferred = () => {
  let done;
  const promise = new Promise(resolve => { done = resolve; });
  return { promise, done };
};

async function staleCss() {
  const styles = new Map();
  const reported = [];
  const old = deferred();
  const started = deferred();
  let persisted = null;
  const context = vm.createContext({
    api: {
      set_active_skin: async id => { persisted = id; return { ok: true, active: id }; },
      get_skin_css: async id => {
        if (id === 'faust') { started.done(); return old.promise; }
        return 'body{color:blue}';
      }
    },
    document: {
      getElementById: id => styles.get(id),
      createElement: () => ({}),
      head: { appendChild: el => styles.set(el.id, el) },
    },
    $: () => null,
    toast: (message, type) => reported.push([message, type]),
    withTimeout: value => value,
    refreshBackgrounds: async () => {},
  });
  vm.runInContext(code('web/app/js/features/skins.js'), context);
  vm.runInContext('refreshSkinAssets = async () => {}', context);
  const a = vm.runInContext("pickSkin({ id: 'faust', name: 'Faust' })", context);
  await started.promise;
  await vm.runInContext("pickSkin({ id: 'deepseek', name: 'DeepSeek' })", context);
  assert.equal(styles.get('skin-css').textContent, 'body{color:blue}');
  old.done('body{color:red}');
  await a;
  const selected = vm.runInContext('skinActiveId', context);
  assert.equal(selected, 'deepseek');
  assert.equal(persisted, 'deepseek');
  assert.equal(reported.at(-1)[1], 'success');
  assert.equal(styles.get('skin-css').textContent, 'body{color:blue}');
  process.stdout.write(JSON.stringify({ case: 'staleCss', selected, persisted, css: styles.get('skin-css').textContent, reported }) + '\n');
}

async function staleDownloadIntent() {
  const commits = [];
  const slow = deferred();
  const started = deferred();
  let active = '';
  let downloads = 0;
  const context = vm.createContext({
    api: {
      prepare_skin: async () => { downloads++; started.done(); return slow.promise; },
      set_active_skin: async id => { active = id; commits.push(id); return { ok: true, active: id }; },
      get_skin_css: async () => '',
    },
    startSkinDownload: () => ({ id: 'test-skin-download' }),
    endSkinDownload() {},
    document: { getElementById: () => null },
    $: () => null,
    toast: () => {},
    withTimeout: value => value,
    refreshBackgrounds: async () => {},
  });
  vm.runInContext(code('web/app/js/features/skins.js'), context);
  vm.runInContext('refreshSkinAssets = async () => {}', context);
  const a = vm.runInContext("pickSkin({ id: 'faust', name: 'Faust', installed: false })", context);
  await started.promise;
  const repeated = vm.runInContext("pickSkin({ id: 'faust', name: 'Faust', installed: false })", context);
  assert.equal(downloads, 1);
  await vm.runInContext("pickSkin({ id: '', name: 'Default' })", context);
  assert.equal(active, '');
  slow.done({ ok: true });
  await Promise.all([a, repeated]);
  assert.deepEqual(commits, ['']);
  assert.equal(active, '');
  process.stdout.write(JSON.stringify({ case: 'staleDownloadIntent', latestClick: '', commits, active }) + '\n');
}

async function staleCloudSuccess() {
  const notifications = [];
  const context = vm.createContext({
    $: () => null, $$: () => [],
    toast: (text, type) => notifications.push({ text, type }),
    api: {
      cloud_sync_achievements: async () => ({
        ok: true, pull_ok: false, error: 'read failed', push_ok: true,
        push_method: 'overwrite', push_count: 1, local_count: 1,
      }),
      get_achievements: async () => ({ ok: true, items: [] }),
    },
  });
  vm.runInContext(code('web/app/js/features/achievements.js'), context);
  await vm.runInContext('cloudSyncAchievements()', context);
  assert.equal(notifications[0].type, 'error');
  assert.match(notifications[0].text, /read failed/);
  process.stdout.write(JSON.stringify({ case: 'staleCloudSuccess', notifications }) + '\n');
}

(async () => {
  await staleCss();
  await staleDownloadIntent();
  await staleCloudSuccess();
})().catch(e => { process.stderr.write(e.stack + '\n'); process.exitCode = 1; });
