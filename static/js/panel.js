(() => {
  const csrf = window.TOTE_CSRF;
  const channelHost = document.getElementById("channels");
  const template = document.getElementById("channel-template");
  let channels = [];
  let poolCodes = [];
  let poolLabels = {};
  let channelGdis = {};
  let publicGdis = {};
  let mixGdis = {};

  const esc = value => String(value ?? "").replace(/[&<>'"]/g, ch => ({"&":"&amp;","<":"&lt;",">":"&gt;","'":"&#39;",'"':"&quot;"}[ch]));
  const when = seconds => seconds ? new Date(seconds * 1000).toLocaleString("en-MY") : "Never";
  const api = async (url, options = {}) => {
    const response = await fetch(url, {cache:"no-store", ...options, headers:{"Content-Type":"application/json", ...(options.headers || {}), ...(options.method && options.method !== "GET" ? {"X-CSRF-Token":csrf} : {})}});
    if (response.status === 401) { location.href = "/login"; throw new Error("Sign in required"); }
    const data = await response.json();
    if (!response.ok) throw new Error(data.error || `HTTP ${response.status}`);
    return data;
  };
  const notice = (message, error = false) => { const box=document.getElementById("notice");box.hidden=false;box.textContent=message;box.className=`notice${error?" error":""}`;setTimeout(()=>box.hidden=true,5000); };

  function renderLauncher(launcher = {}) {
    const pill=document.getElementById("launcher-pill"),warning=document.getElementById("launcher-warning"),host=document.getElementById("launcher-mappings");
    const mappings=Array.isArray(launcher.mappings)?launcher.mappings:[];
    const connected=mappings.filter(item=>item.connected).length;
    pill.textContent=launcher.healthy?"All displays connected":`${connected} / ${mappings.length||4} displays connected`;
    pill.className=`status-pill ${launcher.healthy?"live":"offline"}`;
    host.innerHTML=mappings.length?mappings.map(item=>`<article class="launcher-output${item.connected?"":" missing"}"><strong>${esc(item.role)}</strong><span>${esc(item.device_name||`Windows Display ${item.display_number}`)} · ${item.connected&&item.bounds?`${item.bounds.width} × ${item.bounds.height}`:"Not connected"}</span></article>`).join(""):'<article class="launcher-output missing"><strong>Launcher waiting</strong><span>No monitor report received</span></article>';
    document.getElementById("launcher-browser").textContent=launcher.browser_path||"Not detected";
    document.getElementById("launcher-checked").textContent=launcher.checked_at?new Date(launcher.checked_at).toLocaleString("en-MY"):"Never";
    const messages=[...(launcher.warnings||[]),...(launcher.error?[launcher.error]:[])];warning.hidden=!messages.length;warning.textContent=messages.join(" ");
  }

  function renderChannels(recom = {}) {
    channelHost.innerHTML="";
    channels.forEach((channel,index)=>{
      const gdi=gdiFor(channel,index);
      const node=template.content.firstElementChild.cloneNode(true);node.dataset.id=channel.id;
      node.querySelector("h3").textContent=channel.name;node.querySelector("code").textContent=channel.id;
      node.querySelector(".color-dot").style.background=channel.accent;node.querySelector(".preview").href=`/display/${encodeURIComponent(channel.id)}`;
      node.querySelectorAll("[data-tv-target]").forEach(button=>{
        const target=button.dataset.tvTarget;
        button.title=`Open ${channel.name} fullscreen on ${target.toUpperCase()}`;
        button.onclick=()=>openChannelFullscreen(channel.id,target,button);
      });
      node.querySelector('[data-field="name"]').value=channel.name;
      node.querySelector('[data-field="mapping"]').value=mixGdis[channel.id]?`GDI ${gdi} mixed-in venue → ${channel.id.toUpperCase()}`:publicGdis[channel.id]?`GDI ${gdi} as sent, mixes cycled → ${channel.id.toUpperCase()} (public)`:`GDI ${gdi} main venue → ${channel.id.toUpperCase()}`;
      node.querySelector('[data-field="current"]').value=currentText(channel,gdi,recom);
      const hidden=new Set((channel.hidden_pool_codes||[]).map(code=>String(code).toUpperCase()));
      const fallback=new Set((channel.sdl_fallback_pool_codes||[]).map(code=>String(code).toUpperCase()));
      const poolHost=node.querySelector('[data-field="pools"]');
      poolHost.innerHTML=poolCodes.map(code=>`<div class="pool-option"><label class="pool-check" title="${esc(poolLabels[code]||code)} (${esc(code)})"><input type="checkbox" data-pool-role="visibility" value="${esc(code)}" ${hidden.has(code)?"":"checked"}><span>${esc(poolLabels[code]||code)}</span><code>${esc(code)}</code></label><label class="sdl-check" title="Use matching SDL probables only when REcom/upstream has none. Off by default."><input type="checkbox" data-pool-role="sdl-fallback" value="${esc(code)}" aria-label="${esc(channel.name)} ${esc(poolLabels[code]||code)} SDL fallback" ${fallback.has(code)?"checked":""} ${/^PK\d+$/.test(code)?"disabled":""}><span>SDL fallback</span></label></div>`).join("");
      node.querySelector('[data-pools-action="all"]').onclick=()=>poolHost.querySelectorAll('[data-pool-role="visibility"]').forEach(input=>input.checked=true);
      node.querySelector('[data-pools-action="none"]').onclick=()=>poolHost.querySelectorAll('[data-pool-role="visibility"]').forEach(input=>input.checked=false);
      channelHost.appendChild(node);
    });
  }

  async function openChannelFullscreen(channelId,targetTv,button) {
    const original=button.textContent;
    button.disabled=true;button.textContent="Openingâ€¦";
    try {
      await api("/api/displays/open",{method:"POST",body:JSON.stringify({channel_id:channelId,target_tv:targetTv})});
      notice(`${channelId.toUpperCase()} opened fullscreen on ${targetTv.toUpperCase()}.`);
    } catch(error) {
      notice(error.message,true);
    } finally {
      button.disabled=false;button.textContent=original;
    }
  }

  function updateChannelStatus(recom = {}) {
    [...channelHost.querySelectorAll(".channel-card")].forEach((node,index)=>{
      const channel=channels[index]||{};
      node.querySelector('[data-field="current"]').value=currentText(channel,gdiFor(channel,index),recom);
    });
  }

  const gdiFor=(channel,index)=>Number(channelGdis[channel.id]||mixGdis[channel.id]||publicGdis[channel.id]||index+1);

  // What a TV channel is showing, including a console venue mix: the GDI's
  // main TV (TV1-TV3) keeps the venue with most airtime, its mixed-venue TV
  // (TV4-TV6) shows the other and its public TV (TV7-TV9) cycles both.
  function currentText(channel,gdi,recom) {
    if (mixGdis[channel.id]) {
      const venue=recom.secondary?.[String(gdi)];
      if (!venue) return `No venue mixed onto GDI ${gdi} yet`;
      return `${venue} · mixed onto GDI ${gdi}${recom.mixes?.[String(gdi)]?" (mixing now)":" (last mix)"}`;
    }
    const display=recom.displays?.[String(gdi)];
    if (!display) return recom.source==="upstream"?"Waiting for direct tote feed":"Waiting for REcom";
    const mix=recom.mixes?.[String(gdi)];
    if (mix) return publicGdis[channel.id]?`Cycling ${mix.join(" + ")} (console mix)`:`${mix[0]} · console is mixing ${mix.join(" + ")}; ${mix[1]} on TV${gdi+3}`;
    return `${display.venue||"Unknown venue"} · Race ${display.race_number??"—"} · ${display.cached_page_count||0} cached page${display.cached_page_count===1?"":"s"}${display.stale?" · stale":""}`;
  }

  function addLabelRow(code="",label="") { const host=document.getElementById("pool-labels"),row=document.createElement("div");row.className="label-row";row.innerHTML=`<input class="pool-code" maxlength="8" value="${esc(code)}" aria-label="Pool code"><input class="pool-label" maxlength="16" value="${esc(label)}" aria-label="Display label"><button title="Remove">×</button>`;row.querySelector("button").onclick=()=>row.remove();host.appendChild(row); }
  function renderLabels(labels) { const host=document.getElementById("pool-labels");host.innerHTML="";Object.entries(labels).sort().forEach(([code,label])=>addLabelRow(code,label)); }

  async function saveChannels() {
    const button=document.getElementById("save-channels"),state=document.getElementById("channels-save-state");button.disabled=true;state.textContent="Saving all channels…";
    const payloads=[...channelHost.querySelectorAll(".channel-card")].map(node=>({id:node.dataset.id,name:node.querySelector('[data-field="name"]').value.trim(),hidden_pool_codes:[...node.querySelectorAll('[data-pool-role="visibility"]')].filter(input=>!input.checked).map(input=>input.value),sdl_fallback_pool_codes:[...node.querySelectorAll('[data-pool-role="sdl-fallback"]')].filter(input=>input.checked&&!input.disabled).map(input=>input.value)}));
    try { const data=await api("/api/channels",{method:"PUT",body:JSON.stringify({channels:payloads})});channels=data.channels;state.textContent="All channels saved.";notice("All channels saved.");await loadStatus(); }
    catch(error){state.textContent="Save failed. No changes were written.";notice(error.message,true);} finally {button.disabled=false;}
  }
  async function saveLabels() { const labels={};document.querySelectorAll(".label-row").forEach(row=>{const code=row.querySelector(".pool-code").value.trim().toUpperCase(),label=row.querySelector(".pool-label").value.trim().toUpperCase();if(code&&label)labels[code]=label;});try{await api("/api/pool-labels",{method:"PUT",body:JSON.stringify({pool_labels:labels})});notice("Pool labels saved.");await loadCore();}catch(error){notice(error.message,true);} }

  async function loadCore() { try { const data=await api("/api/channels");channels=data.channels;channelGdis=data.channel_gdis||{};mixGdis=data.mix_channel_gdis||{};publicGdis=data.public_channel_gdis||{};poolCodes=(data.pool_codes||[]).map(code=>String(code).toUpperCase()).sort();poolLabels=data.pool_labels||{};renderChannels();renderLabels(poolLabels); } catch(error){notice(error.message,true);} }
  async function loadStatus() { try {
    const data=await api("/api/status"),feed=data.feed,recom=data.recom,s=data.state,pill=document.getElementById("feed-pill");
    const recomLive=recom.listening&&recom.last_packet_at, sdlLive=feed.connected||feed.replay.active;
    const selected=data.display_source==="upstream"?"Direct tote":"REcom";
    pill.textContent=`${selected} ${recomLive?"live":"waiting"} · SDL ${sdlLive?"live":"offline"}`;pill.className=`status-pill ${recomLive&&sdlLive?"live":"offline"}`;
    document.getElementById("recom-listener").textContent=`${recom.udp_host}:${recom.udp_port}`;document.getElementById("recom-sender").textContent=recom.last_sender||"Waiting";document.getElementById("recom-pages").textContent=Number(recom.counters?.completed_pages||0).toLocaleString();
    const sdlEndpoint=feed.mode==="client"?`${feed.remote_host}:${feed.remote_port}`:`${feed.tcp_host}:${feed.tcp_port}`;
    document.getElementById("tcp-listener").textContent=`${sdlEndpoint}${feed.connected?" · connected":" · waiting"}`;document.getElementById("valid-frames").textContent=feed.valid_frames.toLocaleString();document.getElementById("last-message").textContent=when(Math.max(recom.last_packet_at||0,s.last_valid_at||0));
    renderLauncher(data.launcher);updateChannelStatus(recom);
    document.getElementById("diagnostics").textContent=JSON.stringify({display_source:data.display_source,recom,upstream:data.upstream,recom_diagnostics:data.recom_diagnostics,sdl:{connected:feed.connected,peer:feed.peer,capture:feed.capture,replay:feed.replay,message_counts:s.message_counts,unknown_messages:s.unknown_message_counts,unknown_pools:s.unknown_pool_counts},performance:data.performance,launcher:data.launcher},null,2);
  } catch(error){notice(error.message,true);} }
  async function loadCaptures(){try{const data=await api("/api/captures"),select=document.getElementById("capture-file");select.innerHTML=data.captures.length?data.captures.map(item=>`<option value="${esc(item.name)}">${esc(item.name)} · ${(item.bytes/1024).toFixed(1)} KB</option>`).join(""):'<option value="">No captures</option>';}catch(error){notice(error.message,true);}}

  document.getElementById("save-channels").onclick=saveChannels;document.getElementById("refresh").onclick=()=>{loadCore();loadStatus();loadCaptures();};document.getElementById("add-label").onclick=()=>addLabelRow();document.getElementById("save-labels").onclick=saveLabels;
  document.getElementById("start-replay").onclick=async()=>{try{await api("/api/replay",{method:"POST",body:JSON.stringify({filename:document.getElementById("capture-file").value,speed:Number(document.getElementById("replay-speed").value)})});notice("Replay started.");}catch(error){notice(error.message,true);}};
  document.getElementById("stop-replay").onclick=async()=>{try{await api("/api/replay/stop",{method:"POST",body:"{}"});notice("Replay stopped.");}catch(error){notice(error.message,true);}};
  document.getElementById("logout").onclick=async()=>{await api("/logout",{method:"POST",body:"{}"});location.href="/login";};
  loadCore();loadStatus();loadCaptures();setInterval(loadStatus,2000);
})();
