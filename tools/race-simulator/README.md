# Race Simulator

Officiate simulated meetings on all three GDIs and watch how the display
windows behave from race to race. Double-click `Start.bat`.

It starts an isolated copy of the Tote Display server, opens a control panel
in your browser and opens the three public 4:3 TV windows (TV7–TV9) along the
bottom of the screen. Nothing touches the live ports or the live `data\`
folder.

| Endpoint | Address |
| --- | --- |
| Control panel | `http://127.0.0.1:18021/` |
| Display server | `http://127.0.0.1:18020/display/tv1` … `tv9`, `/display/all` |
| REcom UDP (simulated) | `127.0.0.1:11246` |
| SDL TCP (simulated actual pool totals) | `127.0.0.1:17012` |

Close the simulator window (or press Ctrl+C in it) to stop the feed, the TV
windows and the isolated server.

To open the panel and TVs from another device (phone, tablet, another PC),
use `Start on network.bat` instead and browse to the address it prints, e.g.
`http://203.0.113.19:18021/`. The panel has no login, so only do this on a
trusted network. `Start.bat` keeps everything on this PC only. Run only one simulator at a time: a second
copy would share the same ports.

## Officiating a race

Each card starts with these pools on (set in `DEFAULT_POOLS`), every other
pool off:

| Meeting | Pools on at start |
| --- | --- |
| Tambalang | FCT, TRF (RM500 guarantee), QAT (RM2,000 guarantee) |
| Hk Local Pool | FCT, TRF, QAT |
| 621Hk Direct | WIN, PLA, TFC (EXA), QPS |
| Selangor | WIN, PLA, FCT, TFC (EXA), TRF, TRIO; Pick 3 from races 1 and 4, Pick 4 from race 3 |

Each card is one meeting (venue) on a GDI. The defaults follow 27/9: Tambalang
on GDI 1, Selangor on GDI 3, and on GDI 2 a console mix of Hk Local Pool
(RSTC's own pool, 30 s per turn) and the commingled 621Hk Direct pool (10 s per
turn). HK Direct's SDL meeting is `RSTC HK ESI`, as on the live feed. The
simulator sends its SDL Win/Place probables and its Exacta, Forecast and QPS
grids from the bets placed; QPS uses each pair's fair price. As on the real
display, HK Direct's probables and Pool Totals come from SDL and its results
from REcom. The console sends only the venue on air, while the
others keep racing in the background; the card says which one is on air and
when the console switches. As on the real display, each GDI n has three
screens: TV n (main venue), TV n+3 (mixed venue) and TV n+6 (public).

- **Individual screens, one venue each** (*Open individual TVs (TV1–6)*,
  opened in two rows, or *Open split-view window*): TV2 keeps Hk Local Pool
  and TV5, GDI 2's mixed-venue screen, shows HK Direct. TV4 and TV6 stay empty
  until a venue is mixed onto GDI 1 or 3. Each card's preview is its venue's
  own screen.
- **Public screens** (*Open public TVs (TV7–9)*): TV7–TV9 show GDI 1–3 as
  sent, so TV8 shows one full cycle of each venue in turn (Win > Place >
  exotics > Pool Totals > results). Each card's readback says what its public
  screen is showing.

Use *Mix another venue onto this TV* / *Remove from this TV* and *On air for …
s* (Meeting setup) to build any mix.

1. **Betting open** – REcom sends Win, Place, the Odds page (Win/Pla totals and
   carry-ins), the enabled Lowest Probables pages and QAT's `Qat Pays` page
   with a live `N Minutes To Race` header. Odds drift and pools grow. Use
   −1 min / +1 min / Post now to move the post time.
2. **Close betting · race off** – the countdown header is dropped (as REcom
   does) and the odds freeze. The finishing-order form appears.
3. **Declare official result** – pick 1st–4th (or *Random finish by odds*).
   Dividends are suggested from the closing odds; edit any amount, selection
   or status (Refunded, No Price, Carryover) first, or tick *No race*. More
   than five dividend rows are split into `More to Come` parts sent
   *Result parts* seconds apart. The TV switches to results only when the
   final `End` part arrives.
4. **Next race ▸** – the next race opens with a fresh field and empty pools.
   As with REcom, a pool's probable page is only sent once it holds money:
   until the first bets arrive (*First bets … s after a race opens*, default
   30 s) only the empty Odds page goes out and the TV keeps the previous
   race's result on air. This is the moment to watch: the TV should then move
   straight to the new race's odds rotation.

*Amend result* re-declares the current race; the TV keeps the first result
until the amended one is complete, then replaces it entirely. *Restart
meeting at race 1* reopens betting, and the countdown makes the TV drop the
earlier result for that race. *Auto-officiate* runs the whole cycle
unattended with the betting/running/results durations shown.

## Guaranteed pools and carry-ins

Under *Pools & paging* each pool has:

- **Stake** (shown next to the pool name, not editable) – fixed like the
  tote's own pool set-up: Win/Place RM5, exotics RM2 as at Tambalang. Bets
  arrive one stake at a time, so totals climb in whole stakes (TRF RM514,
  526, 546 … as on 27/9), and each probable is the net pool divided by the
  stakes on that selection, so it moves in steps as bets land (QAT 1120, 560,
  373 …). An unbacked Win runner shows 0 and only backed combinations appear
  on Lowest Probables pages. REcom prints the stake in the Win/Place page
  titles and before each result dividend (`$2 Trf`); the display reads the
  exotic stake from those results (`RM2 TRF Lowest Probables`).

- **Actual** – the real wagered amount, sent over SDL (`PT`) every 2 seconds.
- **Guarantee** – REcom shows this total instead of the actual until wagering
  overtakes it. Tambalang starts with the 27/9 race 1 guarantees: TRF RM500
  and QAT RM2,000. The TV then shows e.g. `Pool total RM 2,000 (92)`.
- **Carry-in** – Win/Pla carry-ins travel on REcom's Odds page; exotic and
  QAT carry-ins in their own page footer. The TV shows it next to the pool
  total in the same style: `Pool total RM 597 · Carry-in RM 500`.
- **On** – any pool, Win and Place included, can be switched off: its pages,
  totals and dividends are no longer sent. The TV keeps the page it already
  has for a short while (REcom cannot withdraw a page) and drops it once the
  rest of the race has cycled about ten times without it, roughly 40 s here.
- **REcom shows** – the total REcom is currently sending, with the actual in
  brackets while a guarantee is holding.

The *SDL meeting name* (Meeting setup) must match the venue the way the live
feed does, e.g. `RSTC TAMBALANG 2023` for REcom's `Tambalang`.

## Pick pools

Pick 3, Pick 4 and Pick 6 run over several races, as on 26/9 at Toowoomba and
Belmont. Under *Pools & paging → Pick pool*, type each pool's first-leg races
(e.g. `1, 4` = Pick 3 on legs 1-3 and 4-6). Selangor starts with Toowoomba's
set-up: Pick 3 from races 1 and 4, Pick 4 from race 3.

- REcom and SDL send no Pick probables. The pool takes bets until its first leg
  goes off. Like REcom, the simulator lists it only on that race's Pool Totals
  page (`PICK-3`, which switches the Pool Totals page on), and SDL sends its
  total under that race (`P03`, `P04`). The TV keeps showing it on later legs
  until the last leg's result is out.
- The dividend comes with the last leg's result: `$2 Pk3 12-6-1 606.00`, and
  for Pick 4 REcom's two-row layout (`Pick-4` + selection, then `4 Out Of 4` +
  dividend).
- A scratched runner counts as a winner in its leg, so scratching runners
  multiplies the Pick 3 rows. The TV collapses them into one line, e.g.
  `2 - 2,5,7 - 4` with "3 combinations". Pick 4 then goes out without a
  selection, as REcom sent it on Toowoomba race 6.
- A pool nobody hits carries over (`Pk3 Carryover`).
- Pick 6's labels and SDL code (`P06`) are assumed; no capture has one.

## Other things worth trying

- Change the venue under *Meeting setup* to mimic the console switching a GDI
  to another meeting. The TV keeps the old venue for up to 60 s in case the
  console is only starting a mix, then follows.
- Mix a venue onto a TV midway through a meeting, or remove it again, with a
  long *On air for … s* for the second venue: the display recognises the mix
  as soon as the first venue comes back, and ends it once the removed venue
  has missed a few turns.
- Untick **Feed** to silence REcom and SDL on one GDI; the TV keeps its last
  pages and turns stale after 60 seconds.
- Scratch runners, enable QPS/TRIO/DBL, or turn on REcom's own Pool Totals
  page. Live REcom sent one on 26/9 but not on 27/9, so it is off by default.
  The TV shows a Pool Totals page either way, built from the totals REcom and
  SDL send.
- Watch a page while its values change: the TV holds the page as drawn and
  shows the new values on its next turn.

## What the panel reports

- **TV shows …** is read back from the display server every second: the
  venue, race and mode each TV is currently publishing, plus any guaranteed
  totals with brackets and any carry-ins it is showing.
- The event log times every change against your last action, for example
  `TV1 now shows Tambalang race 3: odds rotation (1.2s after "Race 3: betting
  open")`.
- **Decoder check** runs the production `recom_service.decode_page` on every
  distinct page sent and flags anything it misreads.

## Page layout

Pages are built with the token layout seen in the live REcom captures
(coordinate token, then a style-prefixed text token, `$5` Win/Place posting,
favourite highlighted with `6F1` on Win pages only, `EXA lowest probables`
titles, the `Qat Pays` and `Odds` pages, `Official Results` with `Win`/`Pla`
columns, `Refunds` line, `-  More  to  Come  -` / `End` footer). The Pool
Totals page follows the decoder's test fixtures, because no live capture
contains one yet.

Start with `start_race_simulator.ps1 -KeepData` to keep the previous session's
captures (the server replays them on start), or `-NoWindows` to skip opening
the TV windows.

## Browser version (GitHub Pages)

`web/` turns the simulator into a static site that needs no Python install:
open the published page (or a local build, see the main README) and the panel
works as above. Everything runs in that browser tab:

| File | Role |
| --- | --- |
| `web/build_site.py` | Builds the site: `index.html` (this panel), `tv.html?tv=tv1` … `tv9` (from `templates/display.html`), `wall.html`, `static/` and `python.zip` |
| `web/sim-worker.js` | Loads Pyodide (CPython in WebAssembly) and Flask in a web worker, then runs the production `app.py` and `race_simulator.py` unchanged |
| `web/sim_bridge.py` | Hands REcom pages to `recom.process_datagram` and SDL frames to `feed.process_frame` directly instead of UDP/TCP, and answers page requests with Flask's test client |
| `web/sim-client.js` | In each page, sends `/api/...` requests to the worker over a `BroadcastChannel` |

Differences from the desktop simulator:

- *Open public TVs* / *Open individual TVs* open one window holding the TVs
  (browsers allow one pop-up per click). The TV links open single TVs in tabs.
  TV windows and tabs only update while the panel tab stays open; a second
  panel tab drives the same simulator.
- Nothing is captured or kept: reloading the panel starts fresh meetings.
- No UDP or TCP ports: the real REcom console, SDL feed and VGS PCs cannot
  connect to the browser version.
- The first visit downloads about 10 MB (Pyodide from cdn.jsdelivr.net,
  Flask from PyPI); later visits use the browser cache.
