(() => {
  const mosaic = document.getElementById("mosaic");
  const empty = document.getElementById("empty-state");
  const tiles = new Map();
  let refreshInFlight = false;

  function sendPayload(tile) {
    const frame = tile.querySelector("iframe");
    if (!tile.venuePayload || !frame?.contentWindow) return;
    frame.contentWindow.postMessage({
      type: "venue-display-payload",
      venue_key: tile.dataset.view,
      payload: tile.venuePayload,
    }, window.location.origin);
  }

  function arrange(active) {
    mosaic.className = `mosaic count-${active.length}`;
    tiles.forEach(tile => tile.classList.remove("active", "slot-1", "slot-2", "slot-3", "slot-4"));
    active.forEach((tile, index) => tile.classList.add("active", `slot-${index + 1}`));
    empty.querySelector("strong").textContent = active.length ? "" : "No active venues";
    empty.querySelector("span").textContent = active.length ? "" : "Waiting for REcom venue control";
  }

  async function refresh() {
    if (refreshInFlight) return;
    refreshInFlight = true;
    try {
      const response = await fetch(`/api/display-venues?t=${Date.now()}`, {cache:"no-store"});
      if (!response.ok) throw new Error(`HTTP ${response.status}`);
      const payload = await response.json();
      const wanted = new Set(payload.views.map(view => view.id));
      tiles.forEach((tile, id) => {
        if (!wanted.has(id)) {
          tile.remove();
          tiles.delete(id);
        }
      });
      const active = payload.views.map(view => {
        let tile = tiles.get(view.id);
        if (!tile) {
          tile = document.createElement("section");
          tile.className = "display-tile";
          tile.dataset.view = view.id;
          const label = document.createElement("strong");
          label.className = "tile-label";
          const frame = document.createElement("iframe");
          frame.title = `${view.venue} tote display`;
          frame.src = view.url;
          frame.addEventListener("load", () => sendPayload(tile));
          tile.append(label, frame);
          mosaic.insertBefore(tile, empty);
          tiles.set(view.id, tile);
        }
        tile.venuePayload = view.payload;
        tile.querySelector(".tile-label").textContent = view.venue;
        sendPayload(tile);
        return tile;
      });
      arrange(active);
    } catch (_error) {
      arrange([...tiles.values()]);
      if (!tiles.size) empty.querySelector("span").textContent = "Display server unavailable · Retrying automatically";
    } finally {
      refreshInFlight = false;
    }
  }

  arrange([]);
  window.addEventListener("message", event => {
    if (event.origin !== window.location.origin || event.data?.type !== "venue-display-ready") return;
    const tile = tiles.get(event.data.venue_key);
    if (tile) sendPayload(tile);
  });
  refresh();
  setInterval(refresh, 3000);
})();
