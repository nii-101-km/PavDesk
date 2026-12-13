'use strict';
// The system views never append messages or alter the selected conversation.
const metaHub = (() => {
  const el = id => document.getElementById(id);
  const reader = el('meta-reader'), items = el('meta-items'), pages = el('meta-pages');
  const scope = el('meta-scope'), query = el('meta-query');
  let view = 'chat', request = 0, cursor = null, previous = [], path = [], offset = 0, search = '';
  let timer, lastRevision, lastEpoch, lastOperation;
  const labels = {archive:'Chat archive', log:'Activity', memory:'Memory'};
  const names = {sleep:'Memory maintenance', sleep_error:'Maintenance failed', chat_error:'Chat error',
    context_reset:'Context reset', context_commit:'Published core', context_prepare:'Prepared core',
    context_validate:'Checked core', context_read:'Read core', memory_create:'Created note',
    memory_update:'Edited note', memory_move:'Moved note', memory_archive:'Archived note',
    memory_restore:'Restored note', memory_revert:'Reverted note', memory_delete:'Deleted note',
    memory_link:'Updated links', history_list:'Listed conversations', history_read:'Read history',
    history_search:'Searched history', memory_search:'Searched memory', memory_read:'Read note',
    memory_list:'Listed notes'};
  function node(tag, text, parent) {
    const n = document.createElement(tag);
    n.textContent = text;
    parent.append(n);
    return n;
  }
  function button(parent, text, click) {
    const b = node('button', text, parent);
    b.onclick = click;
    return b;
  }
  function details(parent, title, body) {
    const box = node('details', '', parent);
    node('summary', title, box);
    node('p', body, box);
    return box;
  }
  function activity(row) {
    const d = row.details;
    const label = d.error && !row.kind.endsWith('_error') ? 'Failed · '+row.kind :
      names[row.kind] || row.kind.replaceAll('_',' ');
    const box = node('details', '', items);
    const heading = node('summary', label+' · '+row.title, box);
    if (d.error) heading.className = 'failed';
    node('small', new Date(row.time).toLocaleString(), heading);
    if (d.summary || d.error) node('p', d.summary || d.error, box);
    if (row.kind === 'sleep') {
      node('p', 'Steps '+(d.after+1)+'–'+(d.through+(d.partial ? 1 : 0))+
        (d.partial ? ' · partial' : '')+' · Core v'+d.version, box);
      if (d.note) node('p','Added note · '+d.note,box);
    } else {
      for (const field of ['title','id','version','published','epoch','valid','changed','matches']) {
        if (d[field] != null) node('p',field+' · '+d[field],box);
      }
    }
    const stats = [d.effort === 'none' ? 'Off' : d.effort, d.seconds != null && d.seconds+' s',
      ...['prompt','completion','reasoning'].map(k => d[k+'_tokens'] != null && number(d[k+'_tokens'])+' '+k+' tokens')];
    node('small',stats.filter(Boolean).join(' · '),box);
  }
  function archived(t, index) {
    const box = details(items, 'Chat '+(t.epoch+1)+' · '+t.user, t.answer || t.error || t.status);
    box.open = index === 0;
    if (t.operations?.length) details(box,'Operations',JSON.stringify(t.operations,null,2));
    if (t.reasoning) details(box,'Reasoning',t.reasoning);
  }
  function browse(data) {
    const trail = el('meta-path');
    button(trail,'All notes',()=>navigate([]));
    path.forEach((entry,i)=>button(trail,'› '+entry.title,()=>navigate(path.slice(0,i+1))));
    if (search) node('small','Results for “'+search+'”',trail);
    if (data.entry) {
      node('h3',data.entry.title,items);
      node('p',data.entry.content || 'Section',items);
      node('small','Version '+data.entry.version+(data.entry.sources.length ? ' · '+data.entry.sources.join(', ') : ''),items);
    } else if (!search) {
      details(items,'Published core · v'+data.core.version,data.core.content || 'No published core yet.');
    }
    for (const row of data.items) {
      const b = button(items, (row.archived ? 'Archived · ' : '')+row.title,()=>navigate([...path,row]));
      node('small','v'+row.version+'  ›',b);
    }
    if (!data.items.length && !data.entry) node('p',search ? 'No matching notes.' : 'No notes yet.',items);
    if (offset) button(pages,'Previous',()=>{offset-=data.size; load();});
    if (data.more) button(pages,'Next',()=>{offset+=data.size; load();});
  }
  function navigate(entries, term='') {
    path = entries;
    offset = 0;
    query.value = search = term;
    load();
  }
  async function load() {
    const ticket = ++request;
    const body = {id:'meta',view,before:cursor};
    if (view === 'memory') Object.assign(body,{scope:scope.value,query:search,parent:path.at(-1)?.id,offset});
    el('meta-path').replaceChildren();
    pages.replaceChildren();
    items.textContent = 'Loading…';
    try {
      const data = await api('meta-view',body);
      if (ticket !== request) return;
      items.replaceChildren();
      if (view === 'memory') browse(data);
      else {
        data.items.forEach(view === 'archive' ? archived : activity);
        if (!data.items.length) node('p',view === 'archive' ? 'No archived messages.' : 'No recorded activity yet.',items);
        if (previous.length) button(pages,'Newer',()=>{cursor=previous.pop();load();});
        if (data.before) button(pages,'Older',()=>{previous.push(cursor);cursor=data.before;load();});
      }
      reader.scrollTop = 0;
    } catch (e) {
      if (ticket === request) items.textContent = e.message;
    }
  }
  function open(next) {
    view = next;
    request++;
    const chat = view === 'chat';
    reader.hidden = chat;
    el('scroll').hidden = document.querySelector('#chat .bottom').hidden = !chat;
    el('meta-filter').hidden = view !== 'memory';
    el('meta-page-title').textContent = labels[view] || '';
    for (const b of document.querySelectorAll('#meta-hub nav button'))
      b.setAttribute('aria-pressed',String(b.dataset.view === view));
    cursor = null;
    previous = [];
    items.replaceChildren();
    if (view === 'memory') navigate([]);
    else if (!chat) load();
    else if (state?.id === 'meta') el('scroll').scrollTop = el('scroll').scrollHeight;
  }
  for (const b of document.querySelectorAll('#meta-hub nav button')) b.onclick = ()=>open(b.dataset.view);
  el('meta-refresh').onclick = ()=>view === 'memory' ? load() : open(view);
  el('meta-past').onclick = ()=>open('archive');
  scope.onchange = ()=>navigate([]);
  el('meta-search').onclick = ()=>navigate([], query.value.trim());
  query.onkeydown = event => { if (event.key === 'Enter' && !event.isComposing) el('meta-search').click(); };
  function render(s, switched) {
    const meta = s.id === 'meta';
    el('meta-hub').hidden = !meta;
    if (switched) {
      clearInterval(timer);
      open('chat');
      scope.replaceChildren();
      query.value = '';
    }
    if (!meta) return;
    const job = s.sleep, turn = turns.at(-1);
    const operation = turn?.operations?.length;
    el('meta-past').hidden = !s.epoch;
    if (switched || s.revision !== lastRevision) {
      const selected = scope.value;
      scope.replaceChildren(new Option('Global memory','global'),new Option('MetaPavlusha','meta'),
        ...s.conversations.filter(c=>c.id!=='meta').map(c=>new Option(c.title,'chat:'+c.id)));
      if (selected) scope.value = selected;
      if (!scope.value) {
        scope.value = 'global';
        if (view === 'memory') navigate([]);
      }
    }
    if (switched || lastRevision !== s.revision || lastOperation !== operation || lastEpoch !== s.epoch) {
      clearInterval(timer);
      const now = el('meta-now');
      const action = turn?.operations?.at(-1)?.action.action;
      now.textContent = s.log_unavailable ? 'Activity log unavailable' :
        job?.active ? (job.cancelling ? 'Stopping maintenance · ' : 'Reviewing memory · ')+job.active :
        s.busy ? (s.stopping ? 'Stopping…' : action ? 'Working · Last action: '+action.replaceAll('_',' ') : 'Working on your request…') :
        job?.failures ? 'Maintenance needs attention · '+job.failures : job?.paused ? 'Background work paused' :
        s.epoch && !turn ? 'New context · Previous messages archived' : 'Ready for your next request';
      el('meta-time').textContent = '';
      if (job?.active) {
        const start = Date.now()-job.elapsed*1000;
        const tick = ()=>{el('meta-time').textContent = Math.floor((Date.now()-start)/1000)+' s';};
        tick();
        timer = setInterval(tick,1000);
      }
      if (view === 'log' && !cursor && !items.querySelector('details[open]')) load();
    }
    lastRevision=s.revision;
    lastOperation=operation;
    lastEpoch=s.epoch;
  }
  return {render};
})();
