# RSTC Tote Display

Central browser display for Royal Sabah Turf Club. The tote console controls
what each television shows; the application keeps the modern RSTC layout.

**▶ [Try the race simulator in your browser](https://randall5429-gif.github.io/tote-sdl-display/)**: no install needed.

![RSTC Tote Display screenshot](assets/tote%20screenshot.png)

## Race simulator in the browser (GitHub Pages)

| Page | Link |
| --- | --- |
| Control panel (open this first) | https://randall5429-gif.github.io/tote-sdl-display/ |
| Public TVs (TV7–9) in one window | https://randall5429-gif.github.io/tote-sdl-display/wall.html?layout=public |
| Individual TVs (TV1–6) in one window | https://randall5429-gif.github.io/tote-sdl-display/wall.html?layout=individual |
| TV1 / TV2 / TV3 (GDI 1–3 main venue) | [TV1](https://randall5429-gif.github.io/tote-sdl-display/tv.html?tv=tv1) · [TV2](https://randall5429-gif.github.io/tote-sdl-display/tv.html?tv=tv2) · [TV3](https://randall5429-gif.github.io/tote-sdl-display/tv.html?tv=tv3) |
| TV4 / TV5 / TV6 (GDI 1–3 mixed venue) | [TV4](https://randall5429-gif.github.io/tote-sdl-display/tv.html?tv=tv4) · [TV5](https://randall5429-gif.github.io/tote-sdl-display/tv.html?tv=tv5) · [TV6](https://randall5429-gif.github.io/tote-sdl-display/tv.html?tv=tv6) |
| TV7 / TV8 / TV9 (GDI 1–3 public) | [TV7](https://randall5429-gif.github.io/tote-sdl-display/tv.html?tv=tv7) · [TV8](https://randall5429-gif.github.io/tote-sdl-display/tv.html?tv=tv8) · [TV9](https://randall5429-gif.github.io/tote-sdl-display/tv.html?tv=tv9) |

The TV pages show races only while the control panel is open in another tab
of the same browser. The first visit takes 20–30 seconds while the page
loads Python.

The [race simulator](tools/race-simulator/README.md) runs entirely in the
web browser, with no install: the simulator and this display server run as
Python in the page (Pyodide, WebAssembly). Pushing to `main` publishes it with
`.github/workflows/pages.yml`.

One-time setup on GitHub: **Settings › Pages › Build and deployment › Source:
GitHub Actions**. A free account needs a public repository for Pages.

Try a build locally:

```powershell
.\.venv\Scripts\python.exe .\tools\race-simulator\web\build_site.py --out _site
.\.venv\Scripts\python.exe -m http.server 8000 --directory _site
```

then open `http://localhost:8000/`. The first visit downloads the Python
runtime (about 10 MB) from the jsDelivr CDN, so the browser needs internet
access. See [tools/race-simulator/README.md](tools/race-simulator/README.md#browser-version-github-pages)
for how it works.

## Hong Kong dashboard

Open `/display/hkjc` for HK Local on the upper left, HK ESI on the lower
left, and HKJC runner information on the right. **Only HK Local selects the
current racing-information race.** Existing TV routes are unchanged. Runner
lookups are optional, cached and nonblocking; live HKJC access still needs
verification on the race-day PC. See [HKJC_DISPLAY.md](HKJC_DISPLAY.md).

## Live sources

TVs with no venue assigned show a branded RSTC standby screen with the club
crest, local clock and "No meeting currently assigned". GDI/receiver details
and feed-stale banners are omitted on standby only. Assigned venues keep their
last-good racing data and stale warning during an outage. A new assignment
automatically replaces standby with racing content.

Official results retain separately labelled **Refunds** runner lists and explicit
**Scratched** lists. A refund is not automatically classified as a scratching.
An official `No Race` or `Abandoned` page is a result even without a `Results`
heading; each pool keeps its own refund or payout declaration (a Pick pool may
still have a dividend). Split TV pairs retain their established venue roles
while the console continues mixing, regardless of page-refresh counts. Real
venue removals/changes still take effect, and feed outages do not swap the pair.

**Default launcher: direct upstream capture.** `Start.bat` now selects the
capture-forwarder's loopback display bus on UDP `1237`. Verified tote drawing
pages populate our independent venue/race cache before REcom renders them.
REcom UDP `1236` remains connected for diagnostics only in this mode. REcom
still owns the tote connection and its initialization; unchanged forwarding
keeps old VGS operational. See [DIRECT_UPSTREAM.md](DIRECT_UPSTREAM.md) for
activation, replay, limitations and the REcom display fallback.

The cache, rotation, guarantees and SDL supplements described below still
apply. References to REcom pages below mean the same verified page content
decoded from upstream when using the default launcher; they do not mean
REcom selects our visible page. SDL supplements are retained rather than
inventing totals from unverified binary records.

The countdown shows **BETTING CLOSED** only after an explicit SDL RI/BI close
for that venue, meeting date and race. A newer explicit OPEN for the same race
clears the closure (including a pre-opening CLOSED), restoring the countdown
without resetting rotation. Older received/replayed status messages cannot
reverse a newer close or reopen. Zero bets, missing countdowns, unknown status
and updates for another race do not clear a confirmed closure.

### REcom-rendered fallback and existing cache behaviour

- **Optional SDL probable fallback, per TV and pool.** In the operator panel,
  each displayed pool has a separate **SDL fallback** checkbox, off by default
  on new and upgraded installations. Enable it, then **Save channels**, to fill
  a missing Win, Place or exotic probable page from SDL. Usable last-good
  REcom/upstream probables always win; SDL cannot replace them just because
  the upstream console is currently showing a different page. **All/None**
  changes visibility only, not fallback choices; a hidden pool stays hidden.
  The fallback requires an unambiguous matching meeting, date and active race.
  HK Local uses only its own meeting identity, never HK ESI or the underlying
  Happy Valley/Sha Tin commingled data. Empty/zero-only and unfunded 5.25
  initialization pages are omitted. Existing pool labels, guarantees, actual
  totals and carry-ins still apply. Results remain upstream/REcom-only; Pick
  pools remain totals/results-only. The established HK ESI SDL source mapping
  is unchanged and independent of these new, default-off fallback options.
- REcom UDP on port `1236` is the source of official displayed tote values and the
  venue assignment. The fixed routing is GDI 1 to TV1, TV4 and TV7, GDI 2 to
  TV2, TV5 and TV8, and GDI 3 to TV3, TV6 and TV9 (see *Individual and public
  screens*). A
  GDI page changes the assigned venue but does not force that same
  page type onto the television.
- Each TV independently rotates its last valid REcom Win, Place, exotic
  (including QAT from REcom's `Qat Pays` page) and Pool Totals pages for the
  venue's active race every 10 seconds. Missing page types are omitted. SDL
  `PT` totals are used only to show the raw wagered amount in brackets while
  it is below a REcom guaranteed pool total, for example `RM 2,000 (92)`, on
  probable pages and on the Pool Totals page. The bracket disappears once raw
  wagering reaches the displayed total. SDL does not send guarantees, so a
  total counts as guaranteed only when it is a whole RM100 that REcom has
  repeated unchanged (every guarantee on 27/9: RM500–RM5,000). A growing pool
  whose REcom total briefly runs ahead of the last SDL figure never gets a
  bracket.
- Every TV shows a Pool Totals page each race, whether or not REcom sends one
  (it did on 26/9 for Belmont, Selangor and Toowoomba, and for no venue on
  27/9). It lists every pool ticked for that channel in the operator panel that
  has a total:
  - REcom's own Pool Totals rows when it sends the page;
  - otherwise REcom's Win/Pla totals from the Odds page and each probables
    page's footer total;
  - SDL's `PT` total for pools REcom shows nowhere (e.g. DBL, QPS);
  - the running Pick pools.

  A guaranteed pool shows `RM 2,000 (258)` here too. Nothing is ever cut off:
  text too wide for its cell is drawn smaller. The page joins the cycle once the
  race's probables are showing.
  - **Which total is shown.** A pool's total on the Pool Totals page and in a
    probables page's footer comes from the newest real figure among:
    - REcom's Pool Totals or Odds page;
    - the probables page's own footer;
    - SDL's `PT` total.

    It is the newest figure, not the largest: a pool can shrink after a
    scratching's refunds. A 0 is no information and never replaces a figure
    (REcom's Pool Totals page can read TRF 0.00 while the pool has bets). A
    whole-RM100 REcom figure above SDL's is a guarantee and stays, with SDL's
    actual in brackets. Since SDL counts as newest when it arrives, this
    relies on the direct, lag-free SDL link (since 28/9).
  - **Carry-ins before any bets.** A pool with a carry-in but no bets yet is
    listed with its carry-in. That alone puts the page on air before the race
    has probables (1/10 Hk Local Pool: "Qat Pays" Total $0.00, Carryin
    $235.57). Probables pages where every value is still 0 are left out.
- A pool unticked for a channel appears nowhere on that TV: not on Pool Totals,
  probables pages, footers or dividends (including carryovers), e.g. the
  Daily Double REcom sends for Australian meetings. REcom and SDL are still
  captured and logged in full.
- REcom carry-ins are shown in probable-page footers, styled like the pool
  total (`Pool total RM 597 · Carry-in RM 500`): exotic and QAT carry-ins from
  each page's own footer, Win/Place carry-ins (and totals) from REcom's Odds
  page, which is otherwise not displayed.
- Probable pages show their stake in the title (`RM5 Win Probable`,
  `RM2 TRF Lowest Probables`). REcom prints Win/Place stakes in those page
  titles but exotic stakes only before each result dividend (`$2 Trf`), so the
  exotic stake is taken from the venue's latest official results (today's, or
  its last meeting in the 7-day result history).
- REcom also supplies the complete Official Results screen: finishing order,
  Win/Place prices, exotic
  dividends, substitutes, scratches, no-race/refund/carry states and
  multi-part `More to Come` pages.
- PuTTY LOG WATCH is not used by the running application.

Each complete REcom segment sequence (A, B, C … — usually up to F, but long
pages such as a 16-combination TRF use G) is validated and published
atomically. Incomplete, malformed, reordered or foreign-sender datagrams are
counted and ignored. Every datagram is still written to the raw capture first.
The last valid page remains visible if REcom stops.

REcom refreshes each page about once a minute. A page type it has stopped
sending while the rest of that race has cycled about ten times over (for
example a pool switched off at the console) leaves the TV's rotation. It stays
cached and returns as soon as REcom sends it again. On 27/9 this happened only
where REcom genuinely stopped a page, such as Tambalang's QAT page from about
ten minutes after post until the result.
Probable value refreshes update the cache in the background: the page on screen is
held exactly as drawn until its 10-second slot ends, and its next turn shows
the latest values. Official result declarations are the exception: newly received
dividends update the visible result immediately without resetting its rotation
timer, including when additional dividends create a second result page.
Official placings do not mean every pool has declared a payout. Results show
**Dividends pending** for funded pools evidenced in the same venue/date/race cache
until a price (including an explicit zero), refund, carryover or no-price
declaration arrives. Channel pool filters and configured labels also apply to
pending notices. Doubles and Pick pools are only due on their final leg; an
abandoned/no-race declaration is not labelled pending. A Win/Place-only result
without prior pool coverage is treated as pending rather than claiming there
are no additional dividends. A TV with a single page redraws it once per slot. A venue,
race or results change still replaces the screen immediately. An unfamiliar
REcom layout is retained as a diagnostic and may update the GDI venue
assignment, but it cannot overwrite a valid display page. Malformed and empty
pages likewise leave the last-good cache intact.

Every TV's normal cycle is Win > Place > exotics > Pool Totals > the venue's
latest official result (both dividend pages). A new official result overrides
the cycle for 20 seconds per result page, and after that for as long as the
next race has no probables yet (REcom only sends them once there is money);
the cycle then resumes. A result shown on two pages overrides for 40 seconds,
so each page shows twice. That happens when it has both the main exotics
(EXA, FCT, TRF, QAT) and other dividends (QPS, TRIO, DBL, Picks).

### Individual and public screens

Each GDI has three screens, all in its colour:

| GDI | Main venue | Mixed venue | Public |
| --- | --- | --- | --- |
| 1 | TV1 | TV4 | TV7 |
| 2 | TV2 | TV5 | TV8 |
| 3 | TV3 | TV6 | TV9 |

- **Main venues, one venue each.** TV1-TV3 show the venue GDI 1-3 gives most
  airtime. Once a mix starts, each venue keeps its TV for as long as the mix
  lasts. The mixed venue takes the main TV only with at least twice the main
  venue's airtime, so an even mix (1/10 GDI 2: Warrnambool and Gatton) doesn't
  swap TV2 and TV5 back and forth.
- **Mixed venues, one venue each.** TV4-TV6 show the venue the console mixes
  in beside GDI 1-3's main one (27/9: HK Direct beside Hk Local Pool on GDI 2,
  so on TV5). Each keeps its last venue after the mix ends, and is empty until
  its GDI first mixes. A third venue mixed onto one GDI shows only on that
  GDI's public screen.
- **Split view.** `/display/all` shows TV1-TV6 together, each GDI's mixed venue
  under its main one.
- **Public screens, sent out to the public.** TV7, TV8 and TV9 show GDI 1, 2
  and 3 as the console sends it. While a GDI is mixing, its public screen shows
  one full cycle per venue in turn, each in its own colour and with its own
  countdown; a venue's new official result takes the whole screen for its 20
  seconds per result page. So TV7 = TV1 plus TV4, and so on.
  - **New results queue.** Two new results each get their full time, one
    after the other, in the order they arrived. On 27/9 Hk Local Pool's
    and HK Direct's results for the same Hong Kong race often came 5-12 s
    apart.
  - **Payouts never mix.** Each venue keeps its own results under its own key
    ("hongkong" / "621hkdirect"). A result page only ever carries that venue's
    payouts; a 27/9 replay found none carrying the other's.

The console can start mixing a
second venue into any GDI midway through a meeting, or take one out, and may
send the second venue only occasionally. So when a GDI first sends a different
venue, its TV keeps the previous venue for up to 60 seconds: if the previous
venue comes back, the GDI is mixing; if not, it was a change of meeting and the
TV follows it. A GDI counts as mixing while it keeps going back and forth
(at least two switches) within a window of three minutes, or three times the
usual gap between a venue's turns if the console cycles more slowly. A venue
that misses that window has been taken out and the mix ends. On 27/9 Hk Local
Pool (RSTC's own pool) alternated with the commingled HK Direct pool about
every 8-40 s from 12:56, and was recognised as a mix 12 s after HK Direct
first appeared. A venue REcom only sends results for (HK Direct on 27/9) shows
its latest official result.

HK Direct (REcom `621Hk Direct`) is SDL's `RSTC HK ESI` meeting. REcom supplies
only its official results and dividends, so its probable pages come from SDL:
Win, Place, Exacta and QPS probables and Pool Totals for SDL's current race,
with SDL's live pool totals in the footers. HK ESI opens every race at once,
so after each REcom result the result stays on air for its 20 seconds per page (and
while SDL has not moved past that race) before the next race's SDL pages,
whose cycle then ends with that result.
A probable page is left out while SDL only carries placeholder values (27/9:
5.25 for every runner, all-zero Exacta/QPS), so on that day HK Direct showed
live Pool Totals between results. HK Direct never uses REcom for probables or
pools: without SDL data it shows only its REcom results.

HK ESI is the commingled Hong Kong pool itself. On 1/10 its pool totals matched
SDL's `SHA TIN ( HK)` meeting to the cent in every race 1 pool. HK ESI's own
probables are placeholders, so HK Direct takes its Win/Place/Exacta/QPS
probables from Sha Tin:
- only HK ESI's runners (Sha Tin also lists standbys, e.g. 15 and 16 in race 1);
- only the pools HK ESI carries (not Sha Tin's Quinella or Double);
- with HK ESI's own pool totals.

REcom sends no countdown for HK Direct, so while SDL has the race open the TV
counts down to Sha Tin's post time (HK ESI's own is a "25:00:00" placeholder).
The source is `SDL_PROBABLES_SOURCE` in `app.py`.

A probables message's pool total never blanks a known one. HK ESI's Win/Place
message carries a total of 0, which used to drop WIN and PLA from HK Direct's
Pool Totals until the next pool-totals message.

HK Direct always airs beside Hk Local Pool, but REcom only sends HK Direct once
it has results. So whenever a GDI shows Hk Local Pool, that GDI's mixed-venue
TV shows HK Direct from SDL straight away (1/10: Hk Local Pool on GDI 1, so
TV4 showed HK ESI's Pool Totals from the start). The pairing is
`PAIRED_VENUES` in `recom_service.py`.

Combinations and amounts are always drawn on one complete line. A value too
wide for its cell is drawn smaller instead of wrapping or being cut off.

Complete official results take over the assigned venue's normal rotation for
its active race. Normal rotation resumes only after valid non-result data for
the next race arrives. REcom moves the console to the next race before its
pools hold money and sends that race's probables only once they do (often
minutes later for RSTC's own pools); until then the TV keeps the venue's latest
official result on air rather than a blank screen. After a meeting's last race REcom keeps sending that
race's odds pages without a countdown, and the result stays on air. A page
with a countdown for a race whose result is held means betting has reopened
(a restarted day or re-run race), and the old result is withdrawn.

An amended declaration (different placings, or a change to or from No Race)
does not merge with the first one. It is assembled separately and replaces the
previous result only once complete, so stale prices from the first declaration
never appear beside the new ones. At startup, today's bounded `*.recom.jsonl` captures
are replayed before the live socket opens, restoring page caches, results,
countdowns and the final GDI assignments without writing duplicate records.

## Start on the VGS PC

1. Double-click `Start.bat`.
2. On first launch, allow Python and the required packages to install. If
   Python is missing, `Start.bat` uses Windows Package Manager to install a
   supported 64-bit Python release for the current Windows user.
3. Open `http://127.0.0.1:8010/setup` and create the operator password.
4. On the Test PC, Tcp2Tcp's **Randal SDL** row (local port `6001`, fed by
   the tote at `198.51.100.10`) forwards directly to `192.0.2.74:7002`, with
   **Don't Disc** and **Auto Rec** ticked. The SDL protocol is one continuous
   stream for the whole racing day; the tote connection must never be
   recycled.
5. Allow inbound TCP 7002/8010 on the VGS PC. UDP `1236` must remain available
   to this application for the local REcom feed.

Runtime defaults can be overridden before starting:

```powershell
$env:TOTE_SDL_MODE = "listen"
$env:TOTE_TCP_HOST = "0.0.0.0"
$env:TOTE_TCP_PORT = "7002"
$env:TOTE_RECOM_UDP_PORT = "1236"
$env:TOTE_RECOM_ALLOWED_IP = "192.0.2.74"
$env:TOTE_HTTP_PORT = "8010"
.\start_server.ps1
```

## REcom shadow validation

The prepared `tools\vgs-tests\REcom01-dual-output-shadow.cfg` sends every GDI
to both destinations:

- old VGS: `192.0.2.74:1235`
- new receiver on the VGS PC: `192.0.2.74:1236`

Back up the active VGS-PC `REcom01.cfg`, install the prepared copy as
`REcom01.cfg`, and restart REcomDC. The old VGS remains the production output
during the one-meeting comparison. If this REcom build rejects multiple video
destinations, restore the original configuration and use the UDP fan-out relay
described in `tools\vgs-tests\RECOM_TEST_INSTRUCTIONS.txt`.

Compare all three TVs for one complete meeting before retiring the old VGS:
venue assignments, races, probables, totals, carry-ins, scratches, results and
multi-part result pages. TCP2TCP remains available for SDL diagnostics.

## Display mapping

- Primary monitor (normally display 1): operator panel.
- The other monitors, in Windows display-number order, not by position: the
  public screens TV7 (GDI 1), TV8 (GDI 2) and TV9 (GDI 3). Laid out 1 4 2 3
  from left to right, they open PANEL TV9 TV7 TV8.
- The main-venue (TV1-TV3) and mixed-venue (TV4-TV6) screens get no monitor;
  open them by URL (`/display/tv1` ... `/display/tv6`) or in the split view.

Windows can skip display numbers (the VGS PC reported Displays 1, 5, 7 and 8
on 28/9), so the order counts, not the number: with that layout TV7 is
Display 5, TV8 Display 7 and TV9 Display 8. The launcher reads the numbers
Windows gives each monitor (`\\.\DISPLAYn`); if the TVs come up in a different
order from *Settings > Display > Identify*, the two numberings disagree on that
PC. The rule lives in `display_layout.ps1` and is shared by
`launch_displays.ps1` and the panel's *Open fullscreen on TV7/TV8/TV9* buttons,
which can put any channel, TV1-TV6 included, on a public monitor.

Settings from 29/9, when TV4 was the only mixed screen and TV5-TV7 the public
screens, move over automatically on the first start: TV5-TV7's names and pool
selections become TV7-TV9's, and the new TV5/TV6 start like TV4.

`Start VGS Displays.bat` is the display-only launcher for the VGS PC and uses
the local server at `http://192.0.2.74:8010`. Test launchers and all REcom
probe utilities are under `tools\vgs-tests\`.

The operator panel intentionally exposes only channel names, fixed colours,
pool-label translation, feed health, diagnostics, display previews and SDL
capture replay. Venue assignment remains controlled upstream. Page ordering
and 10-second durations are fixed locally. Each TV channel has its own operator
pool checklist; unchecked REcom pool pages are skipped for that TV, and its
pool-total and official-result rows are filtered to the same selection.

### Pool codes

SDL and REcom name some pools differently. The display matches them under one
code, so the panel shows one checkbox per pool and a guaranteed Double or Pick
still gets its SDL actual in brackets. Checked against every SDL and REcom
capture from 25-28/9 and the SDL 7.4 specification:

| Code | Label | SDL code | REcom draws | Seen |
| --- | --- | --- | --- | --- |
| WIN | WIN | WIN | WIN | yes |
| PLC | PLA | PLC | PLA | yes |
| EX | EXA | EX | EXA, TFC, Tfc, EX | yes |
| QU | FCT | QU | FCT, Fct, Qnl, QU | yes |
| TRI | TRF | TRI | TRF, Trf, TRI | yes |
| SPR | QAT | SPR | QAT, Qat, SPR | yes |
| OMN | QPS | OMN | QPS, Qps | yes |
| TRO | TRIO | TRO | TRIO, Tro | yes |
| DBL | DBL (a row from SDL's `DD` alone: DAILY DOUBLE) | DD | DOUBLE, Dbl | yes |
| PK3 | PICK 3 | P03 | PICK-3, Pk3 | yes |
| PK4 | PICK 4 | P04 | PICK-4, PICK 4 | yes |
| PK6 | PICK 6 | P06 (assumed) | PICK6 | no |
| SHW | SHOW | SHW | SHOW | no |
| JP, PP, SC6, S6S, 6UP, SV6 | JACKPOT, PLACEPOT, SCOOP 6, SCOOP 6 SOCCER, SIX UP, SURVIVOR 6 | same | — | no (SDL spec only) |

The mapping lives in `recom_service.py` (`POOL_ALIASES` for REcom's names,
`SDL_POOL_ALIASES` for SDL's codes) and the labels in `settings_store.py`.

### Pick pools

REcom lists a Pick pool only on its first leg's Pool Totals page, and SDL sends
its total under that race. On 26/9 Toowoomba had PICK-4 on race 3 (legs 3-6)
and SDL `P04` under race 3.

- **Carried to later legs:** the display keeps the pool on the Pool Totals page
  of every later leg.
- **Dropped after the last leg:** it goes once the last leg's official result is
  out; for Pick 3 from race 3, that is race 5's result.
- **REcom's own row wins:** if REcom lists the same pool on a later race's page
  itself, its row is shown instead.
- **Newest total:** a Pick pool's total is the newer of REcom's figure and SDL's
  `P03`/`P04` for the first leg's race, as for every pool (see *Which total is
  shown*). On 26/9 REcom showed both Pick 3 pools (Toowoomba, Belmont) as
  `0.00` all day while SDL had the money (Toowoomba race 1: RM85.76).
- **Only two places:** Pick pools have no guarantee (no brackets) and no
  probables page. They appear only on Pool Totals pages and, once the last leg
  is decided, in REcom's dividends.
- **Dividends never flood the page:** scratchings multiply Pick winners
  (Toowoomba race 6: 60 Pick 3 rows). Rows with one dividend collapse into one
  line, e.g. `2 - 2,5,7 - 4` with "3 combinations". If a Pick pool still has
  more than 3 lines, or a selection is too long to read, each dividend shows
  once with its count ("60 combinations"). Every dividend REcom sent is kept.

Dividends always come from REcom's Official Results, never SDL. A TV cycle
ends with the latest complete result, e.g. race 2's while race 3's probables
and pool totals cycle. Once race 3's result starts arriving ("More to Come"),
race 2's is no longer shown. Race 3's goes on air when its "End" part arrives.

The operator panel's split-screen link opens `/display/all`, which shows the
main-venue and mixed-venue screens TV1-TV6 together. Each tile uses the same channel endpoint as
its corresponding full-screen display and therefore follows that GDI's venue
assignment and independent cached-page rotation.

## Diagnostics and tests

The panel reports UDP packets, completed/published pages, dropped sequences,
unknown pages, assigned venue, active cached race, cache coverage and
staleness for each GDI, alongside SDL and monitor-launcher health.

With the Tote Display stopped, double-click `Test SDL and UDP Connections.bat`
to test only the two live inputs. Option 3 is the recommended topology: it
waits on VGS TCP `7002` for the Test PC's Tcp2Tcp Randal SDL forwarding and
requires actual SDL bytes. Options 1 and 2 remain available for direct local SDL diagnosis.
The test then listens on UDP `1236` for a valid GDI 1-3 REcom datagram from
`192.0.2.74`. It intentionally refuses to run unless the computer owns the
VGS PC address `192.0.2.74`.

If the SDL link is down, REcom-backed television values and results continue
normally; only the bracketed actual amounts of guaranteed pools are missing.

Until 28/9 the Test PC forwarded to a relay on `192.0.2.73:7001`
(`tools\archive\test-pc-relay-retired-20261014.zip`, archived and retired).
That relay's connection ended after
every minute of tote data, and Tcp2Tcp re-delivered its buffer on each
reconnect, so SDL fell progressively behind: about 1.7–2.8 hours on 26/9 and
10–18 minutes on 27/9. The direct connection above replaces it.

**SDL behind the console, or Tcp2Tcp reconnecting every minute:**
- **Symptom in Tcp2Tcp's log:** `TX error: CAsyncSocket::Send() returned
  WSAEWOULDBLOCK. Slow Mode Enabled.`, then `Could not send slow data in 31
  attempts, so disconnect it`.
- **Meaning:** the Tote Display is not reading the SDL feed fast enough, so its
  receive buffer fills. Each disconnect loses whatever Tcp2Tcp was holding,
  and the SDL figures on the TVs lag the console by minutes.
- **1/10:** this started after 11:00 and dropped the link every 1–1.5 minutes
  from 12:51. Every display poll (each TV once a second) deep-copied all SDL
  meetings while holding the lock the SDL reader needs. Copies now use
  `pickle` and hold the lock about 5× less, and the capture writer no longer
  checks every one of the day's segments per frame.
- **Same overload in `Start.bat`'s window:** `WARNING:waitress.queue:Task queue
  depth is N` means all 12 web threads are busy and N requests are waiting. Each
  TV's payload is now built at most once a second and shared by every screen
  showing that TV (`DISPLAY_SHARE_SECONDS`). An occasional depth of 1–2 is
  harmless; a steady stream means the PC is falling behind again.

`Start.bat` defaults to upstream mode. SDL capture remains enabled, and the
capture-forwarder retains raw `*.upstream.jsonl` files in its configured capture
directory. The REcom UDP receiver stays available for diagnostics but does not
write `*.recom.jsonl` or clean up existing REcom logs in upstream mode.
`Start REcom Display Fallback.bat` enables REcom logging again: raw UDP
datagrams use `*.recom.jsonl` (every datagram, including malformed or rejected
ones). Existing logs are not removed by this change. SDL frames use `*.sdl.jsonl`: every meeting and
every message type (including types the display does not use, such as `WO`
win odds), plus samples of frames that fail to decode (marked `"valid": false`).
Unchanged payloads are skipped separately for each meeting, type, race and
pool; race-card (`CI`) records use the race inside the card. RI feed-clock
changes alone are sampled once per minute, while post-time, condition and
betting-status changes are captured immediately. Identical decoder failures
are sampled once per five minutes and all failures still count in diagnostics.
Every incoming frame is processed even when its capture is skipped. Both
keep three days, in 50 MB files, up to 4000 MB per capture per
day. The direct SDL link ran at about 54 KB/s on 29/9. The allowance can be set
up to 10000 MB, and installs still on the old 250 or 1000 MB default move up to
4000 MB automatically. Worst case this is about 12 GB of disk per capture over
the three days; captures normally stay far smaller.
SDL parsing accepts space-padded numeric fields without changing their fixed
width, explicit zeroes or unavailable monetary values. Checksums and lengths
remain validated. SDL replay revalidates records with the current parser,
including records marked invalid by an older parser.

To measure decoding and estimated capture size against an existing day without
opening sockets or writing/deleting capture files:

```powershell
.\.venv\Scripts\python.exe .\tools\audit_sdl_capture.py .\data\captures --date 2026-10-01
```

REcom captures are diagnostic fixtures and do not appear in the SDL replay
selector. Audit a raw REcom capture with:

```powershell
.\.venv\Scripts\python.exe .\tools\vgs-tests\analyse_recom_capture.py .\data\captures\2026-09-24.recom.jsonl
```

Historical REcom logs are development fixtures only. To audit a log through
the runtime decoder:

```powershell
.\.venv\Scripts\python.exe .\tools\vgs-tests\analyse_recom_log.py C:\path\to\recom.log
```

### LOG WATCH replacement coverage

The pasted REcom video logs confirm that REcom supplies finishing order,
Win/Place and exotic dividends, substitute runners, refunded results and
multi-part `More to Come` result pages. The decoder also handles scratches,
no-race, no-price and carryover result states; automated fixtures cover those
conditions because they did not occur in the supplied REcom video logs.
Repeated Pick combinations forming a complete selection set with the same
status and dividend are collapsed into one readable result row; differing or
incomplete records remain separate. REcom's special Pick 4 layout (including
multi-line selections, as in Ipswich race 7 on 15/10) and wrapped QAT dividend
line are decoded explicitly. Pick 4 payouts stay within their own pool section.
While REcom marks a result as `More to Come`, an empty dividend area says that
more prices are coming;
the display no longer labels a completed result as `Prices pending`.

Complete result histories use two readable dividend pages when both groups
exist. Page 1 contains FCT, TRF and QAT; Page 2 contains doubles, Pick pools
and other dividends, with PK3 immediately before PK4. The browser alternates
the two pages every 10 seconds while that REcom result remains active and
returns immediately to Page 1 when the active venue, race or result mode changes. Canonical result
deduplication also prevents old and new forms of an incomplete QAT selection
from appearing as two dividends.

LOG WATCH's text-file concerns (partial lines, file rollover, duplicate lines
and meeting-name matching) do not apply to the live path. The UDP receiver
instead validates GDI and length, requires a complete consecutive segment
sequence (A onwards) and publishes the completed page atomically. A value-only correction
updates the cached page and appears on its next turn on screen. The
upstream page type is diagnostic only; only venue-to-GDI assignment follows
the console exactly.

To watch the TVs through whole meetings without live feeds, run
`tools\race-simulator\Start.bat`. It starts an isolated server and a control
panel for officiating simulated races on TV1–TV9 (see its README).

### Receiver and display performance

Display builds use an atomic lightweight meeting index, PT totals only for
matched venues, and full race values only where the existing HK Direct/Sha
Tin mapping needs them. Unmatched meeting identities remain in the index so
an ambiguous venue cannot accidentally become a match. First-leg PT totals
remain available for running Pick pools. Panel status reads counters only;
event/pool discovery does not copy runners, matrices or dividends.

SDL and REcom have independent disk-writer threads. Raw JSONL records retain
their receive-time timestamps and existing format, deduplication, retention
and daily limits. Each stream keeps an append handle open and writes batches
of up to 64 KiB, normally within 100 ms. Each buffer is bounded to 8 MiB of
encoded records and 4,096 records, including the in-flight batch. Queued bytes
reserve daily/segment space immediately, so delayed writes cannot bypass
limits. Legacy `written_records`/`written_datagrams`, `written_bytes` and
`today_bytes` include accepted queued records; `buffer.persisted_*` counts
completed writes in this process.

If a buffer fills, producers wait rather than silently drop captures. Disk
errors are reported and the unwritten suffix is retried in order. Backlog,
oldest pending age, high-water usage, back-pressure counts and errors appear
in the panel diagnostics under each capture's `buffer`. If the disk remains
unavailable long enough to fill the bounded buffer, feed reception can still
slow; the diagnostics make this visible instead of hiding it.

Stop the server with Ctrl+C and wait for it to exit before starting it again.
A clean stop drains both buffers; shutdown reports an error if a writer has
not finished within 10 seconds. Force-killing the process or losing power can
lose the queued tail (normally about 100 ms; longer during disk trouble).
Writes are not fsync-on-every-record. This is a capture durability trade-off,
not a guarantee against operating-system or hardware write-cache loss.

The authenticated `/api/status` and panel diagnostics include `performance`:
request, display build, selective/full state copy, frame processing, capture
submission, enqueue and disk timings. Counts/average/max are process-wide;
recent p95 uses at most 512 samples per series, with at most 64 series. No
per-frame timing logs are written and no polling/thread counts are increased.

Run a synthetic comparison on this PC (20 screens polling once per second,
100 changing SDL frames per second) without touching the live server:

```powershell
.\.venv\Scripts\python.exe -B .\tools\benchmark_display_load.py --seconds 20 --screens 20 --feed-rate 100
```

It uses temporary settings and captures, an ephemeral loopback HTTP port,
and no live SDL/REcom sockets. It checks equal display values and capture
draining, then reports request timings and Waitress queue warnings for both
the full-copy/synchronous baseline and optimized paths. These are synthetic
measurements, not a replacement for checking panel timings during a meeting.
`Start.bat` starts only the server; fullscreen outputs still use the separate
`Start VGS Displays.bat` launcher.

Run the automated suite with:

```powershell
.\.venv\Scripts\python.exe -m unittest discover -s tests -v
```

Live data and settings stay under `data\`. The operator endpoints require a
login; display endpoints are read-only.
