(() => {
  const content = document.getElementById("race-content");
  const warning = document.getElementById("racing-warning");
  const esc = value => String(value ?? "").replace(/[&<>"']/g, char => ({"&":"&amp;", "<":"&lt;", ">":"&gt;", '"':"&quot;", "'":"&#39;"}[char]));
  let inFlight = false;
  let rendered = null;
  const clock = seconds => seconds ? new Date(seconds * 1000).toLocaleTimeString("en-MY", {hour:"2-digit",minute:"2-digit",hour12:false,timeZone:"Asia/Kuala_Lumpur"}) : "—";
  function fitText() {
    content.querySelectorAll(".runner-row").forEach(row => {
      row.style.fontSize = "";
      const natural = parseFloat(getComputedStyle(row).fontSize);
      // Keep both jockey/trainer lines and reserve/scratch notes inside the
      // allocated row on compact TV viewports, without dropping runners.
      row.style.fontSize = `${Math.max(5, Math.min(natural, (row.clientHeight - 6) / 2.2))}px`;
    });
    content.querySelectorAll(".horse-name,.connection,.horse-status,.race-details h3").forEach(element => {
      element.style.fontSize = "";
      let size = parseFloat(getComputedStyle(element).fontSize);
      while (element.scrollWidth > element.clientWidth + 1 && size > 5) {
        size -= .5;
        element.style.fontSize = `${size}px`;
      }
    });
  }
  function render(payload) {
    const context = payload.context;
    const info = payload.racing;
    document.getElementById("hk-track").textContent = context.venue;
    document.getElementById("hk-race").textContent = context.race_number ?? "—";
    document.getElementById("meeting-date").textContent = `${context.meeting_date} · CURRENT HK LOCAL RACE`;
    const messages = [];
    if (context.race_number != null && context.tote_stale) messages.push("HK Local data stale · Holding last confirmed race");
    if (info.state === "stale") messages.push(info.message);
    warning.textContent = messages.join(" · ");
    warning.hidden = !messages.length;
    document.getElementById("runner-updated").textContent = info.updated_at ? `Updated ${clock(info.updated_at)}` : "Race controlled by HK Local";
    const signature = JSON.stringify([context.meeting_date,context.venue_code,context.race_number,info.race,info.state]);
    if (signature === rendered) return;
    rendered = signature;
    const race = info.race;
    if (!race || race.number !== context.race_number) {
      content.innerHTML = `<div class="racing-empty"><h2>${context.race_number == null ? "Ready for Hong Kong racing" : `Race ${esc(context.race_number)} runner information`}</h2><p>${esc(info.message)}.</p><p>Tote panels continue independently.</p></div>`;
      return;
    }
    const post = /^\d{2}:\d{2}/.test(race.post_time) ? race.post_time.slice(0,5) : /^\d{4}-/.test(race.post_time) ? clock(Date.parse(race.post_time)/1000) : "";
    const facts = [["Distance",race.distance ? `${race.distance}m` : ""],["Class",race.class],["Post",post],["Going",race.going],["Course",race.course]].filter(([,value]) => value);
    content.innerHTML = `<div class="race-details"><h3>${esc(race.name || `Race ${race.number}`)}</h3><div class="race-facts">${facts.map(([key,value]) => `<span>${esc(key)} <b>${esc(value)}</b></span>`).join("")}</div></div>
      <div class="runner-head"><span>No.</span><span>Horse</span><span>Jockey / Trainer</span><span class="draw">Draw</span><span class="weight">Wt.</span></div>
      <div class="runner-list" style="--runner-count:${race.runners.length}">${race.runners.map(runner => {
        // Only explicit status words are styled; numeric/unknown codes are
        // not guessed to mean scratched, and refunds are not scratch flags.
        const scratched = ["SCRATCHED","WITHDRAWN"].includes(String(runner.status).toUpperCase());
        const status = scratched ? runner.status : runner.reserve ? "Reserve" : "";
        return `<div class="runner-row${scratched ? " scratched" : ""}"><span class="runner-no">${esc(runner.number)}</span><div><span class="horse-name">${esc(runner.name)}</span>${status ? `<span class="horse-status">${esc(status)}</span>` : ""}</div><div><span class="connection">${esc(runner.jockey || "—")}</span><span class="connection">${esc(runner.trainer || "—")}</span></div><span class="draw">${esc(runner.draw ?? "—")}</span><span class="weight">${esc(runner.weight || "—")}</span></div>`;
      }).join("")}</div>`;
    requestAnimationFrame(fitText);
  }
  async function refresh() {
    if (inFlight) return;
    inFlight = true;
    try {
      const response = await fetch("/api/hkjc", {cache:"no-store"});
      if (!response.ok) throw new Error("Unavailable");
      render(await response.json());
    } catch (_error) {
      warning.hidden = false;
      warning.textContent = "Display server unavailable · Retrying automatically";
    } finally { inFlight = false; }
  }
  function tick() { document.getElementById("hk-clock").textContent = clock(Date.now()/1000); }
  tick(); refresh();
  setInterval(tick,1000);
  setInterval(refresh,1000);
  window.addEventListener("resize",fitText);
})();
