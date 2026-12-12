'use strict';
const $ = id => document.getElementById(id);
const token = document.querySelector('meta[name=token]').content;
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
  $('create').disabled = $('rename').disabled = !state || pending;
  $('delete').disabled = !state || pending || state.busy;
  $('send').hidden = !!state?.busy;
  $('send').disabled = !state || pending || !$('input').value.trim();
  $('stop').hidden = !state?.busy;
  $('stop').disabled = pending || !!state?.stopping;
  $('new').disabled = !state || pending || state.busy;
  $('mode').disabled = $('new').disabled || !state?.can_switch_mode;
  $('inspect').disabled = !state?.message_count;
}

function renderTurn(t, i) {
  let card = $('turns').children[i];
  if (!card) {
    card = document.createElement('article');
    card.innerHTML = '<div class="user"></div><div class="author"><svg><use href="#star"/></svg>Pavlusha</div>' +
      '<details><summary></summary><div class="thought"></div></details><div class="answer" dir="auto"></div><div class="note"></div>';
    $('turns').append(card);
  }
  card.classList.toggle('boundary', !!state.keeps_history && t.epoch !== (turns[i+1]?.epoch ?? state.epoch));
  const get = selector => card.querySelector(selector);
  get('.user').textContent = t.user;
  get('details').hidden = !t.reasoning;
  get('summary').textContent = t.status === 'generating' && !t.answer ? 'Thinking…' : 'Reasoning';
  get('.thought').textContent = t.reasoning;
  get('.answer').textContent = t.answer;
  get('.note').classList.toggle('failed', t.status === 'error');
  get('.note').textContent = t.error || (t.status === 'stopped' ? 'Stopped · Excluded from context' :
    (t.status === 'generating' && !t.answer && !t.reasoning ? 'Generating…' : ''));
}

function library(s) {
  const active = s.conversations.find(item => item.id === s.id);
  $('title').textContent = active.title;
  document.title = active.title + ' · PavDesk';
  $('list').replaceChildren(...s.conversations.map(item => {
    const button = document.createElement('button');
    button.title = button.textContent = item.title;
    button.classList.toggle('busy', item.busy);
    button.setAttribute('aria-current', String(item.id === s.id));
    button.onclick = () => {
      if (item.id !== state.id) command('select', {id:item.id});
      if (small.matches) panel(false);
    };
    return button;
  }));
  $('list').querySelector('[aria-current=true]').scrollIntoView({block:'nearest'});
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
  state = s;
  $('welcome').hidden = turns.length > 0;
  s.turns.forEach((t,i) => renderTurn(t,s.start+i));
  if (follow) box.scrollTop = box.scrollHeight;
  $('status').textContent = s.stopping ? 'Stopping' : s.busy ? 'Generating' : 'Ready';
  $('status').classList.toggle('ready', !s.busy);
  $('model').textContent = s.model;
  $('backend').textContent = s.backend === 'ninfer' ? 'NInfer' : 'Chat Completions';
  $('count').textContent = turns.filter(t => t.status==='complete').length;
  $('mode').value = s.mode;
  $('description').textContent = s.can_switch_mode ? descriptions[s.mode] :
    'This server needs a restart to support switching modes without clearing the chat.';
  const last = s.keeps_history && turns.at(-1)?.epoch !== s.epoch ? {} : turns.at(-1) || {};
  for (const key of ['prompt_tokens','completion_tokens','reasoning_tokens']) $(key).textContent = number(last[key]);
  $('seconds').textContent = last.seconds == null ? '—' : last.seconds+' s';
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
      const target = name === 'create' ? await api('create') : data;
      const next = await api('state', {id:target.id});
      render(next);
      poll();
      if (small.matches) panel(false);
      return;
    }
    await api(name, {id, ...data});
    if (name==='chat' && state.id === id) {
      $('input').value = '';
      resize();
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
$('new').onclick = () => confirmAction('reset', 'Reset context',
  'Earlier messages will stay visible. The model will start fresh in this conversation across all tabs.');
$('rename').onclick = () => confirmAction('rename', 'Rename conversation', 'Conversation title');
$('delete').onclick = () => confirmAction('delete', 'Delete conversation',
  'Delete “' + $('title').textContent + '” and its saved history? This cannot be undone.');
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
    $('input').value = ['Help me brainstorm ideas for ', 'Explain in simple terms how ', 'Help me write '][i];
    resize();
    $('input').focus();
  };
});
controls();
poll();
