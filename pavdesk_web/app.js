'use strict';
const $ = id => document.getElementById(id);
const pageToken = document.querySelector('meta[name=token]').content;
if (!pageToken && location.hash) {
  sessionStorage.setItem('workspaceToken', location.hash.slice(1));
  history.replaceState(null, '', location.pathname);
}
const token = pageToken || sessionStorage.getItem('workspaceToken') || '';
const small = matchMedia('(max-width:850px)');
const descriptions = {
  chat: 'Includes messages and replies without prior reasoning.',
  full: 'Includes previous reasoning in requests to the model.',
  none: 'Only the current request is sent. Turns are kept for Chat and Full.'
};
let state = null, turns = [], pending = false;
const drafts = new Map();
let polling;
const wait = ms => new Promise(resolve => setTimeout(resolve, ms));
const number = n => n == null ? '—' : n.toLocaleString('en-US');

// A small wireframe waveform, drawn without external assets.
for (let i=0; i<32; i++) {
  const path = document.createElementNS('http://www.w3.org/2000/svg', 'path');
  const phase = i / 31;
  const points = [];
  for (let x=-105; x<=105; x+=2) {
    const t = x / 105;
    const wave = Math.sin(t*5.4 - phase*3.1 + 1.55);
    const y = (wave*39 + 32*(phase-.5)) * Math.pow(1-t*t,1.8);
    points.push(x + ',' + y.toFixed(2));
  }
  path.setAttribute('d', 'M' + points.join(' L'));
  $('art').append(path);
}

async function api(name, data={}, signal) {
  const response = await fetch('/api/'+name, {
    signal, method:'POST', headers:{'Content-Type':'application/json','X-PavDesk-Token':token},
    body:JSON.stringify(data)
  });
  const result = await response.json();
  if (!response.ok) throw Error(result.error || 'Request failed.');
  return result;
}

function controls() {
  $('configure').hidden = !state?.configurable;
  $('configure').disabled = pending;
  $('configure-meta').hidden = !state?.meta_settings;
  $('configure-meta').disabled = pending;
  $('create').disabled = !state || pending;
  $('rename').disabled = !state || pending || state.id === 'meta';
  $('delete').disabled = !state || pending || state.busy || state.id === 'meta';
  const peer = state?.conversations.find(item => item.id === state.peer);
  $('both').hidden = !peer || state.busy;
  $('both').disabled = pending || peer?.busy || !$('input').value.trim();
  if (peer?.busy) $('delete').disabled = true;
  $('send').hidden = !!state?.busy;
  $('send').disabled = !state || pending || !$('input').value.trim();
  $('stop').hidden = !state?.busy;
  $('stop').disabled = pending || !!state?.stopping;
  $('new').disabled = !state || pending || state.busy;
  $('mode').disabled = $('new').disabled || !state?.can_switch_mode;
  if (state?.sleep) {
    const sleep = state.sleep;
    $('sleep-now').disabled = pending || state.busy || sleep.selected || (!sleep.pending && !sleep.mandatory);
    $('sleep-toggle').disabled = pending;
    if (sleep.mandatory) {
      $('new').disabled = !!sleep.pending || $('new').disabled;
      $('both').disabled = $('send').disabled = true;
    }
  }
  $('inspect').disabled = !state?.message_count;
}

function renderTurn(t, i) {
  let card = $('turns').children[i];
  if (!card) {
    card = document.createElement('article');
    card.innerHTML = '<div class="user"></div><div class="author"><svg><use href="#star"/></svg>Pavlusha</div>' +
      '<details><summary></summary><div class="thought"></div></details><div class="answer" dir="auto"></div><div class="note"></div>';
    if (state.id === 'meta') card.querySelector('.author').lastChild.textContent = 'MetaPavlusha';
    $('turns').append(card);
  }
  card.classList.toggle('boundary', !!state.keeps_history && t.epoch !== (turns[i+1]?.epoch ?? state.epoch));
  const get = selector => card.querySelector(selector);
  get('.user').textContent = t.user;
  get('details').hidden = !t.reasoning;
  get('summary').textContent = t.status === 'generating' && !t.answer ? 'Thinking…' : 'Reasoning';
  get('.thought').textContent = t.reasoning;
  if (t.operations && state.id !== 'meta') {
    let details = get('.operations');
    if (!details) {
      details = document.createElement('details');
      details.className = 'operations';
      details.innerHTML = '<summary></summary><div class="thought"></div>';
      get('.answer').before(details);
    }
    details.querySelector('summary').textContent = 'Operations · ' + t.operations.length;
    details.querySelector('.thought').textContent = JSON.stringify(t.operations, null, 2);
  }
  get('.answer').textContent = t.answer;
  get('.note').classList.toggle('failed', t.status === 'error');
  get('.note').textContent = t.error || (t.status === 'generating' && t.continued ? 'Continuing after output limit…' : '') ||
    (t.status === 'incomplete' ? 'Task interrupted · Completed steps remain in history' : '') || (t.status === 'stopped' ? 'Stopped · Excluded from context' :
    (t.status === 'generating' && !t.answer && !t.reasoning ? 'Generating…' : ''));
}

function library(s) {
  const warning = $('restore-warning');
  const missing = s.unavailable || [];
  warning.hidden = !missing.length;
  warning.textContent = missing.length ? `Unavailable chats (${missing.length}). Check saved sessions and restart.` : '';
  warning.title = missing.join('\n');
  const active = s.conversations.find(item => item.id === s.id);
  $('title').textContent = active.title;
  document.title = active.title + ' · PavDesk';
  $('list').replaceChildren(...s.conversations.map(item => {
    const button = document.createElement('button');
    button.title = button.textContent = item.title;
    button.classList.toggle('busy', item.busy);
    button.classList.toggle('meta', item.id === 'meta');
    button.setAttribute('aria-current', String(item.id === s.id));
    button.onclick = () => {
      if (item.id !== state.id) command('select', {id:item.id});
      if (small.matches) panel(false);
    };
    return button;
  }));
  $('list').querySelector('[aria-current=true]').scrollIntoView({block:'nearest'});
}

function renderCollaboration(s) {
  const peer = s.conversations.find(item => item.id === s.peer);
  $('collaboration').hidden = !peer;
  $('partner').textContent = peer ? 'Open ' + peer.title : '';
  $('votes').textContent = s.shared?.votes === 2 ? '2 / 2 · Closed' : (s.shared?.votes || 0) + ' / 2';
  const lines = [];
  if (s.shared?.plan) lines.push('Revision ' + s.shared.revision, s.shared.plan);
  if (s.shared?.proposal) lines.push('Pending proposal', s.shared.proposal);
  for (const [sender, kind, text] of s.shared?.messages || []) lines.push(sender + ' · ' + kind + '\n' + text);
  $('shared').textContent = lines.join('\n\n') || 'No shared work yet.';
  if (!peer || state?.id !== s.id) $('collaboration').querySelector('details').open = false;
}

function renderProject(project) {
  $('project').hidden = !project;
  $('work-items').replaceChildren();
  if (!project) return;
  const closed = project.work.filter(w => ['DONE', 'SUPERSEDED'].includes(w.status));
  $('closed-items').textContent = closed.length + ' / ' + project.work.length;
  for (const work of project.work) {
    const item = document.createElement('li');
    const label = document.createElement('b');
    label.textContent = work.id + ' · ' + work.status;
    item.dataset.status = work.status;
    item.append(label, work.objective);
    $('work-items').append(item);
  }
}

async function renderImage(s, switched) {
  const panel = $('last-image'), viewer = $('image-viewer');
  if (switched || !s.image_version) {
    panel.hidden = true;
    viewer.close();
    panel.querySelector('img').removeAttribute('src');
    viewer.querySelector('img').removeAttribute('src');
  }
  if (!s.image_version) return;
  try {
    const result = await api('image', {id:s.id});
    if (state.id !== s.id || state.image_version !== result.version || !result.image) return;
    panel.querySelector('img').src = viewer.querySelector('img').src = result.image;
    panel.hidden = false;
  } catch (error) {
    if (state.id === s.id) $('error').textContent = error.message;
  }
}
$('expand-image').onclick = () => $('image-viewer').showModal();
$('image-viewer').querySelector('button').onclick = () => $('image-viewer').close();

function renderSleep(s) {
  const job = s.sleep;
  $('sleep').hidden = !job;
  if (!job) return;
  $('sleep-state').textContent = job.paused ? 'Paused for all conversations' :
    job.active ? 'Processing · ' + job.active : job.error ? 'Needs attention' : job.mandatory ? 'Waiting for context rebuild' :
    job.pending ? 'Waiting for idle time' : 'Up to date';
  $('sleep-count').textContent = number(job.processed);
  $('sleep-pending').textContent = number(job.pending) + (job.offset ? ' · partial step' : '');
  $('sleep-error').textContent = job.error || (job.failures ? 'Failed conversations · ' + job.failures : '');
  $('sleep-toggle').textContent = job.paused ? 'Resume all' : 'Pause all';
  $('sleep-now').textContent = job.error ? 'Retry' : job.paused ? 'Resume & run' : 'Run now';
  $('sleep-log').hidden = !job.recent.length;
  $('sleep-items').replaceChildren(...job.recent.map(item => {
    const row = document.createElement('p');
    const end = item.through_turn + (item.partial ? 1 : 0);
    const steps = item.after_turn + 1 === end ? end : (item.after_turn + 1) + '–' + end;
    const time = new Date(item.created_at / 1e6).toLocaleString();
    row.textContent = item.title + ' · ' + time + '\nSteps ' + steps + (item.partial ? ' (partial)' : '') +
      ' · Core v' + item.core_version + '\n' + item.summary;
    const m = item.metrics;
    if (m) {
      row.textContent += '\n' + (m.effort === 'none' ? 'Off' : m.effort) + ' · ' + m.seconds +
        ' s · ' + number(m.completion_tokens) + ' output tokens · ' + number(m.reasoning_tokens) + ' reasoning';
    }
    return row;
  }));
}

function render(s) {
  const switched = state?.id !== s.id;
  if (switched || state.revision !== s.revision) library(s);
  if (switched) {
    if (state && s.conversations.some(item => item.id === state.id))
      drafts.set(state.id, $('input').value);
    for (const id of drafts.keys()) {
      if (!s.conversations.some(item => item.id === id)) drafts.delete(id);
    }
    $('input').value = drafts.get(s.id) || '';
    const meta = s.id === 'meta';
    $('input').setAttribute('aria-label', meta ? 'Message MetaPavlusha' : 'Message Pavlusha');
    document.querySelector('#welcome h1').textContent = meta ? 'MetaPavlusha' : 'Hello, I’m Pavlusha.';
    document.querySelector('#welcome p').textContent = meta ? 'Review notes, organize memory or prepare a new context.' : 'What would you like to work on?';
    document.querySelectorAll('#prompts button').forEach((button, i) => {
      button.textContent = meta ? ['Review memory', 'Find a note', 'Check a core'][i] :
        ['Brainstorm ideas', 'Explain a concept', 'Help me write'][i];
    });
    $('confirm').close();
    $('error').textContent = '';
    sessionStorage.setItem('conversation', s.id);
    resize();
  }
  const box = $('scroll');
  const follow = box.scrollHeight - box.clientHeight - box.scrollTop < 80 || switched;
  if (switched || state.epoch !== s.epoch) {
    $('turns').replaceChildren();
    $('prompt').close();
    $('prompt').querySelector('pre').textContent = '';
  }
  turns.splice(s.start, turns.length, ...s.turns);
  if (switched || state.project?.revision !== s.project?.revision) renderProject(s.project);
  if (switched || state.revision !== s.revision || JSON.stringify(state.shared) !== JSON.stringify(s.shared))
    renderCollaboration(s);
  if (switched || state.revision !== s.revision) renderSleep(s);
  if (switched || state.image_version !== s.image_version) renderImage(s, switched);
  state = s;
  metaHub.render(s, switched);
  $('welcome').hidden = turns.length > 0;
  s.turns.forEach((t,i) => renderTurn(t,s.start+i));
  if (follow) box.scrollTop = box.scrollHeight;
  $('status').textContent = s.stopping ? 'Stopping' : s.busy ? 'Generating' : s.waiting ? 'Waiting for reply' : 'Ready';
  $('input').placeholder = s.id === 'meta' ? 'Message MetaPavlusha…' : s.waiting ? 'Reply to continue the task…' : 'Message Pavlusha…';
  $('mode').querySelector('[value=none]').disabled = !!s.interactive;
  $('status').classList.toggle('ready', !s.busy);
  $('model').textContent = s.model;
  $('active-loop').textContent = s.loop === 'task' ? 'Task' : 'Chat';
  $('backend').textContent = s.backend === 'ninfer' ? 'NInfer' : 'Chat Completions';
  $('count').textContent = turns.filter(t => t.status==='complete' || t.status==='waiting').length;
  $('mode').value = s.mode;
  $('description').textContent = s.id === 'meta' ? (s.sleep ? 'System chat · Background maintenance enabled.' : 'System chat · Can read conversations and change memory. Runs only on request.') : s.can_switch_mode ? descriptions[s.mode] :
    'This server needs a restart to support switching modes without clearing the chat.';
  const last = s.keeps_history && turns.at(-1)?.epoch !== s.epoch ? {} : turns.at(-1) || {};
  for (const key of ['prompt_tokens','completion_tokens','reasoning_tokens']) $(key).textContent = number(last[key]);
  $('seconds').textContent = last.seconds == null ? '—' : last.seconds+' s';
  const budget = s.budget;
  const status = $('budget-status');
  status.hidden = !budget || !(budget.token_limit || budget.turn_limit || budget.token_threshold || budget.turn_threshold);
  if (!status.hidden) {
    const usage = !budget.turns ? 'No request yet' : budget.tokens == null ? 'Token count unavailable' : number(budget.tokens) + ' tokens';
    const note = budget.blocked ? (s.sleep ? ' · Maintenance required' : ' · Reset context to continue') :
      (s.sleep ? s.sleep.due : budget.due) ? ' · Maintenance due' : '';
    status.textContent = number(budget.turns) + (budget.turns === 1 ? ' turn · ' : ' turns · ') + usage + note;
  }
  const n = last.prompt_tokens;
  $('window').textContent = (n == null ? '—' : number(n)) + ' / ' + number(s.capacity) + ' tokens';
  const percent = s.capacity && n != null ? n*100/s.capacity : null;
  $('percent').textContent = percent == null ? '' : percent.toFixed(2)+'%';
  document.querySelector('progress').value = percent || 0;
  controls();
}

async function poll() {
  polling?.abort();
  polling = new AbortController();
  const {signal} = polling;
  while (!signal.aborted) {
    try {
      const current = await api('state', {
        id:state?.id ?? sessionStorage.getItem('conversation'), revision:state?.revision ?? -1,
        after:state?.version ?? -1, known:turns.length, epoch:state?.epoch ?? -1
      }, signal);
      if (signal.aborted) return;
      render(current);
      await wait(65);
    } catch (e) {
      if (signal.aborted) return;
      $('status').textContent = 'Disconnected';
      $('status').classList.remove('ready');
      $('error').textContent = e.message;
      await wait(2000);
    }
  }
}

async function command(name, data) {
  if (pending) return;
  pending = true;
  controls();
  $('error').textContent = '';
  try {
    const id = state.id;
    if (name === 'select' || name === 'create') {
      const target = name === 'create' ? await api('create', data) : data;
      const next = await api('state', {id:target.id});
      render(next);
      poll();
      if (small.matches) panel(false);
      return true;
    }
    await api(name, {id, ...data});
    if (name==='chat' && state.id === id) {
      // The user may already be editing the next draft when the server replies.
      if ($('input').value === data.text) {
        $('input').value = '';
        resize();
      }
      $('scroll').scrollTop = $('scroll').scrollHeight;
      $('input').focus();
    }
  } catch (e) {
    $('error').textContent = e.message;
  } finally {
    if (name === 'mode' && $('error').textContent) $('mode').value = state.mode;
    pending = false;
    controls();
  }
}

function panel(open) {
  $('inspector').hidden = !open;
  $('toggle').setAttribute('aria-expanded', String(open));
}
panel(!small.matches);
small.onchange = () => panel(!small.matches);
$('toggle').onclick = () => panel($('inspector').hidden);
$('close').onclick = () => panel(false);
function resize() {
  $('input').style.height='auto';
  $('input').style.height=$('input').scrollHeight+'px';
  controls();
}
$('input').oninput = resize;
$('input').onkeydown = event => {
  if (event.key === 'Enter' && !event.shiftKey && !event.isComposing) {
    event.preventDefault();
    if (!$('send').disabled && !state?.busy) document.querySelector('form').requestSubmit();
  }
};
document.querySelector('form').onsubmit = event => {
  event.preventDefault();
  if (!state?.busy && $('input').value.trim()) command('chat', {text:$('input').value});
};
$('both').onclick = () => command('chat', {text:$('input').value, both:true});
$('partner').onclick = () => command('select', {id:state.peer});
$('stop').onclick = () => command('stop');
$('create').onclick = () => command('create');
let action;
function confirmAction(name, label, question) {
  action = name;
  $('heading').textContent = label + '?';
  $('question').textContent = question;
  $('accept').textContent = name === 'rename' ? 'Save' : label;
  $('accept').classList.toggle('danger', name === 'delete');
  $('name').hidden = name !== 'rename';
  $('name').value = $('title').textContent;
  $('confirm').showModal();
  if (name === 'rename') $('name').select();
}
$('sleep-now').onclick = () => command('sleep_now');
$('sleep-toggle').onclick = () => command(state.sleep.paused ? 'sleep_resume' : 'sleep_pause');
$('new').onclick = () => confirmAction('reset', 'Reset context',
  (state.id === 'meta' ? 'This system chat will move to the chat archive. Other conversations will stay open.' :
  'Earlier messages will stay visible but leave the model context across all tabs.') +
  (state.project ? ' The project plan and latest review will remain.' : '') +
  (state.peer ? ' Shared messages, the plan and votes will remain.' : ''));
$('rename').onclick = () => confirmAction('rename', 'Rename conversation', 'Conversation title');
$('delete').onclick = () => confirmAction('delete', 'Delete conversation',
  'Delete “' + $('title').textContent + '” and its saved history? This cannot be undone.' +
  (state.peer ? ' The shared journal will be deleted. Your partner will continue independently.' : ''));
$('mode').onchange = () => command('mode', {mode:$('mode').value});
$('cancel').onclick = () => $('confirm').close();
$('name').onkeydown = event => {
  if (event.key === 'Enter' && !event.isComposing) {
    event.preventDefault();
    $('accept').click();
  }
};
$('accept').onclick = () => {
  const title = $('name').value.trim();
  if (action === 'rename' && !title) return;
  $('confirm').close();
  command(action, action === 'rename' ? {title} : {});
};
$('inspect').onclick = async () => {
  try {
    const {epoch, id} = state;
    const messages = await api('context', {id});
    if (state.id !== id || state.epoch !== epoch) return;
    $('prompt').querySelector('pre').textContent = JSON.stringify(messages, null, 2);
    $('prompt').showModal();
  } catch (e) { $('error').textContent = e.message; }
};
$('prompt').querySelector('button').onclick = () => $('prompt').close();
document.querySelectorAll('#prompts button').forEach((button,i) => {
  button.onclick = () => {
    $('input').value = state.id === 'meta' ?
      ['Summarize the global memory without changing it.', 'Search global notes and the archive for ', 'Show the latest published global core.'][i] :
      ['Help me brainstorm ideas for ', 'Explain in simple terms how ', 'Help me write '][i];
    resize();
    $('input').focus();
  };
});
const metaForm = $('meta-form');
for (const mode of ['chat', 'sleep']) {
  $(mode+'-generation').innerHTML = `
    <label>Reasoning<select name="${mode}.effort">
      <option value="default">Server default</option><option value="none">Off</option>
      <option value="low">Low</option><option value="medium">Medium</option><option value="high">High</option>
    </select></label>
    <label>Max output tokens<input name="${mode}.max_tokens" type="number" required min="1" max="1048576"></label>
    <label>Timeout (seconds)<input name="${mode}.timeout" type="number" required min="1" max="3600"></label>`;
}
$('configure-meta').onclick = () => {
  $('meta-tools').replaceChildren();
  for (const [name, enabled] of Object.entries(state.meta_settings.tools)) {
    const label = document.createElement('label');
    const input = document.createElement('input');
    input.type = 'checkbox';
    input.name = 'tools.' + name;
    input.checked = enabled;
    label.append(input, ' ' + name);
    if (state.meta_blocked.includes(name)) label.append(' (blocked by Security)');
    $('meta-tools').append(label);
  }
  for (const [section, fields] of Object.entries(state.meta_settings)) {
    if (section === 'tools') continue;
    for (const [name, value] of Object.entries(fields)) {
      metaForm.elements.namedItem(section+'.'+name).value = value;
    }
  }
  $('sleep-disabled').hidden = !!state.sleep;
  $('meta-error').textContent = '';
  $('meta-config').showModal();
};
$('meta-close').onclick = () => $('meta-config').close();
metaForm.onsubmit = async event => {
  event.preventDefault();
  const settings = {chat:{}, sleep:{}, budget:{}, tools:{}};
  for (const input of $('meta-tools').querySelectorAll('input')) {
    settings.tools[input.name.slice(6)] = input.checked;
  }
  for (const [key, value] of new FormData(metaForm)) {
    const [section, name] = key.split('.');
    if (section === 'tools') continue;
    settings[section][name] = name === 'effort' ? value : Number(value);
  }
  $('meta-save').disabled = true;
  try {
    await api('meta-settings', {id:'meta', settings});
    $('meta-config').close();
  } catch (e) { $('meta-error').textContent = e.message; }
  finally { $('meta-save').disabled = false; }
};
controls();
poll();

{
  const dialog = $('security');
  const form = $('security-form');
  const save = $('security-save');
  const fields = [...form.querySelectorAll('input[name]')];
  let previous, saving = false, gpuAvailable = false;
  const panels = ['ordinary', 'meta'].map(agent => {
    const meta = agent === 'meta';
    const panel = $('resource-template').content.firstElementChild.cloneNode(true);
    const prefix = meta ? 'meta-' : '';
    panel.id = prefix + 'sandbox-panel';
    for (const node of panel.querySelectorAll('[id]')) node.id = prefix + node.id;
    for (const label of panel.querySelectorAll('[for]')) label.htmlFor = prefix + label.htmlFor;
    $(agent + '-resources').append(panel);
    const get = name => $(prefix + 'sandbox-' + name);
    const key = meta ? 'meta_sandbox' : 'sandbox';
    const network = meta ? 'meta_network' : 'network';
    const lines = id => get(id).value.split('\n').map(s => s.trim()).filter(Boolean);
    function load(data) {
      const policy = data.settings[key];
      get('controls').hidden = !policy;
      get('network').checked = policy ? policy.shell_network : data.settings[network];
      get('project').textContent = policy ? 'Workspace · ' + data.workspace :
        'Web GET is available without a workspace. Start with --workdir DIR for folders and programs.';
      if (!policy) return;
      get('mode').value = policy.mode;
      get('ro').value = policy.read_only.join('\n');
      get('rw').value = policy.read_write.join('\n');
      get('programs').checked = policy.programs;
      get('gpu').checked = gpuAvailable && policy.gpu;
      get('gpu-info').textContent = gpuAvailable ? 'Use the GPU selected at launch.' :
        'Select a GPU at launch with --gpu-uuid.';
      get('devices').replaceChildren();
      for (const device of new Set([...data.devices, ...policy.devices])) {
        const label = document.createElement('label');
        const input = document.createElement('input');
        input.type = 'checkbox';
        input.setAttribute('role','switch');
        input.value = device;
        input.checked = policy.devices.includes(device);
        label.append(device + (data.devices.includes(device) ? '' : ' (unavailable)'), input);
        get('devices').append(label);
      }
    }
    function read(settings) {
      if (!previous?.[key]) {
        settings[network] = get('network').checked;
        return;
      }
      settings[key] = {mode:get('mode').value, read_only:lines('ro'), read_write:lines('rw'),
        shell_network:get('network').checked, gpu:gpuAvailable ? get('gpu').checked : previous[key].gpu,
        programs:get('programs').checked,
        devices:[...get('devices').querySelectorAll('input:checked')].map(node => node.value)};
    }
    function refresh() {
      get('folders').hidden = get('mode').value !== 'selected';
      get('android').hidden = meta || get('mode').value === 'all';
      for (const control of panel.querySelectorAll('select,textarea,input')) {
        control.disabled = saving || (control === get('gpu') && !gpuAvailable) ||
          (control.checked === false && control.closest('.device-list') && !availableDevices.includes(control.value));
      }
    }
    return {read, load, refresh};
  });
  let availableDevices = [];
  function readSecurity() {
    const settings = Object.fromEntries(fields.map(field => [field.name, field.checked]));
    for (const panel of panels) panel.read(settings);
    return settings;
  }
  function refreshSecurity() {
    const current = readSecurity();
    save.disabled = saving || !previous || Object.keys(current).every(key =>
      JSON.stringify(current[key]) === JSON.stringify(previous[key]));
    for (const panel of panels) panel.refresh();
    for (const field of fields) field.disabled = saving;
    $('security-close').disabled = $('security-cancel').disabled = saving;
  }
  $('open-security').onclick = async () => {
    previous = null;
    $('security-groups').hidden = true;
    $('security-error').textContent = '';
    $('security-scope').textContent = 'Loading settings…';
    refreshSecurity();
    dialog.showModal();
    $('open-security').disabled = true;
    try {
      const data = await api('security');
      previous = data.settings;
      gpuAvailable = data.gpu;
      availableDevices = data.devices;
      for (const panel of panels) panel.load(data);
      $('security-isolation').textContent = data.isolated ?
        'Bubblewrap · Approved tools run separately. Sleep has no access to these resources.' :
        'In-process agent · Bubblewrap isolation is off for this server.';
      for (const field of fields) field.checked = previous[field.name];
      $('security-scope').textContent = data.persistent ?
        'Applies to current and future chats in this storage directory.' :
        'Applies to all chats until this server stops.';
      $('security-meta-status').textContent = data.meta ?
        'Notes and activity remain readable.' + (data.sleep ? ' Sleep can still process history and update private memory.' : '') :
        'System chat is off. These limits apply when it is enabled.';
      $('security-groups').hidden = false;
      refreshSecurity();
    } catch (error) {
      $('security-scope').textContent = '';
      $('security-error').textContent = error.message;
    } finally {
      $('open-security').disabled = false;
    }
  };
  form.oninput = form.onchange = refreshSecurity;
  dialog.oncancel = event => { if (saving) event.preventDefault(); };
  $('security-close').onclick = $('security-cancel').onclick = () => dialog.close();
  form.onsubmit = async event => {
    event.preventDefault();
    if (save.disabled) return;
    const settings = readSecurity();
    saving = true;
    refreshSecurity();
    try {
      await api('security-save', {settings, previous});
      dialog.close();
    } catch (error) {
      $('security-error').textContent = error.message;
    } finally {
      saving = false;
      refreshSecurity();
    }
  };
}
