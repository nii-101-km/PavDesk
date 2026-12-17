'use strict';
(() => {
  const box = $('builder');
  const fields = ['model','url','backend','context','system','loop','max_tokens','temperature'];
  const budgetFields = ['token_limit','turn_limit','token_threshold','turn_threshold'];
  const controls = new Map();
  let catalog, selected, timer, version = 0, valid = false, saving = false;

  function element(tag, text) {
    const node = document.createElement(tag);
    node.textContent = text;
    return node;
  }

  function checkbox(title, parent) {
    const label = document.createElement('label');
    const input = document.createElement('input');
    input.type = 'checkbox';
    label.append(input, title);
    parent.append(label);
    return input;
  }

  function modules() {
    controls.clear();
    $('workspace-info').textContent = catalog.workspace
      ? 'Workspace · ' + catalog.workspace + ' — files and command output may be sent to the model.'
      : 'Start with --workdir DIR to enable workspace modules.';
    $('module-list').replaceChildren();
    for (const [name, spec] of Object.entries(catalog.modules)) {
      const row = document.createElement('section');
      const enabled = checkbox(spec.label, row);
      row.append(element('small', spec.description));
      const settings = document.createElement('div');
      row.append(settings);
      const inputs = {};
      const nested = new Map();
      for (const field of spec.fields) {
        if (field === 'allowed_tools') {
          settings.append(element('small', 'Python tool calls · grant tools in their modules first.'));
          for (const tool of spec.targets) {
            const grant = checkbox('Python can call ' + tool, settings);
            grant.parentElement.className = 'permission';
            nested.set(tool, grant);
          }
          continue;
        }
        if (spec.limits?.[field]) {
          const [initial, maximum] = spec.limits[field];
          const label = element('label', {timeout_seconds:'Timeout (seconds)', max_calls:'Maximum tool calls',
            output_limit:'Output limit (bytes)'}[field]);
          const input = document.createElement('input');
          input.type = 'number';
          input.min = 1;
          input.max = maximum;
          input.value = initial;
          inputs[field] = input;
          label.append(input);
          settings.append(label);
          continue;
        }
        if (field === 'review_every') {
          const label = element('label', 'Review every N operations (0 disables reviews)');
          const input = document.createElement('input');
          input.type = 'number';
          input.min = 0;
          input.value = 10;
          inputs[field] = input;
          label.append(input);
          settings.append(label);
          continue;
        }
        const input = document.createElement('textarea');
        input.rows = 2;
        input.maxLength = 16000;
        input.placeholder = {ignore_dirs:'Ignore directories, separated by commas', base_url:'Local expert URL ending in /v1',
          model:'Expert model name', instructions:'Module instructions…'}[field];
        input.setAttribute('aria-label', spec.label + ' ' + field);
        settings.append(input);
        inputs[field] = input;
      }
      const permissions = new Map();
      for (const tool of spec.tools) {
        const permission = checkbox('Allow ' + tool, settings);
        permission.parentElement.className = 'permission';
        if (tool === 'browser_evaluate' && !catalog.evaluate) {
          permission.disabled = true;
          permission.parentElement.append(' (disabled at launch)');
        } else if (catalog.blocked.includes(tool)) {
          permission.parentElement.append(' (blocked by Security)');
        }
        permissions.set(tool, permission);
      }
      if (name === 'gui') {
        enabled.oninput = () => {
          if (!enabled.checked) controls.get('dexter').enabled.checked = false;
        };
      }
      if (name === 'dexter') {
        enabled.oninput = () => {
          if (enabled.checked) controls.get('gui').enabled.checked = true;
        };
      }
      if (name === 'finish' || name === 'project_state') {
        enabled.oninput = () => {
          if (enabled.checked) controls.get(name === 'finish' ? 'project_state' : 'finish').enabled.checked = false;
        };
      }
      controls.set(name, {enabled, settings, inputs, permissions, nested, spec});
      $('module-list').append(row);
    }
  }

  function read() {
    const p = {modules:{}, allow:[], budget:{}};
    for (const key of budgetFields) p.budget[key] = $('cfg-'+key).valueAsNumber;
    for (const key of fields) {
      const input = $('cfg-'+key);
      p[key] = input.type === 'number' ? input.valueAsNumber : input.value;
    }
    for (const [name, c] of controls) {
      if (!c.enabled.checked || c.enabled.disabled) continue;
      p.modules[name] = {};
      if (c.nested.size) p.modules[name].allowed_tools = [...c.nested].filter(([,v]) => v.checked).map(([k]) => k);
      for (const [field,input] of Object.entries(c.inputs)) {
        p.modules[name][field] = input.type === 'number' ? input.valueAsNumber : field === 'ignore_dirs'
          ? input.value.split(',').map(s => s.trim()).filter(Boolean) : input.value;
      }
      for (const [tool, permission] of c.permissions) if (permission.checked) p.allow.push(tool);
    }
    return p;
  }

  function presets() {
    const select = $('preset');
    select.replaceChildren(new Option('Launch defaults', 'default'));
    if (catalog.current) select.add(new Option('Current conversation', 'current'));
    for (const name of Object.keys(catalog.templates)) select.add(new Option(name, 'saved:'+name));
  }

  function choose(value) {
    $('preset').value = value;
    selected = value.startsWith('saved:') ? value.slice(6) : null;
    const p = selected ? catalog.templates[selected] : value === 'current' ? catalog.current : catalog.initial;
    $('preset-name').value = selected || '';
    $('remove-preset').hidden = !selected;
    for (const key of fields) $('cfg-'+key).value = p[key];
    for (const key of budgetFields) $('cfg-'+key).value = p.budget?.[key] ?? 0;
    for (const [name, c] of controls) {
      c.enabled.checked = Object.hasOwn(p.modules, name);
      for (const [field,input] of Object.entries(c.inputs)) input.value = p.modules[name]?.[field] ?? c.spec.limits?.[field]?.[0] ?? (field === 'review_every' ? 10 : '');
      for (const [tool, grant] of c.nested) grant.checked = !!p.modules[name]?.allowed_tools?.includes(tool);
      for (const [tool, permission] of c.permissions) permission.checked = !permission.disabled && p.allow.includes(tool);
    }
    update();
  }

  function buttons() {
    $('save-preset').textContent = selected && selected === $('preset-name').value.trim() ? 'Update template' : 'Save template';
    $('start-profile').textContent = controls.get('collaboration')?.enabled.checked ? 'Start pair' : 'Start conversation';
    $('start-profile').disabled = $('save-preset').disabled = saving || !valid;
    $('remove-preset').disabled = saving;
  }

  function update() {
    const request = ++version;
    clearTimeout(timer);
    valid = false;
    buttons();
    for (const [name, c] of controls) {
      c.enabled.disabled = (c.spec.task && $('cfg-loop').value !== 'task') ||
        ((c.spec.workspace && !catalog.workspace || name === 'gpu_shell' && !catalog.gpu ||
          name === 'dexter' && !catalog.dexter ||
          name === 'device_shell' && !catalog.devices ||
          name === 'browser' && !catalog.browser) && !c.enabled.checked);
      if (c.enabled.disabled) c.enabled.checked = false;
      c.settings.hidden = !c.enabled.checked;
      if (!c.enabled.checked) for (const permission of c.permissions.values()) permission.checked = false;
    }
    const program = controls.get('programmatic');
    if (program) {
      const granted = new Set(read().allow);
      for (const [tool, grant] of program.nested) {
        grant.parentElement.hidden = !granted.has(tool);
        if (!program.enabled.checked || !granted.has(tool)) grant.checked = false;
      }
    }
    $('config-error').textContent = $('preset-status').textContent = '';
    $('compiled').textContent = 'Preparing preview…';
    $('size').textContent = $('tool-count').textContent = $('schema').textContent = '';
    $('compiled-tools').replaceChildren();
    $('schema-box').hidden = true;
    timer = setTimeout(async () => {
      try {
        const result = await api('preview', {profile:read()});
        if (request !== version) return;
        $('compiled').textContent = result.system || 'No system instructions';
        $('size').textContent = number(result.characters) + ' characters';
        $('tool-count').textContent = result.tools.length;
        $('compiled-tools').textContent = result.tools.length ? '' : 'Text replies only';
        for (const tool of result.tools) {
          const line = element('div', tool.name);
          line.className = 'row';
          line.append(element('b', tool.allowed ? 'Allowed' : 'Denied'));
          $('compiled-tools').append(line, element('div', tool.description));
        }
        $('schema-box').hidden = !result.tools.length;
        $('schema').textContent = JSON.stringify(result.schema, null, 2);
        valid = true;
      } catch (e) {
        if (request !== version) return;
        $('compiled').textContent = 'Check configuration';
        $('config-error').textContent = e.message;
      }
      buttons();
    }, 140);
  }

  $('configure').onclick = async () => {
    try {
      catalog = await api('config', {id:state.id});
      modules();
      presets();
      choose(catalog.current ? 'current' : 'default');
      box.showModal();
      box.querySelector('.settings').scrollTop = 0;
      box.querySelector('.profile-summary').scrollTop = 0;
    } catch (e) { $('error').textContent = e.message; }
  };
  $('dismiss').onclick = () => box.close();
  box.onclose = () => { version++; clearTimeout(timer); };
  $('preset').onchange = () => choose($('preset').value);
  box.querySelector('.settings').oninput = e => {
    if (e.target !== $('preset')) update();
  };
  $('preset-name').oninput = () => {
    $('preset-status').textContent = '';
    if (valid) $('config-error').textContent = '';
    buttons();
  };

  async function submit(action) {
    if (saving) return;
    saving = true;
    buttons();
    $('config-error').textContent = '';
    const name = $('preset-name').value.trim();
    const profile = read();
    try {
      if (action === 'start') {
        if (await command('create', {profile})) box.close();
        else $('config-error').textContent = $('error').textContent || 'Could not start conversation.';
      } else if (action === 'save') {
        catalog.templates = await api('save-template', {name, profile, replace:selected === name});
        presets();
        choose('saved:'+name);
        $('preset-status').textContent = 'Template saved.';
      } else if (window.confirm('Delete template “' + selected + '”? Existing conversations will stay unchanged.')) {
        catalog.templates = await api('delete-template', {name:selected});
        presets();
        choose('default');
      }
    } catch (e) { $('config-error').textContent = e.message; }
    finally { saving = false; buttons(); }
  }
  $('save-preset').onclick = () => submit('save');
  $('remove-preset').onclick = () => submit('delete');
  $('start-profile').onclick = () => submit('start');
})();
