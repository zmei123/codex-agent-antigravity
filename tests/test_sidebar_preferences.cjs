const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const vm = require('node:vm');
const {test} = require('node:test');

const html = fs.readFileSync(path.join(__dirname, '../app/history.html'), 'utf8');
const lastHandler = "$('saveGlobalPrefs').onclick = saveGlobalPreferences;";
const handlers = html.slice(html.indexOf("$('globalModel').onchange"), html.indexOf(lastHandler) + lastHandler.length);
const prefs = html.slice(html.indexOf('let globalCfg,'), html.lastIndexOf('\u003c/script\u003e'));
function sidebar(data, {failLoad = false, failSave = false} = {}) {
  const elements = new Map(), calls = [];
  const el = (id) =\u003e {
    if (!elements.has(id)) elements.set(id, {value: '', replaceChildren(...options) { this.options = options; }});
    return elements.get(id);
  };
  const ctx = vm.createContext({$: el, Option: function(text, value) { Object.assign(this, {text, value}); },
    callTool: async (name, args) =\u003e {
      if (name === 'app_models' \u0026\u0026 failLoad) throw Error('catalog unavailable');
      if (name === 'app_save_global_preferences') {
        calls.push(JSON.parse(JSON.stringify(args)));
        if (failSave) return {isError: true, content: [{text: 'not saved'}]};
        Object.assign(data.global_preference, args);
      }
      return {structuredContent: data};
    }});
  vm.runInContext(prefs + '\\n' + handlers, ctx);
  return {el, calls, load: ctx.loadGlobalPreferences, save: ctx.saveGlobalPreferences,
    change(id, value) { el(id).value = String(value); el(id).onchange(); }};
}

const catalog = (model = 'other', effort = 'low') =\u003e ({
  default: 'local', effort: 'high', models: [
    {slug: 'local', name: 'Local Model', efforts: ['high', 'medium']},
    {slug: 'other', efforts: ['low'], default_effort: 'low'},
  ], global_preference: {model, effort, max_parallel: 4, context_limit: 256000},
  effective: {model, effort}, stale_preference: model === 'stale',
});

test('budget-only save preserves model and effort, even if the saved model is stale', async () =\u003e {
  for (const model of ['other', 'stale']) {
    const data = catalog(model), ui = sidebar(data);
    await ui.load();
    assert.equal(ui.el('globalModel').disabled, false);
    assert.equal(ui.el('globalEffort').disabled, false);
    assert.match(ui.el('globalModel').options[0].text, /Local Model/);
    ui.change('contextLimit', 512000);
    await ui.save();
    assert.deepEqual(ui.calls, [{context_limit: 512000}]);
    assert.equal(data.global_preference.model, model);
    assert.equal(data.global_preference.effort, 'low');
  }
});

test('switching back to the local model clears an incompatible effort', async () =\u003e {
  const ui = sidebar(catalog());
  await ui.load();
  ui.change('globalModel', '');
  assert.match(ui.el('globalEffort').options[0].text, /high/);
  await ui.save();
  assert.deepEqual(ui.calls, [{model: '', effort: ''}]);
});

test('an explicitly selected default effort is saved as an empty override', async () =\u003e {
  const ui = sidebar(catalog());
  await ui.load();
  ui.change('globalEffort', '');
  await ui.save();
  assert.deepEqual(ui.calls, [{effort: ''}]);
});

test('load and save failures keep budget editable without touching hidden model settings', async () =\u003e {
  const ui = sidebar(catalog(), {failLoad: true, failSave: true});
  await ui.load();
  assert.equal(ui.el('globalModel').disabled, true);
  assert.equal(ui.el('contextLimit').disabled, false);
  assert.equal(ui.el('retryLoadModels').hidden, false);
  ui.change('contextLimit', 1000000);
  await ui.save();
  assert.deepEqual(ui.calls, [{context_limit: 1000000}]);
  assert.match(ui.el('globalPrefsStatus').textContent, /not saved/);
  assert.equal(ui.el('contextLimit').disabled, false);
  assert.equal(ui.el('contextLimit').value, '1000000');
});
