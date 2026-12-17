/* Durable workflow navigation. Molecular rendering remains owned by Studio's ACK bridge. */
import {installGenerationExplanation, generationModeText} from './generation-explanation.js';

export async function installWorkspace({frame, trigger, url}) {
  const panel = document.getElementById('workspace-panel');
  if (!panel) return {start: async () => {}};
  const apiRoot = new URL('api/workspaces', url).href;
  const key = 'rfd4.workspace';
  const selectionCheckpointKey = 'rfd4.pending-selection';
  const selectionCheckpoints=new Map();
  const checkpointId=(workspaceId,nodeId)=>JSON.stringify([workspaceId,nodeId]);
  try {const pending=JSON.parse(sessionStorage.getItem(selectionCheckpointKey)||'null');
    if(pending?.selection)selectionCheckpoints.set(checkpointId(pending.workspace_id,pending.node_id),pending);
  }catch{}
  const navigationClient=crypto.randomUUID();let saveSequence=0,selectionSequence=0;
  let workspace = null, history = [], legacy = [], navigation = 0, syncRevision = '', activeRun = null;
  let restoring = null, stopped = false, timer = null, busy = false;
  let observedGenerate = null, observedStatus = null;
  let documentSync = null, optionsCopy = null;
  frame.studioWorkspaceOptionsContext = null;
  const pendingStates = new Set(['pending','queued','running','uncertain','recovering']);
  const generationContext = document.getElementById('generation-context');
  const explanation = installGenerationExplanation();
  const optionsFeedback = document.createElement('p');
  optionsFeedback.id = 'workspace-options-feedback';
  optionsFeedback.className = 'workspace-message';
  optionsFeedback.setAttribute('role', 'status');
  generationContext?.after(optionsFeedback);
  function optionsMessage(text, error=false) {
    optionsFeedback.textContent=text;
    optionsFeedback.classList.toggle('workspace-error',error);
  }
  const prepare = document.createElement('button');
  prepare.id = 'prepare-design'; prepare.type = 'button';
  prepare.textContent = 'Use as design input';
  prepare.title = 'Create an editable child of this preserved structure, including its conditions. Review it, then Generate design.';
  prepare.hidden = true;
  prepare.addEventListener('click', () => {
    const state = actionState();
    if (state.kind === 'preserved') openNode(workspace.id, state.node.id, true).catch(showError);
  });
  const header = document.createElement('div'); header.className = 'workspace-header';
  const label = document.createElement('label'); label.textContent = 'Design history'; label.className = 'workspace-label';
  const chooser = document.createElement('select'); chooser.id = 'workspace-history'; chooser.setAttribute('aria-label','History workspaces');
  chooser.disabled=true;
  chooser.title = 'Restore a saved workspace, its design tree, applied edits and generation settings.';
  label.append(chooser); header.append(label);
  const button = (text, id, title, fn, parent=header) => {
    const el = document.createElement('button'); el.type='button'; el.id=id; el.textContent=text; el.title=title;
    if(parent===header)el.disabled=true;
    el.addEventListener('click', () => Promise.resolve(fn()).catch(showError)); parent.append(el); return el;
  };
  button('New','workspace-new','Start a separate input and design history.', async () => {
    if(optionsCopy){optionsMessage('Wait for the settings acknowledgement before opening another input.',true);return;}
    saveSelection().catch(showError);
    navigation++; workspace=null; restoring=null; syncRevision=''; activeRun=null;
    localStorage.removeItem(key); const here=new URL(location.href); here.searchParams.delete('workspace'); historyReplace(here);
    const fresh=new URL(url); fresh.searchParams.delete('session'); fresh.searchParams.set('example','enzyme_design');
    frame.studioWorkspace=null; frame.studioWorkspaceReadOnly=false; frame.studioWorkspacePending=false;
    frame.studioWorkspaceOpening=false; frame.dataset.navigating='false';
    frame.dataset.ready='false'; frame.studioRequestedSession=null; frame.studioDocument=null;frame.studioApplied=null;frame.studioServerAck=null;
    frame.src=fresh.href; message('Opening a new input…'); render();
  });
  button('Rename','workspace-rename','Give this workspace a recognizable name.', async () => {
    if (!workspace) return; const name=window.prompt('Workspace name', workspace.name);
    if (name?.trim()) {
      const id=workspace.id, serial=navigation;
      const renamed=await api('/'+id,{method:'PATCH',body:{name:name.trim()}});
      if(workspace?.id===id&&serial===navigation)workspace=renamed;
      await refreshHistory();render();
    }
  });
  button('Refresh','workspace-refresh','Check saved workspaces and original task states without submitting a model request.',async()=>{await refreshHistory();await refresh();});
  const body=document.createElement('div'); body.className='workspace-body';
  const tree=document.createElement('div'); tree.id='workspace-tree'; tree.className='workspace-tree'; tree.setAttribute('role','tree'); tree.setAttribute('aria-label','Input and design lineage');
  const detail=document.createElement('div'); detail.id='workspace-context'; detail.className='workspace-context';
  const runDetail=document.createElement('div');runDetail.id='workspace-run-context';runDetail.className='workspace-context workspace-run-context';
  body.append(tree,runDetail);
  (document.getElementById('design-context') || body).append(detail);
  const feedback=document.createElement('p'); feedback.id='workspace-message'; feedback.className='workspace-message'; feedback.setAttribute('role','status');
  panel.append(header,body,feedback);
  function message(text,error=false){feedback.textContent=text;feedback.classList.toggle('workspace-error',error);}
  function showError(error){message(error?.message || String(error),true);}
  async function api(path='', options={}) {
    const response=await fetch(apiRoot+path,{credentials:'same-origin',cache:'no-store',...options,
      headers:{'Content-Type':'application/json',...options.headers},...(options.body?{body:JSON.stringify(options.body)}:{})});
    const data=await response.json(); if(!response.ok) throw new Error(typeof data.detail==='string'?data.detail:'Could not save or restore this workspace.'); return data;
  }
  function historyReplace(here){window.history.replaceState(null,'',here);}
  function remember(){if(!workspace)return;localStorage.setItem(key,workspace.id);const here=new URL(location.href);here.searchParams.set('workspace',workspace.id);historyReplace(here);}
  function renderChooser(){
    const current=workspace?.id || ''; chooser.replaceChildren();
    const empty=document.createElement('option');empty.value='';empty.textContent='Choose saved workspace';chooser.append(empty);
    for(const item of history){const option=document.createElement('option');option.value=item.id;option.textContent=item.name;chooser.append(option);}
    if(current && !history.some(item=>item.id===current)){const option=document.createElement('option');option.value=current;option.textContent=workspace.name;chooser.append(option);}
    if(legacy.length){const group=document.createElement('optgroup');group.label='Surviving older sessions (lineage unknown)';
      for(const item of legacy){const option=document.createElement('option');option.value='legacy:'+item.session_id;option.textContent=item.name || item.session_id.slice(0,8);group.append(option);}chooser.append(group);}
    chooser.value=current;
  }
  async function refreshHistory(){const response=await api();history=Array.isArray(response)?response:response.workspaces||[];legacy=response.legacy_sessions||[];renderChooser();}
  function currentNode(){
    const document=frame.studioDocument;
    const accepted=workspace?.nodes.find(node=>node.session_id===document?.session_id);
    return accepted ? {...accepted,revision:document.revision} :
      (frame.dataset.ready!=='true' ? workspace?.nodes.find(node=>node.id===workspace.selected_node_id) : null);
  }
  function readOnly(node){return ['output','snapshot','input_snapshot'].includes(node?.kind);}
  function nodeRuns(node){return workspace?.runs.filter(run=>run.parent_id===node?.id && pendingStates.has(run.status)&&workspace.nodes.find(n=>n.id===run.input_node_id)?.revision===node?.revision)||[];}
  function actionState(){
    const node=currentNode();
    if(frame.studioWorkspaceOpening||frame.dataset.navigating==='true'||frame.dataset.ready!=='true')
      return {kind:'opening',node,message:'Opening structure…'};
    if(!node)return {kind:'tracking',node,message:'Saving this input to the design tree…'};
    if(optionsCopy)return {kind:'settings',node,message:'Copying Run settings. Generation is paused until all settings are acknowledged.'};
    if(readOnly(node))return {kind:'preserved',node,message:'Create a child input to edit conditions and generate from this structure.'};
    const pending=nodeRuns(node);
    if(pending.length)return {kind:'pending',node,message:pending.some(run=>run.status==='uncertain')?
      'Original task outcome is uncertain. Recover that task in the tree before generating again.':
      'This input has an active task. Its results remain attached to the original Run.'};
    return {kind:'editable',node,message:''};
  }
  function generationBlocked(){return actionState().kind!=='editable';}
  function currentGenerationOptions(){
    const saved=workspace?.options || {};
    const selected=id=>document.querySelector(`#${id} input:checked`)?.value;
    const numeric=(id,fallback)=>{
      const input=document.querySelector(`#${id} input[type=number],#${id} input[type=range]`);
      return input ? input.value===''?null:Number(input.value) : fallback;
    };
    return {...saved,
      samples:numeric('generation-samples',saved.samples),
      thinking:selected('generation-thinking') ?? saved.thinking,
      backend:selected('generation-backend') ?? saved.backend,
      partial_diffusion:document.querySelector('#generation-partial input')?.checked ?? saved.partial_diffusion,
      partial_diffusion_percent:numeric('partial-diffusion-percent',saved.partial_diffusion_percent),
    };
  }
  function generationSummary(){
    if(!generationContext)return;
    finishOptionsCopy();
    // Gradio mounts these controls after the workspace bridge and may replace
    // them during updates. Attach actions to the current mounted control.
    if(!prepare.isConnected)document.getElementById('generate-design')?.before(prepare);
    const state=actionState(),node=state.node;
    const options=currentGenerationOptions();
    const submittedRun=workspace?.runs.find(run=>run.input_node_id===node?.id);
    explanation.update({
      data:frame.contentWindow?.studioGenerationExplanationData?.get?.(),
      document:frame.studioDocument,options,kind:state.kind,node,
      run:readOnly(node)?submittedRun:null,
    });
    if(state.kind!=='editable'){
      generationContext.textContent=state.message;
      generationContext.title=state.message;
    }
    else {
      const {samples:count,thinking,backend,partial_diffusion:refine}=options;
      generationContext.textContent=[count ? `${count} design${String(count)==='1'?'':'s'}` : null,
        typeof refine==='boolean'?(refine ? 'refine input coordinates' : 'design from conditions'):'loading mode',
        thinking ? `${thinking} thinking` : null, backend ? `on ${backend}` : null].filter(Boolean).join(' · ');
      generationContext.title=generationModeText(options);
    }
    const useSettings=document.getElementById('workspace-run-settings');
    if(useSettings)useSettings.disabled=!!generationBlocked();
    const continuation=document.getElementById('workspace-continue');
    if(continuation)continuation.disabled=frame.dataset.ready!=='true'||frame.dataset.navigating==='true'||!!frame.studioWorkspaceOpening||!!optionsCopy;
    frame.dataset.workflowState=state.kind;
    prepare.hidden=state.kind!=='preserved';prepare.disabled=state.kind!=='preserved'||!!optionsCopy;
    document.getElementById('generation-actions')?.classList.toggle('preserved-input',state.kind==='preserved');
    document.getElementById('generation-actions')?.classList.toggle('unavailable-input',['opening','tracking','preserved'].includes(state.kind));
    const status=document.getElementById('generation-status');
    if(status&&status!==observedStatus){
      statusChanges.disconnect();
      statusChanges.observe(status,{subtree:true,childList:true,characterData:true});
      observedStatus=status;
    }
    // The accepted document and Run decide readiness. A late Gradio placeholder
    // must not contradict them; real progress and error messages remain visible.
    status?.classList.toggle('idle-status',status.textContent.trim()==='Ready to generate.');
    for(const paragraph of status?.querySelectorAll('p')||[])
      paragraph.classList.toggle('idle-status',paragraph.textContent.trim()==='Ready to generate.');
  }
  function guardGenerate(){
    const generate=document.querySelector('button#generate-design,#generate-design button');
    if(generate&&generate!==observedGenerate){
      guards.observe(generate,{attributes:true,attributeFilter:['disabled']});
      observedGenerate=generate;
    }
    if(generate && generationBlocked()){
      if(!generate.disabled)generate.disabled=true;
      if(generate.getAttribute('aria-disabled')!=='true')generate.setAttribute('aria-disabled','true');
    }else if(generate && !generate.disabled)generate.removeAttribute('aria-disabled');
    generationSummary();
  }
  function applyContext(){
    const previouslyBlocked=frame.studioWorkspaceReadOnly||frame.studioWorkspacePending;
    const node=currentNode(); frame.studioWorkspace={workspace,node};frame.studioWorkspaceReadOnly=readOnly(node);
    frame.studioWorkspacePending=!node||!!nodeRuns(node).length;
    frame.contentWindow?.dispatchEvent(new CustomEvent('studio-workspace-context',{detail:{workspace,node}}));
    guardGenerate();
    if(previouslyBlocked&&!generationBlocked())trigger('document',{});
  }
  function render(){
    const focused=tree.contains(document.activeElement) ? document.activeElement.dataset.nodeId : null;
    renderChooser();tree.replaceChildren();detail.replaceChildren();runDetail.replaceChildren();
    if(!workspace){
      const empty=document.createElement('p');empty.className='workspace-empty';empty.textContent='Inputs and generated designs appear here.';tree.append(empty);
      detail.textContent='Open a CIF or choose an example in Studio.';applyContext();return;
    }
    const node=currentNode(), rows=[...workspace.nodes,...workspace.runs.map(run=>({...run,kind:'run',name:`Run ${workspace.runs.indexOf(run)+1} · ${run.status}`}))];
    const byId=new Map(rows.map(row=>[row.id,row]));
    function depth(row,seen=new Set()){if(!row.parent_id||!byId.has(row.parent_id)||seen.has(row.id))return 0;seen.add(row.id);return Math.min(12,1+depth(byId.get(row.parent_id),seen));}
    const visited=new Set();
    function visit(parent){for(const row of rows.filter(row=>(row.parent_id||null)===parent&&!visited.has(row.id))){
      visited.add(row.id);
      const el=document.createElement('button');el.type='button';el.setAttribute('role','treeitem');el.dataset.nodeId=row.id;el.dataset.kind=row.kind;
      el.style.setProperty('--indent',`${Math.min(5,depth(row))*10}px`);el.setAttribute('aria-level',String(depth(row)+1));el.setAttribute('aria-selected',String(activeRun===row.id || !activeRun && node?.id===row.id));
      if(node?.id===row.id)el.setAttribute('aria-current','page');
      el.tabIndex=(focused?focused===row.id:activeRun===row.id||!activeRun&&node?.id===row.id)?0:-1;
      const name=document.createElement('span');name.className='workspace-node-name';name.textContent=row.name;
      const kind=document.createElement('span');kind.className='workspace-node-kind';kind.textContent=row.kind==='run'?'Run':row.kind==='output'?'Output':readOnly(row)?`Snapshot v${row.revision}`:'Draft';
      el.append(name,kind);
      el.title=row.name+' · '+(row.kind==='run'?'Inspect submitted settings and original task status.':readOnly(row)?'Preserved structure. Use as design input creates an editable child.':'Editable input. Changes are saved automatically.');
      el.onclick=()=>Promise.resolve(row.kind==='run'?showRun(row):openNode(workspace.id,row.id)).catch(showError);
      tree.append(el);visit(row.id);
    }}visit(null);
    const focusRow=[...tree.children].find(el=>el.dataset.nodeId===focused);
    if(focusRow)focusRow.focus({preventScroll:true});
    if(!tree.querySelector('[tabindex="0"]'))tree.firstElementChild?.setAttribute('tabindex','0');
    if(activeRun){const run=workspace.runs.find(row=>row.id===activeRun);if(run)renderRun(run);else activeRun=null;}
    const current=document.createElement('div');current.className='workspace-current';detail.append(current);
    const title=document.createElement('strong');title.id='workspace-current-name';title.textContent=node?.name || workspace.name;current.append(title);
    const context=document.createElement('span');context.className='workspace-mode';context.dataset.kind=node?.kind||'';
    context.textContent=node?`${node.kind==='output'?'Output · read-only':readOnly(node)?'Snapshot · read-only':'Editable draft'} · v${node.revision}`:'Loading input…';current.append(context);
    const actions=document.createElement('div');actions.className='workspace-actions';current.append(actions);
    if(node){const branch=button('Branch from here','workspace-continue','Create an editable child with these conditions and the current workspace generation settings. This does not run a model.',()=>{
        const current=currentNode();
        if(current)return openNode(workspace.id,current.id,true);
      },actions);
      branch.hidden=readOnly(node);
      const link=document.createElement('a');link.textContent=readOnly(node)?'Download preserved CIF':'Export current CIF';link.id='workspace-download';link.href=apiRoot+`/${workspace.id}/nodes/${node.id}/cif`;link.setAttribute('download',node.name+'.cif');link.title='Download this node with its saved conditions.';
      link.onclick=event=>{
        const current=currentNode();
        if(!current||frame.dataset.ready!=='true'||frame.dataset.navigating==='true'||frame.studioWorkspaceOpening){event.preventDefault();return;}
        link.href=apiRoot+`/${workspace.id}/nodes/${current.id}/cif`;link.download=current.name+'.cif';
      };
      actions.append(link);}
    if(node?.extra_sources?.length){const sources=document.createElement('p');sources.textContent=`Additional sources: ${node.extra_sources.map(value=>typeof value==='string'?value:value.node_id).join(', ')}`;detail.append(sources);}
    const live=nodeRuns(node);
    if(live.length){const status=document.createElement('p');status.textContent=live.map(run=>`Run ${workspace.runs.indexOf(run)+1}: ${run.status}${run.job_id?' · job '+run.job_id:''}`).join(' | ');detail.append(status);}
    applyContext();
  }
  function showRun(run){activeRun=run.id;render();}
  function renderRun(run){
    const title=document.createElement('strong');title.textContent=`Run ${workspace.runs.indexOf(run)+1} · ${run.status}`;runDetail.append(title);
    const input=workspace.nodes.find(node=>node.id===run.input_node_id);
    const target=document.createElement('p');target.textContent=`Submitted input: ${input?.name || 'preserved snapshot'}${input ? ' · v'+input.revision : ''}`;runDetail.append(target);
    const mode=document.createElement('p');mode.className='workspace-submitted-mode';
    mode.textContent=`Submitted settings. ${generationModeText(run.options)} Current workspace settings do not change this Run.`;
    runDetail.append(mode);
    const state=document.createElement('p');state.textContent=run.message || (run.status==='completed'?`${run.output_node_ids?.length || workspace.nodes.filter(node=>node.parent_id===run.id&&node.kind==='output').length} outputs saved.`:'This task remains attached to its original input.');runDetail.append(state);
    const disclosure=document.createElement('details'), summary=document.createElement('summary');summary.textContent='Submitted settings';
    const settings=document.createElement('pre');settings.textContent=JSON.stringify({backend:run.backend,job_id:run.job_id,...run.options},null,2);disclosure.append(summary,settings);runDetail.append(disclosure);
    const actions=document.createElement('div');actions.className='workspace-actions';runDetail.append(actions);
    if(run.status==='completed'){const link=document.createElement('a');link.textContent='Download all outputs';link.id='workspace-download-all';link.href=apiRoot+`/${workspace.id}/runs/${run.id}/zip`;link.title='Download the preserved CIF outputs from this run as a ZIP.';actions.append(link);}
    button('Use these settings','workspace-run-settings','Save all submitted settings to the current editable workspace input.',()=>{if(!generationBlocked())restoreOptions(run.options,{persist:true});},actions);
    if(['uncertain','failed'].includes(run.status)&&run.job_id)button('Recover original job','workspace-recover','Check and collect this exact backend job. Never submits a new generation.',async()=>{message('Checking the original backend job…');await api(`/${workspace.id}/runs/${run.id}/recover`,{method:'POST'});await refresh();message('Original job status updated.');},actions);
    if(run.input_node_id)button('View submitted input','workspace-run-input','Inspect the immutable input captured at submission.',()=>openNode(workspace.id,run.input_node_id),actions);
  }
  function restoreOptions(options,{persist=false}={}){
    frame.studioWorkspaceOptionsContext=null;
    if(!options||!Object.keys(options).length)return;
    if(persist){
      const doc=frame.studioDocument,node=currentNode();
      if(generationBlocked())return;
      if(documentSync||workspace?.selected_node_id!==node?.id||
          syncRevision!==`${doc?.session_id}:${doc?.revision}`){
        optionsMessage('Settings were not copied. Waiting for this input to be saved and its navigation acknowledged. Try Use these settings after saving completes.',true);
        return;
      }
      frame.studioWorkspaceOptionsContext={
        persist:true,workspace_id:workspace.id,session_id:doc.session_id,revision:doc.revision,
      };
      optionsCopy={context:frame.studioWorkspaceOptionsContext};
      optionsMessage('Copying submitted settings… Generation is paused until the settings acknowledgement arrives.');
      guardGenerate();
    }
    frame.studioWorkspaceOptions=structuredClone(options);
    trigger('workspace_options',{});
  }
  function optionsResult(event){
    const result=event.detail;
    if(result?.schema!=='studio.workspace.options.v1'||!optionsCopy)return;
    const expected=optionsCopy.context;
    if(result.workspace_id!==expected.workspace_id||result.session_id!==expected.session_id||
        result.revision!==expected.revision)return;
    optionsCopy.result=result;
    queueMicrotask(finishOptionsCopy);
  }
  function finishOptionsCopy(){
    const result=optionsCopy?.result;
    if(!result)return;
    const expected=optionsCopy.context;
    if(result.ok&&result.saved&&result.options){
      for(const [key,id] of Object.entries(result.control_ids||{})){
        const control=document.getElementById(id),value=result.options[key];
        if(!control)continue;
        const input=typeof value==='boolean'?control.querySelector('input[type=checkbox]'):
          typeof value==='number'?control.querySelector('input[type=number],input[type=range]'):
            control.querySelector('input:checked,select,input:not([type=radio])');
        if(!input)continue;
        const actual=typeof value==='boolean'?input.checked:
          typeof value==='number'?(input.value===''?null:Number(input.value)):input.value;
        if(actual!==value)return;
      }
    }
    optionsCopy=null;
    frame.studioWorkspaceOptionsContext=null;
    if(result.ok&&result.saved&&result.options){
      if(workspace?.id===expected.workspace_id)workspace.options=result.options;
      optionsMessage('Submitted settings saved to the workspace.');
    }else optionsMessage(result.message||'Settings were not copied. The input or workspace changed. Copy the settings again.',true);
    guardGenerate();
    if(!generationBlocked())trigger('document',{});
  }
  window.addEventListener('studio-workspace-options-result',optionsResult);
  // The host calls this at document acceptance, before exposing ready controls.
  // Persistence must never restore an old selection after the user can edit.
  frame.studioRestoreSelection=()=>{
    const target=restoring, doc=frame.studioDocument;
    if(!target || target.session_id!==doc?.session_id)return;
    restoring=null;
    // A reload may fetch the workspace before the outgoing page's keepalive
    // PATCH arrives. Only this tab's exact node/session/revision can supply the
    // pending selection, synchronously before the existing ready/ACK boundary.
    const pending=selectionCheckpoints.get(checkpointId(workspace?.id,target.id));
    const restore=pending?.workspace_id===workspace?.id&&pending.node_id===target.id&&
      pending.selection?.session_id===doc.session_id&&pending.selection.revision===doc.revision
      ? pending.selection : target.selection;
    if(restore && frame.contentWindow.studioWorkspaceSelection?.set)
      Promise.resolve(frame.contentWindow.studioWorkspaceSelection.set(restore)).catch(showError);
  };
  async function openNode(workspaceId,nodeId,continuation=false){
    if(optionsCopy){optionsMessage('Wait for the settings acknowledgement before opening another input.',true);return;}
    if(continuation && (frame.dataset.ready!=='true'||frame.dataset.navigating==='true'||frame.studioWorkspaceOpening))return;
    // Capture before navigation locks the outgoing editor. Persistence runs in
    // parallel; a return before its ACK uses this node's exact pending snapshot.
    saveSelection().catch(showError);
    const intent=++navigation; activeRun=null; message(continuation?'Creating an editable branch…':'Opening saved structure…');
    frame.studioWorkspaceOpening=true;guardGenerate();
    try{
      if(!frame.studioDocument)throw new Error('Wait for the editor to finish opening.');
      const opened=await api(`/${workspaceId}/nodes/${nodeId}/${continuation?'continue':'open'}`,{method:'POST'});
      if(intent!==navigation)return;
      const current=frame.studioDocument; if(!current)throw new Error('Wait for the editor to finish opening.');
      const switched=workspace?.id!==opened.workspace.id;
      workspace=opened.workspace;restoring=opened.node;remember();
      frame.studioRequestSelection(opened.session_id);
      frame.contentWindow.postMessage({source:'atomworks-studio-host',type:'load-session',session_id:opened.session_id,
        document:{session_id:current.session_id,revision:current.revision,epoch:current.epoch},result:true,
        target_version:opened.target_version,intent:frame.studioSelectionIntent},location.origin);
      frame.studioWorkspaceOpening=false;
      if(switched)restoreOptions(workspace.options); render();
    }catch(error){
      if(intent!==navigation)return;
      frame.studioWorkspaceOpening=false;guardGenerate();
      if(!generationBlocked())trigger('document',{});
      throw error;
    }
  }
  async function refresh(){if(!workspace)return;const id=workspace.id;const next=await api('/'+id);if(workspace?.id!==id)return;
    const signature=JSON.stringify(next);if(signature!==JSON.stringify(workspace)){workspace=next;render();} }
  window.addEventListener('studio-workspace-continue',event=>{const node=event.detail?.node;if(workspace&&node&&node.id===currentNode()?.id)openNode(workspace.id,node.id,true).catch(showError);});
  chooser.onchange=async()=>{const value=chooser.value;if(!value)return;
    if(optionsCopy){renderChooser();optionsMessage('Wait for the settings acknowledgement before opening another input.',true);return;}
    saveSelection().catch(showError);
    const intent=++navigation;frame.studioWorkspaceOpening=true;guardGenerate();
    try{
    if(value.startsWith('legacy:')){const restored=await api('/ensure',{method:'POST',body:{session_id:value.slice(7)}});if(intent===navigation)await openNode(restored.id,restored.selected_node_id);}
    else{const restored=await api('/'+value);if(intent===navigation)await openNode(restored.id,restored.selected_node_id || restored.nodes[0].id);}
    }catch(error){
      if(intent===navigation){frame.studioWorkspaceOpening=false;guardGenerate();if(!generationBlocked())trigger('document',{});}
      showError(error);
    }};
  async function syncDocument(){
    const doc=frame.studioDocument;if(!doc?.session_id||frame.dataset.ready!=='true'||frame.dataset.navigating==='true'||frame.studioWorkspaceOpening)return;
    const signature=doc.session_id+':'+doc.revision;if(signature===syncRevision)return;syncRevision=signature;
    const serial=navigation;
    const syncing={signature,serial};documentSync=syncing;
    try{
      const known=workspace?.nodes.some(node=>node.session_id===doc.session_id&&node.revision===doc.revision);
      // Opening a preserved version already supplies its durable node. Only a
      // new document or an edit needs another export/ensure round trip.
      const next=known?workspace:await api('/ensure',{method:'POST',body:{session_id:doc.session_id}});
      if(serial!==navigation||frame.studioDocument?.session_id!==doc.session_id)return;
      const node=next.nodes.find(item=>item.session_id===doc.session_id);workspace=next;remember();
      // Returning to the already-saved node is still a newer navigation intent:
      // advance its cursor so an older, delayed PATCH cannot reopen another node.
      if(node){const saved=await api('/'+workspace.id,{method:'PATCH',body:{selected_node_id:node.id,navigation_client:navigationClient,navigation_sequence:++saveSequence}});if(serial!==navigation||frame.studioDocument?.session_id!==doc.session_id)return;workspace=saved;}
      render();message('Saved');
      if(!Object.keys(workspace.options||{}).length)trigger('workspace_save_options',{});
    }catch(error){syncRevision='';showError(error);}
    finally{if(documentSync===syncing)documentSync=null;}
  }
  window.addEventListener('message',event=>{
    if(event.origin!==location.origin||event.source!==frame.contentWindow||event.data?.source!=='atomworks-annotation-studio')return;
    // Paint the accepted document immediately. Persisting the selection involves
    // network round trips and must not leave old-node actions visible meanwhile.
    if(['ready','changed','navigation','changing','navigation-error'].includes(event.data.type))setTimeout(()=>{render();syncDocument();},0);
  });
  tree.addEventListener('keydown',event=>{
    if(!['ArrowDown','ArrowUp','Home','End'].includes(event.key))return;
    const rows=[...tree.querySelectorAll('[role=treeitem]')],index=rows.indexOf(document.activeElement);
    if(index<0)return;event.preventDefault();
    const next=event.key==='Home'?0:event.key==='End'?rows.length-1:Math.max(0,Math.min(rows.length-1,index+(event.key==='ArrowDown'?1:-1)));
    for(const row of rows)row.tabIndex=-1;rows[next].tabIndex=0;rows[next].focus();
  });
  // Gradio may apply a late interactive=True update; the current document still
  // decides whether clicking Generate is allowed. Never enable without its ACK.
  const guards=new MutationObserver(guardGenerate);
  guards.observe(frame,{attributes:true,attributeFilter:['data-ready','data-navigating']});
  const options=document.getElementById('generation-settings');
  const optionChanges=new MutationObserver(generationSummary);
  const statusChanges=new MutationObserver(generationSummary);
  if(options){
    optionChanges.observe(options,{subtree:true,childList:true,attributes:true,attributeFilter:['value','checked']});
    options.addEventListener('input',generationSummary);options.addEventListener('change',generationSummary);
  }
  document.addEventListener('click',event=>{
    if(event.target instanceof Element&&event.target.closest('#generate-design')&&generationBlocked()){
      event.preventDefault();event.stopImmediatePropagation();guardGenerate();
    }
  },true);
  const pendingSelections=new Map();
  const selectionSignature=selection=>selection&&JSON.stringify([
    selection.session_id,selection.revision,selection.scope??'atom',
    selection.syntax??'expression',selection.expression??null,selection.atom_indices,
  ]);
  async function saveSelection({keepalive=false}={}){
    const selection=frame.contentWindow?.studioWorkspaceSelection?.get?.();
    const node=currentNode();
    if(!workspace||!selection||frame.dataset.ready!=='true'||frame.dataset.navigating==='true'||frame.studioWorkspaceOpening||
       node?.session_id!==frame.studioDocument?.session_id||selection.session_id!==node.session_id||selection.revision!==node.revision)return;
    // The accepted document owns editing before the asynchronous navigation
    // PATCH updates selected_node_id. Never save against that older pointer.
    const snapshot={workspace_id:workspace.id,node_id:node.id,selection};
    const snapshotId=checkpointId(snapshot.workspace_id,snapshot.node_id);
    const encoded=selectionSignature(selection),pending=pendingSelections.get(snapshotId);
    if(pending?.encoded===encoded)return pending.promise;
    if(!pending&&encoded===selectionSignature(node.selection))return;
    const checkpoint=JSON.stringify(snapshot);
    selectionCheckpoints.set(snapshotId,snapshot);
    // Synchronous handoff survives refresh; acknowledgement clears only this
    // exact snapshot, never a newer user selection.
    try{sessionStorage.setItem(selectionCheckpointKey,checkpoint);}catch{}
    const saved=api('/'+workspace.id,{method:'PATCH',keepalive,body:{
      selection,selection_node_id:node.id,selection_revision:selection.revision,
      selection_client:navigationClient,selection_sequence:++selectionSequence,
    }});
    const request={promise:saved,encoded};pendingSelections.set(snapshotId,request);
    try{
      const ack=await saved,accepted=ack.nodes.find(item=>item.id===node.id);
      // A newer edit can invalidate an in-flight selection PATCH. HTTP 200
      // alone does not acknowledge the selection; confirm the exact version
      // and members before removing this tab's recovery checkpoint.
      if(accepted?.revision===selection.revision&&selectionSignature(accepted.selection)===encoded){
        if(workspace?.id===snapshot.workspace_id&&pendingSelections.get(snapshotId)===request){
          const current=workspace.nodes.find(item=>item.id===node.id);
          if(current?.revision===accepted.revision)current.selection=accepted.selection;
        }
        if(selectionCheckpoints.get(snapshotId)===snapshot)selectionCheckpoints.delete(snapshotId);
        try{if(sessionStorage.getItem(selectionCheckpointKey)===checkpoint)sessionStorage.removeItem(selectionCheckpointKey);}catch{}
      }
    }finally{if(pendingSelections.get(snapshotId)===request)pendingSelections.delete(snapshotId);}
  }
  async function tick(){if(stopped)return;
    if(!busy && !document.hidden){busy=true;try{await syncDocument();await refresh();
      await saveSelection();
    }catch(error){showError(error);}finally{busy=false;}}
    timer=setTimeout(tick,1800);
  }
  window.addEventListener('pagehide',()=>{saveSelection({keepalive:true}).catch(()=>{});stopped=true;clearTimeout(timer);guards.disconnect();optionChanges.disconnect();statusChanges.disconnect();window.removeEventListener('studio-workspace-options-result',optionsResult);});
  async function start(){
    try{await refreshHistory();const desired=new URL(location.href).searchParams.get('workspace')||localStorage.getItem(key);
      if(desired){workspace=await api('/'+desired);const opened=await api(`/${workspace.id}/nodes/${workspace.selected_node_id||workspace.nodes[0].id}/open`,{method:'POST'});
        workspace=opened.workspace;restoring=opened.node;url.searchParams.delete('example');url.searchParams.set('session',opened.session_id);remember();restoreOptions(workspace.options);render();}
    }catch(error){showError(error);}
    finally{for(const control of header.querySelectorAll('button,select'))control.disabled=false;}
    timer=setTimeout(tick,1800);
  }
  // Useful for owned browser verification, without bypassing the navigation/ACK protocol.
  frame.studioWorkspaceUI={refresh,openNode,saveSelection,get:()=>workspace};
  render();return {start};
}
