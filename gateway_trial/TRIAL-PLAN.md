# Gateway trial plan — dummy account, live, ~1 week

Decided Dec 6, 2026. A Discord Gateway reader (`gateway_reader.py`) hears
the same rooms as the Chrome extension, on a **dummy account**, and posts
each message to the bridge. The bridge dedupes by Discord message id
across both paths: first arrival trades, second is dropped. The gateway
usually wins on speed; if it dies, extension posts start winning again
with no switch to flip. At week's end, `compare_paths.py` produces the
numbers and Gian decides: gateway primary, extension stays, or hybrid.

**The ToS statement, once, plainly:** automating a user account violates
Discord's Terms of Service. The dummy account absorbs that risk — it may
be restricted or banned, and that outcome is itself trial data. **Never
run this on the main account.** The reader takes its token from
`DISCORD_GATEWAY_TOKEN` or `settings.json` (`gateway_reader.token`,
gitignored) and never logs it.

## What the dummy must join

35 Discord channels across 9 servers — every `on` Discord room in
`extension/rooms.txt` at build time. Whop rooms (5) stay extension-only;
Whop has no Discord gateway. The dummy only hears channels it can view:
any channel below that the dummy cannot join simply stays extension-only
for the trial, and the comparison reports it per channel so the gap is
visible rather than silent.

### Honeydrip / Aristotle — guild 525113944239767562 (paid: Honey Drip Network)
- Honeydrip daytrades — 829754942817828884
- Aristotle — 987515353670221834
- Aristotle small — 1433933203302776852
- Midas — 1144369893760831489

### TradingTheTrend (TTT) — guild 769790224921395200
- Option Alerts — 769797179992571914
- TTT Lotto — 880503518878892143

### Vero — guild 725117609275555851
- Vero 1 — 1323708708374450247
- Vero 2 — 760694103401955378

### Platinum Trading — guild 911385966864896081
- Platinum nitro — 911389167169191946
- Platinum futures-alerts — 911390080285962290
- Platinum day-trades — 1086120203009658982
- Platinum ei-alerts — 1533885258724937739
- Platinum equity — 983807207625859143

### NGD — guild 1065277732684058624
- NGD ngd-trades (Ninjago Futures Radar) — 1537061197931618344

### ELITE OPTIONS — guild 1286017515625119804
- Brando Alerts — 1286022517869514874
- Shoof Alerts — 1368263191632543956

### OWLS Capital hub — guild 718624848812834903
- shabs — 1513300726141419550
- eli — 1519039282537300209
- OWLS all-alerts — 1449226651064991806
- Mugzone Options — 1503509270526951575
- FloridaManFinance — 1319444838826905650
- AbTrades Alert Bot — 1235366372385493074
- OWLS jon-and-kian — 728711121128652851

### Low Key Stonks — guild 722872384800948227 (paid via Whop sub)
- Demon day-trades — 1169216956746969088
- Nando Alerts — 1315500058573144166
- Brick Alerts — 1315498906036994129
- Maguro Alerts — 1315499172425764975
- PhiccDuck Alerts — 1315499512353128498
- Xephyr Alerts — 1315504529898209310
- Chika Alerts — 1315502322985603082 (read-only room: heard, never traded)
- Ducci Alerts — 1316182395652669510
- Jon Tran Alerts — 1478913485579489330
- Hog Alerts — 1535565295350194187
- Quantum Alerts — 1360350391522426940

### Optionality — guild 799082461538943046
- Optionality free-trades — 1439358275047915660

Paid communities need the dummy's own memberships/roles — a role granted
to the main account does not extend to the dummy. Where a server sells
access through Whop or a paywall bot, the dummy needs its own purchase
or an admin-granted role. That spend is Gian's call per server; the
trial still works with a subset (unjoined channels show up as
extension-only in the report, which is honest data, not a failure).

## Setup (Gian, ~30 minutes + join approvals)

1. Create the dummy Discord account with a fresh email. Verify the
   email; add a phone number if Discord asks (fresh accounts that join
   many servers fast get flagged — join over a day or two if possible).
2. Join the 9 servers above; get the roles that unlock the listed
   channels. Confirm in the dummy's own client that each listed channel
   is visible and messages load.
3. Get the dummy's user token from its own logged-in client session
   (the token your own client already holds for your own account).
   Treat it like a password: it goes in exactly one place, below.
4. Put the token in `settings.json` under `gateway_reader.token`
   (copy the block from `settings.example.json` if your settings file
   predates it) **or** set the `DISCORD_GATEWAY_TOKEN` environment
   variable. settings.json is gitignored; the token never leaves the PC.
5. `pip install websockets` (in requirements.txt; START HERE installs
   requirements on first run).
6. Make sure Node.js is installed (`node --version`) — the bridge runs
   the production parser through it for gateway messages. Without node
   the gateway path stands down and the extension carries everything
   (the log says so; nothing breaks).
7. Flip `"enabled": true` in the `gateway_reader` block. The bridge
   re-reads settings on every intake, so no restart is needed for the
   flip itself (restart the bridge once anyway to pick up the new code
   if it predates this build).
8. Start the reader: `python gateway_reader.py`. It prints
   "gateway connected as <dummy> — watching N channels".
9. Verify the first gateway trade: within the first session, trades.log
   should show gateway orders firing (FILLED lines end with
   `[gateway]`), and `gateway_trial/path_compare.jsonl` should grow
   lines for both paths. The first `DEDUP … dropped` lines are the
   arbitration working, not an error.
10. Leave the extension exactly as it is. Both paths run; do not close
    room tabs "to give the gateway a clean run" — the trial measures
    the race, and the extension is the failover.

Two settings to keep in sync by hand during the trial (the bridge cannot
see chrome-storage toggles):
- Flip a room to TESTING in the popup → also add its channel id to
  `gateway_reader.testing_channels`, or the gateway keeps firing it live
  while the extension papers it. (The bridge also mirrors the live flag
  from the extension's last order in that room, but the explicit list is
  the one that cannot be stale.)
- Flip the Strategies pullback switch → set
  `gateway_reader.entry_mode` to `"instant"` or `"pullback"` to match.

## Kill switch

`"gateway_reader": {"enabled": false}` in settings.json. Instant: the
bridge refuses gateway posts from the next message on, the reader
process can keep running harmlessly or be closed. The extension is
unaffected either way. `GATEWAY_READER_ENABLED=0` in the environment
forces off regardless of settings.

## What to watch during the week

- **Fill latency vs the extension-era baseline.** Telemetry now tags
  every fill `source=gateway|discord-extension`; compare `total_ms`
  (posted→filled) medians per source, and run
  `python gateway_trial/compare_paths.py` daily for the arrival deltas.
- **One-sided messages.** Gateway-only arrivals are messages the
  extension never posted an order for (chatter it filtered, tabs
  asleep, rooms the dummy joined but a tab missed). Extension-only
  arrivals are the dangerous direction: calls the gateway missed
  (disconnect gaps, channels the dummy can't view, parse divergences).
  Read the samples; every unexplained extension-only ENTRY is a mark
  against adoption.
- **Disconnects.** trades.log names them: `GATEWAY SILENT` (no
  heartbeat >30s in market hours) and `GATEWAY BACK`. Count them; note
  whether any entry landed inside a silent window (the extension
  carried it — that is the architecture working, but frequent windows
  erode the gateway's edge).
- **Dummy account health.** Warnings, forced password resets, phone
  verification walls, "account limited" notices, or a ban. Any of these
  is trial data with a price tag: it says what running this on a real
  account would cost.
- **Divergences.** Gateway orders the extension would have refused (or
  vice versa): AI holds, verify holds, stale refusals — all logged with
  `GATEWAY` lines in trades.log. A divergence that costs money is a
  finding, not noise.

## End-of-week decision criteria

- **Adopt gateway as primary** (extension becomes the fallback that
  still runs): gateway median arrival ≥300ms faster than extension on
  matched messages, zero unexplained extension-only entries, no dummy
  account action beyond at most a warning, and no gateway-caused bad
  trade. "Primary" still means both run — the dedup registry is the
  permanent architecture, not trial scaffolding.
- **Hybrid** (gateway primary for the rooms it hears best, extension
  primary elsewhere): speed win is real but partial — e.g. gateway
  faster on bot-embed rooms, extension-only misses concentrated in
  channels the dummy couldn't join, or disconnects cluster at the open.
  Per-channel numbers in the report decide the split; `testing_channels`
  / `channels` config already supports running a subset.
- **Revert to extension-only** (`enabled:false`, reader retired): any
  dummy ban/lockout, any double-fire (should be structurally
  impossible — if it happens, the registry has a bug and the trial
  stops until it's found), median speed win under ~100ms (not worth a
  ToS-violating account), or unexplained misses in either direction
  that trace to the gateway path.

Whatever the verdict, the comparison record (`path_compare.jsonl`,
telemetry source tags) stays: it is the first honest measurement of how
fast the extension path actually is, room by room.
