# Hong Kong dashboard

Open `http://127.0.0.1:8010/display/hkjc` (or this PC's LAN address).

The first of three equal-width columns contains HK Local above HK ESI.
The racing panel spans columns two and three. The tote panels are pinned to separate
venue identities, not TV channel numbers. The existing page rotation, labels,
GDI-related visibility filters, results and pool-boundary checks are reused.
Existing `/display/tv1` through `/display/tv9` pages remain unchanged.

HK tote tiles reuse the same responsive sizing and complete pages as
`/display/all`: two columns of up to eight rows for standard probables and
exotics, with three columns for larger runner fields. There are no additional
HK-specific short-page splits or visible duplicate pool headers. Pages retain
the existing 10-second rotation; no selections or values are omitted.

The right two columns show runner numbers, horse names, jockeys, trainers, draws,
weights and available race details. **Only non-result HK Local tote data
selects the current race.** HK ESI, older official results and scheduled start
times cannot advance it. It keeps the highest confirmed HK Local race for
the meeting/track during this process; a new Kuala Lumpur date resets it.
Unknown track/race information produces a waiting screen, never a guessed
meeting. Today's direct-tote track context distinguishes Happy Valley/Sha Tin.

Runner metadata is retrieved from HKJC's unofficial website GraphQL backend,
with explicit date and track parameters. No financial fields are requested.
All browsers share one in-memory cache; a separate background worker performs
at most one meeting request per minute, with an 8-second network timeout,
2 MiB response limit and failure backoff up to ten minutes. Race cards are
validated individually. Bad/empty refreshes keep the same race's last-good
card, marked stale; missing new-race cards never show the previous race.
No external requests occur until a known HK Local race and track exist.

HKJC access is unofficial and may change/block requests. Live requests from
the development PC timed out on 9 October 2026: real runner reception has
not yet been verified. The tote panels remain independent and continue when
runner information is unavailable. Commercial display/data permissions need
separate confirmation. No paid Anakin account or third-party dependency is
required. `TOTE_HKJC_ENABLED=0` disables runner lookups without disabling tote.

Only literal SCRATCHED/WITHDRAWN status words get scratched styling. Unknown
HKJC codes are not guessed, and tote refunds are never inferred as scratches.
Reserve runners are labelled when HKJC supplies a nonzero standby number.

Verification: unit tests use mocked metadata and isolated tote fixtures.
`tests/hkjc_browser_check.py` uses synthetic race cards in local headless Edge
and tests 18 runners, standby, unavailable/stale data and a race transition.
It does not connect to live tote or HKJC services.
