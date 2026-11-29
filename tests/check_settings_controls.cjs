const fs = require('node:fs');
const vm = require('node:vm');
const path = require('node:path');
const assert = require('node:assert/strict');

async function run() {
  const values = [];
  const restored = [];
  const errors = [];
  const context = vm.createContext({
    BOOT: { settings_schema: { threads: { value: 2 } } },
    SETTING_CHANGES: {},
    api: { set_setting: async (_key, v) => {
      values.push(v);
      return v === 5 ? { ok: false, error: 'file locked' } : true;
    } },
    toast: (...args) => errors.push(args),
    restore: value => restored.push(value),
  });
  const source = fs.readFileSync(path.join(__dirname, '../web/app/js/features/settings.js'), 'utf8');
  vm.runInContext(source, context);
  const lastWrite = vm.runInContext(`
    saveControlValue('threads', 4, restore);
    saveControlValue('threads', 5, restore);
    pendingSettingWrites.get('threads')
  `, context);
  await lastWrite;
  assert.deepEqual(values, [4, 5]);
  assert.deepEqual(restored, [4]);
  assert.equal(context.BOOT.settings_schema.threads.value, 4);
  assert.deepEqual(errors, [['file locked', 'error']]);
}
run().then(() => console.log('Settings controls preserve the last saved value'))
  .catch(error => { console.error(error); process.exitCode = 1; });
