# REcom upstream live capture and forward

This opt-in tool captures the raw TCP stream **before REcom receives it**, while
forwarding bytes to REcom unchanged. It also captures REcom's requests to the tote.
It does not read or replay the display application's `*.recom.jsonl` files.

```text
198.51.100.13:9999 <--> 127.0.0.1:19991 --+
                                       +--> REcomDC --> old VGS
198.51.100.14:9999 <--> 127.0.0.1:19992 --+
                    raw capture here --> loopback UDP 1237 --> our display cache
```

REcom still sends its own initialization, TIF/CSN identity, requests and replies.
This tool does not invent protocol messages or establish an independent tote client.
It now also tees complete upstream frames to our display's local UDP `1237`
receiver after successful forwarding. The display decodes verified drawing
pages into its independent venue/race cache, including results and carry-ins.
Unverified raw market odds and binary financial fields remain diagnostic-only.
This is not a standalone tote client: REcom must still connect through the proxy.

## What was confirmed from the supplied REcom folder

`D:\REcom_and_REcomDC_exe_v3\REcom01.cfg` lists the two upstream servers above,
CSN 13, and the existing video outputs on UDP 1235 and 1236. The October 5 log
contains `TCPS` connection messages on port 9999. `REcom33_sample.cfg` and the
V3.35 changelog explicitly support `Server01=IP:port`, allowing separate local
listeners without changing the UDP video outputs, CSN or serial-port settings.

The two addresses are not proven to be SD-WAN primary/backup by those files.
The supplied log includes connection failures and initialization retries; switching
addresses alone is not proof of healthy failover.

## Safe checks first

Run on the **same VGS PC as REcomDC**. This folder is now self-contained: it includes
the official CPython 3.14.8 Windows x64 embeddable runtime. No installed Python,
copied `.venv`, main Tote SDL Display project, Apache, admin packet driver, pip,
extra packages or Internet access is needed to launch it on Windows 10/11 x64.
The Python license, source URL and verified checksum are in `runtime/PROVENANCE.md`.

Copy the **entire `recom-upstream-capture` folder**, including `runtime`, to any
writable folder on the REcom PC, or extract `REcom Upstream Capture Portable.zip`.
Do not run directly inside the ZIP. Double-click `Check.bat`, then `Test.bat`.
All launchers resolve their paths relative to themselves, even when the folder or
drive letter changes. The private runtime ignores system Python, PYTHONHOME and
PYTHONPATH. The main display application's Python setup is not changed.

- `Check.bat`: validate and print configuration. Opens no sockets.
- `Test.bat`: run 21 forwarding tests, 4 display-tee tests and 6 portable packaging tests against dummy
  loopback servers and temporary files, including relocation without system Python.
  Does not connect to either tote host or change production settings.
- `Prepare REcom Config.bat`: asks for the actual `REcom01.cfg` path, or accepts
  that file dragged onto the BAT. It generates
  `REcom01-capture-candidate.cfg` in this tools folder. Creates a new file only,
  refusing an existing destination or an unexpected upstream configuration.
  Only Server01/Server02 are changed; all other bytes remain intact.
  An initial candidate generated from the supplied October 5 configuration is also
  included. Compare it to the actual live configuration before using it; the helper
  refuses to overwrite that existing candidate. To generate a differently named
  candidate, use the command shown below.
- `Start.bat`: asks for confirmation, then opens the console capture-forwarder.
  It does **not** start REcom or apply the candidate configuration.

Listeners bind loopback only. Both must bind successfully before accepting clients.
Occupied ports cause startup to fail; the tool never takes over another listener.
No tote connection is opened until a REcom client connects to a local listener.
There is at most one live session per route, preventing extra clients on that route.
The proxy makes no independent host probes and does not choose when to fail over;
REcom retains that choice. No Windows firewall/hosts-file changes are needed.

## Activation: planned REcom restart required

This is an **inline proxy, not passive sniffing**. It cannot attach to a connection
REcom already has open. Changing REcom's upstream requires a maintenance window;
a short interruption to old VGS updates is possible. Closing/crashing this proxy
while REcom uses it disconnects that feed. Do not activate mid-race.

1. Verify that the supplied REcom folder is the folder actually used by the running
   REcomDC shortcut/process. Do not repoint a different or second instance.
2. Run the checks/tests above and prepare the candidate. Review it:

   ```ini
   [PCTIP]
   Server01=127.0.0.1:19991
   Server02=127.0.0.1:19992
   ```

3. At a planned pause, stop the existing REcomDC instance. Save a separately named
   backup of its actual `REcom01.cfg` before replacing it with the candidate.
   Never start another instance with the same CSN as a test.
4. Start this tool with `Start.bat` and check that it reports both local listeners.
5. Start the original REcomDC instance using the reviewed candidate as its
   `REcom01.cfg`. Keep CSN and video outputs unchanged.
6. Check REcom host/status and verify old VGS and the new display still receive
   data. The capture console should show an active session and increasing logged
   bytes. If it fails to initialize, **roll back**, rather than guessing handshake
   changes or launching extra upstream clients.

Local tests verify byte-transparent forwarding, not the live tote handshake or any
embedded-address requirements. Live compatibility remains to be confirmed during
that planned test. The console shows connection/forwarding error counts and the last
error; capture alone does not prove initialization or old VGS output is healthy.

Rollback: stop REcomDC, restore its backed-up original configuration with
`Server01=198.51.100.13` and `Server02=198.51.100.14`, restart that same instance, then
stop this proxy. Stopping the proxy first interrupts the inline connection.
No production REcom configuration is automatically edited by any of these tools.

If you need literally no REcom restart, use passive packet capture instead;
that is a different workflow and is not performed by this tool.

## Direct display tee and deployment

`proxy_config.json` enables `"display_forward": ["127.0.0.1", 1237]`.
Only loopback is allowed. This port must match `TOTE_UPSTREAM_UDP_PORT` in the
display application. The proxy and display must run on the same PC.
The display tee has a separate bounded queue (4 MiB / 2048 chunks), worker and
non-blocking UDP socket. A stopped display, queue overflow or send failure
cannot hold up TCP forwarding. Sequence gaps are reported to the receiver,
which clears incomplete page assemblies and waits for another complete page.
UDP is best-effort; last-good cache and stale warnings cover interruptions.

Updating a proxy already in use requires a planned restart: stop REcom first,
start the updated proxy, then start that same REcom instance. Keep its existing
reviewed loopback configuration. Do not close the proxy beneath a running
REcom connection. Copy/extract the entire updated portable folder, not just
`capture_proxy.py`; `display_publisher.py` and `upstream_wire.py` are required.

Launch the display project's `Start.bat` afterwards. It no longer launches
fullscreen browsers; use `Start VGS Displays.bat` separately. For a display-only
rollback, stop the display server and use `Start REcom Display Fallback.bat`.
Leave the proxy and REcom running unchanged.

## Capture location and disk limits

```text
recom-upstream-capture\captures\YYYYMMDD-HHMMSS-unique-id\
  0001.upstream.jsonl
  0002.upstream.jsonl
  ...
```

Settings in `proxy_config.json`: 20 MiB segments, **200 MiB total per run**, an
8 MiB / 4096-record bounded queue, and a quiet status line every 5 seconds.
No per-packet console spam. Writes use one persistent buffered file handle per
segment with short flush intervals. No historical captures are deleted/overwritten.
The cap is **per launch**, not cumulative across multiple runs; retained runs need
manual archiving/removal when no longer required. The application's existing
`*.recom.jsonl` capture retention does not manage this separate subfolder.
`log_directory` is now `captures`, relative to `proxy_config.json`, so capture files
travel with the portable folder. Existing captures at the previous
`D:\Tote SDL Display\data\captures\upstream-tcp` location are not moved or deleted.
If you prefer that location, set `log_directory` to `../../data/captures/upstream-tcp`
when the tool is installed under the display project's `tools` folder; an explicit
absolute output path also works. A custom absolute path is naturally not portable.

Forwarding and logging have different failure rules:

- TCP sends preserve byte order and use normal socket backpressure. Receive buffers
  are bounded at 64 KiB per direction. No arbitrary idle timeout cuts off a healthy feed.
- Logging uses a separate worker. If the queue fills, only capture records are
  dropped. Missing sequence numbers and byte offsets expose these capture gaps.
- At the size cap or a disk error, capture is disabled for the rest of that run;
  forwarding continues. The console reports `CAPTURE INCOMPLETE`, a reason and drop
  counts. Logging failure is not silently treated as a complete capture.
- Normal Ctrl+C shutdown closes sessions and attempts to drain the queue for up to
  10 seconds. Force-killing/closing the window can lose the buffered capture tail.
  A disk failure may also lose buffered lines or leave a partial final JSON line.
  Counters indicate writes accepted by the buffer, not crash-proof durable storage.

Each raw record includes Kuala Lumpur timestamp, session/route, direction, byte
offset, byte count and base64 bytes. Connection events include endpoints and errors;
close events include received/forwarded byte counters. `bytes` records describe bytes
received by the proxy; a subsequent send failure may mean not all were delivered.
TCP receive chunks are **not** tote-protocol messages. Reassemble by session and
direction before decoding; do not assume one JSON line is one complete message.

Captures can contain proprietary/internal traffic. Treat them as sensitive, do not
publish them or print raw payloads into shared support logs.

## Inspect a completed run

From the portable capture folder, substituting the actual run directory:

```powershell
& '.\runtime\python.exe' -B '.\capture_proxy.py' summary '.\captures\YOUR-RUN'
```

The summary reports byte counts per direction, malformed records, sequence/stream
gaps, connection errors and whether capture is incomplete. A missing orderly-stop
record marks the capture incomplete; it cannot prove there is no uncaptured tail.
Payloads are not printed. To prepare a candidate from a different actual REcom folder:

```powershell
& '.\runtime\python.exe' -B '.\capture_proxy.py' prepare-config 'X:\Actual REcom\REcom01.cfg' '.\NEW-candidate.cfg'
```

No changes to the tote display application's inputs, routes, launchers, settings or
SDL connection are made. This is an independent diagnostic tool only.

For automated BAT checks only, set `CAPTURE_NO_PAUSE=1` to skip the final keypress;
the exit code is preserved. `Start.bat` still requires its inline-proxy confirmation.
Start the capture **before** starting REcom with the reviewed local-server settings.
REcom is still required: this portability update does not replace its handshake or
make the tool a standalone tote client. Do not replace/restart a running inline
capture tool while REcom depends on it; plan a pause and follow the rollback procedure.
