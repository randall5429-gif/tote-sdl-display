(() => {
  const root = document.getElementById("display");
  const channelId = root.dataset.channel;
  const pinnedPool = /^hkjc\/(local|esi)$/.test(channelId) ? channelId.split("/")[1] : null;
  if (pinnedPool) root.classList.add("hkjc-tote");
  const displayEndpoint = pinnedPool ? `/api/display/hkjc/${pinnedPool}` : `/api/display/${encodeURIComponent(channelId)}`;
  // Previews (all-channels view, simulator panel) must not count as a real
  // TV4 screen, which decides whether a console mix is split across two TVs.
  const previewQuery = new URLSearchParams(window.location.search).has("preview") ? "&preview=1" : "";
  const screen = document.getElementById("screen");
  const warning = document.getElementById("warning");
  let snapshot = null;
  let pageIndex = 0;
  let rotationKey = null;
  let dataRevision = null;
  let visiblePage = null;
  let pageChangedAt = 0;
  let layoutFrame = 0;
  let resizeFrame = 0;
  let serverClockOffset = 0;
  let refreshInFlight = false;
  const rotationMemory = new Map();  // rotation key -> last page shown and for how long
  const venueAccents = new Map();
  const VENUE_ACCENTS = [
    "#38bdf8", "#f05a78", "#4ade80", "#c084fc",
    "#22d3ee", "#fb7185", "#34d399", "#a78bfa",
    "#60a5fa", "#2dd4bf", "#e879f9", "#818cf8",
  ];

  const esc = (value) => String(value ?? "").replace(/[&<>'"]/g, ch => ({"&":"&amp;","<":"&lt;",">":"&gt;","'":"&#39;",'"':"&quot;"}[ch]));
  const wholeMoney = value => Math.trunc(Number(value) / 100).toLocaleString("en-MY", {maximumFractionDigits:0});
  const money = (value, currency = "RM") => value == null ? "—" : `${currency} ${wholeMoney(value)}`;
  const shortMoney = value => value == null ? "—" : wholeMoney(value);
  // "Pool total" and "Carry-in" share one style: muted label, gold amount.
  // A carry-in is shown even before REcom has published the pool total.
  const totalBar = (page, currency) => {
    const parts = [];
    if (page.pool_total != null) {
      const actual = page.actual_pool_total == null ? "" : ` (${wholeMoney(page.actual_pool_total)})`;
      parts.push(`<span>Pool total</span><strong>${esc(money(page.pool_total, currency) + actual)}</strong>`);
    }
    if (Number(page.carry_in) > 0) {
      parts.push(`<span>Carry-in</span><strong>${esc(money(page.carry_in, currency))}</strong>`);
    }
    return parts.length ? `<div class="total-bar">${parts.join("")}</div>` : "";
  };
  function combinationSlots(values) {
    const runners = (values || []).filter(Boolean).map(String);
    if (runners.length < 2 || !runners.every(runner => /^\d+$/.test(runner))) {
      return esc(runners.join(" – "));
    }
    // Equal-width number slots; separators occupy their own narrow columns.
    const slots = runners.map(runner => `<span class="combo-number">${esc(runner)}</span>`)
      .join(' <span class="combo-separator">-</span> ');
    return `<span class="combo-slots" style="--combo-count:${runners.length}">${slots}</span>`;
  }
  const pageEvent = page => page?.event || snapshot?.event || {};
  const resultCombination = value => String(value || "").replace(/\s*\/\s*/g, " - ");
  const resultCombinationSlots = value => {
    const text = String(value || "").trim();
    // Preserve dead heats, alternative selections, ranges and textual statuses.
    return /^\d+(?:\s*\/\s*\d+)+$/.test(text)
      ? combinationSlots(text.split(/\s*\/\s*/))
      : esc(resultCombination(value));
  };
  const dateTime = seconds => seconds ? new Date(seconds * 1000).toLocaleTimeString("en-MY", {hour:"2-digit", minute:"2-digit", second:"2-digit"}) : "Never";

  function venueAccent(venue, fallback) {
    const key = String(venue || "").trim().toUpperCase().replace(/\s+/g, " ");
    if (!key) return fallback || "#17c3b2";
    if (venueAccents.has(key)) return venueAccents.get(key);

    // Start from a stable venue-name hash, then avoid colours already assigned
    // on this television. This keeps venue identities consistent while making
    // a console-controlled venue change immediately obvious.
    let hash = 2166136261;
    for (let index = 0; index < key.length; index += 1) {
      hash ^= key.charCodeAt(index);
      hash = Math.imul(hash, 16777619);
    }
    const used = new Set(venueAccents.values());
    const start = (hash >>> 0) % VENUE_ACCENTS.length;
    let accent = VENUE_ACCENTS[start];
    for (let offset = 0; offset < VENUE_ACCENTS.length; offset += 1) {
      const candidate = VENUE_ACCENTS[(start + offset) % VENUE_ACCENTS.length];
      if (!used.has(candidate)) {
        accent = candidate;
        break;
      }
    }
    venueAccents.set(key, accent);
    return accent;
  }

  function normalizeRaceHeaderMarkup() {
    const countdown = document.getElementById("countdown");
    const minute = document.getElementById("countdown-minutes");
    const unit = document.getElementById("countdown-unit");
    if (countdown && minute && unit && !countdown.querySelector(".countdown-label")) {
      const label = document.createElement("span");
      label.className = "countdown-label";
      label.append(unit, document.createTextNode(" to"));
      countdown.replaceChildren(minute, label);
    }
    if (countdown && !document.getElementById("betting-closed")) {
      const closed = document.createElement("span");
      closed.id = "betting-closed";
      closed.className = "betting-closed-label";
      closed.textContent = "BETTING CLOSED";
      closed.hidden = true;
      countdown.append(closed);
    }
    const raceNumber = document.getElementById("race-number");
    const race = document.querySelector(".race-block > strong");
    if (race && raceNumber && !race.querySelector(".race-label")) {
      const label = document.createElement("span");
      label.className = "race-label";
      label.textContent = "RACE";
      race.replaceChildren(label, raceNumber);
    }
  }

  function updateCountdown(page) {
    const countdown = document.getElementById("countdown");
    if (!page || page.type === "results") {
      countdown.hidden = true;
      return;
    }
    countdown.hidden = false;
    const closed = page.betting_closed === true;
    countdown.classList.toggle("betting-closed", closed);
    document.getElementById("countdown-minutes").hidden = closed;
    countdown.querySelector(".countdown-label").hidden = closed;
    document.getElementById("betting-closed").hidden = !closed;
    if (closed) return;
    const date = pageEvent(page).performance_date;
    const postTime = page.post_time;
    let minutes = null;
    const countdownTarget = Number(page.countdown_target_at ?? snapshot?.countdown_target_at);
    const suppliedPostAt = Number(page.post_at);
    if (Number.isFinite(countdownTarget) && countdownTarget > 0) {
      minutes = Math.max(0, Math.ceil((countdownTarget * 1000 - (Date.now() + serverClockOffset)) / 60000));
    } else if (Number.isFinite(suppliedPostAt) && suppliedPostAt > 0) {
      minutes = Math.max(0, Math.ceil((suppliedPostAt * 1000 - (Date.now() + serverClockOffset)) / 60000));
    } else if (/^\d{4}-\d{2}-\d{2}$/.test(date || "") && /^\d{2}:\d{2}:\d{2}$/.test(postTime || "")) {
      const target = new Date(`${date}T${postTime}`);
      if (!Number.isNaN(target.getTime())) {
        minutes = Math.max(0, Math.ceil((target.getTime() - (Date.now() + serverClockOffset)) / 60000));
      }
    }
    document.getElementById("countdown-minutes").textContent = minutes == null ? "—" : minutes;
    document.getElementById("countdown-unit").textContent = minutes === 1 ? "Minute" : "Minutes";
  }

  function title(page, extra = "", headingOverride = "") {
    const heading = headingOverride || (page.type === "results" ? `Race ${page.race_number} ${page.title}` : page.title);
    const eyebrow = page.type === "results" ? "Race declared" : page.race_number == null ? "Console controlled" : `Race ${page.race_number}`;
    return `<div class="screen-title ${page.type}-title"><div><p>${esc(eyebrow)}</p><h2>${esc(heading)}</h2></div>${extra}</div>`;
  }

  function probablePage(page, place = false) {
    const currency = pageEvent(page).currency || "RM";
    const heading = page.posting_price == null ? page.title : `${currency}${wholeMoney(page.posting_price)} ${page.title}`;
    const columns = page.entries.length > 16 ? 3 : 2;
    const rowCount = columns === 3 ? Math.ceil(page.entries.length / 3) : 8;
    const rows = page.entries.map(item => {
      let value;
      if (!place) value = shortMoney(item.probable);
      else if (item.low == null && item.high == null) value = "—";
      // PLACE arrives as a projected range. Show the conservative (lowest)
      // return; the official dividend may settle anywhere within that range.
      else value = shortMoney(item.low ?? item.high);
      return `<div class="probable-row${item.is_favourite?" favourite":""}${item.is_scratched?" scratched":""}"><span class="runner">${esc(item.runner)}</span><span class="amount">${esc(value)}</span></div>`;
    }).join("");
    return `${title(page, "", heading)}<div class="probables-layout"><div class="probable-grid${columns === 3 ? " three-columns" : ""}" style="--probable-rows:${Math.max(rowCount, 1)}">${rows}</div>${totalBar(page, currency)}</div>`;
  }

  function featurePage(page) {
    const currency = pageEvent(page).currency || "RM";
    const heading = page.posting_price == null ? page.title : `${currency}${wholeMoney(page.posting_price)} ${page.title}`;
    const rows = page.entries.map(item => `<div class="probable-row"><span class="combo">${combinationSlots(item.runners)}</span><span class="amount">${esc(shortMoney(item.amount))}</span></div>`).join("");
    const rowCount = 8;
    return `${title(page, "", heading)}<div class="probables-layout"><div class="probable-grid feature-grid" style="--probable-rows:${rowCount}">${rows}</div>${totalBar(page, currency)}</div>`;
  }

  function poolsPage(page) {
    const currency = pageEvent(page).currency || "RM";
    const rows = page.entries.map(item => {
      // A guaranteed pool shows the guarantee with the raw SDL amount in
      // brackets until wagering overtakes it.
      const actual = item.actual_amount == null ? "" : ` (${wholeMoney(item.actual_amount)})`;
      return `<div class="pool-row"><strong>${esc(item.pool_label)}</strong><span class="money">${esc(money(item.amount, currency) + actual)}</span><span>${item.carry_in ? esc(money(item.carry_in, currency)) : "—"}</span></div>`;
    }).join("");
    return `${title(page)}<div class="pool-table"><div class="pool-head"><span>Pool</span><span>Pool total</span><span>Carry-in</span></div><div class="pool-body" style="grid-template-rows:repeat(${Math.max(page.entries.length, 1)},1fr)">${rows}</div></div>`;
  }

  function resultsPage(page) {
    const currency = pageEvent(page).currency || "RM";
    const finishPositions = (page.finish?.positions || []).slice(0, 4);
    const finishRunners = new Set(finishPositions.flatMap(position => position.runners.map(item => String(item.runner))));
    const attachedPrices = new Set();
    const payoutsByRunner = new Map();
    const resultAmount = item => {
      const status=String(item.status||"").toUpperCase();
      let amount=item.amount==null?"—":money(item.amount,currency);
      if(status==="REFUNDED") amount="REFUNDED";
      else if(status==="NO_PRICE") amount="NO PRICE";
      else if(status==="CARRYOVER") amount="";
      const carry=[];
      if(item.carry_add!=null) carry.push(`Carry add ${money(item.carry_add,currency)}`);
      if(item.carryout!=null) carry.push(`Carryover ${money(item.carryout,currency)}`);
      return carry.length ? [amount,...carry].filter(Boolean).join(" · ") : amount;
    };
    const finishAmount = item => {
      const status = String(item.status || "").toUpperCase();
      if (status === "REFUNDED") return "REFUND";
      if (status === "NO_PRICE") return "NO PRICE";
      return item.amount == null ? "—" : shortMoney(item.amount);
    };
    page.prices.forEach((item, index) => {
      if (!['WIN', 'PLC'].includes(String(item.pool_code || '').toUpperCase()) || !item.combination) return;
      const runners = String(item.combination).split(/[,/]/).map(value => value.trim()).filter(value => finishRunners.has(value));
      if (!runners.length) return;
      attachedPrices.add(index);
      runners.forEach(runner => {
        const payouts = payoutsByRunner.get(runner) || [];
        payouts.push({pool_code:String(item.pool_code || '').toUpperCase(), amount:finishAmount(item)});
        payoutsByRunner.set(runner, payouts);
      });
    });
    const positions = finishPositions.map(position => {
      const runners = position.runners.map(item => item.runner + (item.entry || ""));
      const payouts = position.runners.flatMap(item => payoutsByRunner.get(String(item.runner)) || []);
      const win = payouts.filter(item => item.pool_code === 'WIN').map(item => item.amount).join(' / ');
      const place = payouts.filter(item => item.pool_code === 'PLC').map(item => item.amount).join(' / ') || '—';
      const winClass = !win ? " empty" : win.length > 6 ? " long" : "";
      const placeClass = place === '—' ? " empty" : place.length > 6 ? " long" : "";
      return `<div class="finish-position"><strong>${esc(runners.join(", "))}</strong><span class="finish-price${winClass}">${esc(win)}</span><span class="finish-price${placeClass}">${esc(place)}</span></div>`;
    }).join("");
    const remainingPrices = page.prices.filter((item, index) => !attachedPrices.has(index));
    const rows = remainingPrices.map(item => {
      const amount=resultAmount(item);
      const count=item.collapsed_count>1?`${item.collapsed_count} combinations`:"";
      // A Pick pool with too many winning selections shows their count alone.
      const combo=item.combination
        ? `${resultCombinationSlots(item.combination)}${count?`<small>${esc(count)}</small>`:""}`
        : esc(count);
      return `<div class="price-row"><strong>${esc(item.pool_label)}</strong><span class="combo">${combo}</span><span class="money textual">${esc(amount)}</span></div>`;
    });
    const notes=[];
    if(page.substitute_runner) notes.push(`Substitute: ${page.substitute_runner}`);
    if(page.scratched_runners?.length) notes.push(`Scratched: ${page.scratched_runners.join(", ")}`);
    if(page.refunded_runners?.length) notes.push(`Refunds: ${page.refunded_runners.join(", ")}`);
    if(page.dividends_pending && !page.no_race) {
      const pending = page.pending_pool_labels?.join(", ");
      notes.push(`Dividends pending${pending ? `: ${pending}` : ""}`);
    }
    const pageBadge = page.page_count > 1 ? `<div class="stake">Page <strong>${page.page} / ${page.page_count}</strong></div>` : `<span class="official-badge">${page.abandoned?"Abandoned":page.no_race?"No race":"Official"}</span>`;
    const resultMeta = `<div class="result-title-meta">${pageBadge}${notes.length?`<div class="result-title-notes">${notes.map(note=>`<div>${esc(note)}</div>`).join("")}</div>`:""}</div>`;
    const emptyFinish=page.no_race?`<div class="no-race-message">${page.abandoned?"ABANDONED":"NO RACE"}</div>`:"—";
    const emptyPrices=page.no_race
      ? '<div class="price-row"><span class="result-empty">No additional declared dividends</span></div>'
      : page.dividends_pending || page.more_to_come
        ? '<div class="price-row"><span class="result-empty">Dividends pending</span></div>'
        : '<div class="price-row"><span class="result-empty">No additional dividends</span></div>';
    const useTwoDividendBoxes = rows.length > 5 && window.innerWidth >= 1180 && window.innerHeight >= 600;
    const splitAt = useTwoDividendBoxes ? Math.ceil(rows.length / 2) : rows.length;
    const groups = useTwoDividendBoxes ? [rows.slice(0, splitAt), rows.slice(splitAt)] : [rows];
    const dividendCards = groups.map((group, index) => {
      const density=group.length>9?" very-dense":group.length>7?" dense":"";
      return `<div class="prices-card"><div class="price-list${density}" style="grid-template-rows:repeat(${Math.max(group.length,1)},1fr)">${group.join("")||emptyPrices}</div></div>`;
    }).join("");
    return `${title(page, resultMeta)}<div class="result-layout"><div class="finish-card"><div class="finish-head"><span>${pinnedPool ? "No." : "Runner"}</span><span>Win</span><span>Pla</span></div><div class="finish-list" style="grid-template-rows:repeat(${Math.max(finishPositions.length,1)},minmax(0,1fr))">${positions||emptyFinish}</div></div><div class="dividend-columns${groups.length > 1 ? " split" : ""}">${dividendCards}</div></div>`;
  }

  function recomPage(page) {
    const detail = page.message || "Waiting for the next complete cached page.";
    return `${title(page)}<div class="empty-state recom-fallback"><p>${esc(detail)}</p></div>`;
  }

  function isStandby() {
    return snapshot.standby ?? (!snapshot.assigned_venue && !snapshot.event?.track_name
      && !snapshot.event?.meet_name && !snapshot.pages?.length);
  }

  function updateLiveStatus() {
    if (isStandby()) {
      document.getElementById("updated").textContent = "Ready for racing";
      warning.hidden = true;
      warning.textContent = "";
      return;
    }
    const source=snapshot.data_source==="upstream-cache"?"Direct tote":"REcom";
    document.getElementById("updated").textContent = snapshot.last_update ? `${source} ${dateTime(snapshot.last_update)}` : `Waiting for ${source}`;
    const messages = [];
    if (snapshot.control_stale) messages.push(`${source} data stale · Showing last good cache from ${dateTime(snapshot.last_update)}`);
    warning.hidden = !messages.length;
    warning.textContent = messages.join(" · ");
  }

  function render() {
    const channel = snapshot.channel;
    const currentPage = visiblePage || snapshot.pages[pageIndex];
    const currentEvent = pageEvent(currentPage);
    const venue = currentEvent.track_name || currentEvent.meet_name || "";
    const standby = isStandby();
    root.classList.toggle("standby", standby);
    document.querySelector(".race-block").hidden = standby;
    // A TV cycling two venues colours each page by its own venue.
    root.style.setProperty("--accent", currentPage?.venue_accent || snapshot.venue_accent || venueAccent(venue, channel.accent));
    root.dataset.venue = venue;
    document.getElementById("channel-marker").textContent = channel.name || String(channel.id || "TV").toUpperCase();
    document.getElementById("venue").textContent = standby ? "RSTC" : venue || snapshot.assigned_venue || channel.name;
    const race = currentPage?.race_number ?? snapshot.current_race;
    document.getElementById("race-number").textContent = race ?? "—";
    const timingPage = currentPage && snapshot.pages.find(page => page.id === currentPage.id) || currentPage;
    updateCountdown(timingPage);
    updateLiveStatus();
    if (standby) {
      const logo = document.querySelector(".venue-brand img").src;
      screen.innerHTML = `<div class="empty-state standby-card"><img src="${esc(logo)}" alt="RSTC crest"><h2>Royal Sabah Turf Club</h2><p>No meeting currently assigned</p></div>`;
      document.getElementById("page-label").textContent = "Standby";
      document.getElementById("page-count").textContent = "";
      scheduleLayoutCheck();
      fitCellText();
      return;
    }
    if (!currentPage) {
      const message = snapshot.data_source==="upstream-cache"?"Waiting for direct tote data":"Waiting for REcom control";
      const detail = `GDI ${snapshot.gdi || "—"} · UDP receiver port ${snapshot.display_receiver_port || 1236}`;
      screen.innerHTML = `<div class="empty-state"><p>${esc(channel.name)}</p><h2>${esc(message)}</h2><span>${esc(detail)}</span></div>`;
      document.getElementById("page-label").textContent = "Awaiting race information";
      document.getElementById("page-count").textContent = "";
      scheduleLayoutCheck();
      return;
    }
    if (currentPage.type === "win") screen.innerHTML = probablePage(currentPage, false);
    else if (currentPage.type === "place") screen.innerHTML = probablePage(currentPage, true);
    else if (currentPage.type === "feature") screen.innerHTML = featurePage(currentPage);
    else if (currentPage.type === "pools") screen.innerHTML = poolsPage(currentPage);
    else if (currentPage.type === "results") screen.innerHTML = resultsPage(currentPage);
    else if (currentPage.type === "recom") screen.innerHTML = recomPage(currentPage);
    document.getElementById("page-label").textContent = currentPage.title;
    document.getElementById("page-count").textContent = [snapshot.gdi ? `GDI ${snapshot.gdi}` : "",
      currentPage.display_parts > 1 ? `${currentPage.display_part}/${currentPage.display_parts}` : ""].filter(Boolean).join(" · ");
    scheduleLayoutCheck();
    // Fit before the first paint so a cut-off value is never visible, then
    // again once the compact-layout check has settled.
    fitCellText();
  }

  // Combinations, amounts, pool labels, page headings and the venue name
  // always stay on one complete line: rather than wrapping or being cut off
  // with "…", text too wide for its cell is drawn at a smaller size.
  const FIT_SELECTOR = ".combo, .amount, .money, .finish-price, .finish-position strong, .pool-row span, .pool-row strong, .price-row strong, .pool-head span, .finish-head span, .total-bar strong, .screen-title h2, .result-title-notes > div, .no-race-message, .result-empty";
  const FRAME_FIT_SELECTOR = "#venue, footer span";
  function fitCellText() {
    const cells = [...screen.querySelectorAll(FIT_SELECTOR + (pinnedPool ? ", .runner" : "")), ...document.querySelectorAll(FRAME_FIT_SELECTOR)];
    const numberSlots = cell => cell.matches(".combo") ? [...cell.querySelectorAll(".combo-number,.combo-separator")] : [];
    const overflowing = cell => cell.clientWidth && (cell.scrollWidth > cell.clientWidth + 1
      || numberSlots(cell).some(slot => slot.scrollWidth > slot.clientWidth + 1));
    cells.forEach(cell => { cell.style.fontSize = ""; });
    if (pinnedPool) {
      // Embedded tote tiles are half-height. Width-only fitting misses text
      // taller than its row (and previously reported those rows as unclipped).
      cells.forEach(cell => {
        const row = cell.closest(".probable-row, .pool-row, .price-row, .finish-position");
        if (!row) return;
        const style = getComputedStyle(row);
        const height = row.clientHeight - parseFloat(style.paddingTop) - parseFloat(style.paddingBottom);
        const size = parseFloat(getComputedStyle(cell).fontSize);
        if (size > height * .9) cell.style.fontSize = `${Math.max(8, height * .9)}px`;
      });
    }
    // Cells sharing a row (the total bar's pool total and carry-in) give each
    // other room as they shrink, so fit again until nothing overflows.
    for (let pass = 0; pass < 4; pass += 1) {
      const wide = cells.filter(overflowing);
      if (!wide.length) break;
      wide.forEach(cell => {
        const size = parseFloat(getComputedStyle(cell).fontSize);
        const ratio = Math.min(cell.clientWidth / Math.max(1, cell.scrollWidth),
          ...numberSlots(cell).map(slot => slot.clientWidth / Math.max(1, slot.scrollWidth)));
        cell.style.fontSize = `${Math.max(8, Math.floor(size * ratio * 0.97))}px`;
      });
    }
    // Also a cell pushed past the edge of its card or panel, which hides it.
    const outside = cell => {
      const box = cell.closest((pinnedPool ? ".finish-position, .price-row, .pool-row, " : "")
        + ".finish-card, .prices-card, .pool-table, .probable-row, .total-bar, .screen, footer, header");
      if (!box) return false;
      const inner = cell.getBoundingClientRect(), outer = box.getBoundingClientRect();
      return inner.width > 0 && (inner.left < outer.left - 1 || inner.right > outer.right + 1
        || (pinnedPool && (inner.top < outer.top - 1 || inner.bottom > outer.bottom + 1)));
    };
    const clipped = cells.filter(cell => overflowing(cell) || outside(cell))
      .map(cell => cell.id || cell.className || cell.tagName.toLowerCase());
    // Read by the layout check: text still too wide even at the smallest size.
    root.dataset.clipped = String(clipped.length);
    root.dataset.clippedCells = clipped.join(" ");
    root.dataset.viewport = `${window.innerWidth}x${window.innerHeight}`;
  }

  function scheduleLayoutCheck() {
    root.classList.remove("force-compact");
    if (layoutFrame) clearTimeout(layoutFrame);
    layoutFrame = setTimeout(() => {
      const header = root.querySelector(".display-header");
      const overflowing = screen.scrollWidth > screen.clientWidth + 1 || screen.scrollHeight > screen.clientHeight + 1;
      root.classList.toggle("force-compact", overflowing);
      fitCellText();
      setTimeout(() => {
        root.dataset.overflow = String(
          screen.scrollWidth > screen.clientWidth + 1
          || screen.scrollHeight > screen.clientHeight + 1
          || header.scrollWidth > header.clientWidth + 1
        );
      }, 0);
    }, 0);
  }

  function applyIncoming(incoming) {
    const firstSnapshot = snapshot === null;
    serverClockOffset = Number(incoming.server_time || 0) * 1000 - Date.now();
    const nextPage = incoming.pages?.[0] || null;
    const rotationChanged = incoming.rotation_key !== rotationKey;
    const valuesChanged = incoming.data_revision !== dataRevision;
    snapshot = incoming;
    if (firstSnapshot || rotationChanged || (!visiblePage && !isStandby())) {
      // The console may mix venues on one GDI, switching every few seconds.
      // Follow each switch at once, but remember where each venue's rotation
      // stood so that returning to it continues instead of restarting at its
      // first page (which would starve the later pages).
      if (rotationKey && visiblePage) {
        rotationMemory.delete(rotationKey);
        rotationMemory.set(rotationKey, {id: visiblePage.id, shownMs: Date.now() - pageChangedAt});
        if (rotationMemory.size > 24) rotationMemory.delete(rotationMemory.keys().next().value);
      }
      rotationKey = incoming.rotation_key;
      dataRevision = incoming.data_revision;
      pageIndex = 0;
      const pages = incoming.pages || [];
      const memory = rotationMemory.get(rotationKey);
      const resumeAt = memory ? pages.findIndex(page => page.id === memory.id) : -1;
      if (resumeAt >= 0) {
        // A page cut short by the switch is shown again; one that had most
        // of its slot is followed by the next page.
        const duration = Math.max(1000, Number(incoming.page_duration_ms || 10000));
        pageIndex = memory.shownMs >= duration / 2 ? (resumeAt + 1) % pages.length : resumeAt;
      }
      visiblePage = pages[pageIndex] || nextPage;
      pageChangedAt = Date.now();
      render();
    } else if (valuesChanged) {
      // Official declarations must update immediately, even during a held
      // rotation slot. Preserve its timer and identity across a 1 -> 2 page
      // dividend split; other venue/race results cannot replace this page.
      if (visiblePage?.type === "results") {
        const resultId = id => String(id || "").replace(/:dividends:\d+$/, "");
        const pages = incoming.pages || [];
        const latest = pages.find(page => page.id === visiblePage.id)
          || pages.find(page => page.type === "results"
            && resultId(page.id) === resultId(visiblePage.id));
        if (latest && JSON.stringify(latest) !== JSON.stringify(visiblePage)) {
          visiblePage = latest;
          pageIndex = pages.indexOf(latest);
          render();
        }
      }
      // Probable values stay held until their slot ends. Result declarations
      // above are the exception: they update in place without resetting it.
      dataRevision = incoming.data_revision;
      updateLiveStatus();
    } else {
      updateLiveStatus();
    }
  }

  async function refresh() {
    if (refreshInFlight) return;
    refreshInFlight = true;
    try {
      const response = await fetch(`${displayEndpoint}?t=${Date.now()}${previewQuery}`, {cache:"no-store"});
      if (!response.ok) throw new Error(`HTTP ${response.status}`);
      applyIncoming(await response.json());
    } catch (error) {
      warning.hidden = false;
      warning.textContent = "Display server unavailable · Retrying automatically";
    } finally {
      refreshInFlight = false;
    }
  }

  function rotatePage() {
    const duration = Math.max(1000, Number(snapshot?.page_duration_ms || 10000));
    const pages = snapshot?.pages || [];
    if (!pages.length || Date.now() - pageChangedAt < duration) return;
    // Continue after the page on screen even if the list changed meanwhile.
    // A page that has left the list is replaced by whatever now occupies
    // its slot.
    const current = visiblePage ? pages.findIndex(page => page.id === visiblePage.id) : -1;
    pageIndex = current >= 0 ? (current + 1) % pages.length : pageIndex % pages.length;
    const next = pages[pageIndex];
    // A lone page is redrawn once per slot so its held values catch up, but
    // only when they actually changed.
    const unchanged = next === visiblePage || JSON.stringify(next) === JSON.stringify(visiblePage);
    visiblePage = next;
    pageChangedAt = Date.now();
    if (!unchanged) render();
  }

  function tickClock() {
    document.getElementById("clock").textContent = new Date().toLocaleTimeString("en-MY", {hour:"2-digit", minute:"2-digit", hour12:false});
    if (snapshot) {
      const currentPage = visiblePage || snapshot.pages[pageIndex];
      const timingPage = currentPage && snapshot.pages.find(page => page.id === currentPage.id) || currentPage;
      updateCountdown(timingPage);
    }
  }
  normalizeRaceHeaderMarkup();
  tickClock();
  setInterval(tickClock, 1000);
  setInterval(rotatePage, 500);
  refresh();
  setInterval(refresh, 1000);
  window.addEventListener("resize", () => {
    if (resizeFrame) cancelAnimationFrame(resizeFrame);
    resizeFrame = requestAnimationFrame(() => {
      if (snapshot) render();
    });
  });
})();
