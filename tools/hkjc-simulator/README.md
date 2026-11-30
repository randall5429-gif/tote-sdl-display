# HKJC simulator — 11 October 2026

Run `Start.bat` in this folder. It opens controls at `http://127.0.0.1:18030/` and the dashboard at `http://127.0.0.1:18030/display/hkjc`.

This is an **isolated offline test**. Do not change REcom settings. The live application, capture-forwarder and REcom do not need to be running. They may also remain running: the simulator does not bind any of their ports or send them data. Only a loopback HTTP listener is started; no tote TCP/UDP listeners, capture replay or live HKJC requests are started. Settings use a temporary directory removed on a clean exit. It reuses the project's Python environment and existing `tools/race-simulator/race_simulator.py` page builders.

## Meeting data

`meeting-20261011.json` contains an offline snapshot of published Sha Tin declared starters for 11 October 2026, retrieved 9 October from [HKJC race cards](https://racing.hkjc.com/en-us/local/information/racecard?RaceNo=1&Racecourse=ST&racedate=2026/10/11). Race 6 could not be retrieved and instead contains explicitly labelled test runners and a test post time. No stand-by starters are included. Published declarations can change. This fixture does **not** validate the live HKJC GraphQL integration, late withdrawals or race-day track conditions.

All pools, odds/probables, bets, guarantees, dividends, scratches and results are simulated. The test also supplies synthetic SDL supplements for HK ESI and actual guaranteed-pool totals. Drawing pages are passed into the real decoder/cache **in memory**, never forwarded to a socket. The real dashboard, page rotation, HK Local race selection and result rendering are reused.

## Suggested walkthrough

1. Check Race 1 runners on the right, Local above ESI on the left. The left pages rotate every 10 seconds.

   HK Local and HK ESI occupy the first column, using the same compact sizing and complete pages as `/display/all`. Racing information spans columns two and three. There is only one simulation banner above the dashboard, not one repeated inside each tile. The normal 10-second rotation is retained.
2. Advance **ESI alone**: its values move to Race 2, while the racing panel must remain at Race 1.
3. Advance **Local**: the right panel now changes to the actual Race 2 card.
4. Scratch a Local runner before results. Verify its dash, runner status and refund annotation after declaring a test result.
5. Select the RM500 guarantee / RM12 actual test; wait for the TRF probable page. Then select RM600 actual and confirm the brackets disappear. QAT has a test carry-in of RM30.34.
6. Close betting, declare a test official result, or abandon the race. Results remain until advancing that pool to the next race. The real application's short result hold still applies: the right-hand card changes immediately with Local, while a fresh result can remain on the left briefly before the next-race rotation returns. Prior results may also appear at the end of the rotation, matching the existing application.
7. Pause either pool to show last-good values with stale warnings; resume to recover. Simulate a metadata outage to retain the current cached card.
8. Reset, or use automatic walkthrough (20 seconds betting, 20 seconds closed, 20 seconds results per race). It stops at the final result for Race 11.

Advancing both means advancing each pool **by one**, not synchronizing their race numbers if you previously advanced them separately. Reset restores both to Race 1.

Stop with Ctrl+C. No production files are modified. If port 18030 is already occupied, stop the other simulator instance, or run `.venv\Scripts\python.exe tools\hkjc-simulator\hkjc_simulator.py --port 18031 --open-browser` from the project directory.

Tests: from this folder run `..\..\.venv\Scripts\python.exe test_simulator.py`. Browser checks: `..\..\.venv\Scripts\python.exe browser_check.py` (Microsoft Edge required).
