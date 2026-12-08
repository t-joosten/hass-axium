# Working conventions — hass-axium

Read this at the start of every session and apply it. **Keep it current:** when the
user establishes a new preference or the workflow changes, update this file in the
same pass (it's the durable, repo-shared record — see [Maintaining this file](#maintaining-this-file)).

`hass-axium` is a Home Assistant custom integration controlling Axium multi-zone
amplifiers over Ethernet (TCP 17037), distributed via HACS. Repo:
`t-joosten/hass-axium`. Integration code lives in `custom_components/axium/`.

## Release & versioning

- **Versioning is `v0.0.x` patch increments.** The next release after `v0.0.N` is
  `v0.0.(N+1)`. Do not jump minor/major without being asked.
- **Bump `manifest.json` `version` ONLY at release**, not per commit. One manifest
  bump per release, matching the tag.
- **All releases are pre-releases** until the integration is verified on real
  hardware. Cut them with `gh release create vX --prerelease`.
- **Hardware-verification checklist = GitHub issue #1.** Everything is currently
  simulator-verified only. Add any new unverified framing to issue #1. Reaching a
  stable (non-pre-release) `v0.1.0` means that checklist is done.

## Release flow (every change)

1. Make the change. **Update `README.md` in the same pass** — keep docs in sync with
   code, never as a follow-up.
2. **Keep `scripts/simulator.py` in sync** — it emulates the amp's *control protocol*
   (not AirPlay/audio). Every new command the integration sends must be handled by the
   simulator so features can be verified end-to-end.
3. Verify against the simulator (see below). For card JS also run `node --check` and,
   for non-trivial logic, a small standalone node harness with a fake `hass`.
4. Bump `manifest.json` `version` to the release version.
5. Commit. End the commit message with:
   `Co-Authored-By: Claude Opus 4.8 <noreply@anthropic.com>`
6. Push `main`, watch CI to green (`gh run watch`), then `gh release create vX --prerelease`.
   - CI = hassfest + HACS validate. Both must be green. (The HACS `brands` check is
     expected to be ignored since the domain isn't in home-assistant/brands.)
   - Pushing straight to `main` may get flagged by the auto-approver; if a combined
     `commit && push` is denied, commit first, then push as a separate step.

## Verifying against the simulator

- `python scripts/simulator.py` emulates an AX-800DAV on TCP 17037. Run it in the
  background and stop it with **TaskStop** (a user rule denies `powershell -Command`
  via Bash; do not use taskkill/powershell to stop it).
- `python scripts/probe.py <host>` is a standalone stdlib diagnostic — sends framing
  and prints decoded replies. Output is ASCII-only (Windows cp1252 consoles can't
  print Unicode arrows — use `>>`/`<<`).
- The integration package `__init__` imports HA, so unit-test submodules by loading
  them directly rather than importing the package.
- **Real amplifiers do NOT echo a *set*** — they only reply to an explicit *request*
  (verified on hardware, AX-800-X fw v5). So every write is followed by a read-back:
  media_player setters call `_refresh()` (→ `async_request_zone_state`); the controller
  name/gain/special/auto-power setters and the tone `number` re-request after writing;
  `async_set_source_name`/`async_set_zone_name` re-read the name. Without this, control
  changes never reflect in HA on real hardware and the cards look dead. The **simulator
  models this**: a client's set updates state silently (`echo=False`); only a change
  typed at the sim console broadcasts (front-panel emulation). The sim's old
  always-broadcast-on-set behavior *hid* this whole class of bug — keep sets silent.
- **Zone polling**: the amp broadcasts changes made by *other TCP controllers* (verified:
  a second client's source change reaches HA), but front-panel/IR changes aren't reliably
  pushed. `__init__` schedules `async_track_time_interval` (30s) → `controller.async_poll_zones`
  (re-reads power/mute/volume/source for every known zone, **plus source names** so an on-amp
  rename shows without a reconnect) so on-amp changes reach HA and the cards. Firmware/temp come
  from the temperature sensor's own extended-info poll. Poll re-requests are cheap and cause no
  state write when unchanged. **The poll must be GENTLE (v0.0.145)** — the old one wrote every
  zone's 4 reads + 4 extended-info requests (temp AND peak sensor each asked, for both units)
  back to back, half for the OFFLINE expansion amp, and the amp's Media Player then dropped out
  3-10 s on ~1 in 8 polls (the user's "random pauses", always on the poll's :00/:30 beat).
  Measured 2026-12-07 off-beat with a 2nd TCP client replaying the exact 57-frame poll: control
  3/20 bursts → dropout; same frames paced 30 ms apart 0/20; burst without the offline unit 0/20;
  isolated SOAP (watchdog/MA polls), source names, ext-info alone: no effect. So the poll now
  paces frames (`POLL_FRAME_GAP`), skips zones/units silent > `POLL_SILENT_AFTER` (90 s, counted
  from the later of last reply / connect) except every `POLL_SILENT_EVERY` (10) cycles, and
  `async_poll_extended_info` dedupes per unit (`POLL_DEDUPE`). Dropouts ~4 s after an MA track
  change are a separate, stream-side effect.
- **Reconfigure flow**: `config_flow.async_step_reconfigure` lets the user edit host/port on an
  existing entry (Settings → the entry → Reconfigure) without losing discovered zones/sources —
  needed because the ICS-bridge amp IP changes on reboot ([[axium-amp-network-setup]]). It
  re-probes to validate, then `async_update_reload_and_abort(data_updates=…)`.
- **Media Player source detection** (verified on the AX-800-X, fw 5.6.0): the amp HAS an internal
  **Media Player** (source `0x12`) — it answers media-status there and `0x12` is selectable — but
  NO **AirPlay** (`0x10` silent; `0x3A/88h` AirPlay-status also silent). So it streams via
  UPnP/DLNA/Pandora/TuneIn/USB, not AirPlay. The integration **auto-detects** internal players:
  `_request_media_sources` probes each `MEDIA_SOURCE_BYTES` with a media-status request at connect;
  a `0x3E` reply marks it present (`controller.media_sources()`), and the media_player appends them
  to `source_list`/`source_ids`/select via `_effective_source_ids`. now-playing/transport already
  lights up for `MEDIA_SOURCE_BYTES`. Simulator (a DAV) answers media-status only for `>=0x10` sources
  it has (0x10+0x12) — keep it that way so the integration doesn't over-detect Media Player 2-8.
- **One internal media player per *stack*, not per amp** (probed on the real 2-amp AX-800-X stack):
  only Media Player 1 (`0x12`) answers a media-status probe, and it answers for **every** zone on both
  amps (1-16); `0x13`-`0x19` and AirPlay `0x10` stay silent. `0x29` (Source Name and Options) lists only
  the 8 analog sources (S1-S8, device byte 0) — the media player is not a reassignable source slot there.
  So a second internal player would need enabling/assigning **on the expansion amp itself** (feature-
  unlock/setup, not in the control protocol; the expansion amp isn't even directly TCP-reachable — only
  via the master's relay). Nothing to change in code: `_request_media_sources` already probes `0x12`-`0x19`,
  so if a 2nd player were ever enabled it'd auto-appear. **CORRECTION — the Media Player stream is
  PER-AMP, NOT stack-wide** (an earlier "stack-wide" claim here was WRONG; disproved by direct
  hardware listening tests on 2026-07-10): each amp drives only ITS OWN zones' Media Player.
  Amp 1's MA stream → zones 1-8, amp 2's → zones 9-16; they are **independent** streams. Verified:
  playing on amp 2's MA player (`media_player.zone_16_2`) made zone 9 play *that* content while amp 1
  played something else; with amp 1 streaming and amp 2 idle, zone 9 was **silent**. The `0x12`
  media-status answering for all 16 zones (above) is about *source detection*, not audio routing —
  don't infer stack-wide playback from it. **The amps CANNOT be synced**: `media_player.join` → HTTP
  500 (GROUPING feature bit off), and pushing amp 1's live flow URL to amp 2's renderer makes amp 2
  play amp 1's *queue from its own start position* (different song), so there's no way to time-align
  them. **Whole-home audio = play the same content on BOTH amp MA players** (drifts slightly, no sync).
  Zones tap in/out via the Media Player source + power; toggling a zone must NOT stop its amp's stream.
- **`state` must check power FIRST** (media_player `AxiumMediaPlayer.state`): while the shared internal
  Media Player plays, the amp reports **every** zone's source as `0x12` with the **turn-on bit clear**
  (verified on hardware: powered-off zones show `POWER=OFF SOURCE=0x12`). `media_state(0x12)` is global,
  so reading it before power made those off zones report `PLAYING` — which lit up every zone's Media
  Player cell in the matrix. So: `power is None`→None, `not power`→OFF, else check the media source. An
  off zone is OFF regardless of the shared player.
- **Per-source audio delay is per-ZONE (0x31)** — verified on real hardware (probed the amp:
  each zone replies with a delay byte PER SOURCE; zone 2 had `[0,0,0,0,0,0,0,120]` = S8 600 ms,
  matching the amp web app's *Delays* screen). NOT a single per-zone value — the OLD `state.audio_delay`
  (one byte) was wrong. Now `ZoneState.source_delays` = `[ms per source, S1 first]`; the setter
  `async_set_source_delay(zone, index, ms)` resends the WHOLE 8-byte array (others from cache) with just
  one entry changed, then re-reads (the amp doesn't echo a set). Exposed as **`AxiumSourceDelay` numbers,
  one per source (S1..S8) per zone**, on the ZONE device (`number.py`, `EntityCategory.CONFIG`, **mode
  SLIDER**, **0-600 ms / 5 ms steps**). **MAX IS 600 ms (byte 120), NOT 1275** — verified on hardware: the
  AX-800(-X) firmware/web app cap at 600 ms and **silently reject** a set of 605 ms+ (the delay stays at
  its previous value, no error). A 1275 ms slider was the "after sliding I can't update again" bug: any
  drag above 600 ms was rejected so the value never moved. `AUDIO_DELAY_MAX_BYTE=120` caps the entity and
  clamps the outgoing bytes (`async_set_source_delay`); the sim models the reject (ignores per-source bytes
  >120, keeping the prior value). The entity **`name` is a live property** = `<source name> delay` —
  it maps its source number → byte (`SOURCE_NUMBER_TO_BYTE`) → `controller.source_name(byte)` (the amp's
  renamed name, e.g. "PC delay"), falling back to `SOURCE_BYTE_TO_NAME` ("Source N"); it registers a
  **diagnostic listener** (as well as the zone listener) so a source rename refreshes the label. The
  entity_id stays the `..._source_N_delay` original (registered in v0.0.103), so the rename-driven label
  only changes the friendly name. "No delay for the media player source" (protocol), so only the 8 analog
  sources. Simulator: `Zone.source_delays` (list of 8); 0x31 handled separately (reply lists all sources;
  a single-byte command sets all — the protocol's back-compat rule). **Replacing `audio_delay` left 16
  orphaned `..._zone_N_audio_delay` numbers** (permanently `unavailable`, one per zone) — `number.py`
  `_prune_obsolete_numbers` (called each `async_setup_entry`) removes any `number` whose unique id ends
  with a suffix in `_OBSOLETE_NUMBER_SUFFIXES` (`("_audio_delay",)`), so a removed number-key self-cleans
  on reload. Add future removed number keys to that tuple. (Same pattern as the alarm-sensor prune.)
- **What the control protocol can/can't do** (AxiumCommsProtocol.pdf, 25pp): network config IS
  settable — `0x3A`: setting `01h` = amp network name, `02h` = NTP time server, `03h` = flags
  (bit0 0=DHCP/1=Static) + 16 bytes IP/subnet/DNS/router; `83h` reads the IP config back;
  `08h`/`88h` = AirPlay enable/status (only meaningful on AirPlay hardware). We implement `01h`
  (name, mirrored from the hub rename) and `03h`/`83h` (IP). The amp's clock/DST + NTP (`02h`)
  and KNX/feature-unlock (`0x64`)/digital-IO are **intentionally not implemented** — the amp's
  native scheduler is unused (HA does alarms/sleep), and the rest are niche/model-specific.
  **UPnP/DLNA/Pandora/TuneIn are NOT in the protocol** (amp web-UI/app only, at `http://<amp-ip>`);
  media servers (SMB shares) = `0x3B`; media control/status = `0x3D`/`0x3E`/`0x3F`.
- **Multi-amp stacks / per-unit devices**: the controller tracks a `UnitInfo` per amp
  (`controller._units`, keyed by unit id; `units()`, `unit(id)`, `primary_unit_id`). Device
  info (0x14) accumulates one unit per reply; extended info (0xB9) is keyed by the unit id at
  `data[2:4]` and requested **per unit** (`async_request_extended_info(unit_id)`). Legacy
  single-value props (`temperature`/`_firmware`/`_mac`) mirror the **primary**. **Device model:
  the logical HUB and the PRIMARY AMP are SEPARATE devices** (so they carry independent names —
  hub "Axium Hub" vs primary amp "Main"): the hub is `(<entry>)` (model "Hub", a container), the
  primary amp is `(<entry>_amp_primary)` (`via_device` the hub) — its identifier has NO `_unit_`
  so the dashboard still treats it as the master stream; expansions are `(<entry>_unit_<uid>)`
  `via_device` the hub. `_amp_identifier(primary)` → `_amp_primary`. **The primary-amp identifier is
  `helpers.primary_amp_identifier(entry_id)` — use it, never the raw `f"{entry_id}_amp_primary"`
  literal** (a copy-paste of the old `(DOMAIN, entry_id)` idiom silently strands an entity on the hub;
  that's how clipping/preset-select/source-name got left behind and later moved). ALL amp-hardware
  entities go on the amp device (zones' `via_device`, temp/peak, **clipping binary_sensor**, static-IP,
  auto-power/gain switches, source-gain + standby numbers, **preset select, source-name texts**); only
  the stack-wide/system entities stay on the hub (alarm switch + alarm sensors, all-zones sleep number
  + sensor). Renaming the **hub** device syncs the entry title only;
  renaming the **primary amp** device (or an expansion) pushes the amp network name. **Migration
  note:** on upgrade, existing amp entities re-parent from the old hub device to `_amp_primary`
  (unique_ids unchanged, so no data loss); the old hub keeps its `name_by_user` (rename to "Axium
  Hub"), the amp defaults to "Axium 1" (matching the amp-stream MA player name), and expansion amps keep their own names. **MAC-collision trap (fixed):** the amp's MAC was still registered on the OLD hub
  device from before the split, so `_update_unit_extended` setting it on `_amp_primary` raised
  `DeviceConnectionCollisionError` on EVERY extended-info (0xB9) reply — which unwound the read loop
  and made the controller reconnect (a flapping connection: zones up, sources flashing then gone).
  Setup now clears the hub's leftover `connections` (`async_update_device(hub.id, new_connections=set())`)
  so the primary amp claims the MAC. **Defensive:** the controller wraps its device-info / extended-
  info / stack callbacks in try/except + `LOGGER.exception` — a registry callback must NEVER take down
  the amp link (that's what turned a one-line bug into a full outage). **The entity-listener dispatch is
  guarded too:** `_notify` (per-zone) and `_notify_diagnostics` both wrap `callback()` in try/except —
  they fire from the read loop just like the registry callbacks, so a raising `_handle_update` would flap
  the connection the same way; guarding only the registry callbacks left that gap. Zones
  nest under their owning amp (`media_player` `via_device`); per-unit temp/peak sensors
  (`AxiumSensor(unit_id=…)`, expansion ids suffixed `_unit_<uid>` so primary sensors aren't
  orphaned). Config: `CONF_UNITS=[{unit_id,primary}]` + `UNIT_KEY` on each `CONF_ZONES` entry
  (`helpers.zones_from_units`/`units_config`/`get_units`). **Auto-detect**: controller debounces
  a `set_stack_callback` ~2s after the stack settles; `__init__._handle_stack` reloads the entry
  when a new unit/zone appears (guarded to add-only; primary implicit for legacy config → no
  spurious reload). The **reconfigure flow re-scans** the stack too. Simulator: `--peer-zones`
  gives a 2nd unit; its 0x39 handler now replies **per requested unit** (distinct temp/fw/MAC).
- **Stack discovery + zone-conflict auto-resolve** (verified on real 2-amp hardware): the runtime
  `_request_device_info` must **NOT** set `NO_EXPANSION_REPLY` (0x01) — that flag makes real amps
  answer only for the connected unit (the sim ignores it, which hid the bug); use
  `REPLY_ON_PORT_ONLY|LIST_ZONES` (0x06) so the connected amp relays to and surfaces every stacked
  unit. A factory expansion amp also claims zones 1-8 (clash), so units won't merge; the controller
  auto-resolves in `_run_stack_check` → `_find_zone_conflict`/`_resolve_zone_conflict`: reassign the
  non-primary clashing unit to a free block via `async_set_zone_assignment` (**`CMD_ZONE_ASSIGN`
  0x2E** = dev id + zone list; **relays across the stack** — send it to the connected amp and it
  reaches the target), then re-discover. `_resolved_units` guards against loops; the primary is never
  touched. Self-healing: re-applies each connect (0x2E may not persist a reboot). Sim handles 0x2E
  (updates `peer_zone_numbers`); test the clash with `--peer-zones "1=..,..,8=.."`.
- **Per-amp diagnostics/network**: extended info (0xB9) also yields `UnitInfo.ip`, `manufacture_date`
  (→ device `hw_version`) and `locked`. Network settings (0x3A) are **per unit** (keyed by the unit id
  in the reply, requested per unit at connect, relayed like 0x2E): `network_known/is_static/ip(unit_id)`
  + `async_set_network_static(static, unit_id)`. So there's a **Static IP switch per amp** device (primary
  keeps the legacy unique id; expansion suffixed `_unit_<uid>`). media_player exposes `zone_number`
  (stack-wide physical zone).
- **Zone device model = physical channel (+ pre-out)**: each zone device's `model` is `Zone <N>` where
  `<N>` is the zone's 1-based **physical channel within its owning amp** (`helpers.amp_zone_positions`),
  matching the amp web app's "Amp Zone" (a stacked amp's zones 9-16 show as Zone 1-8 under that amp).
  Shown as the device's subtitle in the devices list. **Zone type is NOT in the control protocol** —
  verified by raw probe: device-info (0x94) lists zones as plain bytes (`01..08`), no pre-out marker,
  and the amp's own web app (which tunnels the *same* protocol over `/axium.cgi`) computes it from a
  fixed per-model layout. So `helpers.zone_type_label` mirrors that: `PREAMP_ZONES_BY_MODEL` (const)
  marks AX-800/AX-800-X (type `0x84`/`0x90`) physical channels **7-8 as `Pre-out`** (6 amplified + 2
  pre-out), appended to the model (`Zone 7 · Pre-out`). Derived from the unit's `model_code` (read over
  the protocol), so it needs no HTTP scraping and covers the whole stack. media_player sets it at setup
  (best-effort if `model_code` is known then); `__init__._enrich_zone_models` re-applies it idempotently
  when device info (with the type code) arrives, covering the setup/device-info race. Sources already
  carry their physical label: the source-name text entity is named `Source <N>` via `SOURCE_NUMBER_TO_BYTE`.
- **Static IP switch** (`AxiumStaticIPSwitch`, switch.py): reads the amp's network config at connect
  (`controller._request_network_config` → `_handle_network_settings` caches `NetworkConfig`); the hub
  switch toggles `async_set_network_static` which re-writes the *current* IP/subnet/DNS/router with the
  static flag set/cleared (pins the working IP; DHCP direction can move the IP → risky over the
  portproxy). Turn back to DHCP before relocating the amp to another subnet.
- **Static-IP-across-subnets trap** (hit on real hardware): a static address is only valid on the
  subnet it was set on. If both amps are static on the old subnet and you move them to a new
  router/subnet, they keep the invalid address and are **unreachable** (no DHCP lease, no mDNS/SSDP).
  Flag byte (`0x3A/03` `data[3]`): bit0 = static (`0x03` static, `0x02` DHCP; bit1 is an always-set
  status bit — mask with `NET_FLAG_STATIC`=0x01, don't compare the whole byte). **Recovery** (verified):
  reconnect the amps to the original subnet, clear static (switch off → `async_set_network_static(False)`,
  or write `0x3A/03` with bit0 cleared + current addresses directly to the amp), then move — they DHCP a
  new lease on the new subnet. The amp keeps its address on DHCP renewal, so clearing static on the old
  subnet doesn't drop the connection. HA's switch state can lag the amp; a `config_entries/reload`
  re-reads the config and syncs it. The primary keeps `.137.2` on the portproxy; the expansion is cleared
  via relay. When the HA switch write's read-back lags, verify the real state with `probe.py --send 3AFF<uid>83`.
- **Zone rename → amp**: renaming a zone's device (HA pencil) is mirrored to the amp.
  `__init__` listens for `dr.EVENT_DEVICE_REGISTRY_UPDATED`; when a zone device's
  `name_by_user` changes it calls `async_set_zone_name` (`CMD_ZONE_NAME` 0x1C, ~15-byte
  cap). We never write the registry back, so it can't loop. (Source names have their own
  editable text entity; zone names use the device pencil.)
- **Hub rename**: the same `_handle_device_rename` listener also mirrors the **hub**
  device's `name_by_user` → the **config-entry title** (so the integrations page shows the
  chosen name) **and pushes the amp's own network name** to the primary via
  `controller.async_set_amp_name` (`0x3A` setting `01h`; the amp name is hostname-style
  `a-z 0-9 - _`, so the display name is slugified by `_slug_amp_name`, cap `AMP_NAME_MAX=31`).
  Renaming an **expansion amp** device pushes the name to *that* unit (relayed). No read-back
  (nothing reflects the amp's own name; it just mirrors the HA name). The **reconfigure flow**
  also carries a **Name** field (the whole stack is one TCP connection — a single host/port —
  so there's no per-amp connection to configure; renaming there updates the title *and* the hub
  device name unless it has a `name_by_user` override). **`async_setup_entry` NO LONGER forces the
  title from the hub device's `name_by_user`** — that was reverting a user's own entry-title edit
  back to the device name on every reload ("Axium Hub" → "Axium 1"). The config-entry **title** and
  the hub **device name** are now independent HA names; renaming the hub *device* (pencil) still
  syncs the title via `_handle_device_rename` + pushes the amp network name, and the hub card shows
  the hub device name (`_hub().name` = `name_by_user||name`). (Note: the hub device IS the primary
  amp device — one device, one name; a separate hub-vs-"Main"-amp split would need re-parenting.)
  A title-only update does **not** reload the entry (`_async_update_listener` compares only
  `entry.options`). Expansion amps are separate devices renamed via their own pencils.

## Dashboard card (`custom_components/axium/lovelace/axium-source-card.js`)

- Vanilla-JS web component (shadow DOM, no build step). Validate with `node --check`
  and **check for stray control/null bytes** before committing:
  `perl -ne 'print "$." if /[\x00-\x08\x0b\x0c\x0e-\x1f]/'`. A null byte has twice
  slipped into a string literal that renders as a space (e.g. `.join(" ")`), making
  `file` report "data"/"binary" — replace the separator with a printable char.
- **A card's `Axium<Name>Card.styles = \`…\`;` assignment MUST come AFTER its `class`
  declaration.** `class` declarations are NOT hoisted (TDZ), so a `.styles` assignment
  placed *before* the class throws `ReferenceError: Cannot access 'Axium…Card' before
  initialization` at module-eval time — which aborts the whole script so the trailing
  `customElements.define` block never runs and **every** card fails ("custom element not
  found"). This bit v0.0.128 (the sleep card's styles were inserted before its class).
  **`node --check` does NOT catch it** (syntax is valid) — before releasing card JS, also
  **evaluate the module**: stub `HTMLElement`/`customElements`/`window`/`document` and run
  `new Function(fs.readFileSync(file,'utf8'))()` in node; a clean run + `window.customCards`
  length == card count proves it loads.
- **Shared card design system** (introduced with the Quick Play redesign, then applied
  to ALL cards in v0.0.128, **one self-contained commit per card so any card's look can be
  `git revert`ed on its own**): 16px `ha-card` padding, **1.25rem / weight-500** titles with
  `letter-spacing:0.2px`, **full-round pills** (`border-radius:999px`, selected = `--primary-color`
  bg + `--text-primary-color`) for chips/selectors, **rounded list surfaces / tiles**
  (`border:1px --divider-color`, radius 12-14px, hover = primary border + soft shadow),
  **circular icon buttons** (hover `--secondary-background-color`), primary accents, and larger
  sheet radii (18px mobile). Each card keeps its OWN `Axium<Name>Card.styles` string. **The Sleep
  card used to reuse `AxiumAlarmsCard.styles`** — it now has its own `AxiumSleepCard.styles` (a copy,
  then redesigned) so alarms/sleep are independently revertible; don't re-point it back at the alarms
  styles. When restyling, prefer **styles-only** edits (no markup/handler changes) so a card's
  redesign is a clean, revertible diff.
- **Card title + `hide_title`**: every card renders a title (**source** = source name, **hub** = hub/amp
  name, **matrix** = `name || "Zones"`, **alarms** = "Alarms", **sleep** = "Sleep timers", **volumes** =
  "Volumes", **quickplay** = NONE by default — shown only when `config.name` is set, per user request), overridable by `config.name`. A **`hide_title: true`** config
  key hides it on any card (default shown); each editor has a **"Hide card title"** boolean
  (`{name:"hide_title", selector:{boolean:{}}}` + a `computeLabel` entry). Cards that rebuild markup gate
  it with `${this._config.hide_title === true ? "" : \`<div class="title">…\`}`; the build-once cards
  (source, hub) toggle `titleEl.hidden`. The hub card's title is a top row **above** the icon/status
  body (the amp name moved out of the body into the title, so `.hub`'s `align-items:center` centers the
  **icon against the status+amp-list**, per the request).
- **Alarm/sleep countdown lives in a row header, NOT a full-height right column.** Both cards put the
  countdown (`.cd`) in a `.rhead` flex line next to the name (`justify-content:space-between`), so it sits
  **top-right by the name** instead of vertically-centered over the day/quick buttons (the reported
  overlap). Sleep's `.row` is `flex-direction:column` (`.rhead` over the `.quick` buttons); its `.cd`+
  cancel `.x` sit in a `.rright` group. Alarm's `.cd` keeps its `data-id` (that's how `_tickCountdowns`
  finds it). Matrix corner all-power button is `align-items:flex-start; padding-top:4px` so it tops the
  header row instead of centering low.
- **Alarm add-form media picker** ("Pick a Music Assistant track") is the **last** field and
  **collapsible**: `_openMediaBrowse` toggles (`if (!box.hidden) { box.hidden = true; return; }`) so
  re-clicking closes it instead of re-expanding.
- Chip interactions: **tap** toggles the zone, **long-press (500ms)** opens the zone's
  device page (`_attachChipHandlers`/`_openZoneDevice`, pointer events; navigates to
  `/config/devices/device/<device_id>` via a `location-changed` event, more-info
  fallback). Device id comes from `hass.entities[id].device_id`.
- The same JS file defines THREE cards, all registered in one guard block and pushed to
  `window.customCards`: `axium-source-card`; `axium-hub-card` (compact amp status:
  model/fw/zones-on/temp/clipping + all-off; tap opens the hub device page); and
  `axium-matrix-card` (zones × sources routing grid; tap a cell to route a zone to a
  source, tap the zone's currently-active cell to turn that zone off — no Off column).
  The matrix headers are interactive too (a popover overlay, `#overlay`/`#sheet`, covering the **dashboard
  content but NOT HA's sidebar/header**: `.overlay` is `position:fixed`, and `_showOverlay` measures
  `ha-sidebar` (`document.querySelector("home-assistant")…ha-sidebar` bounding rect) to set the overlay's
  `left`, and offsets `top` by `var(--header-height,56px)` — best-effort, falls back to full-viewport if
  HA internals moved. **The `.sheet` is a SIZED, centered popover, not a fill** (`.ssresults` still
  flexes): mobile = almost-full (`width:94%`, `max-height:88vh`, rounded) with a backdrop margin so you
  can **tap outside to close** (the overlay-target click handler now actually reaches the backdrop);
  desktop (`@media min-width:768px`) = small (`width:360px`, `max-height:72vh`) and **anchored just below
  the tapped header** — `_showOverlay(anchorEl)` measures the anchor's rect vs the overlay's and clamps
  the sheet into view (`sheet.style.left/top`, `transform:none`), so the cursor barely moves; no anchor
  or mobile → CSS-centered. The three openers (`_openZonePanel`/`_openStreamPanel`/`_openPresetPanel`)
  take the clicked `rh`/`ch` element and forward it. It used to `width/height:100%`-fill the region (an
  earlier `inset:0` full-viewport covered the menus — the user didn't want that either).):
  **tap a zone name** → the zone popover (`_openZonePanel`): a
  **power** toggle (`_togglePower`), a **volume** slider + mute, and the zone's **tone/EQ** controls —
  **bass/treble/balance** sliders (`number.set_value`) + **loudness** and **mono** toggles
  (`switch.toggle`; both rendered by a generic `toggle()` and refreshed by iterating `.toneswitch`),
  found on the zone's device via `_toneEntities` (matched by entity-id suffix `_loudness`/`_mono`).
  **Mono is hardware-verified** (AX-800-X: toggling `..._mono` on/off is accepted and reflected in the
  0x0C special-features read-back) — it's the fix for a **single-speaker zone** (sums L+R so the one
  speaker plays the full mix; balance on such a zone only changes the connected side, which is expected,
  not a bug — the amp accepts balance −20..+20 both ways, also verified).
  Now-playing and transport
  were removed from the zone popover (they belong to the stream, not the room). Slider debounced via
  `_scheduleVolume`, live-refreshed by `_refreshPanel` from `_update` unless mid-drag (tone sliders
  skip refresh while `_panel.toneDrag`); `disconnectedCallback` clears the timer.
  **Amp streams link by amp — NOT by zone name** (names collide with unrelated devices, e.g. a "Woonkamer" TV):
  `_ampNameFor` walks the device tree (zone device → `via_device` amp device → `name_by_user||name`,
  e.g. "Axium 1"); `_ampStreamPlayerFor` returns the `music_assistant` player whose friendly_name
  **equals that amp name** (so the user renames the ~2 amp-stream MA players to the amp device names in
  MA; unmatched → null → falls back to the zone, never a wrong device). Turning a zone **off**
  (`_turnZoneOff`, used by both `_togglePower` and the cell-tap `_route`) **only powers off the amp zone
  — it must NOT stop the MA stream**: an amp's Media Player stream is shared by all its zones (its 8
  per-amp DLNA renderers alias one stream), so stopping it silences every other zone on that amp (the
  reported "disable one zone → all go silent" bug). The state fix
  (power-first) is what makes an off zone read OFF instead of the shared stream's PLAYING. **Amps
  advertise only
  1 MediaRenderer/amp via SSDP** (the first embedded zone) so MA/HA discover only a few of the 16
  per-zone renderers — an amp-firmware limit, not fixable card-side. **hold a zone name** →
  open the zone device page (`_attachHold`, reused 500ms hold pattern); **tap an analog source name**
  → preset picker (`_openPresetPanel`) that applies a preset onto that column set-exactly
  (`_applyPresetToSource`: preset zones → that source, other zones on it → off), mirroring the
  source card's preset semantics.
  **The "Media Player" source column is split into one STREAM column PER AMP** (`_columns()` +
  `_amps()`, which groups zones by their `via_device` amp → `Axium 1`/`Axium 2` and flags the **master**
  = the amp whose identifier has **neither `_unit_` nor `_zone_`**). The `_zone_` exclusion matters:
  `_amps()`/`axiumAmps` fall back to the zone device (`|| zdev`) when the `via_device` amp isn't
  resolvable yet (a registry-sync window, e.g. the split's re-parent) and a zone id also lacks `_unit_`,
  so `!includes("_unit_")` alone mis-flagged a lone zone as the master amp. Each stream column carries the media source id (0x12)
  so routing/toggle is unchanged. **Ownership is per-amp (the corrected, honest model):** each stream
  column owns **only its own amp's zones** (`Axium 1` → 1-8, `Axium 2` → 9-16; `.cell.blank` for the
  rest) — an amp's stream can NEVER play another amp's zones, so there's no "master spans all". **Zones
  rest) — an amp's stream can NEVER play another amp's zones, so there's no "master spans all".
  **Highlighting** (`_streamCellActive`) is now trivial: a stream cell only exists for the zone's own
  amp, so the zone lights there whenever it's powered on and on the Media Player. **Tapping a stream
  cell** (`_route(zone, src, ampId)`): the room's *active* cell → turn that room off; else put it on the
  Media Player and `media_play` (resume) that amp's stream. **Tapping a stream header** opens
  `_openStreamPanel(ampId)`: now-playing + transport + volume driving that amp's MA player
  (`_ampStreamPlayerByName(amp name)`), a **preset dropdown** (`_applyPresetToStream`: start the amp's
  stream, its own preset rooms → Media Player, drop the amp's others), an inline **Music Assistant
  search** — the **shared `<axium-ma-search>` custom element** (`AxiumMaSearch`, own class + shadow DOM),
  embedded by BOTH the matrix stream panel (`mode="play"` — a row tap plays it now via `enqueue:"play"`)
  AND the alarms wake-song picker (`mode="pick"` — a row tap fires a **`pick` CustomEvent** to store it and
  plays nothing; `startBrowse=true` opens on the library root). One implementation → identical search UX
  everywhere. Set-once props `.hass`/`.player`/`.mode`/`.startBrowse` (no attributes); parents push fresh
  `.hass` on every update (it's read at query time). **Searches auto-run ~1s after typing stops**
  (debounced) as well as on Enter / the button. **Search speed (v0.0.144):** slowness is MA↔Spotify, not the
  card — MA 2.10.14 gives each provider an **8 s soft timeout** (`SEARCH_PROVIDER_SOFT_TIMEOUT`); a slow provider
  keeps running in the background, its result is **cached**, and identical concurrent searches share ONE
  provider task (`task_id` dedupe). Spotify (2 accounts on the box → 2 requests/search; the provider is now
  "unofficial", **no client-id option**) rate-limits after ~3-4 rapid searches → answers at exactly ~8 s with
  no Spotify results (measured 2026-11-30; unthrottled = 0.7-2.2 s). So the element: auto-search only from
  `AXIUM_SEARCH_MIN_AUTO`=3 chars and never the query on screen; page-wide `axiumSearchCache` (10 min,
  `${player}|${query}`); an answer ≥ `AXIUM_SEARCH_PARTIAL_MS` (7.5 s) is partial → `_refill` re-asks the same
  query (pauses `AXIUM_SEARCH_REFILL_MS`, max 4) until one answers in time, updating the list (only re-rendered
  while `_state.view === "results"`; a drill keeps its screen, groups still updated for Back) with a
  `.ssmore` "More results loading…" note. `searchSeq` = query identity (refill/cancel), `seq` = render guard.
  `music_assistant.search` `library_only` is instant but the box's library is ~empty — not useful. Results group into an **All** tab (default, all hits) plus
  a tab per type (`_tabOrder`/`_tabLabel`: Tracks/Albums/Playlists/Artists/Radio/…), common types first
  then the rest alphabetically, so **nothing a search returns is dropped**; empty search → no tabs. **A new
  search keeps the currently-selected tab** if the new results still have that category (else falls back to
  All) — so refining a query from within e.g. the Tracks tab stays on Tracks.
  **Bucketing (`_bucket`) is NOT purely `media_class`:** radio stations come back with a generic
  `media_class: "music"` (radiobrowser/TuneIn) — detect them by the **raw content-id provider prefix**
  (`radiobrowser://`/`tunein://`/`radionet://`, or `media_class === "radio"`) and put them in a dedicated
  **Radio** tab; the leftover generic `"music"` is labelled **Music**. (Match the raw prefix, NOT
  `_providerLabel`'s display string — that would couple bucketing to a human-facing label.) Rows show
  cover art, title, and the **provider** (`_providerLabel`). A **"›"** drills in (`_drill(item, back)`),
  **one browse per tap, on demand**, with a spinner while loading (MA↔provider-bound). **Back steps up
  exactly one level at any depth:** each list is rendered with a `back` (parent re-render, null at top)
  and a `rerenderSelf` (passed as the child's `back` when drilling) — no `_state.home` single-level hack.
  Error paths use `_renderError(msg, back)` which KEEPS the Back button (don't overwrite `.ssresults` with
  bare text). **Do NOT re-add a `media_play` nudge** in play mode: this MA player reports `state:"playing"`
  even while paused (DLNA desync, verified via `media_position` freezing), so a nudge un-pauses a
  just-paused stream (the old "pause doesn't work" bug); `enqueue:"play"` reliably auto-starts without one
  (`"replace"` was flaky for a lone track). **Switch-from-playing double-fire** (`_activate`): verified on
  hardware that a `play_media` arriving while the amp's renderer is already PLAYING **stops it (→ idle)
  instead of switching** — and a second `play_media` from the now-idle state actually plays the new track
  (the user's "tap once → music stops, tap again → plays"). So `_activate` fires `play_media`, and **if the
  player state was "playing", fires it again ~1.5s later**. From idle it's a single fire (no double). Don't
  "simplify" this to a single call. **The deferred play is a stored, cancellable timer** (`_playTimer`,
  cleared by `_cancelPlay`): cancelled at the start of a new `_activate` (rapid taps don't stack), in
  `disconnectedCallback`, and via the public `cancelPending()` which the matrix `_closePanel` calls — else
  it would fire `play_media` ~1.5s AFTER the user closed the popover / hit Stop (the popover only hides,
  it doesn't remove the element). **`_activate` (play mode) dispatches a `play` CustomEvent** so the stream
  panel can set its optimistic `_panel.streamPlaying=true` + refresh the stop-button icon (the isolated
  component can't touch `_panel`, and `_refreshStreamPanel` never sets streamPlaying=true because reported
  "playing" is untrusted) — without it the Stop button stayed on ▶ and did `media_play` (resume) after a
  search-initiated play. **DO NOT prefetch per-row browses** (an old `_streamItemCount`
  fired a `browse_media` per album/playlist row for a track count — a burst of ~10-15 concurrent
  `browse_media` calls **hangs Music Assistant**; removed). The WS calls are the module fns
  `axiumMaSearch`/`axiumMaBrowse`. NB: `search_media`/`browse_media` return items whose
  `media_content_type` is a generic **`"music"`** for every class (Spotify etc.) — the `media_class` is
  what differentiates track/album/artist/playlist; pass the item's own `media_content_type` back to
  browse/play (it works). **Async guards:** every `await` in the search/browse path re-checks the panel is
  still the same object (`this._panel === panel`) and search re-checks `panel.searchSeq` — closing the
  popover, switching amps, or a slower older query can't render into the wrong/torn-down panel. NB: `search_media` returns only
  title/thumbnail/type/content_id/can_* — NOT duration, year, or a separate artist (baked into the
  title); MA exposes no per-item WS for the richer fields. There's also a **Browse Music Assistant** button
  (native `hass-more-info` on the amp's MA player). Shows a "rename the MA player to <amp name>"
  hint when unmatched. `_refreshPanel` dispatches to `_refreshStreamPanel` for `type:"stream"`.
  **NO "play on all amps"/whole-home** — it was built then REMOVED: the two amps can't be time-synced
  (see the media-player note), so playing the same content on both drifts badly and is useless. A single
  external streamer (e.g. WiiM) feeding all zone inputs is the real whole-home path, not the control
  integration.
  **Zone ordering:** every card lists zones by physical `zone_number` (1..16+) via module helpers
  `axiumZoneNumber`/`axiumSortZones` (matrix/source/volumes/sleep/alarm-add). Card editors' "zones to
  show" is a **sorted `select`** (not the HA entity picker, which can't be ordered) via
  `axiumZoneSelectOptions`, so the config lists zones 1..16 too. Sleep rows sort by the zone number
  parsed from the timer entity id (`_sleepZoneNum`).
  Matrix **corner power button** (`.allpower`, `_toggleAllPower`): if any zone is on → `turn_off` all,
  else `turn_on` all; highlighted `.on` when any is on. **Per-source power toggle** (`.srcpwr` in each
  `.colhead`, `_toggleSourcePower`): OFF (source has active zones) → remember them + `_turnZoneOff` each;
  ON (none active) → `_route` each remembered zone back onto that source (analog: `select_source`; stream:
  `media_play` + Media Player). The remembered set persists in **localStorage** keyed `axium-matrix-srcmem:
  <hubId>` (survives reload; empty memory → ON is a no-op). `_colKey` = analog id or `stream:<ampId>`;
  `_activeZonesForColumn` uses `_streamCellActive` for streams, `_currentSourceId === id` for analog;
  `.srcpwr.on` lit in `_update` when the column has any active zone. The button `stopPropagation`s so it
  doesn't also open the header's preset/stream panel. The **alarms card** Add form (collapsed until
  `+ Add alarm`; `.addform[hidden]` needs its own display:none rule since `.addform{display:flex}` beats
  the UA `[hidden]`) lists **amp streams** (`_ampStreams`/`_maByName`) in its source select — a `stream:`
  option sets `source`=media-player-byte + `media_player`=that amp's MA player; `src:` options are the
  analog sources. **Layout** (`_buildAddForm`): labelled fields (`.af-field` = `.af-label` over a control),
  Name+Time in a 2-col `.af-row2`, **quick day presets** (`.qd`: Every day / Weekdays / Weekend → set the
  `.f-days` chips; days are 0=Mon..6=Sun), 2-letter day chips, `Rooms`/`Wake to`/`Volume`/`Auto turn-off`
  sections, and a right-aligned `.af-actions` footer (Cancel → `_toggleAdd`, Add). Selectors `_submitAdd`
  reads are unchanged (`.f-name`/`.f-time`/`.f-days .daychip.on`/`.f-zones .zonechip.on`/`.f-source`/
  `.f-volume`→`input[type=range]`/`.f-duration`).
  The hub card finds hub-owned entities via `entityHub` + the entity-registry `platform`,
  and the hub device by identifier `["axium", <hub id>]`. The matrix + hub cards reuse
  `axium-hub-card-editor` (hub + name) for their visual editor.
- Source card volume: `+`/`−` send `volume_up`/`volume_down` (relative step) to all zones
  on that source — each moves by the same amount from its own level (not equalised to one
  absolute level). Axium has no master-volume command.
- **EQ is NOT implementable**: protocol command `0x21` (Equalisation) is marked
  "Unsupported by Axium products" and its Frequency/Gain/Q are "only stored and not used
  by the amplifier." Don't build a parametric EQ; the real tone stack is bass/treble/
  balance/loudness (already implemented). (Corrected an earlier wrong assessment.)
- **Sleep timer**: per-zone `AxiumSleepTimer` number (number.py) — fades volume down over
  the last ~30s then powers the zone off; restores the pre-fade volume. HA-side asyncio
  task, no protocol dependency. Also `AxiumAllZonesSleepTimer` (hub device) fades + powers
  off ALL zones (`CMD_POWER ZONE_ALL`); its deadline is stored under the `"all"` key and it
  has a hub-level `AxiumSleepSensor(zone="all", hub_device=True)`. Both numbers carry
  `axium_kind: "sleep_timer"`; the all-zones one adds `sleep_all: true` (sleep card sorts it
  first, labels it "All zones"). **Both `_run`s re-read zone state after the power-off**
  (`async_request_zone_state` per zone; the amp doesn't echo a set and a `ZONE_ALL` off isn't
  picked up per zone until the 30s poll), so HA and the matrix reflect the off immediately —
  without this the matrix kept showing the zones (and the all-power button) as on.
- **Alarms (wake-to-music)**: HA-side (the amp's native alarm needs clock+preset+favourite
  config — too rigid/unverified). Stored in options (`CONF_ALARMS`, helper `get_alarms`):
  `{name,time,days[0=Mon..6=Sun],zones[entity_ids],source id,volume,enabled,duration,media,media_type,media_title,media_player}`.
  Managed via options-flow steps `add_alarm`/`remove_alarm` — the `add_alarm` step also carries a
  **`duration`** number and a **`media`** `MediaSelector` (browse to a wake song; its dict
  `{entity_id, media_content_id, media_content_type, metadata.title}` maps to the alarm's
  media/media_type/media_player/media_title). Scheduler `_async_setup_alarms` in
  __init__ registers `async_track_time_change(second=0)`; on a due minute it activates each
  zone via `controller.async_activate_zone(zone, source, start)` (the shared power-on + source
  `| SOURCE_FLAG_TURN_ON` + volume primitive, also used by the notification service), then fades
  up to target. **`duration` = auto turn-off** (minutes; 0 = stay on): after the fade, `_fire`
  spawns a background task that sleeps `duration*60`s then `CMD_POWER`/`POWER_OFF`s the woken zones
  and re-reads them. Carried through the service schema + `get_alarms` (same must-preserve rule as
  the media fields) + the `alarm_duration` sensor attr; the Add form has an "Auto turn-off after
  <min>" number, and each alarm row shows "· off after Xm". **Wake to a Music Assistant playlist:** if the alarm has `media` (a MA
  media-content-id), it activates the zones on the **Media Player** source (0x12) and calls
  `media_player.play_media` on the **master** stream player (`_master_stream_player`) — `media_player`
  overrides the target. **`_master_stream_player` matches by name in priority order: the primary-amp
  device name (the convention, e.g. "Axium 1"), then the hub device name, then the entry title** — the
  last two are a fallback for entries that upgraded from before the hub/amp split, where the match key
  used to be the hub's display name / title; without it an upgrader who named their MA player after the
  old title matches nothing and the wake song silently never plays. **LIMITATION (per-amp reality):**
  the wake media plays on the master amp only, so a wake song reaches the **master amp's zones**;
  alarm zones on an expansion amp are activated + faded but won't hear the song (would need play_media
  on each activated zone's own amp — TODO if wake-on-expansion is wanted). The alarms card's Add form embeds the **shared `<axium-ma-search>` element in `mode="pick"`**
  (`_openMediaBrowse` mounts it; a `pick` event → `_pickMedia` stores `media`/`media_type`/`media_title`
  on the form dataset → `axium.set_alarm`). It's the SAME search UI as the matrix stream panel (tabs,
  spinner, provider labels, drill-in, 1s debounce) — the old bespoke `_browseTo`/`_searchMedia`/
  `_renderMediaItems`/`_renderCrumbs` flat browser was removed. The Add form's amp-stream source options come from **`_ampStreams`, which matches the primary amp
  by `<hub>_amp_primary` (NOT the bare hub id — that's the empty logical container with no MA player)**
  plus expansions `<hub>_unit_*`; matching the hub id there dropped the primary amp's stream and listed
  the empty hub instead. Master arm/disarm = `AxiumAlarmsSwitch` (switch.py, runtime flag
  `hass.data[DATA_ALARMS_ENABLED]`).
- **Notifications**: `axium.play_notification` service (services.py/.yaml) — plays a sound on
  `zones`/`presets`, then restores each zone **exactly** (power/source/volume/mute, or off). A
  spoken **`message`** (opt. `tts_engine`/`language`) is turned into a `media-source://tts/<engine>`
  id by `_tts_content_id` (engine defaults to the first `tts.*` entity) and flows through the same
  resolve+push path; it takes precedence over `media_content_id`.
  Snapshots `controller.zone_state` (inside a per-entry `asyncio.Lock` so queued calls capture
  the *restored* state), overrides via `controller.async_activate_zone(..., unmute=True)` (the
  shared primitive the alarm also uses). **Default playback = direct UPnP push** (`dlna.py`,
  `async_push` = `SetAVTransportURI`+`Play`) to each zone's own amp renderer at
  `http://<amp-ip>/upnp/av_transport_ctrl<index>` (`_renderer_url_for_zone`: index = per-amp
  channel from `amp_zone_positions` − 1; amp IP = `controller.host` for the primary else the
  expansion `UnitInfo.ip`). **No DLNA discovery needed** — the amp only advertises one renderer per
  amp over SSDP, so auto-discovery can't reach all 16; the push does. Media is resolved+signed via
  `_resolve_media` (`media_source.async_resolve_media` → `async_process_play_media_url`, mime from
  content-type-if-mimey else guessed) so the amp fetches it from HA. Waits with `_wait_dlna_done`
  (polls each renderer's `GetTransportInfo` — start grace, then a run of non-`ACTIVE_STATES`
  samples), or a fixed `duration`, or ~5s. **Loudness is the control protocol (0x04) on the Axium
  zone, NOT the renderer's RenderingControl** — the amp stores a DLNA volume but doesn't apply it to
  output (verified: `SetVolume` changes the reported value, not the sound), so notification volume
  is set on the zone. Optional `media_player` overrides the direct push to route through a given HA
  renderer / MA player (`_wait_media_done` for that path). Restore is in a `finally` (which also
  `dlna.async_stop`s every pushed renderer first, so audio halts before the source switches back):
  only `power is False` powers the zone back off (unknown `None` left on), and an off zone's
  source/volume/mute are restored too (source without the turn-on bit) so its next power-on is
  correct. **The amp can't mix audio** (a zone = one source), so it *overrides* — no true ducking.
  Uses only existing control commands for override/restore (no sim change; DLNA push is real-amp
  only — sim is control-protocol-only). Needs the amp on the main LAN so HA can reach its HTTP/UPnP
  port (the 17037-only bridge doesn't pass UPnP). Verified push on AX-800-X fw 5.6.0.
  **Default path since v0.0.135 = Music Assistant announcement** (`_ma_announce` →
  `music_assistant.play_announcement`) on each zone's amp MA player (`_amp_ma_player_for_zone`: zone
  device → `via_device` amp → the MA player named after it), when that player exists and isn't
  unavailable; the direct push is only the FALLBACK (no MA player / MA call raised). **Why:** pushing to
  the renderer under MA hijacked MA's flow stream — MA restarted it, logged "produced no audio data -
  skipping" and advanced the queue, so after a notification the music came back on a DIFFERENT song
  (the old `media_play`-resume just resumed the skipped-to track). MA's own announcement stops, plays,
  and resumes the same track (verified on hardware: Bohemian Rhapsody before and after, no skip).
  `announce_volume` is pinned to the player's current volume (MA's default percentual +85%/max 75
  strategy would otherwise change it; with Spotify Connect active MA's volume sync to the Spotify
  backend times out ~10s BEFORE the clip plays). Rooms not already on the stream (`joiners`) are muted
  before activation, unmuted once the MA player leaves "playing" (MA stopped the music), and re-muted
  when the clip ends (before MA resumes) — via `async_track_state_change_event` + `_wait_player_state`
  (returns on match / announcement-task done / timeout). The `finally` restore now sends MUTE_OFF as
  well as MUTE_ON (it used to only re-mute). `DATA_NOTIFYING[entry_id]` is set for the duration.
  **Spotify Connect: PAUSE it, never let MA stop it (v0.0.142, verified MA 2.10.14).** MA's announcement
  STOPS the queue → stream teardown → the plugin's `on_source_unselected` sees `daemon.playing` and calls
  `backend.deactivate()` = **releases the Connect session**; MA's resume then tries "Taking Spotify playback
  back" → go-librespot `/player/play` **500** → music stays off (MA log, 2026-11-28). A `media_pause` instead
  (→ `on_source_control(PAUSE)`, `playing` cleared BEFORE the pause-stop) keeps the session; `media_play`
  → `backend.resume()` → MA restarts the amp stream, **same track, audio back ~1.6-2 s** (measured on the
  amp's renderer). So `_announce`: if the MA player is playing a live source (`ma_live_source` = content id /
  `app_id` contains `://audio_source/`), `media_pause` + wait idle → MA `play_announcement` on the IDLE player
  (no stop, no MA resume) → after the clip `media_play` (in `_announce`'s finally, after joiners re-muted /
  listeners' levels restored, before the zone restore; fallback pushes of that amp are stopped + removed from
  `pushed_urls` first so the restore can't cut the resumed stream). Verified live: pause → announce →
  play resumed "Sally MacLennane" on the same session. **Ducking
  (music lowered under the voice) is impossible**: a zone is one source and an amp's zones share one
  stream; nothing upstream mixes. Don't re-attempt.
  **Per-zone announce levels (v0.0.136):** each zone has `AxiumNotifyVolume` numbers (number.py,
  `RestoreNumber`, HA-side, unique id `<entry>_zone_<n>_{notification,alarm}_volume`, defaults in
  `NOTIFY_VOLUME_DEFAULTS` 50/85) published into `hass.data[DATA_NOTIFY_VOLUMES][entry][zone][kind]`.
  `play_notification` has `type: notification|alarm` (default notification); per-zone level = explicit
  `volume` (all zones) → that zone's number → default. NB their entity ids are device-name based
  (e.g. `number.gang_wc_notification_volume`, created after the `axium_<uid>_` migration ran), so the
  card resolves them via `axiumZoneNumberEntity` (fast path, then device scan). **Listener volume timing:**
  on the MA path, zones already on the stream ("listeners") are activated with level None and only get
  their announcement level after the MA player leaves "playing", and their music level back when the
  clip ends — history showed zone 1 jumping to 85 % ~1 s BEFORE MA stopped the music. Those mid-
  announcement volume sets aren't read back (no echo), so HA history won't show the transient level.
  **Volumes card** has a Music / Notification / Alarm switch (`_vtype`, localStorage
  `axium-volumes-vtype:<hub>`): non-music modes read/write those numbers (`number.set_value`), hide mute,
  don't dim off rooms; Link/Match work in all modes.
- **Stream volume** (`AxiumStreamVolume`, number.py, one per amp, unique id `<entry>_stream_volume`
  (+`_unit_<uid>`)): value = loudest zone of that amp that's on + on a `MEDIA_SOURCE_BYTES` source
  (keeps the last value when none, so MA's slider doesn't drop to 0); set = move every such zone by the
  same delta, clamped to each zone's `max_volume`, then re-read volumes. Exists because the amp IGNORES
  the DLNA renderer volume, so MA's slider / phone volume buttons (Spotify Connect) did nothing. The user
  sets it in MA as the amp player's **volume control** (HA plugin → player controls → volume controls;
  MA 2.10 supports `number`/`input_number` via `set_value` 0-100 and reads the state as an int). Sets are
  ignored while `DATA_NOTIFYING` is true (MA applies/restores a temp announcement volume).
  **Live box wired 2026-12-03:** HA plugin `volume_controls` = both stream-volume numbers, Axium 1
  `volume_control` = `number.axium_1_stream_volume` (verified: MA volume_set → zone moves in <1 s).
  The Spotify **app** slider only reaches MA with the Spotify Connect plugin's `volume_mode:
  sync_spotify` (default `player_only` pins the app at 100 % and drops its changes). The plugin now runs
  the **Soloist** engine (official client): go-librespot logged in a second household account but
  Spotify refused the audio key (code 1) for every track. NB `config/providers/get` still shows
  `backend: go_librespot`; the real engine is in `setup_data` (`get_setup_value`), so saving other plugin
  values does not revert it. Amp volume quantises to ~2.5 % steps (a 1 % set can read back unchanged).
  **Never "unknown" (v0.0.148):** it was `None` after every HA restart until a room joined the stream;
  MA read that as volume 0 and the Spotify Connect plugin (sync_spotify) pushed 0 % to the Soloist
  session on SESSION_ACTIVE. Now a `RestoreNumber` (last level survives restarts) with a fallback
  to the loudest known volume of the amp's rooms. **The volume was NOT why Connect didn't play**
  (disproved: a retry at 40 % stalled the same way).
  **"Spotify Connect connects but never plays" = the Soloist engine is stuck (2026-12-07/08):** the
  session goes "active", the daemon logs `playing <track> [0:59 / 3:01]` with a FROZEN position, never
  sends a `playing` status, so MA never logs "Starting Spotify Connect playback" (MA player stays
  idle; selecting the Connect source fails "not the active Spotify playback device" and the session
  drops). Fix = reload the plugin: MA WS `config/providers/reload` {instance_id "spotify_connect"}
  (takes >20 s; restarts the daemon + its audio sink) — the next play from the app worked at once.
  Not detectable from HA (MA shows nothing but idle). Debugging Connect: set the plugin's `log_level`
  to DEBUG via MA WS `config/providers/save` {provider_domain/instance_id "spotify_connect", values}
  (left on DEBUG on the live box 2026-12-08).
  **Automated (v0.0.149): `connect_guard.py`** follows the MA add-on log via the Supervisor
  (**through HA's own transport, `hassio.handler.get_supervisor_connection(hass)`** — session/base_url/
  auth_headers; since ~2026-11 Core reaches the Supervisor over a Unix socket and a raw
  `$SUPERVISOR_TOKEN` call over TCP raises the repair "Deprecated use of the Supervisor API token"
  (breaks in 2027.6) — v0.0.149/150 did that; v0.0.151 uses the connection, token only as a fallback
  for older Core; `hassio` is in `after_dependencies`. `/addons` → slug `*music_assistant(_beta)`, then
  `/addons/<slug>/logs/follow` — it first replays ~100 lines, so lines older than 60 s are skipped;
  needs `ClientTimeout(total=None)`). `StuckDetector`: 3 consecutive engine `playing … [pos / dur]`
  reports (10 s apart, DEBUG only) with the same uri+pos, volume reports ignored, any other report
  resets. Skipped while MA's player IS playing that live source (that's the stream watchdog's case).
  Reload = HA's own MA client (`music_assistant` entry `runtime_data.mass.send_command(
  "config/providers/reload", instance_id=…)`), cooldown 300 s, fires `axium_spotify_connect_restarted`.
  Manual: `axium.restart_spotify_connect`. Tested offline on the 2026-12-08 log (hit 20 s into the stall,
  none on the healthy session). **Live (v0.0.150):** the follow works — with
  `logger.set_level custom_components.axium.connect_guard: debug` + an entry reload the core log shows
  "following the d5369777_music_assistant add-on log". **NOT yet verified:** that HA's MA connection
  may run `config/providers/reload` (token scope) — test with the action while nothing plays.
  **Not every Connect stop is the stuck engine:** the MA log line `[Spotify Connect/Axium 1] …: paused <uri> … [pos]` followed by `Received playback_changed event` / `Stopping player … after pause` = a PAUSE command from a Spotify controller (app, lock screen, watch, another device on the account); the session stays active. Seen 2026-12-08 16:35 after 2h40m of clean playback: no HA service call in the logbook, no watchdog/guard line — not Axium, nothing to fix; play in the app resumes. The guard correctly ignores it (a non-`playing` report resets its count).
- **Time-left is exposed as `device_class: timestamp` sensors** (automation-usable):
  `AxiumAlarmSensor` (per alarm, next fire via `helpers.next_alarm_fire`; recomputes on a
  minute tick + `SIGNAL_ALARM_UPDATE` from the switch) and `AxiumSleepSensor` (per zone,
  reads `DATA_SLEEP_DEADLINES` written by the sleep-timer number, updated via
  `SIGNAL_SLEEP_UPDATE`). Both carry an `axium_kind` attribute ("alarm"/"sleep").
  **Deleting an alarm leaves a stale `unavailable` sensor** — its config drops so the sensor
  isn't recreated, but the entity-registry entry lingers on the hub device. `sensor.py`
  `_prune_orphan_alarm_sensors` (called each `async_setup_entry`) removes any `sensor` whose
  unique id is `<entry>_alarm_<name>` for a name no longer in `get_alarms` — so orphaned alarm
  sensors clean themselves up on reload. (Scoped to `domain=="sensor"`; the alarms master switch
  is `<entry>_alarms_enabled`, a different prefix, so it's never touched.)
- Cards `axium-alarms-card` / `axium-sleep-card` (bundle now has SEVEN cards) find those
  sensors via `axiumKindSensors(hass, hub, kind)` and render a live countdown
  (`axiumCountdown`, `setInterval` in connectedCallback, cleared in disconnectedCallback);
  reuse `axium-hub-card-editor`. Don't compute time-left only in the card — it must also
  be a sensor so automations can use it.
- Cards are **interactive**: the alarms card enables/disables, edits time/days, removes
  and adds alarms via the `axium.set_alarm` / `axium.remove_alarm` services (services.py +
  services.yaml; upsert/remove in options). The sleep card sets/cancels each zone's timer
  via `number.set_value` on the `axium_kind: "sleep_timer"` number. Rows rebuild only when
  the entity set changes (signature check) so in-progress inputs aren't clobbered; per-tick
  updates only the countdown/toggle/time. The alarms card also renders each alarm's target
  zones (from the `alarm_zones` attr) and reuses `axium-matrix-card-editor` so its
  `zones`/`sources` config whitelist what the Add form offers (empty = all). Each alarm row
  also shows a one-line **source/media label** (`_alarmSourceLabel`): a wake song `♪ <title> ·
  <amp>` when the alarm has `media`, else the configured source name — never the raw protocol
  byte or content id. This needs the alarm sensor to expose `alarm_media`/`alarm_media_title`/
  `alarm_media_player` (the picker stores `media_title` alongside `media`; `set_alarm`
  service + config carry it). **`helpers.get_alarms` must preserve the media fields** — it
  rebuilds each alarm dict from a fixed key list, so anything omitted there is silently dropped
  on every read (this bit us: a wake song was stored but stripped by `get_alarms` before the
  scheduler/sensor saw it, so the alarm only changed volume). The alarm scheduler plays the wake
  media with `enqueue: "replace"` so it interrupts current playback instead of queueing behind
  it. The sleep
  card is section-configurable via its own
  editor (`axium-sleep-card-editor`): `sections` = subset of `["all","zones","presets"]`
  (default all), plus a **`zones` whitelist** (sorted select) that narrows the individual-zone
  rows (`_zoneNumberIds` filters by `_numberZone` = the media_player sharing each sleep number's
  device). "presets" rows apply a sleep timer to every zone in a `axium_presets`
  preset (via each zone's sleep-timer number); preset countdown = furthest deadline among
  its zones. Editing an existing alarm's fields does NOT
  reload the entry — `_async_update_listener` reloads only when the alarm-name set or a
  non-alarm option changes (else dispatches `SIGNAL_ALARM_UPDATE`); the alarm sensor reads
  its config fresh by name so edits reflect without a reload.
- **Volumes card** (`axium-volumes-card`, sixth card): one **vertical** volume slider per zone
  (native range via `writing-mode: vertical-lr; direction: rtl` + `-webkit-appearance:
  slider-vertical` for WebKit) plus a mute button; drags are debounced (`_scheduleVolume`, 200ms)
  and the final `change` still fires. Filterable via its own editor (`axium-volumes-card-editor`:
  hub/zones/name) — the `zones` whitelist (empty = all). Reads/writes only the zones'
  media_player state. **Off zones still show their real level:** HA's media_player base **strips
  `volume_level`/`is_volume_muted` from an OFF player** (`state_attributes` returns None when off), so
  the media_player also exposes `axium_volume`/`axium_muted` in `extra_state_attributes` (unrecorded;
  these survive the off state) and the card falls back to them when the standard attrs are absent —
  otherwise off zones read 0%. **Max-volume cap:** the region above a zone's max volume is **greyed out** on the
  slider (`axiumApplyVolCap` sizes a `.volcap`/`.slidcap` overlay to `100 − max`), and drags/sets are
  **clamped** to it. The max is `axiumMaxVolume(hass, zoneId)` (0-100) from the zone's `number.*_max_volume`
  entity. **Fast path** derives the number id from the zone id (`number.<zone-slug>_max_volume`, O(1) — it
  ran on every hass tick per zone, so a full `hass.entities` scan was too costly); falls back to a
  device+`platform==="axium"` scan only if that id is absent (renamed). **Caches the last known value per
  zone** (`_axiumMaxVolCache`) so a transient `unavailable`/`unknown` doesn't briefly UNCAP the slider
  (returning the 100 default). Same greying on the **matrix zone popover** slider (`_openZonePanel`/
  `_refreshPanel`). **Gang modes** (two mutually-exclusive toolbar toggles, state in
  `this._mode` = null|"link"|"match", persisted per hub in `localStorage["axium-volumes-mode:<hub>"]`):
  **BOTH act on a user-selected subset** (`_selected` Set) — **Link** moves them together by the SAME
  delta (relative), **Match** sets them all to the slider's absolute level. **Selection starts EMPTY**
  (no auto-select) and is shared by both modes; when either mode is active the card shows a **selection
  bar** (`.selbar`) with **zone-preset chips** (`_presets()`→`axium_presets`; `_togglePreset` adds/removes
  a preset's shown zones — `.presetchip.active` when all its zones are selected) plus **All/None**
  (`_selectAll`/`_selectNone`), and a per-column select circle (`.selbtn`, shown when `.cols.selmode`;
  `.col.sel` highlight). On the first `input` of a drag `_startGang` (only if the dragged zone is
  selected) snapshots the selected group's current % (from `_lastVal`, the last non-drag value recorded
  in `_update`) and **freezes their `_drag` flags** so `_update` doesn't fight the live drag; `_applyGang`
  moves the others each `input` (`match`→anchor value, `link`→`snap[zz]+delta`), clamped to each zone's own
  `axiumMaxVolume`; `change` → `_commitGang` sends the final `_setVolume` for each and clears the snapshot.
  Dragging an **unselected** zone moves it alone.
- **Quick-play card** (`axium-quickplay-card`, seventh card, `AxiumQuickPlayCard`): pick an amp stream
  (segmented **stream pills** of the `axiumAmps` that resolve to an MA player by name via `_maByName`),
  a **Now playing** strip for the selected stream, then a grid of favourite **tiles** (cover art +
  title + `provider · type` sub-label from `axiumProviderLabel`/`axiumMediaTypeLabel`/`axiumMediaTypeIcon`
  — the three MA display helpers promoted to module-level free fns so the search element and this card
  share them). The tile whose title matches the stream's live `media_title` gets a **playing** ring +
  badge. **Unlimited tiles, only set ones shown.** **Edit** mode (pencil) appends an **Add** tile
  (`data-i="-1"` → `_openPicker(items.length)`) and a per-tile **✕** remove (`_clear` = `splice`);
  tapping a tile in edit mode re-assigns it. Non-edit: tap plays via `media_player.play_media`
  (`enqueue:"play"`, same play-while-playing double-fire as the stream panel). Picker = the shared
  **`<axium-ma-search mode="pick">`**; the `pick` event stores `{title, media_content_id,
  media_content_type, media_class, thumbnail}`.
  **Favourites are SYNCED across devices** (the user asked for this): stored in **entry options**
  (`CONF_QUICKPLAY`, `helpers.get_quickplay`), written by the **`axium.set_quickplay`** service (replaces
  the whole ordered list; the card sends the full list on every add/remove), and read by the card from
  the **`axium_quickplay`** media_player attribute (exposed like `axium_presets`, in
  `_unrecorded_attributes`; each zone re-reads on `SIGNAL_QUICKPLAY_UPDATE`). The **update listener does
  NOT reload** on a quickplay-only change — it's in the no-reload live-keys set alongside `CONF_ALARMS`
  and dispatches `SIGNAL_QUICKPLAY_UPDATE` instead (a reload on every button edit would be disruptive).
  The card uses an **optimistic `_pending` list** reconciled against the server (`_sameSeq`) so edits feel
  instant while options round-trip. **One-time localStorage→options migration** (`_migrateLegacy`, guarded
  by `axium-quickplay-migrated:<hub>`) lifts any legacy per-browser `axium-quickplay:<hub>` list when the
  server list is empty. Only the **selected stream** stays local (`axium-quickplay-src:<hub>`, a per-device
  UI pref). **Stream selection (`_selPlayer`, v0.0.143):** a tap this session (`_selUser`) → config `stream`
  (amp DEVICE id) → the remembered stream if AVAILABLE → the first available amp (master first). The old code
  kept whichever amp resolved first, so while Axium 1's MA player didn't match by name it sat on the offline
  Axium 2. Own editor `axium-quickplay-card-editor` = `AxiumHubCardEditor` subclass (hub + name + "Stream"
  dropdown, "Automatic" = no key) via the hub editor's `_extraSchema`/`_extraLabels` hooks. The picker overlay is the responsive sheet pattern
  (mobile almost-full, desktop ~520px); an open picker survives hass updates (`_render` refreshes the
  search's `.hass`).
  **Rooms picker (v0.0.138):** a `.roomsbtn` under the stream pills summarises the selected amp's rooms on
  the stream and expands `.room` chips (`_roomsHtml`); `_roomOn` = powered (checked FIRST — off zones report
  0x12 while the amp streams) + current source id ≥ `STREAM_SOURCE_MIN`; `_toggleRoom` routes via
  `select_source` to the zone's first ≥0x10 source (+ `media_play` the amp MA player if not playing) or
  `turn_off`s the room (never stops the stream). `_onButton` calls `_ensureRooms` before `_play`: with no
  room on, it re-routes the last non-empty room set (`localStorage axium-quickplay-rooms:<hub>` per amp id)
  or opens the picker with a hint. `_amps()` now carries each amp's sorted `zones`.
  **Search (v0.0.140):** a `.searchbtn` in the `.topbar` (stream pills + tools on one row) opens
  `_openSearch` = the shared `<axium-ma-search mode="play">` on the selected stream; its `play` event calls
  `_ensureRooms`. `_closePicker` only HIDES the sheet in search mode (`_searchOpen`) — emptying it would
  disconnect the element and cancel its deferred switch-from-playing second `play_media`.
  **Volume (v0.0.139):** `_volumeHtml` (only while ≥1 room is on the stream) = a master slider
  (`data-z="__master"`, shows the loudest room; a drag snapshots `_volSnap` and moves every on-room by the
  same delta, clamped to `axiumMaxVolume`) + ⌄ per-room sliders (`_volOpen`, in the sig). Levels are NOT in
  the render sig — `_updateVolumes` refreshes sliders in place after every render, skipping dragged ones
  (`_volDrag`/`_volSnap`), else a hass tick would rebuild the card mid-drag. Debounced 200 ms
  (`_scheduleVol`), `change` commits immediately; timers cleared in `disconnectedCallback`.
  **Sheet-scroll trap (fixed):** the sheet CSS must NOT set `display: block` on the embedded
  `<axium-ma-search>` — that overrides the component's `:host{display:flex;flex-direction:column}`, which
  collapses the flex chain so `.ssresults` (which has `overflow-y:auto`) never gets a bounded height and
  the results can't scroll. Style it `flex:1 1 auto; min-height:0;` only (same as the matrix stream panel).
- **The internal Media Player source is SPLIT per amp everywhere** (id ≥ `STREAM_SOURCE_MIN`):
  `axiumSourceChoices` emits **one choice per amp** ("Axium 1", "Axium 2" — NOT one combined
  "Media Player" or "Axium 1 / Axium 2"), each amp-scoped by a 3-part token
  `<hub>|<sid>|<ampId>` (analog sources keep the 2-part `<hub>|<sid>`). `axiumAmps(hass, hubId)`
  (free fn, master first, with `zones`) backs this and `axiumAmpNames`. **Matrix editor** Sources
  filter values are `stream:<ampId>` for streams (`String(id)` for analog); `_columns()` filters
  each per-amp stream column by `stream:<ampId>` (a legacy numeric Media-Player id whitelists all
  streams — migration), analog by id — the whitelist is applied in `_columns()`, not `_sources()`
  (`_sourceFilter()`). **Source-card editor**: picking a stream carries `ampId` into the config;
  the source card's `_zones()` then scopes to that amp's zones (`_zoneAmpId`), so a source card for
  "Axium 1" shows only zones 1-8. Editor `_changed`/`_currentToken` round-trip the `ampId`.
- **Stream-panel transport / PAUSE IS A HARDWARE NO-OP** (verified on real hardware, 2026-07-11):
  the amp's DLNA renderer **ignores pause even when Music Assistant owns the queue** — `media_pause`/
  `media_play_pause` leave both `state` and `media_position` unchanged (an earlier note here optimistically
  claimed transport works with an MA queue; it does NOT for pause). **`media_stop` DOES work** (→ `idle`),
  and `media_play` after a stop resumes the queue (restarts the current track, not exact-position). So the
  stream panel's middle transport button is **play/STOP, not play/pause** (`_togglePlayStop`: `media_stop`
  when playing, `media_play` when stopped). **The reported state is unreliable** — this MA player reports
  `state: "playing"` even when stopped/paused, and `media_position`/`..._updated_at` don't tick live — so
  the button icon is driven by an **optimistic `_panel.streamPlaying` flag** (`_setStreamPlayIcon`; set
  true on play, false on stop, and cleared only by a *definite* off/`idle` state in `_refreshStreamPanel`,
  never by a reported "playing"). Do NOT re-add a `media_play_pause` toggle or trust `st.state` for the
  icon. `prev`/`next` still call their services (next tends to stop the stream — hardware). **A
  `data-t="pauseplay"` button sits BEFORE the stop button** (`_toggleStreamRooms` →
  `_toggleSourcePower` on the amp's stream column): since a true transport pause is impossible, it
  "pauses"/resumes by powering the amp's stream ROOMS off/on (the MA stream keeps running, so resume is
  instant — but it rejoins live, not at the pre-pause position). Icon pause↔play via `_setStreamPauseIcon`
  (pause when any room is on). It shares the SAME localStorage memory (`stream:<ampId>`) as the matrix
  column power button. Reliable true transport is still via Music Assistant itself. **BOTH pause paths were tested and neither works
  (2026-07-11) — do not retry:** (1) `media_pause` on the MA player relays a DLNA pause the amp ignores
  (MA's own queue `elapsed_time` keeps ticking through it); (2) the Axium **native** `0x3D` `MEDIA_PAUSE`
  (via the zone media_player entity) controls the amp's *internal* media player, NOT the DLNA stream MA
  pushes — it doesn't pause the audio and its `MEDIA_PLAY`/`NEXT` can **change the track** (desyncs MA's
  queue). `media_seek` DOES work, but a stop→replay→seek "pause" is a dead end: the only position source
  (`get_queue` `elapsed_time`) is unreliable (sometimes cumulative across repeats, > track duration).
  Conclusion: **there is no working pause for a streamed source on this amp — `media_stop` is the
  ceiling.** Never wire native `0x3D` media control to the amp-stream panel.
- **Sleep card Custom… button**: each sleep row (zone and preset) has a "Custom…" button beside
  the 15/30/60/90m presets that opens a clean in-card popover (`_openCustom` → an `#overlay`/`#sheet`
  absolutely-positioned over the `ha-card`, closed by the backdrop/Cancel/Esc) with a minutes
  number field + quick chips, applying via the same `apply()` path (not `window.prompt`).
- Show/hide: card config `zones` (zone entity_ids; source + matrix + volumes cards) and `sources`
  (source ids; matrix card) are optional whitelists — empty/unset = show all. Editors use
  an axium-scoped entity selector for zones and a source-id select for sources. Matrix has
  its own editor (`axium-matrix-card-editor`: hub/zones/sources/name); the source editor
  gained a zones field. `entities` remains a legacy alias for `zones` on the source card.
- The integration serves it from a **version-stamped path**
  (`/axium/axium-source-card-<version>.js`) via `AxiumCardView.extra_urls`, not a `?v=`
  query — a new path defeats stale browser/service-worker caches on every release.
  The unversioned path stays for manual dashboard resources.
- It's registered as a **managed Lovelace module resource** (storage mode:
  `ResourceStorageCollection`; one resource kept, repointed to the current versioned
  URL each release), NOT `add_extra_js_url`. The card picker *awaits* resources but not
  `add_extra_js_url` imports — the latter races the gallery and shows a perpetual
  spinner / "Custom element not found". Falls back to `add_extra_js_url` only in
  YAML-dashboard mode. (`lovelace` is in `after_dependencies`.)
- Only ever list **Axium-owned** entities: filter media players by
  `hass.entities[id].platform === "axium"` (helper `axiumMediaPlayers`).
- The frontend's `hass.entities` is a *lightweight* display registry: it has
  `platform` and `device_id` but **NOT `config_entry_id`**. To find an entity's hub
  (config entry), go via the device: `hass.entities[id].device_id` →
  `hass.devices[device_id].config_entries[0]` (helper `entityHub`). Relying on
  `entity.config_entry_id` silently returns nothing in the frontend (that's what made
  the source dropdown fall back to a plain text field).
- The card stores the **stable source id** (protocol byte), not the display name,
  so renaming a source on the amp doesn't break a card. The media_player exposes a
  `source_ids` attribute parallel to `source_list`; the card resolves id→current
  name per zone (`_sourceNameFor`). Editor dropdown value = `"<hub id>|<source id>"`
  token, label = current name. Legacy name-based configs still resolve and migrate
  to the id on re-save.
- **Zone presets** (shared): named zone sets stored in entry options
  (`CONF_PRESETS = [{name, zones:[entity_id,...]}]`, helper `get_presets`), managed via
  the options flow menu (`init` menu → `settings` / `add_preset` / `remove_preset`;
  zones via `EntitySelector(integration=DOMAIN, domain=media_player, multiple)`).
  media_player exposes them as the `axium_presets` attribute (hub-wide, in
  `_unrecorded_attributes`). The card shows a top-corner dropdown (`_presets()`,
  `_applyPreset`) that applies **set-exactly**: preset zones → this source,
  other zones on this source → off. Changing presets reloads the entry (update listener).

## Voice control (Assist / hassil, NOT LLM)

- The user runs **Whisper + Piper with HA's built-in conversation agent** (template/hassil,
  not an LLM), and wants **Dutch (primary) + English**. Voice is **entity-driven**: exposing the
  zone media_players (+ areas/aliases) already gives power/volume/mute/transport in both languages
  via HA's own localized intents. We only add the **Axium verbs**.
- **Two halves** (`intent.py` handlers + `voice_sentences.py` pure builder):
  - **The module MUST be `intent.py` AND expose `async def async_setup_intents(hass)`** — HA's
    `intent` component auto-discovers each integration's `intent.py` as an intent platform and
    awaits that hook; a module named `intent.py` WITHOUT it raises `AttributeError: ... has no
    attribute 'async_setup_intents'` during platform processing, which fails the config entry
    (`setup_error`) even though the entities already loaded (this bit us — voice worked but the
    entry errored). Do NOT register intents from a custom `async_setup` instead; use this hook. It
    registers 4 `IntentHandler`s (idempotent): `AxiumSetSource`
    (→ `media_player.select_source`), `AxiumSleep` (→ the zone's `_sleep` number, or every
    `_sleep_all` number when the `everywhere` slot is set), `AxiumPreset` (→ `select_source` if a
    source was named, else `media_player.turn_on` the preset's zones), `AxiumAnnounce`
    (→ `axium.play_notification`). **Announce TTS-engine rule (learned the hard way):** it passes the
    Assist pipeline's `tts_engine` (via `_pipeline_tts_engine`, which scans pipelines for one that
    HAS an engine — the *preferred* pipeline often has none; the user's Piper pipeline "Whispiper"
    isn't the default) so announcements use the LOCAL voice (Piper), not `play_notification`'s default
    "first `tts.*`" which may be a **cloud** engine. **When passing that engine, do NOT also pass
    `language`** — Piper rejects a bare `nl` ("Language 'nl' not supported"; it wants a full locale
    `nl_NL`), which makes TTS resolve to NO media → the zones activate but stay **silent** (the
    reported bug). Only the fallback (no pipeline engine → e.g. Google Translate) gets `language`. Sleep number for a zone = the media_player's
    `unique_id` + `"_sleep"` (`reg.async_get_entity_id("number", DOMAIN, …)`). Responses are
    localized in code (`_RESPONSES`, keyed nl/en) so they can't drift from the sentences.
  - **CRITICAL — target zones via a baked `axium_zone` list, NOT the builtin `{name}`/`{area}`
    slots.** Verified live: builtin `{name}` sentences LOSE to HA's own intents — a plain "zet de
    keuken op de pc" gets grabbed by a builtin (greedy `{name}` = the whole tail), and a trailing
    "over N minuten" is eaten by HA's **delayed-command** feature ("Opdracht wordt uitgevoerd over
    15 minuten"), so our handler never runs. A fully custom-slot sentence (like the all-zones
    `everywhere` one) matches cleanly. So `axium_zone` bakes **spoken zone name → `entity_id`**
    (`out` = the entity id; handler reads it straight from the slot via `_zone_target`, validates
    `platform=="axium"`), and each zone bakes its friendly name **plus its registry `aliases`** (so
    an English alias "Kitchen" works next to Dutch "Keuken"). Trade-off: targeting is by zone NAME,
    not area/alias-resolution — no `async_match_targets`. Disabled zones are skipped
    (`_axium_zone_entries` filters `disabled_by`).
  - **The built-in agent only reads sentences from `<config>/custom_sentences/<lang>/`** — NOT from
    the integration folder. So `async_update_sentences` writes `custom_sentences/nl/axium.yaml` +
    `…/en/axium.yaml` (**a folder per language**) with the live zones (name+aliases→entity_id),
    source names (`controller.source_name` ∪ each zone's `source_list`) and preset names **baked
    into hassil lists**, then calls `conversation.reload`. Called at `async_setup_entry` end AND
    from a controller **diagnostic listener** (so a rename refreshes the phrases); guarded by a
    `(zones,sources,presets)` signature in `hass.data["axium_voice"]` + a file-content compare, so
    it only rewrites/reloads on a real change. Only `axium_zone`/`axium_source`/`axium_preset`/
    `minutes`(range 0-180)/`everywhere`/`message`(wildcard) are baked. Empty presets → the
    `AxiumPreset` intent + list are omitted (no dangling `{list}`); no zones → source/announce-zone
    sentences drop too. `voice_sentences.build_language_doc(language, zones, sources, presets)` is
    **pure/stdlib-only** (no HA import) so it's unit-testable directly; sanitize each spoken `in`
    form (`_spoken`, strips hassil specials `()[]{}<>|:`).
- Spoken numbers must be **digits** ("30", not "dertig") — hassil range lists match digits; note this
  as a limitation. `manifest.json after_dependencies` includes `conversation` + `assist_pipeline` so
  they're set up first (assist_pipeline is imported lazily in `_pipeline_tts_engine`; hassfest requires
  the dep declared).
- **Whisper `initial_prompt`**: `voice_sentences.build_whisper_prompt(zone_names, sources, presets)`
  (pure) builds a short Dutch STT-priming prompt (room/source/preset names + example commands) so
  Whisper transcribes the unusual words. STT config lives in ANOTHER integration (can't set it), so
  `async_update_sentences` writes it to `config/axium_whisper_prompt.txt` for the user to paste into
  their faster-whisper "initial prompt" field; regenerated with the sentences (kept current on rename).
- **Announce has a no-zone → ALL zones form** (`(roep om|omroepen|…) {message}`); trigger phrases were
  widened (announce: `omroep`/`kondig aan`/`zeg tegen iedereen`/`meld overal`; source: `doe`/`put`/`on`;
  preset: `zet aan`). Add more synonyms in `voice_sentences._SENTENCES`.
- **Built-in intents need de-punctuated aliases.** HA's OWN intents (turn on/off, set volume…) match
  the exact entity name, so "PC-Edifier" only answers to "PC-Edifier", never the natural "PC Edifier"
  (you don't speak the hyphen) — "turn off PC Edifier" → "not aware of any device called PC Edifier".
  `intent.async_add_voice_aliases` (called each setup) adds `_readable(name)` ("PC Edifier",
  "Slaapkamer Groot", "Gang WC") as an **entity alias** via `registry.async_update_entity` — additive/
  idempotent (never removes the user's, skips if present). This fixes the built-ins; our custom intents
  already handle it via the sanitized `axium_zone` list. (Aliases are also baked into `axium_zone`.)
- **`axium_source` and `axium_zone` are `(spoken, out)` PAIRS** (`build_language_doc` bakes `{in,out}`);
  a source's `out` is the `select_source` name. The media_player only lists the ONE generic "Media
  Player" (not per-amp), so `_collect_vocab` adds each **amp device name ("Axium 1"/"Axium 2") as a
  spoken alias whose `out` is the Media Player source name** — so "zet de keuken op axium 1" →
  `select_source("Media Player")` routes the zone to its stream. `SetSourceIntent` then, when the
  chosen source is the zone's Media Player stream (`_is_stream_source`), also **`media_play`s the
  zone's amp MA player** (`_amp_device_for_entity` via_device → `_ma_player_by_name`) so the music
  actually starts (like tapping a stream cell), and answers with the amp name, not "Media Player".
  Amp names also go in the Whisper prompt sources.
- Test live via `POST /api/conversation/process {text, language}`: check `response.speech.plain.speech`
  == our localized reply (proves OUR intent ran, not a builtin) and that the side effect happened.
  **All 4 verified nl+en on hardware** (source-select, sleep incl. "over N min" + "overal", preset);
  announce is audible so it's demoed only on request.

## Deploying to / debugging the user's live HA

- **"Zones on Media Player but no sound" = check the amp renderer, not MA's state.** MA's amp player can
  report `playing` for hours after its stream died (2026-10-04 22:39: MA's UPnP subscription to the amp
  failed — `async_upnp_client ... Failed (re-)subscribing` — and MA never noticed; `media_position_updated_at`
  was ~10 h stale). Ground truth = UPnP `GetTransportInfo` on the amp: **MA streams to
  `http://<amp-ip>/upnp/av_transport_ctrl7`** (the SSDP-advertised renderer — ctrl0-6 read
  `NO_MEDIA_PRESENT`; all 8 alias one stream). Recovery: `media_stop` the MA player, WAIT until MA is
  really idle (a `media_play` sent too soon is dropped: "Ignore PLAY request … already playing"), then
  `media_play` → ctrl7 goes `PLAYING` (restarts the current track).
  **Automated since v0.0.141:** `stream_watchdog.py` (`StreamWatchdog`, 30 s, wired in `__init__` next to the
  zone poll): for amps with a listening room whose MA player says `playing`, queries ALL 8 renderers
  (`amp_renderer_urls`); `stream_is_dead` = amp answered and none in `dlna.ACTIVE_STATES` (all-unreachable is
  NOT dead). Acts after `DEAD_CHECKS`=2 consecutive dead checks, `COOLDOWN` 300 s per player, silent while
  `DATA_NOTIFYING` and `QUIET_AFTER_NOTIFY` 60 s after. Recovery = stop → wait until MA leaves "playing" → +1 s
  → play; **a live source (Spotify Connect) is `media_pause`d instead of stopped** (a stop kills the Connect
  session, see the notification note). Reuses `services._amp_ma_player_for_zone` / `_renderer_url_for_zone`.
  **Stall detection (v0.0.142):** 2026-11-30 a cold Spotify Connect start stayed SILENT 3m45s (MA streaming,
  renderer apparently PLAYING/TRANSITIONING — the renderer check saw nothing wrong; a 2nd cold start the same
  day took 1.5 s, pause→play 1.6 s, so it's an intermittent amp-side hang, not codec/buffering — MA's
  "prefer WAV for live sources" is NOT the fix). Ground truth = the amp's **`0x3E`/`09h` elapsed-time pushes**:
  ~1/s to every zone on the Media Player, ONLY while the amp's player outputs audio (verified for MA queue AND
  Spotify Connect; a zone entity's ~1 s state-write cadence in history is the visible trace).
  `controller.media_progress_age(zones)` = seconds since the position last CHANGED on those zones.
  `stream_is_stalled`: MA "playing" ≥ `STALL_SECONDS` (30, from the MA state's `last_changed`) and no progress
  within 30 s → counts as dead (same 2-check/cooldown rules). Guard `_stall_fixed`: after a stall-restart,
  no further stall-restart until progress is seen again (an amp that never pushes positions → at most one).
- **Spotify Connect rooms (v0.0.147)**: option `CONF_CONNECT_ZONES` (zone entity_ids; options-flow
  step `connect_zones`, `helpers.get_connect_zones`; a live key, so no reload). `connect_autostart.py`
  listens to `state_changed` on `media_player.*`: `is_connect_start` = new `playing` on a live source
  (`ma_live_source`) and the old state wasn't playing-live. If NONE of that amp's zones is listening
  (power + `MEDIA_SOURCE_BYTES`) and not notifying, it `async_activate_zone`s the configured zones of
  THAT amp (`_amp_ma_player_for_zone == player`) on `media_sources()[0]` (fallback 0x12) + reads
  them back. The no-room-listening rule keeps pause/resume, announcement resume and watchdog
  restarts from re-enabling rooms. Live box: Woonkamer configured (user request 2026-12-07).
- **"MA doesn't start music" = stuck on an ENDED Spotify Connect source** (2026-12-07): after the
  phone's Connect session ends, MA keeps `active_source = spotify_connect://audio_source/<player>`;
  `media_play` then returns 200 and does NOTHING (idle for hours, nothing logged). `select_source`
  `"Music Assistant Queue"` + `media_play` fixes it. So every place that STARTS an amp stream goes
  through `services.async_resume_stream` (py, used by the voice SetSource intent) / `axiumResumeStream`
  (card: matrix stream cell, preset-to-stream, stream-panel ▶, Quick Play room): play, then if still
  not playing on a live source after 3.5 s → queue source + play. A live-but-paused session resumes on
  the first play and is untouched. Don't use it for the announcement resume / watchdog (those resume a
  session that was just paused and must stay on Spotify).
- **MA player lookup MUST go through `helpers.ma_player_by_name` (py) / `axiumMaPlayerByName` (card).** It
  was an exact FRIENDLY-name match everywhere; on the live box the MA entity has registry name "Axium 1" on a
  device named "Axium 1", so HA composes the friendly name **"Axium 1 Axium 1"** (since ~2026-11-17) and
  nothing matched: announcements silently used the stream-hijacking push fallback (= "announcements stop the
  music") and the stream watchdog found no player, so it never ran. The helpers match friendly name first,
  then entity-registry `name`/`original_name`, then the device `name_by_user`/`name`.

- Test instance: `http://192.168.1.119:8123` (LAN, reachable from the user's PC).
  The card view is `requires_auth=False`, so the card JS and the frontend index HTML
  can be fetched unauthenticated to check MIME/injection.
- For REST/WS actions the user provides a **temporary long-lived token** and revokes
  it afterward. Never store the token in the repo or memory.
- **HACS tracks this repo by main-branch commit SHA**, not release tags, *because all
  releases are pre-releases* (HACS ignores pre-releases). To push a commit to the box
  without waiting for HACS's schedule:
  1. WS `hacs/repository/refresh` `{repository: 1285095493}` — forces a GitHub re-fetch.
  2. REST `update/install` on `update.axium_amplifier_update` — downloads files.
  3. REST `homeassistant/restart` — applies (running code changes need a restart).
  **Since ~2026-11 the box has NO HACS** — HA's built-in **`marketplace`** integration owns the
  repo (and `update.axium_amplifier_update`, platform `marketplace`); every `hacs/*` WS command
  returns "Unknown command". Same repo id, same SHA tracking: WS `marketplace/repository/refresh`
  `{repository: "1285095493"}`, then WS `marketplace/repository/install` `{repository: …}` (returns
  only after the files are written — preferred over `update/install`), then restart. Other
  commands: `marketplace/repository/info|version|releases`, `marketplace/repositories/list`
  (source: `homeassistant/components/marketplace/websocket/` in HA core). Used for v0.0.143.
  Supervisor REST (`/api/hassio/addons/...`) is blocked except logs — use WS `supervisor/api`
  `{endpoint, method}`; MA's own API (8095) needs auth — go through ingress (WS `supervisor/api`
  `/ingress/session` → cookie `ingress_session` on `/api/hassio_ingress/<entry>/ws`).
  Verify by fetching the new version-stamped card path (only exists in the new code)
  and grepping the index HTML for the injected `/axium/axium-source-card-<ver>.js`.
- **ALWAYS verify AFTER the restart that the entry actually loaded** — check
  `config_entries/get` shows the axium entry `state: "loaded"` AND the versioned card path
  returns 200, not just that `update.install` returned 200. **`update/install` can silently
  fail** (returns HTTP 200, `update` entity flips to `installed=<sha>`, but writes nothing —
  seen when the box had a DNS/GitHub hiccup mid-download). The symptom: after restart the entry
  is `not_loaded` (reason None), every `/axium/...js` path 404s, and the log shows **"Unable to
  get manifest for integration axium: Integration 'axium' not found"** — HA scanned
  `custom_components/` before/without the files. A plain restart does NOT fix it (files are
  genuinely absent). **Recovery: force a re-download** — WS `hacs/repository/download`
  `{repository: 1285095493}` (returns `success: True` when done), then restart. (HACS's
  `hacs/repository/info` may report `installed: None` in this broken state — trust the card-path
  200 + entry `loaded`, not HACS's own flags.)
  **Seen again 2026-10-01 (v0.0.140) with a different root cause:** HACS logged `Download failed -
  Got status code 404 when trying to download .../archive/refs/heads/<sha>.zip` (GitHub serves a commit
  at `archive/<sha>.zip`, not `refs/heads/<sha>`), yet `update/install` still returned 200 and flipped the
  update entity to the new sha. After restart: entry `not_loaded`, card path 404. Same recovery worked
  (`hacs/repository/download` → restart). So after EVERY deploy check the HA core log for
  `custom_components.hacs ... Download failed` and the entry state before calling it done.
- Restarting HA is disruptive; the user has delegated updates, but keep them informed.

## Other

- **Actions (`axium.*`) are registered in `async_setup`, NOT `async_setup_entry`** (`CONFIG_SCHEMA =
  cv.config_entry_only_config_schema(DOMAIN)`). Registering them after the amp connect meant they didn't
  exist while the amp was offline (entry in setup-retry), so user automations calling
  `axium.play_notification` raised "uses an unknown action" repairs. Handlers that need the amp must look
  the controller up with `hass.data.get(DOMAIN, {}).get(entry_id)` and raise `HomeAssistantError` ("not
  connected") when absent — never `hass.data[DOMAIN][…]`.

- **Entity-id prefix migration** (`__init__._async_migrate_entity_ids`, guarded by
  `_ENTITY_ID_MIGRATION` in `entry.data`): a one-time rename of every Axium entity_id to
  `<domain>.axium_<primary unit id hex>_<suffix>` (e.g. `media_player.axium_0681_zone_1`), derived
  from each entity's `unique_id` (strip the entry-id prefix → `slugify`). Runs before platforms load
  so entities come up renamed; also rewrites zone entity_ids stored in **presets/alarms** options
  (`_zone_refs_migrated`). Skips until the primary unit id is known (from `get_units`), never
  overwrites an existing id, runs once. It does NOT touch external references (dashboards,
  user automations/scripts, templates) — those must be updated by hand after the rename.
- Prefer clean, self-explanatory UI over config dialogs and comma-separated inputs —
  the user has repeatedly asked to auto-detect and to avoid burying options in the
  settings wheel / global "save" flows.
- Risky level/gain settings (source gain 0x32 especially) stay behind the opt-in
  **Advanced settings** toggle with per-setting disclaimers. Nothing is auto-written
  to the amp on connect — reads only; writes are user-initiated and within documented
  ranges.

## Maintaining this file

This is the shared, per-session source of truth for *how to work in this repo*. When
the user gives new feedback, when the release process changes, or when you discover a
non-obvious operational fact, add it here in the same session. Keep entries terse and
factual. (Longer design history lives in the harness `MEMORY.md`; curated notes may
also live in the user's Obsidian vault.)
