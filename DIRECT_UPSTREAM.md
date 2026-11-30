# Direct upstream display

`Start.bat` defaults to `TOTE_DISPLAY_SOURCE=upstream`. The updated capture
proxy still forwards the original TCP bytes to REcom, then asynchronously
tees complete incoming frames to our loopback UDP `1237` receiver. REcom
continues initializing the tote connection and feeding old VGS. Our display
does not depend on REcom's rendered UDP values in this mode.

## What is supported

- Verified upstream drawing pages reuse the existing venue/date/race cache,
  decoding explicit zeroes, dashes, favourite styles, combinations, totals,
  carry-ins and official results. Invalid or empty pages cannot erase good data.
- Venue/GDI assignments follow complete upstream pages. Our fixed 10-second
  Win, Place, exotic, Pool Totals rotation and results takeover are unchanged;
  value refreshes do not reset its timer. Current pool filters/labels still apply.
- HK Local and HK Direct remain separate cache/pool identities. Local displays
  as `RSTC HK Hap val` or `RSTC HK sha Tin` when verified track metadata exists;
  direct displays as `RSTC HK ESI`. Unknown track metadata is not guessed.
- Existing SDL supplements remain for actual guarantee wagers and available
  ESI totals/probables. Track selection uses verified upstream metadata and
  never substitutes local totals for ESI totals.
- REcom UDP `1236` remains diagnostic-only, with duplicate `*.recom.jsonl`
  logging and REcom-log cleanup disabled in upstream mode. Existing logs are
  left untouched; the REcom display fallback enables its normal capture again.
  Raw upstream HK market odds
  and binary financial records are also diagnostic-only until units and pool
  mappings are verified. This update does not claim full standalone protocol
  coverage or synthesize missing values from those records.

## Activate safely

1. At a planned pause, stop REcom before restarting its inline proxy. Do not
   restart the proxy mid-race. If installed elsewhere, replace the entire
   portable capture folder with this project's updated portable package.
2. Start `tools\recom-upstream-capture\Start.bat`, then start the same REcom
   instance using its existing reviewed loopback configuration. No extra CSN
   client or new tote connection is introduced.
3. Start the display project's `Start.bat`. The panel identifies the upstream
   receiver, cached venue/race coverage, stale state and diagnostic limitations.
4. Open fullscreen browsers separately with `Start VGS Displays.bat`. Check
   old VGS, the upstream display and carry-ins/results against an active race.

The tee requires the proxy and display on the same PC. It is nonblocking and
independent of raw logging: missing display clients or full logging queues
must not delay REcom. UDP can lose frames; sequence-gap recovery clears partial
assemblies and retains complete last-good pages. Normal stale warnings remain.
No production REcom configuration is edited automatically.

## Startup restoration and offline audit

Before listening, the display replays current Kuala Lumpur calendar-day
`*.upstream.jsonl` captures from `data\captures` and
`tools\recom-upstream-capture\captures` (including one subfolder level).
Set `TOTE_UPSTREAM_CAPTURE_DIR` for another directory. Replay is limited to
128 files and 200 MiB, preserves per-session frame order, skips malformed
records and writes no duplicate captures. Previous-day pages do not reappear.
If there are no valid pages today, a waiting screen is expected until live
data arrives. Keep bounded captures available locally for restart restoration.

Offline inspection opens no live sockets and writes no capture files:

```powershell
.\.venv\Scripts\python.exe -B tools\replay_upstream.py data\captures --day 2026-10-07
```

The ordinary raw capture 200 MiB/run cap and retention behaviour are unchanged.
Historical proxy captures still need manual archival; this update does not
delete them or add high-volume duplicate raw logs.

## Display-only rollback

Stop only the display server, then run `Start REcom Display Fallback.bat`.
This selects the existing rendered REcom UDP/cache path. Keep the proxy and
REcom running; do not restore/repoint their TCP configuration for this fallback.
To return to upstream mode, stop that display server and use `Start.bat`.
An explicit `TOTE_DISPLAY_SOURCE=recom` environment override also remains valid.
