# ApplicantScout Companion Release Notes

## 0.26.1 - 01-Jan-2027 — More consistent Mythic+ results

Paired release with ApplicantScout addon `0.14.16`.

Supports Retail 12.1.7. The screenshot and QR format remains compatible with previous supported versions.

### Fixed

- Keep Fit and dungeon details consistent when logs overlap or a player has only one recorded run. When displayed scores and timed coverage tie, favor players with broader logged experience.
- Refresh Fit when the source of timed runs changes. Keep timed runs visible ahead of missed timers.
- Accept manual keys from +2 to +50 and use 0 to return to automatic selection. Invalid entries such as +51 no longer turn into +5. Leaving a party clears unfinished edits.
- Process screenshots with matching timestamps in the same order at startup and during play so cleared applicants stay cleared.
- Refresh the folder and watcher status when you reopen diagnostics.
- Protect pending settings when quitting or installing an update. If a save is still in progress, retry the action once it finishes.

## 0.26.0 - 27-Dec-2026 — Open Party before the first QR

Paired release with ApplicantScout addon `0.14.15`.

Supports Retail 12.1.7. The screenshot and QR format remains compatible with previous supported versions.

### New

- Open Party from the launcher before the first QR arrives. Names and ratings fill in as data becomes available.
- Check capture progress and individual row status to see what the overlay is waiting for.

### Fixed

- Clear departed players and stale pins when the roster changes, even while filtering by role.
- Keep Mythic+ dungeon matches, key ranges and percentiles consistent. Failed boss lookups no longer count as results.
- Keep validated Warcraft Logs settings and pending edits while checking the screenshot folder.
- Avoid switching to an inactive WoW installation or closing Companion when Windows cannot confirm whether WoW is running.
- Read JPEG and TGA screenshots with Qt and recover pending updates after a temporary interruption. Keep cached results tied to the correct character, realm and region.

### Paired addon

- Refresh inspections when players rejoin and keep repeated roster updates from delaying the first capture.
- Reflect slash commands in the open settings window without replacing unfinished edits.

## 0.25.2 - 15-Dec-2026 — Recover WoW sync and Party updates

Paired release with ApplicantScout addon `0.14.14`.

Supports Retail 12.1.7. The screenshot and QR format remains compatible with previous supported versions.

### Fixed

- Resume WoW sync after a watcher has exited following an earlier stop timeout.

### Paired addon

- Retry inspections when party members come into range. Recover the party roster when member identities become available again after the short retries have ended.

## 0.25.1 - 10-Dec-2026 — More reliable Mythic+ results and updates

Paired release with ApplicantScout addon `0.14.13`.

Supports Retail 12.1.7. The screenshot and QR format remains compatible with previous supported versions.

### Fixed

- Resolve conflicting records for the same dungeon and key before selecting a Mythic+ result. Keep the existing selection when two results have equal Fit.
- Wait for a fresh QR snapshot before fetching Warcraft Logs for players restored from cache.
- Discard stale screenshot-folder warnings after settings change and cancel pending window updates when the window closes.
- Keep waiting if the installer's status is temporarily unavailable. Preserve the underlying update error when Windows blocks cleanup of a temporary download.

### Windows packaging

- Update the bundled `idna` dependency from 3.20 to 3.21. Update the Windows build tools to Inno Setup 7.1.1 and PyInstaller hooks 2026.11, and the development linter to Ruff 0.17.7.

### Paired addon

- Resume queued manual QR captures after a Mythic+ run, keep the QR frame steady while dragging, and continue raid inspections when a member doesn't respond. Auto Hi skips follower NPCs.

## 0.25.0 - 02-Dec-2026 — Party opens when you join

Paired release with ApplicantScout addon `0.14.12`.

Supports Retail 12.1.7. The screenshot and QR format remains compatible with previous supported versions.

### Added

- Open Party automatically when you join a group and WoW is in focus. Member names appear first, with placeholders until rankings arrive. Manually collapsing the overlay keeps it closed for that group.

### Fixed

- Clear stale raid context when the roster changes, honor active applicants and manual tab selection, and keep a pinned Party member when a listing clears.
- Count each Mythic+ dungeon once when rankings contain duplicate entries. Resolve conflicting results for the same key conservatively.
- Recover missed Windows screenshot notifications and retain screenshots until the active overlay accepts them. Keep WoW sync running if a screenshot-folder change fails.
- Share Warcraft Logs sign-in retries across pending lookups while keeping cached results available. Keep raid detail retries and settings changes responsive.
- Open the requested Explorer folder once. Keep update progress confined to the installer staging folder and verify that the launched build was installed.

### Windows packaging

- Update the bundled Qt runtime, Windows screenshot watcher, HTTP client and certificate data.

### Paired addon

- Send group names while specializations are still loading, preserve queued updates during screenshot completion and keep the QR frame positioned across UI scale changes.

## 0.24.9 - 18-Nov-2026 — Reliable screenshot and overlay updates

Paired release with ApplicantScout addon `0.14.11`.

### Fixed

- Use the posted Mythic+ level for Fit, preserve manual targets and keep ordinary dungeon listings out of Mythic+ scoring.
- Preserve group updates through rapid character changes and delayed realm information.
- Recover captures skipped or replaced during a scan. Keep newer multipart captures when file timestamps move backwards, and report incomplete captures for the current group.
- Reuse the active watcher for equivalent screenshot paths and recover monitoring after a path change. Finish saving screenshot settings before quitting.
- Keep WoW foreground and process detection consistent, and expire incomplete local control requests.
- Respect Warcraft Logs retry delays and keep authentication error details private.

### Windows packaging

- Ship a QR-only ZBar 0.23.95 build. The screenshot and QR data format remains compatible with previous supported versions.
- Update AnyIO from 4.15.1 to 4.16.0, PyInstaller hooks from 2026.9 to 2026.10, nodeenv from 1.11.1 to 1.12.0 and Ruff from 0.17.3 to 0.17.5.

### Paired addon

- Send the party roster sooner after joining. Specializations and item levels follow as they become available.
- Preserve screenshot preferences, avoid repeated Auto Hi greetings during roster loading and reject conflicting group data.

## 0.24.8 - 05-Nov-2026 — Dependency maintenance

Paired release with ApplicantScout addon `0.14.10`.

- Update bundled certificate data and build dependencies.
- Keep the existing screenshot and QR capture format.

### Paired addon

- Keep window controls above their parent when opening or raising addon windows.
- Group ApplicantScout under Antrakt92 in the AddOns list and simplify the setup guide.

## 0.24.6 - 29-Oct-2026 — Screenshot cleanup

Paired release with ApplicantScout addon `0.14.8`.

### Fixed

- Clean up older ApplicantScout screenshots gradually while the companion runs.
- Retry temporary Windows deletion failures and verify that the file has not been replaced.
- Preserve screenshots without a readable ApplicantScout QR code, including unrelated and unreadable codes.
- Keep historical captures from replacing live data during background cleanup, and recover cleanup warnings after temporary interface errors.
- Keep shutdown responsive while cleanup notifications are being delivered.

### Paired addon

- The addon capture format and in-game behavior are unchanged.

## 0.24.5 - 29-Oct-2026 (not published) — Screenshot cleanup

Paired release with ApplicantScout addon `0.14.7`.

### Fixed

- Clean up older ApplicantScout screenshots gradually while the companion runs.
- Retry temporary Windows deletion failures and verify that the file has not been replaced.
- Preserve screenshots without a readable ApplicantScout QR code, including unrelated and unreadable codes.
- Keep historical captures from replacing live data during background cleanup, and recover cleanup warnings after temporary interface errors.
- Keep shutdown responsive while cleanup notifications are being delivered.

### Paired addon

- The addon capture format and in-game behavior are unchanged.

## 0.24.4 - 29-Oct-2026 — Faster overlay updates

Paired release with ApplicantScout addon `0.14.6`.

### Improved

- Reduce CPU work when calculating Mythic+ Fit and decoding local RaiderIO profiles.
- Avoid unnecessary full-screen image conversion during QR recovery.
- Update build dependencies and automated security checks.

### Paired addon

- Avoid processing the same pending snapshot twice in one update.
- Apply the always-visible QR setting immediately.
- The addon capture format is unchanged.

### License

- Simplify the wording of the reuse license.

## 0.24.3 - 22-Oct-2026 — Security and reliability

Paired release with ApplicantScout addon `0.14.5`.

### Fixed

- Update bundled screenshot decoding, trusted certificates and Qt to address dependency security advisories and remove unused Qt components.
- Keep the target key readable in the compact overlay controls.
- Label temporary Warcraft Logs server outages as **WCL offline**, separately from rejected credentials.
- Preserve player realm information when queued captures temporarily lose identity data.
- Keep WoW sync helpers under control when enabling, disabling or closing the app during a launch.
- Recover damaged usage preferences safely without enabling reporting.
- Reject incomplete RaiderIO databases and invalid Warcraft Logs key levels instead of using unreliable results.

### Paired addon

- Copy detailed diagnostics from a scrollable in-game window, including long reports and unusual listing text.
- Distinguish an unavailable group count from an empty group.
- Retry capture setup when WoW does not accept the required screenshot settings, and preserve settings restoration.
- Keep setup and settings windows layered correctly alongside other addons.
- The addon capture format is unchanged.

### License

- Let authors choose their positive reward share when reusing original code. Earlier permissions and third-party terms remain valid.

## 0.24.2 - 18-Oct-2026 — Raid progress and installation fixes

Paired release with ApplicantScout addon `0.14.4`.

- Restore recorded Nymrissa Wavecaller kills when RaiderIO moves her raid out of its current raid list.
- Keep seasonal boss progress matched to the correct raid and reject duplicate raid records.
- Avoid false running-app errors when Windows process checks are slow during installation.

## 0.24.1 - 17-Oct-2026 — Missing raid kills (not published)

Paired release with ApplicantScout addon `0.14.3`.

- Restore recorded Nymrissa Wavecaller kills when RaiderIO moves her raid out of its current raid list.
- Keep seasonal boss progress matched to the correct raid and reject duplicate raid records.

## 0.24.0 - 16-Oct-2026 — Kith'ix and Retail 12.1.5

Paired release with ApplicantScout addon `0.14.2`.

- Add Kith'ix to Warcraft Logs raid results, logged coverage and manual boss details.
- Refresh saved Warcraft Logs results for the expanded raid roster.
- Keep RaiderIO Kith'ix kills on the correct boss when its current raid roster changes.
- Update compatibility information for Retail 12.1.5.

## 0.23.0 - 13-Oct-2026 — Clearer player estimates and dungeon results

Paired release with ApplicantScout addon `0.14.1`.

- Combine applying-spec WCL damage near the target key with verified in-time
  experience in Mythic+ Fit. Show which sources are available and flag limited logs.
- Match the M+ DPS summary, colours and sorting to the visible dungeon logs,
  with the selected key range and available best/median results.
- Preserve timed experience when targets change; untimed completions and rating
  alone do not establish timed experience.
- Sort applications by target Fit by default, keeping grouped players together
  and retaining one-click WCL and RaiderIO sorting.
- Keep missing evidence unknown, label incomplete groups, and show recorded
  dungeon/raid coverage and sample counts alongside coloured estimates.
- Keep raid evidence and specialization results current during refreshes;
  unavailable or private scopes no longer supply stale cells or estimates.
- Improve table contrast, seasonal RaiderIO colours and resizing so visible
  columns keep their space; compact windows retain access to data by scrolling.
- Accept compatible addon versions without unnecessary update warnings.
- Update bundled dependencies and original-code reuse terms. Earlier license
  grants and third-party terms remain in force; see `LICENSE`.

## 0.22.2 - 02-Oct-2026 — Keyboard sorting and reliability

Paired release with ApplicantScout addon `0.13.5`.

- Add a keyboard-accessible grouped sort menu.
- Improve class-name contrast, detail refreshes and settings on narrow screens.
- Preserve manual detail actions and current results during refreshes.
- Reduce repeated panel updates and dungeon-name processing.
- Improve screenshot ordering, replacement detection and cleanup.
- Keep settings and usage preferences consistent during background work.
- Improve Warcraft Logs retries, cache persistence and shutdown handling.
- Keep installer progress checks off the interface thread and acknowledge update shutdown promptly.

## 0.21.2 - 27-Sep-2026 — Clearer tooltips and reliability fixes

Paired release with ApplicantScout addon `0.13.2`.

- Shorten overlay tooltips and remove them from obvious labels. Keep explanations
  for ratings and missing data; M+ uses DPS for every role, while raid healers use HPS.
- Preserve non-English folder paths and multiline settings when saving configuration.
- Recover safely from damaged cache and window-state files.
- Protect private files from the moment they are written, including during startup.
- Fix foreground-window tracking during shutdown and restart.
- Stop an update if the installed version cannot be read safely.

## 0.21.0 - 26-Sep-2026 — Party tab, launcher badge and loading-screen stability

Paired release with ApplicantScout addon `0.13.0`.

### Added

- Open the Party tab automatically when you join a group with no applicants
  yet, so you immediately see who you are playing with. Applicants still open first
  when there is anything to review.
- Keep a small launcher badge whenever the overlay is hidden. It works as an
  open/close toggle and stays sharp on HiDPI displays.
- Load raid boss details on demand from the player panel with a compact
  inline button.
- Show when a Companion update is available directly in the overlay.
- Warn in the overlay when the WoW addon is older than required or newer
  than the paired companion version, with update guidance.

### Improved

- Stop the overlay from closing itself on raid loading screens: a missing
  game window is no longer treated as leaving the game, and a manually
  reopened overlay stays open for a few seconds. Alt-tabbing to another app
  still hides it as before.
- Bring the overlay back instantly when the game is focused again, and keep
  it hidden under the task switcher until the game is stable.
- Fit the player summary (Fit, past-season chips, Normal/Heroic/Mythic/M+
  parses) into one row to save vertical space.
- Wrap hover tooltips so they no longer cover the whole table.
- Sort any column with three clicks: largest first, then smallest first,
  then back to the default order.
- Keep the overlay responsive during hover, refresh and settings actions, and
  shorten startup checks without delaying QR screenshots or cache writes.
- Apply first-run setup and Settings changes in the background and keep
  dialogs non-modal.
- Show live progress while the update downloads, without update popups
  stealing focus.
- Get the WoW addon from CurseForge or Wago; setup copy names current Retail
  and PTR builds without pinned version numbers.
- Use PySide6 for the Windows interface while keeping the existing overlay and
  settings layout.

### Privacy and security

- Keep usage statistics off until you choose to share them; preserve existing
  choices, and allow turning reporting off in Settings.
- Show the privacy notice during install and offer anonymous usage reports
  unchecked by default; builds stay unsigned until signing is configured.
- Validate update destinations and versions before download, protect saved
  state from damaged update metadata, and avoid exposing credentials in logs.

### Fixed

- Finish background actions safely when Settings closes, and bound shutdown
  waits so exiting the app does not hang on a worker.
- Reject a newer settings file instead of misreading it, and repair damaged
  usage state without changing your sharing choice; do not reuse a 0.20+
  config with older builds.
- Make installer upgrades safer around downgrades, free space, interrupted
  upgrades and leftover files; preserve user settings during uninstall.
- Keep the portable application's entry point and packaged license/source
  notices consistent with the Windows build.
- Harden first-run setup against interrupted or damaged state, and keep quiet,
  actionable logs without private data.
- Fix unreadable white-on-light text in table metric cells, and a background
  startup crash from snapshot dispatch.
- Refuse to install over companion files with a pending Windows reboot
  operation; restart Windows before updating instead of risking a corrupt
  payload.
- Drop deferred overlay refreshes during window teardown instead of touching
  released widgets.

## 0.20.1 - 24-Sep-2026

Companion-only patch.
Paired release with ApplicantScout addon `0.12.0`.

### Improved

- Put direct installer and portable ZIP links at the top of GitHub Release
  notes, followed by the current version's changes.
- Give the portable download an `ApplicantScoutCompanion` folder and
  `ApplicantScoutCompanion.exe` entry point.
- Show the build version in the setup filename, Windows file properties,
  installer display name, and installed-app version.

## 0.20.0 - 24-Sep-2026

Paired release with ApplicantScout addon `0.12.0`.

### Added

- Support Retail 12.1.0 and PTR 12.1.5 with the same addon package. Select the
  desired client's Screenshots folder in Companion Settings; its local RaiderIO
  data is read from the same installation.
- Show approximate past-season Raider.IO scores from the installed RaiderIO
  addon for applicants and party members, including character, main and Warband history.
  Missing local data stays hidden; no extra API requests are needed.
- Show the highest available historical score below the current RIO rating as
  `S1 4024`. Hide it when it is lower than the character's current rating.
  Keep the table compact with at most two lines per player; details and tooltips
  identify each available score's source and season. History does not affect
  Fit or sorting.
- Thanks to @yoyo-boop862 for the historical Raider.IO suggestion in #22.

### Fixed

- Find WoW's Screenshots folder again after the game moves to another drive.
- Keep historical ratings through roster and applicant refreshes, and clear
  them when a row belongs to a different player.
- In the paired addon, drag Group Finder from its background, title or buttons
  while preserving normal clicks, text entry and controls with their own drag
  actions. Movement remains unavailable in combat.
- Keep other open windows stationary while Group Finder moves, including
  windows managed by NoAutoClose or EllesmereUI. Use BlizzMove's movement when
  it is enabled.
- Keep Group Finder's position for the current UI session only. Reloading
  returns it to the default position without restoring an old saved location.

## 0.19.1 - 16-Sep-2026

Paired release with ApplicantScout addon `0.11.1`.

First public release of the raid Fit and overlay improvements listed below.
Version 0.19.0 was not published.

## 0.19.0 - 16-Sep-2026

Paired release with ApplicantScout addon `0.11.0`.

### Improved

- Show raid Fit in Party without a Group Finder listing. Use the selected raid
  difficulty outside a raid and the instance's actual difficulty inside it.
- Sort by any column. Click again to reverse the order; grouped applications
  stay together and missing values stay last.
- Keep Applicants or Party selected when the roster, applicants, or listing changes.
- Colour Fit estimates using the same thresholds as Warcraft Logs percentiles.
  Changing the target key or raid difficulty updates Fit and its colour.
- Detect when Windows blocks the WoW launch watcher and offer a repair in
  Settings. The watcher stays in the background until WoW starts.
- Fit the Warcraft Logs setup example to its window, keeping Copy buttons
  visible without horizontal scrolling.
- Remove opaque corners from the collapsed launcher.
- Remove repeated download-file lists from release notes.

## 0.18.3 - 16-Sep-2026

Paired release with ApplicantScout addon `0.10.6`.

### Improved and fixed

- Fix unexpected overlay width changes after screen-size updates.
- Ship the QR decoder with a verified libiconv build and complete source and
  license records for its native dependencies.
- Clarify setup instructions and third-party notices.

## 0.18.2 - 11-Sep-2026

Paired release with ApplicantScout addon `0.10.5`.

### Improved and fixed

- Connect optional usage statistics to the reporting service. Participating
  installations can now report daily setup and overlay-use milestones.
- Preserve saved sharing choices across updates and exclude earlier activity.
  Turn sharing off in Settings at any time.
- Explain what is sent, Cloudflare hosting, 90-day active retention and the
  additional seven-day recovery window in the privacy notice.

## 0.18.1 - 10-Sep-2026

Paired release with ApplicantScout addon `0.10.4`.

### Improved and fixed

- Make Settings more compact, with setup fields and preferences easier to scan.
- Start all scouting options and optional usage sharing enabled when no choice
  is saved, while preserving existing choices. Reporting remains inactive in
  builds without a configured collection service.
- Preserve the previous startup configuration if first-time setup cannot be saved.
- Center dungeon parse values in the detail card.
- Keep the complete release history available in release notes.

## 0.17.1 - 09-Sep-2026

Paired release with ApplicantScout addon `0.10.2`.

### Improved and fixed

- Keep the table compact, with visible roles, numeric parses and explanations
  available on hover. Neutral `~` Fit estimates are distinct from WCL colours.
- Sort applications by the listing's M+ or raid percentile, keeping grouped
  applicants together.
- Adapt maximum width to the visible content and screen. Scroll long cards in
  short windows and show complete raid values in narrow ones.
- Match raid results to the applying specialization and keep displayed
  percentiles consistent with their colour bands.
- Prevent older screenshot results from replacing newer applicant data.
- Show update progress and allow cancellation before the installer starts.
- Keep the WCL setup example usable on small screens.
- Safely finish background folder checks when Settings closes.

## 0.16.0 - 08-Sep-2026

Paired release with ApplicantScout addon `0.10.0`.

### Improved

- Show Normal, Heroic, Mythic and Mythic+ WCL results in their percentile
  colors in every listing and Party view.
- Separate target Fit from raw parses, with clear raid difficulty names,
  group and player estimates, and visible explanations of the metrics.
- Explain boss kill counts, overall/item-level boss parses and single-run
  dungeon evidence without confusing them with best/median summaries.
- Keep partial-group estimates and RaiderIO-only Fit available when WCL data
  is incomplete, while preserving cached updates and stable table positioning.

- Add an optional usage-sharing consent control, off by default. Reporting
  remains inactive in this build because no collection service is configured.
- Keep setup actions visible while scrolling on smaller screens.
- Add a step-by-step setup guide and clearer Windows download instructions.

### Fixed

- Resume screenshot-folder validation after reopening Settings, and handle
  Escape consistently with the window's save and quit behavior.
- Stop obsolete Warcraft Logs requests after credentials change or shutdown.
- Prevent interrupted cache writes from restoring a cleared applicant snapshot.
- Keep optional reporting failures from interrupting startup or Settings.

## 0.15.2 - 08-Sep-2026

Paired release with ApplicantScout addon `0.9.16`.

### Fixed

- Ignore malformed cached timestamps without preventing startup or discarding
  other valid character data.
- Preserve other file writes when saving settings or caches fails.
- Show the raid difficulty evidence actually used by the Fit calculation.
- Preserve applicant data when Group Finder temporarily withholds application
  status, and reject invalid numeric snapshot values in the paired addon.

### Maintenance

- Update the packaged dependencies and build tools.

## 0.15.1 - 05-Sep-2026

Paired release with ApplicantScout addon `0.9.15`.

### Improved

- Mythic+ Fit combines RaiderIO and Warcraft Logs evidence by dungeon. The same
  dungeon no longer counts twice, distinct dungeons contribute to coverage,
  and summary-only data stays conservative.
- Applicant details separate key experience from evidence strength, making the
  score easier to interpret. Familiar colors, highlighting, and grouped sorting
  remain in place.
- Zero Fit keeps its explanation visible. Mythic+ tooltips clarify that WCL
  damage evidence does not measure healing, survival, or utility.
- The key controls fit the narrowest supported window, with full key values
  and counts preserved; wider windows restore the usual labels.
- Long names and realms shorten with an ellipsis in narrow applicant cards,
  keeping detail actions readable; tooltips retain the full identity.
- Settings can show a pasted Client Secret for checking, hide it again when
  leaving the window, and take you to missing fields during first-run setup.

### Fixed

- Fast responses from the running app are recognized correctly when opening
  Settings or requesting shutdown, including during update handoff.
- The paired addon resumes scouting after leaving a key when WoW's challenge
  status becomes readable shortly after the loading screen.
- Corroborating RaiderIO runs no longer reduce Fit by removing support from
  weaker logs, and a weaker duplicate WCL bracket cannot inflate that support.
- Better WCL evidence no longer lowers Fit at the 25th and 50th percentile
  boundaries, including low keys and mixed dungeon results.
- WCL test results stay tied to the credentials tested. Late folder checks no
  longer overwrite update or cache-action progress.
- Rapid listing or character changes no longer restore applicants from an
  earlier context when the newest screenshot has incomplete data.
- Background sorting preserves mouse browsing position. Returning to keyboard
  activation reveals the selected row before pinning it.
- The paired addon fixes external keystone-provider detection, cross-realm
  leader-name collisions, and stale cached party item levels.

### Release Checks

- Pinned Python dependencies are checked against known PyPI advisories before
  release installation and artifact builds; incomplete checks block the build.

## 0.14.7 - 02-Sep-2026

Paired release with ApplicantScout addon `0.9.13`. This patch refreshes bundled
libraries without changing the overlay workflow or APS1 payload compatibility.

### Security

- Update Pillow to 12.3.0, including fixes for malformed-image parsing.

### Improved

- Refresh the bundled Qt runtime and supporting libraries.
- The paired addon retains its existing Mythic+ background-work suppression;
  its gameplay logic is unchanged.

## 0.14.6 - 02-Sep-2026

Paired release with ApplicantScout addon `0.9.12`, which reduces in-game
background work during Mythic+ and spreads QR encoding across frames.

### Improved

- The paired addon stops optional scanning, roster, inspect, keystone, and
  greeting work throughout an active key, then restores fresh tracking state.
- Loading transitions and delayed challenge-completion state no longer resume
  QR work prematurely or leave normal tracking paused indefinitely.
- QR error correction avoids redundant calculations without changing APS1
  compatibility. Companion runtime behavior and dependency versions are unchanged.

## 0.14.5 - 30-Aug-2026

Paired release with ApplicantScout addon `0.9.11`. This patch keeps screenshot
discovery and background recovery reliable through transient startup and worker
failures without blocking the overlay.

### Fixed

- An unexpected startup backlog-scan failure now retries off the GUI thread
  with a shutdown-aware capped backoff, so an already-created QR screenshot can
  recover without restarting the companion.
- Screenshot-folder startup work is bounded, retired watchers stop before
  decoding, and equal-time files use a stable full source order. Together these
  prevent old watcher work or timestamp ties from replacing newer applicant
  state.
- Failed background-worker launches restore their Settings actions immediately;
  the WoW lifecycle watcher retries on its next tick instead of remaining stuck.
- Warcraft Logs private-character responses are shown as restricted evidence
  rather than being misreported as missing logs.

### Improved

- First-run setup and the regular Settings dialog now share the same compact,
  actionable Screenshots-path guidance and recovery controls.
- Local release builds run source checks before entering the artifact-isolated
  Python environment, so repository test helpers remain available while frozen
  runtime discovery stays isolated.

## 0.14.4 - 28-Aug-2026

Paired release with ApplicantScout addon `0.9.10`. This patch restores reliable
QR delivery around ordinary Blizzard panels, loading transitions, and transient
screenshot decoder failures.

### Fixed

- A transient PIL/zbar screenshot scan failure now receives two bounded retries
  for the exact file generation, then surfaces a visible decode failure instead
  of waiting silently for another filesystem event or companion restart.
- A screenshot that exhausts those immediate native-decoder retries receives
  one final generation-checked retry without needing another filesystem event;
  the same recovery also covers the newest snapshot discovered during startup.
- Keeping a vendor, map, character, or other tracked interaction panel open no
  longer blocks applicant updates indefinitely; the addon uses a short visual
  grace and then resumes transport.
- Loading screens invalidate in-flight QR captures, and closing a long-lived
  interaction panel schedules one safe resend of the latest snapshot.
- Snapshot work is always queued onto Qt's GUI thread. Planning retries once
  before mutation, and an unexpected apply failure clears memory and disk state
  before replaying the complete original plan once from a clean baseline.
- Local RaiderIO enrichment failures cannot interrupt authoritative listing,
  applicant, or roster updates, and the current compact provider schema is
  validated against real installed data.
- Config, cache, and log writes now preserve ownership and fail closed when
  Windows ACL hardening cannot be verified.
- A legacy log directory with an unrecoverable Windows ACL no longer blocks
  startup; the companion preserves it and continues in a new private recovery
  log directory without weakening settings or cache protections.
- Windows builds isolate native runtime discovery, reject conflicting ICU DLLs,
  verify the frozen Qt/zbar runtime, and support staged upgrades plus clean
  custom install directories.

### Improved

- Installer shutdown targets the staged `current` executable before using the
  bounded forced-stop fallback, and release CI exercises the upgrade layout.
- Release validation now exercises the pending-reboot guard with correctly
  typed Windows registry data before any installer is published.
- Payload directory swaps now retry bounded transient Windows directory
  contention before rolling an otherwise valid upgrade back.
- Frozen builds exclude unused NumPy/pytest code, reject its accidental return,
  bundle the CPython license explicitly, and ship only runtime plus incorporated
  bootloader dependency notices instead of the test/build environment.

## 0.14.1 - 27-Aug-2026

Paired release with ApplicantScout addon `0.9.7`. This patch keeps QR transport
current while removing avoidable in-game work during combat and active runs.

### Fixed

- Recreated or relisted groups publish their new applicant state without
  requiring a WoW `/reload`.
- The addon pauses QR work during combat, active Mythic+ runs, and raid boss
  encounters, while remaining available between raid pulls.
- Missed combat, challenge, or encounter end events recover from the current
  client state instead of leaving transport stuck.
- Disabling the addon stops idle QR interaction and LFG polling after its final
  clear has settled.

### Improved

- Identical redundant deliveries reuse the already rendered QR, avoiding a
  second encode and texture pass while preserving two physical screenshots.

## 0.14.0 - 21-Aug-2026

Paired release with ApplicantScout addon `0.9.6`. This release makes the live
scouting window denser, steadier, and more legible during rapid applicant review.

### Added

- A WoW-native visual pass adds clearer active, hover, pressed, focus, drag,
  resize, and scrollbar states while retaining the compact always-on-top layout.

### Fixed

- Applicant rows are contiguous and fixed-height, removing the dead pointer
  space that could clear hover while moving between people.
- The info panel keeps a stable height during continuous row review, then
  releases that reservation when the pointer leaves or the user changes
  context, preventing both menu jumps and permanent blank space.
- Dark class colours use contrast-aware text, and populated raid views reserve
  enough width to avoid an immediate horizontal scrollbar.

## 0.13.5 - 21-Aug-2026

Paired release with ApplicantScout addon `0.9.5`. This patch updates all
seasonal evidence and listing fallbacks for Midnight Season 2.

### Updated

- Seasonal Warcraft Logs, RaiderIO, localized listing, and party-keystone
  mappings now target Midnight Season 2, including its eight-dungeon Mythic+
  pool, The Venomous Abyss, and Nymrissa Wavecaller in the Tidebound Grotto.

### Fixed

- Dungeon-name matching now handles punctuation consistently, so Kings' Rest
  evidence merges and sorts correctly for localized and activity-ID listings.

## 0.13.4 - 12-Aug-2026

Paired release with ApplicantScout addon `0.9.4`. This release accompanies the
addon's Retail Midnight 12.1.0-only compatibility metadata.

## 0.13.3 - 03-Aug-2026

Paired release with ApplicantScout addon `0.9.3`. This patch preserves the
newest authoritative applicant and Party state through transient identity,
cache, watcher, and shutdown failures.

### Fixed

- Placeholder or realm-less version frames no longer replace a confirmed
  producer identity or discard queued and cached full snapshots, while region
  changes no longer carry a realm from the previous region.
- Live snapshot cache reads, writes, expiry deletes, and source rebinds are
  serialized so stale cleanup cannot remove a newer save. Failed source clears
  are retried unless newer authoritative state has already won.
- Runtime owner, screenshot watcher, updater handoff, and shutdown transitions
  are one-shot and failure-safe, preventing retired work from reviving or
  replacing the active session.
- Private Windows file permissions are rebuilt from an explicit allow-list, so
  stale access entries are removed instead of surviving later repairs.

### Improved

- Live snapshot, RaiderIO, and Warcraft Logs caches now share stricter identity,
  freshness, atomic-write, and retry rules.
- Duplicate and unreachable runtime, updater, seasonal, overlay, and release
  paths were removed while keeping the published artifact contract unchanged.
- Draft verification now retries bounded transient GitHub read failures without
  repeating asset creation or publication.

## 0.13.1 - 28-Jul-2026

Paired release with ApplicantScout addon `0.9.1`. This patch keeps screenshot
ingestion and QR transport responsive across long-running sessions, while
showing the intended Mythic+ damage evidence for every role.

### Fixed

- Screenshot watcher replacement, retirement, and queued callback ownership are
  generation-safe, so a stale worker cannot silence the active watcher or leave
  ingestion stopped until the Companion is restarted.
- Valid screenshots already waiting for the GUI are preserved across later
  decode failures, watcher shutdown, and burst backlogs instead of being lost
  behind a failed or retired generation.
- Screenshot backlog recovery is supervised independently from the visible
  overlay lifecycle, allowing ingestion to resume after transient watcher and
  filesystem failures.
- Screenshots-folder checks use a lightweight isolated launcher, avoiding cold
  GUI imports that could incorrectly time out during startup or Settings edits.

### Improved

- Mythic+ Warcraft Logs evidence now uses damage percentiles for every role,
  including healers; raid healer rankings continue to use healing percentiles.
- Snapshot ownership, updater validation, seasonal checks, and visual fixture
  rendering now share their canonical helpers, reducing divergent behavior
  between runtime, tools, and tests.

## 0.13.0 - 25-Jul-2026

Paired release with ApplicantScout addon `0.9.0`. This release prevents stale
or misattributed enrichment from surviving identity, region, cache, and window
lifecycle changes, while making updater and publication failures fail closed.

### Fixed

- RaiderIO data is accepted only when its dungeon ordering matches the shipped
  seasonal contract, and every provider is bound to the requested region so a
  fallback cannot silently return another region's character data.
- Expired RaiderIO data has a bounded stale-cache grace period instead of
  remaining reusable indefinitely during repeated refresh failures.
- Failed configuration saves restore the exact persisted configuration and
  in-memory state, without leaving a partially normalized replacement behind.
- Deferred live-snapshot cache writes and deletes preserve call order, so an
  older pending operation cannot overwrite or remove newer accepted state.
- Runtime-control frames received before GUI handlers are ready are buffered
  and replayed instead of dropping early focus, settings, or shutdown requests.
- Later screenshot decode failures retain their own diagnostics and cannot be
  overwritten by an older worker finishing out of order.
- Warcraft Logs responses that omit the requested character are rejected
  instead of being cached as a valid empty result.
- Overlay fetches and detail state are bound to stable row identity, preventing
  a reused table row from displaying enrichment requested for another player.
- Clearing unchanged Party state no longer cancels the valid in-flight or
  completed enrichment that still belongs to the same group.
- Accessibility titles refresh with current row and status context, and
  frameless overlay and Settings windows are clamped after runtime move,
  resize, and display-geometry changes.
- The Windows installer stops rather than replacing files if a running
  Companion process remains after the bounded close request.

### Improved

- Published-release verification can be rerun safely without re-entering the
  immutable writer after delayed GitHub propagation or a transient read error.
- Watcher shutdown coverage proves that failed screenshot-path validation
  cannot leak a replacement watcher into later configuration work.

## 0.12.1 - 23-Jul-2026

Paired release with ApplicantScout addon `0.8.1`. This release keeps incomplete
applicant and Party reads from erasing the last complete overlay state, and
binds restored data to the exact screenshot source, player, and listing that
produced it.

### Fixed

- Applicant-partial APS1 v11 frames preserve the last complete applicant surface
  only for the same source and listing, while full recovery, identity changes,
  terminal clears, and simultaneous applicant/roster partials retire exactly the
  domains they own.
- Screenshot-folder changes now commit the new watcher and source identity
  transactionally. Failed starts cannot leak pre-commit frames or retire the
  working watcher, and restored cache data from another source is rejected.
- Persisted live snapshots record canonical source and producer context;
  deferred writes, source rebinds, and process-environment overrides cannot
  resurrect stale applicants or Party data from another WoW session.
- Windows startup holds one user-scoped runtime owner through shutdown and
  keeps legacy local-control compatibility, preventing concurrent launches from
  opening duplicate overlays.
- Screenshot-path validation runs in a bounded child process that is terminated
  on timeout, replacement, or dialog close, so disconnected paths cannot leave
  Settings or startup work stuck.
- Destroying Settings now cancels an active screenshot-path helper before Qt
  deletes its child timer, preventing a late process callback from escaping the
  dialog lifecycle.
- Retired Warcraft Logs OAuth work can no longer overwrite or delete credentials
  owned by a newer client after a settings or identity change.

### Improved

- Partial applicant state is exposed consistently in overlay health and
  accessibility text, and the Warcraft Logs client link is keyboard focusable.
- Runtime ownership, snapshot merging, row grouping, and presentation logic are
  isolated behind focused modules with regression coverage for source changes,
  shutdown ordering, partial authority, and cache persistence.
- Public support guidance now treats the complete local config/cache directories
  and live-snapshot/manual-index files as private diagnostic data.

## 0.11.1 - 20-Jul-2026

Paired release with ApplicantScout addon `0.7.1`. This patch restores automatic
QR updates on fractional WoW UI scales and prevents stale interaction state
from suppressing every later capture until `/reload`.

### Fixed

- Dense top-left QR captures whose module widths were blurred by fractional UI
  scaling are normalized and decoded instead of leaving the overlay on stale
  applicant or Party data.
- Screenshot cleanup reconsiders files once when decoder behavior changes while
  avoiding repeated full-image scans of unchanged manual screenshots.
- World transitions clear stale merchant, bank, trade, auction, taxi, and quest
  suppression state so missed close events cannot stop later addon captures.

### Improved

- QR recovery validates the complete APS1 payload and checksum before claiming
  a screenshot, and skips the expensive full-screen scan after successful
  top-left recovery.

## 0.11.0 - 20-Jul-2026

Paired release with ApplicantScout addon `0.7.0`. This release adds reliable
overflow transport for unusually large applicant and raid snapshots, while
keeping normal and terminal snapshots on APS1 v9.

### Added

- Oversized applicant and raid-roster snapshots now use bounded APS1 v10
  fragments and are applied only after the companion has reassembled and
  validated the complete snapshot, including retained fragments after restart.

### Fixed

- Large grouped applicant backlogs are now bounded by the APS1 payload itself
  instead of an obsolete 200-row decoder limit.
- Restored snapshots, cache expiry, and terminal clears now retire only the
  applicant or roster domain they authoritatively replace, so fresh data in the
  other domain is not erased by provisional startup state.
- Coalesced full, partial, and terminal snapshots preserve complementary
  applicant/roster data and source ordering instead of letting a later partial
  screenshot overwrite a complete snapshot.
- Listing, region, and roster identity changes now invalidate stale WCL and
  RaiderIO enrichment before preserved rows are shown in their new context.
- Authoritative Party transitions clear obsolete raid context, while partial or
  unavailable roster updates cannot falsely turn a raid view into Party data.
- RaiderIO cache reuse now preserves the original transport provenance behind
  local enrichment and keys decoded data by content, detecting replacements
  even when file timestamps and sizes are unchanged.
- Invalid UTF-8, mixed-generation, or changing RaiderIO source files are
  rejected with bounded retries instead of producing shifted or incoherent
  character records; concurrent region loads share one stable refresh.
- Seasonal Warcraft Logs cache entries are invalidated when their zone or
  encounter contract changes, instead of carrying old-season evidence forward.
- WoW startup sync now reconciles the latest Settings choice across delayed
  shortcut work, timeout, close, and shutdown instead of applying a stale
  enable/disable request.
- Screenshot watcher replacement is transactional: failed startup or RaiderIO
  preload keeps the working watcher active, and retired watchers finish cleanup
  before shared resources close.
- Slow or disconnected screenshot-path probes run outside the GUI process with
  a bounded timeout, and a newer Settings choice supersedes stalled older work.
- Closing and restoring the overlay now rebuilds its visible state instead of
  leaving a hidden stale window that cannot be reopened cleanly.
- M+ and raid detail rows now reflow within compact overlay widths instead of
  clipping or forcing the detail panel wider than the main table.
- The updater now accepts only immutable stable GitHub Releases, preventing a
  mutable release from becoming an automatic installer source.

### Improved

- Release builds use the isolated pinned setuptools backend rather than an
  undeclared environment copy.
- The narrow publisher now downloads and verifies the exact draft assets,
  hashes, sizes, title, and body immediately before immutable publication.

## 0.10.1 - 18-Jul-2026

Paired release with ApplicantScout addon `0.6.1`. This release hardens the QR
capture lifecycle and makes the overlay easier to read, navigate, and use with
a keyboard or assistive technology.

### Added

- The overlay now has a complete keyboard focus path for settings, filters,
  applicant rows, Party calibration, and available detail actions.

### Fixed

- Packaged, developer, and WoW-watcher launches now share one atomic
  single-instance endpoint, so waiting helpers cannot block a manual launch or
  race into duplicate overlay windows.
- Party calibration keeps detected and manual target keys valid through `+99`,
  so the displayed key and fit scoring no longer diverge above `+30`.
- In-app updates arm the installer handoff before launch, allow the expected
  control shutdown during setup, and roll back safely when launch fails.
- WoW lifecycle detection treats failed process scans as unknown instead of
  counting them as evidence that WoW closed, and routine polling now uses a
  native Windows process snapshot.
- QR build, paint, capture, retry, and stale-texture cleanup work now has
  bounded recovery instead of leaving transport frozen until `/reload`.
- Screenshot format and quality are leased only around each capture and are
  restored after success, failure, `/apscout off`, or an interrupted session.
- Local RaiderIO lookups now index realm character names once and coalesce
  duplicate preload work instead of repeating full scans.
- WCL cache reuse now checks only the finite set of compatible metric scopes
  instead of scanning every cached character on the overlay thread.
- Startup screenshot cleanup now remembers confirmed manual files and shares
  decode ownership with the live observer, so bounded scans reach older
  ApplicantScout leftovers without repeating the same work after each launch.
- Companion shutdown now drains pending WCL and live-snapshot cache work before
  closing shared state.
- `/apscout qrvisible` now survives `/reload`, while disabling ApplicantScout
  clears the override.
- Current Warcraft Logs raid evidence uses the full Chimaerus, the Undreamt God
  and Belo'ren, Child of Al'ar encounter names.

### Improved

- Numeric columns align consistently, empty states are centred, and footer
  chips separate screenshot health, WCL credentials, and fetch activity.
- Background row updates no longer rebuild an unchanged pinned or hovered
  applicant panel on the GUI thread.
- Repeated applicant refreshes now reuse unchanged score inputs, package-fit
  results, metric widths, and live-snapshot materialization instead of repeating
  the same overlay and cache work during dense applicant bursts.
- Updater cleanup now bounds old ApplicantScout installer files while leaving
  unrelated downloads untouched.
- Release assets are bound to the exact paired tags, require complete dependency
  notices, and are published only after GitHub confirms immutable release state.
- Screenshots-folder checks now run once per edit off the GUI thread, so a slow
  or disconnected filesystem cannot freeze Settings or trigger duplicate probes.
- M+ fit, grouped-applicant evidence, partial-roster state, and manual raid
  detail cooldowns now use more explicit wording.
- The overlay reports exact installed and required addon versions when the WoW
  addon is older than this companion expects.
- `/apscout status` exposes the current QR phase, job age, recovery count, and
  texture cleanup high-water mark for support diagnostics.

## 0.9.2 - 15-Jul-2026

Paired release with ApplicantScout addon `0.5.2`. This patch restores reliable
applicant and Party updates for dense raid snapshots and makes partial roster
state visible instead of presenting an older count as current.

### Fixed

- Dense raid snapshots no longer depend on reload timing: addon `0.5.2` can
  encode a 19-player roster and an active applicant without exceeding WoW's
  script-safe QR texture budget.
- Party tabs now show `Party (count?)` with `shot partial` when the latest valid
  APS1 snapshot intentionally omitted roster rows, clearly identifying the
  displayed count as the last known roster.
- Local RaiderIO progress for Sporefall now stays aligned with Rotmire instead
  of appearing on Imperator Averzian when multiple current raids share the
  encoded progress record.

### Improved

- Transport contracts now parse Lua-produced placeholder snapshots through the
  companion decoder and verify complete class/role enum parity across both
  halves of the APS1 protocol.
- Release publication now requires updater smoke from the latest published
  stable companion rather than accepting any older baseline.

## 0.9.1 - 08-Jul-2026

Paired release with ApplicantScout addon `0.5.1`. This patch makes Warcraft
Logs token use more deliberate during raid building and keeps the overlay
footer accurate while manual raid-detail work is running.

### Changed

- Raid boss-by-boss Warcraft Logs details now load only from the row action
  instead of automatically spending tokens during hover, tab changes, stale
  responses, or retry timers.
- Removed the local near-quota soft stop so the companion no longer disables
  all WCL fetching merely because a cached quota snapshot is close to the
  hourly limit. Real Warcraft Logs rate-limit responses still pause fetches
  normally.

### Fixed

- The WCL footer now counts manual raid boss-detail fetches while quota data is
  still pending instead of reporting idle.
- Role-filter copy now describes the default unfiltered state more clearly.

## 0.9.0 - 03-Jul-2026

Paired release with ApplicantScout addon `0.5.0`. This release advances the
live QR transport to APS1 v9 for oversized applicant bursts and adds Rotmire
raid-detail logs for Sporefall while preserving current Party state when the
addon has to omit roster rows from a dense QR snapshot.

### Added

- Added APS1 v9 `roster_unavailable` snapshot handling. The companion now
  applies the applicant update while keeping the current Party roster when the
  addon intentionally sends an applicant-only fallback payload.
- Added Rotmire per-boss Warcraft Logs detail rows for Sporefall raid listings.
- Expanded the raid detail panel so the additional boss row has room instead of
  compressing the visible detail list.

### Fixed

- Partial roster-unavailable snapshots are no longer written as the latest live
  snapshot cache, so a companion restart cannot restore an applicant-only frame
  as if it contained a complete Party roster.
- Release checks now fail if the seasonal online validation helper masks an
  earlier failed command behind a later successful one.
- CurseForge copy checks now validate the public paste slice instead of the
  whole private form buffer, while still blocking local paths and copy markers
  from public text.

## 0.8.6 - 18-Jun-2026

Companion-only reliability patch paired with the already published
ApplicantScout addon `0.4.9`. No addon update is required for this release.

### Fixed

- Preserved a pending valid screenshot snapshot when a later decode failure is
  waiting for the same GUI flush, so a good-frame-plus-bad-frame burst no
  longer turns into no overlay update.
- Treated failed WoW process scans as unknown instead of closed, and waited for
  three consecutive missing-WoW scans before quitting after WoW was previously
  observed. This reduces accidental companion exits from transient `tasklist`
  or process-enumeration misses.

### Improved

- Applicant counters now count distinct Blizzard LFG applications instead of
  rendered member rows, so grouped applicants no longer inflate overlay counts,
  role-filter status, or snapshot logs.
- Screenshot decode logs now say `applicant_rows` where the value is row count,
  making group snapshots easier to interpret while debugging.

## 0.8.5 - 12-Jun-2026

Reliability and release-gate patch paired with ApplicantScout addon `0.4.8`.
This release keeps the current APS1 v8 QR wire format while improving live
snapshot recovery, WCL cache/detail handling, local RaiderIO resilience,
WoW lifecycle helpers, seasonal release checks, and the optional signing-ready
Windows build path.

### Added

- The companion can restore the latest decoded ApplicantScout snapshot after a
  restart, so recent applicant or Party context can reappear while the in-game
  addon waits to emit the next QR snapshot.
- Release tooling can optionally Authenticode-sign the Windows installer before
  generating the `.sha256` checksum when a signing certificate is configured.
- Seasonal release checks now validate both localized Mythic+ activity IDs and
  tracked challenge-map IDs before release prep relies on leader-key or listing
  fallback data.

### Improved

- WCL raid boss detail rows now use the same cache discipline as applicant
  rank data, including broader-scope reuse, malformed disk-data sanitizing,
  stale-generation rejection, and cleanup after not-found results.
- WCL fetches for unknown future spec IDs skip invalid M+ ranking queries while
  still keeping enabled raid evidence available.
- Local RaiderIO reads now reject incomplete Mythic+ encoding metadata without
  losing available raid-progress context.
- WoW lifecycle sync tracks the current helper process more explicitly and can
  stop a live helper without leaving a stale in-process reference behind.
- Public visual fixtures and release checks were refreshed for the current
  overlay sizing, dependency-license, pinned-dependency, and paired-asset
  contracts.

### Fixed

- Fixed cache and row-refresh edges where stale live snapshots, stale WCL raid
  detail cache writes, or same-target completions could leave the overlay
  waiting on outdated evidence.
- Fixed malformed WCL OAuth `expires_in` responses, including huge numeric
  strings, so they fail as credential/API errors instead of writing bad token
  cache state.
- Fixed grouped Party/manual-key and leader-key release contracts so paired
  addon metadata, release assets, and seasonal dungeon mappings are validated
  before public artifacts are prepared.
- Paired addon `0.4.8` hardens secret-tagged Midnight unit API reads and keeps
  active transport heartbeats running through temporary LFG-read lockdown.

## 0.8.4 - 02-Jun-2026

Performance and responsiveness patch paired with ApplicantScout addon `0.4.7`.
This release keeps the current APS1 v8 QR wire format while reducing overlay
hitches, startup blocking, screenshot watcher stalls, RaiderIO local cache work,
Settings path probes, startup-shortcut work, and WCL/character-cache disk
pauses.

### Changed

- Screenshot watcher replacement now starts the new watcher first, commits a
  generation gate, marks the old watcher stopped immediately, and lets slow old
  observer cleanup finish off-thread.
- Snapshot and decode-failure signals from screenshot workers are coalesced onto
  the Qt event loop, keeping bursts of screenshot events from repeatedly
  interrupting overlay rendering.
- Local RaiderIO preload now owns fingerprinting, decoded lookup cache loading,
  and realm-block hydration instead of letting the first overlay lookup do that
  work on the UI path.
- WoW lifecycle startup no longer performs the expensive current-process check
  on the normal startup/apply path; duplicate current-session watchers are
  tracked directly.

### Improved

- Reduced overlay open/collapse, tab switching, button, and Alt-Tab hitches by
  debouncing transient foreground changes, preserving interaction grace while
  the cursor is over the overlay, and avoiding immediate hide/show flicker when
  Windows briefly reports the companion or overlay as foreground.
- Reduced table refresh cost during applicant bursts by keeping sort, grouping,
  package-fit, and group-marker state current while rewriting only rows whose
  rendered data actually changed when row IDs/order/count stay stable.
- Reduced hover/pin repaint cost by repainting only the rows whose interaction
  highlight changed instead of repainting the full table surface.
- Reused grouped-applicant package-fit results from sorting during rendering,
  avoiding duplicate package score computation for the same snapshot.
- Reduced startup and Settings pauses by lazy-loading the QR decoder, deferring
  Screenshots path health checks, and moving Windows startup shortcut updates
  off the Qt UI thread.
- Settings now reuses the already-computed Screenshots path warning during
  autosave/test status updates, avoiding duplicate slow health probes.
- Moved local RaiderIO fingerprinting, decoded payload loading, and realm
  hydration work off the UI path and into the preload/cache flow.
- Decoded local RaiderIO lookup payloads continue to use the configured cache
  directory, so relaunches can reuse fingerprinted lookup data.
- Kept WCL character-cache disk writes out of cache read locks so applicant
  refreshes can continue while slow storage writes finish.
- Cached Windows private ACL setup for config/cache paths, reducing repeated
  `icacls` subprocess work during autosaves and cache writes.

### Fixed

- Replaced screenshot watchers without blocking the UI on old watcher cleanup,
  while generation gates prevent stale watchers from applying fresh snapshots.
- Prevented a stale watcher from decoding or deleting a fresh marker screenshot
  after the user changes the Screenshots folder.
- Reported lazy pyzbar/zbar load failures as decode health failures and kept
  screenshots in place for support/debugging instead of silently treating them
  as unrelated no-QR images.
- Screenshot cleanup and manual decode now treat decoder-unavailable states as
  explicit decode failures and preserve matching screenshots.
- Distinguished rapid reused WoW screenshot filenames by precise stat metadata
  instead of dropping same-second updates.
- Prevented slow, stale character-cache writes from overwriting newer cache
  entries and kept WCL same-target/cache-hit completion maps in sync.
- Preserved dirty WCL cache state after failed writes so a later flush can retry
  instead of losing the pending save.
- Kept cache-hit rows updated even while a same-target WCL worker is still
  pending, so a row does not stay in loading state just because an older waiter
  owns the network request.
- Kept WoW lifecycle watcher re-arm behavior explicit: startup can avoid the
  expensive initial process scan, while re-arm still checks for an existing
  watcher before launching another one.
- Reported Windows startup shortcut update failures in Settings after the save,
  without freezing the UI or rolling back the already-applied runtime setting.
- Paired addon `0.4.7` chunks large QR painting across frames and preserves
  dirty snapshots that arrive while a QR is painting or settling for capture.
- Paired addon `0.4.7` cancels stale QR paint/capture jobs on session end,
  guards screenshots by completed paint generation, and reuses addon-side
  RaiderIO M+ summaries during large applicant payloads.

## 0.8.2 - 30-May-2026

Self-update restoration patch paired with ApplicantScout addon `0.4.5`. This
release keeps the current APS1 v8 QR wire format and addon runtime unchanged
while restoring checksum-gated in-app installer launches for unsigned Windows
builds.

### Fixed

- Restored one-click in-app updates for unsigned installer releases after
  `.sha256` verification; checksums verify file integrity, not publisher
  identity.

## 0.8.1 - 30-May-2026

WCL retry and release-media hardening patch paired with ApplicantScout addon
`0.4.4`. This release keeps the current APS1 v8 QR wire format while improving
Warcraft Logs retry handling and refreshing anonymized public visual assets.

### Improved

- Refreshed anonymized public overlay media and added a release-prep check so
  the addon README and public screenshots stay aligned with committed visual
  baselines.
- Hardened release preparation checks so existing companion releases are refused
  by the shared release-version script before Windows artifacts are rebuilt.

### Fixed

- Made temporary Warcraft Logs OAuth outages reuse the normal rate-limit/server
  retry blocks, and added a scoped Retry WCL action for malformed or GraphQL
  row/detail failures.

## 0.8.0 - 28-May-2026

APS1 v8, screenshot cleanup, and local reliability release paired with
ApplicantScout addon `0.4.3`. This release keeps ApplicantScout's QR/screenshot
transport as the public API bridge, adds safer handling for temporary
LFG-read lockdown snapshots, and improves local cleanup, settings, updater,
and Warcraft Logs resilience.

### Changed

- Added APS1 v8 QR decoding flags so temporary LFG-read lockdown snapshots can
  refresh roster/version state without clearing active listing/applicant rows,
  while explicit terminal clears remain authoritative.
- Made unsigned companion updates manual-install only until a trusted signed
  installer path is configured; checksum sidecars remain integrity checks, not
  publisher identity.

### Improved

- Improved raid listing display by keeping target raid evidence distinct from
  supporting M+ context and showing per-boss raid parse segments more clearly.
- Added an explicit screenshot cleanup support command so leftover ApplicantScout
  QR screenshots can be checked or removed without starting the overlay.
- Hardened Screenshots path validation plus local config/cache privacy
  boundaries, reducing accidental bad-folder setup and private artifact leaks.
- Improved tray/settings restore behavior so tray-opened overlay windows can
  return to focus without requiring WoW to be the foreground window.
- Improved Settings accessibility and tooltips for support, update, and close
  controls.
- Hardened release preparation and publishing gates with explicit visual smoke
  mode, existing-release refusal, tag ancestry checks, portable ZIP validation,
  paired tag-push guidance, and paired asset checks.

### Fixed

- Fixed addon-side GitHub checks using the companion wrapper so they pass the
  explicit smoke visual-fixture mode instead of accidentally running strict
  overlay baseline comparisons after intentional UI changes.
- Fixed updater handoff edge cases so unsigned or incomplete update paths stay
  visible as manual installs instead of silently losing the pending update.
- Fixed WoW lifecycle shutdown handling so the companion does not quit until the
  startup watcher has been re-armed successfully.
- Fixed preserved applicant and Warcraft Logs state being reused across LFG
  region/default-realm identity changes.
- Fixed placeholder roster identities being accepted from snapshots, preventing
  duplicate `UNKNOWN` rows from poisoning Party state.
- Hardened local RaiderIO fallback handling so temporary lookup/cache failures
  preserve existing character evidence when the applicant identity is unchanged.
- Fixed settings close/quit paths so failed config writes block shutdown instead
  of discarding user changes, and made cache reset failures report cleanly.
- Fixed malformed or incomplete Warcraft Logs raid alias responses being treated
  as valid empty raid evidence.

## 0.7.1 - 26-May-2026

Reliability, updater, and startup-polish release paired with ApplicantScout
addon `0.4.2`. This release keeps the current QR wire format while making
bursty applicant loads, duplicate Warcraft Logs lookups, update handoffs,
screenshot scanning, and release-train validation more predictable.

### Improved

- Reduced startup and applicant-burst stutter by deferring character-cache
  writes and reusing decoded RaiderIO lookup payloads.
- Coalesced duplicate Warcraft Logs post-fetch work so party/applicant rows that
  share a character receive cached or completed results consistently.
- Preserved full grouped-applicant visibility while avoiding duplicate group
  marker rebuild work.
- Hardened local RaiderIO recovery paths so invalid or partially written cache
  files are handled cleanly instead of blocking startup.
- Refreshed setup, trust, updater, and Warcraft Logs OAuth copy for the current
  addon/companion install flow.

### Fixed

- Fixed stalled self-update handoffs so the installed companion can recover when
  an installer launch, process handoff, or relaunch marker does not complete as
  expected.
- Fixed stale screenshot watcher snapshots being processed after startup, which
  could replay old QR payloads before the current WoW session produced fresh
  screenshots.
- Fixed lazy raid-detail Warcraft Logs failures showing weak feedback or getting
  stuck too long; transient failures now show clearer row state and retry after a
  cooldown.
- Hardened private config/cache writes on Windows by applying stricter ACL
  handling to sensitive local files.
- Fixed stale Warcraft Logs fetch waiters that could leave later duplicate
  requests waiting on work that had already failed or completed.
- Hardened paired release gates so companion releases validate the required
  addon version, release assets, and release notes before publishing.
- Fixed release-check coverage around deterministic raid-detail retry expiry.

## 0.7.0 - 24-May-2026

Raid-fit and Party-focus release paired with ApplicantScout addon `0.4.1`.
This release makes raid applicants read like raid applicants: the main fit signal
moves into the relevant Normal/Heroic/Mythic column, while M+ remains supporting
evidence instead of looking like the primary recommendation.

### Added

- Added raid-target fit cells for active raid listings. Heroic listings now use
  the `H` column, Mythic listings use `M`, and Normal listings use `N`.
- Added estimated raid fit in the target raid column when the exact raid
  difficulty is disabled but other raid evidence is available.
- Added raid detail rows in the hover/pin panel, including per-boss Warcraft
  Logs parses and local RaiderIO raid kill progress.
- Added Raid/M+ detail tabs so raid applicants can still expose their M+
  support evidence without replacing the raid-first view.
- Added local RaiderIO raid-progress enrichment and current-score fallback for
  applicants and current party/raid members.

### Improved

- Raid listings now force the target raid column visible when needed, so
  disabled metric settings do not hide the column that explains the active raid.
- Raid fit columns now auto-size to their rendered recommendation text instead
  of truncating `FIT`, `OK`, `RISK`, or `SUP` cells.
- The info panel now previews the first visible applicant or party member by
  default instead of showing an empty hover placeholder while rows are present.
- Empty applicant and party views now keep the full info-panel height, avoiding
  window jumps while rows disappear or reload.
- Party view now keeps the last raid listing difficulty in memory after the LFG
  listing closes, so Heroic/Mythic raid fit does not collapse to unknown context
  while the formed group remains visible.
- M+ cells in raid context now render as neutral support text instead of using a
  saturated fit-style background.
- Party view now respects a manual click on the already-selected Party tab, so a
  new applicant or refresh does not pull you back to Applicants while you are
  reviewing the group.
- Raid contexts now hide the manual M+ target-key control, avoiding a
  meaningless key selector while reviewing Normal/Heroic/Mythic applicants.
- Transient zero spec/item-level snapshots now preserve the last known identity
  data instead of wiping usable WCL state.
- Raid boss detail fetches now ignore stale character, difficulty, or metric
  completions and retry transient WCL failures without overwriting current
  M+/raid evidence.
- Overlay visual baselines and raid/M+ panel layout coverage were refreshed for
  the new raid detail surface.

### Fixed

- Fixed raid target cells showing fit-like output while WCL data was still
  loading.
- Fixed grouped raid applicants showing a premature package fit before every
  group member had finished loading.
- Fixed raid listings where a green M+ support row could be mistaken for the
  raid recommendation.

## 0.6.0 - 23-May-2026

Leader-key and party-context release paired with ApplicantScout addon `0.4.0`.
This release keeps the overlay focused on the active search while adding
automatic Mythic+ target-key calibration from the current group leader.

### Added

- Added APS1 v7 payload decoding, including the optional leader-keystone block
  emitted by the addon.
- Added automatic Party target-key calibration from the current leader's key.
  Manual Party key overrides still win, and raid contexts ignore leader-key
  calibration.
- Added Party context from leader-key data when you are in a group but the
  original listing is no longer visible.

### Improved

- The overlay now stays on Applicants while an active listing/search is open,
  even if the applicant list temporarily drops to zero.
- Party roster refreshes are more reliable when group composition changes; the
  paired addon waits briefly for inspect/spec data and then sends a fallback
  snapshot instead of forgetting the update.
- Cache reset and WCL cache recovery are more responsive around locked files,
  stale state, and partial cache data.
- WCL character-not-found cache entries are scoped by character identity with a
  short TTL, so a missing character result no longer poisons later spec, role,
  or metric-scope lookups indefinitely.
- Malformed Warcraft Logs Mythic+ payloads now fail with explicit malformed-data
  errors instead of being treated like valid empty evidence.
- Mythic+ evidence display is more explicit for sparse or low-evidence rows;
  all-single-run rows are marked as `N=1` instead of presenting best as a
  stable median-like signal.
- RaiderIO local database loading retries after missing or malformed DB files
  appear or become valid, instead of caching the failure for the whole session.
- Cache reset also invalidates WCL OAuth token state, and OAuth invalidation is
  protected against parallel refresh races.
- Update checks now preserve an already pending installable update across
  transient GitHub/network failures while still clearing stale pending state for
  confirmed no-release or incomplete-asset responses.
- Screenshots path validation now rejects nested `_retail_` folders such as
  addon subdirectories without creating the bad path.
- Setup, updater, seasonal activity mapping, overlay visual fixtures, overlay
  tab behavior, Lua payload golden coverage, and paired release gates all have
  stronger regression coverage.

### Fixed

- Fixed Party key context staying stale when the companion receives a newer
  leader key from the addon.
- Fixed active-search tab fallback cases that could make the user look at Party
  view while they were still scouting applicants.
- Fixed several release/setup hardening edges around paired addon metadata,
  local cache handling, and update validation.

## 0.5.5 - 22-May-2026

Release and log-rollover hardening patch paired with the latest addon roster
transport fix.

### Fixed

- Fixed startup/log rollover recovery when the previous companion log file is
  still locked by Windows or another process.
- Fixed companion release metadata checks so paired addon requirements can
  accept a newer already-published addon release.
- Hardened paired release validation around addon metadata before publishing
  companion installer assets.

## 0.5.4 - 21-May-2026

Lifecycle and fetch-scope hardening patch for live applicant scouting.
This release focuses on cleaner startup/shutdown behavior, safer update/cache
I/O, and avoiding unnecessary Warcraft Logs work when an applicant snapshot
temporarily lacks spec context.

### Improved

- Launcher hover and click handling is more responsive during fast interactions
  and overlay refreshes.
- Mythic+ fit scoring now uses the same representative per-dungeon WCL rows that
  the details panel shows, so hidden older/worse brackets no longer overrule the
  visible evidence for a dungeon.
- Broad Mythic+ listings now treat strong near-target RaiderIO completion
  history as real evidence even when sparse WCL logs are weak, keeping risky
  applicants in a reviewable `Fit` range instead of collapsing to a misleading
  zero-like score.
- Update downloads now stream to disk and private cache/config writes are more
  defensive against partial writes and file-permission edge cases.
- Developer watcher startup and detection are more explicit, making packaged
  and local development launches easier to distinguish.

### Fixed

- Fixed WoW lifecycle re-arm warnings caused by the watcher detector matching
  the PowerShell probe process instead of a real companion watcher.
- Fixed unknown-spec applicants temporarily queueing Mythic+ Warcraft Logs
  fetches with `spec=0`; M+ evidence now waits until the addon supplies a real
  spec, while raid-only scopes remain available.
- Fixed stale WCL completions from an older applicant/spec snapshot overwriting
  the current ready/no-data state.
- Fixed the debug cache-TTL environment override persisting into the saved
  settings file.
- The paired addon now prioritizes empty applicant-list clears after applicants
  were previously shown, so the overlay does not keep a stale applicant visible
  while the in-game list is already empty.

## 0.5.1 - 20-May-2026

Overlay reliability and release hardening patch for live applicant scouting.
This release focuses on keeping the collapsed launcher, Applicants/Party tabs,
and update/install lifecycle predictable during real WoW foreground changes.

### Improved

- Settings now includes an in-app changelog viewer and an explicit Quit action
  in the secondary actions menu, making release notes and full shutdown easier
  to find.
- The cache reset action copy is clearer about what will be deleted before the
  user confirms it.
- The collapsed launcher is now much more stable during long drags, fast mouse
  movement, WoW foreground changes, and background overlay refreshes.
- The launcher can now reach the physical screen edge and restores saved edge
  positions without being pulled back to the Windows work area.
- Overlay hover/details refreshes are batched more carefully, reducing visible
  table and top-panel jitter while moving between applicant rows.
- New Mythic+ listings created after a roster-only Party view now return focus
  to `Applicants`, while manually selected Party views stay intact for group
  review.
- Release workflows now pin more build dependencies, and branch checks cover
  more companion/addon contract, release metadata, and parser surfaces before
  packaging.

### Fixed

- Fixed the Party roster staying hidden or losing focus after the last applicant
  leaves the list while the current group still needs review.
- Fixed the collapsed launcher sometimes appearing above non-game windows after
  companion restart while WoW was running in the background.
- Fixed launcher clicks hiding the small icon and then restoring it instead of
  opening the full overlay.
- Fixed launcher drag stalls caused by synchronous WoW lifecycle checks running
  on the GUI event loop.
- Fixed launcher position resets, disappearing launcher states, and stale
  foreground polling during drag/release edge cases.
- Fixed the overlay staying on `Party` after creating a new key when the next
  thing the host needs to see is incoming applicants.
- Fixed stopped screenshot watcher snapshots and stale watcher callbacks that
  could otherwise update the overlay after a watcher replacement.
- Fixed settings save/apply and update-install handoff races that could leave
  stale config, lost pending saves, or unclear blocked-quit behavior.
- Fixed overlay geometry and launcher-position clamps around monitor/work-area
  changes so saved positions recover safely.
- Fixed hidden role-filter state and malformed applicant/roster snapshot inputs
  that could otherwise leave stale rows, stale focus, or unclear rejected data.
- Hardened config, updater, screenshot, Warcraft Logs, cache, and malformed
  snapshot boundaries that could leave stale UI state or unclear runtime
  errors.

## 0.5.0 - 18-May-2026

Mythic+ ranking calibration release for making applicant order, group packages,
and hover explanations match the evidence more closely.

### Improved

- Reworked Mythic+ fit scoring around a clearer evidence ladder: RaiderIO
  completion readiness carries key experience, Warcraft Logs quality carries
  performance, and missing logs stay a low-confidence unknown rather than a
  hidden failure.
- Warcraft Logs Mythic+ quality now blends best and median percentile, so one
  isolated parse spike no longer outranks steadier nearby-key performance.
- Gray Warcraft Logs evidence now counts only as weak completion experience;
  clean logs, RaiderIO timed keys, and broad near-target evidence keep their
  intended order across `+10`, `+16`, and `+20` style listings.
- Group applications now rank with a softer weak-link package score and
  smoother carry credit, avoiding cases where improving a strong group member
  could lower the package score.
- Unknown-key group sorting now uses the weakest visible member as the headline
  M+ signal, so one very strong player no longer hides a risky grouped friend.
- The overlay table now labels known Mythic+ cells as `Fit <score> +<key>`, and
  hover details show compact confidence, coverage, Warcraft Logs/RaiderIO
  source, and group high/average/low context.
- Hover details now clamp against the top of the screen when they expand above
  the table, keeping the frameless title controls reachable near the display
  edge.
- Release checks now run the paired addon contract tests from the companion
  wrapper, making companion releases catch addon transport regressions before
  packaging.
- Quit requests from the tray, Settings, WoW lifecycle watcher, or control
  socket now respect an in-progress update and surface a clear blocked-quit
  message instead of interrupting installer handoff.

### Fixed

- Fixed Party manual target keys carrying across newly detected real listings
  or raid context while keeping M+ key-step overrides clickable.
- Fixed first-snapshot local RaiderIO dungeon rows sometimes staying empty until
  a later QR snapshot after the companion preloaded the RaiderIO addon DB.
- Fixed partial RaiderIO dungeon rows double-counting summary best-key evidence
  and inflating applicant fit above equivalent explicit dungeon evidence.
- Fixed repeated Warcraft Logs brackets for the same dungeon inflating breadth
  as if they were separate dungeon coverage.
- Fixed high gray Warcraft Logs keys showing their raw overqualified key in the
  visible `+key` headline even though scoring had already downgraded that
  evidence.
- Fixed loading or pending scorecard rows sorting above ready rows while still
  displaying as `...`.
- Fixed RaiderIO-only and Warcraft Logs-error hover states so the panel explains
  when fit is based on RaiderIO fallback evidence.
- Fixed malformed ApplicantScout snapshots with duplicate applicant or roster
  identities being accepted as valid overlay state.
- Fixed Warcraft Logs GraphQL "not found" responses showing as generic API
  errors instead of normal missing-character state.
- Fixed malformed local RaiderIO profile records so one bad record no longer
  breaks local dungeon-row enrichment for the rest of the overlay.

## 0.4.0 - 18-May-2026

Party roster overlay release for reviewing the current group or raid alongside
normal Mythic+ applicants.

### Added

- Added `Applicants` / `Party` tabs in the overlay so the same window can switch
  between incoming applicants and the current party or raid roster.
- Added full party/raid roster display from addon snapshots, including
  companion-side Warcraft Logs and RaiderIO context for current group members.
- Added a manual Mythic+ key control beside the source tabs for cases where the
  addon cannot read the hosted key from the current listing or group context.
- Added a draggable launcher: hiding the overlay now collapses it to a small
  always-available in-game icon, and the launcher keeps its position across
  companion restarts.

### Improved

- Party fit scoring now refreshes immediately when the manual key changes and
  can combine partial RaiderIO and Warcraft Logs key evidence more accurately.
- The overlay can be resized much smaller while keeping the table usable.
- Hover details now expand upward above the roster instead of pushing the player
  list downward, so the roster scroll position stays stable while scouting.
- The target-key control now uses visible, separate up/down buttons instead of
  relying on hard-to-see native spinbox arrows.
- The overlay now limits its visible window/launcher behavior to the WoW
  foreground context instead of sitting above unrelated desktop apps.

### Fixed

- Fixed party-only snapshots not showing the overlay when the player was in a
  group but had no active applicant listing.
- Fixed stale party roster state and row mapping issues when switching between
  Applicants and Party views.
- Fixed the Party title and scoring context losing the active listing key.
- Fixed target-key increase clicks being swallowed by the spinbox hitbox.
- Fixed background visibility edge cases around the collapsed launcher and WoW
  foreground detection.

## 0.3.2 - 17-May-2026

Screenshot decode startup/performance release for faster first overlay display
during live applicant waves.

### Improved

- QR decoding now scans the normal top-left transport region first and only
  falls back to a full-screen scan when needed, reducing decode work on large
  1440p/4K screenshots.
- Screenshot processing now logs slow stable-file wait and decode stages, making
  it clear whether future startup delays come from WoW writing the JPG or from
  the QR decoder itself.

## 0.3.1 - 17-May-2026

Warcraft Logs resilience hotfix for busy applicant waves when the WCL API is
slow, timing out, or returning transient server errors.

### Fixed

- Fixed repeated Warcraft Logs network timeouts causing the overlay to spend
  minutes draining the applicant queue one 15-second timeout at a time.
- Fixed retry behavior so the first WCL network failure starts a short global
  retry pause and queued applicants fail fast into the normal retry path instead
  of hammering the API.
- Moved cached WCL lookups back onto the worker path so opening/updating the
  overlay stays responsive even with a large local character cache.

## 0.3.0 - 17-May-2026

RaiderIO completion-aware Mythic+ scoring, local RaiderIO per-dungeon evidence
next to Warcraft Logs rows, plus screenshot startup, settings launch, WCL
configuration, faster cached WCL display, and release-readiness hardening for
live applicant scouting.

### Improved

- Mythic+ fit scoring now uses ApplicantScout addon RaiderIO completion
  summaries as experience evidence, so players with near-target keys completed
  are no longer punished as heavily when Warcraft Logs has no current data.
- Mythic+ applicant ranking now uses a combined scorecard: RaiderIO per-dungeon
  keys define completion readiness, Warcraft Logs defines performance quality,
  missing logs stay unknown instead of bad, and bad relevant logs are worse than
  no logs.
- Mythic+ fit cells now show the numeric score and key only, coloured with the
  Warcraft Logs palette, instead of adding extra `TOP` / `FIT` / `OK` / `RISK`
  wording on top of the colour.
- Applicant hover details now show the highest timed RaiderIO key per dungeon
  next to the Warcraft Logs key/percentile row by reading the installed
  RaiderIO addon database locally, making stale or missing log coverage easier
  to judge without bloating the QR payload.
- Applicant hover details now separate the Warcraft Logs key and percentile
  into distinct columns, making side-by-side RaiderIO/WCL evidence easier to
  scan during live invites.
- Cached Warcraft Logs results now apply before new API work is queued, so
  already-known applicants can become ready immediately instead of waiting
  behind slower network fetches.
- Applicant add/update bursts and Warcraft Logs completion bursts now coalesce
  overlay table refreshes, reducing UI churn during fast applicant waves.
- The WCL footer now shows active queued/running fetches while quota data is
  still pending instead of implying no fetch has happened yet.
- RaiderIO dungeon rows remain visible when Warcraft Logs has no logs for the
  applicant, so the card can still show real timed-key experience.
- RaiderIO local database loading runs in the background; the overlay stays
  responsive and fills dungeon rows on later snapshots once the cache is ready.
- The RaiderIO completion signal can lift missing or low-key WCL evidence, but
  bad relevant same-level logs still cap the score to avoid overrating risky
  applicants.
- M+ rows with no current Warcraft Logs report can now still rank and display
  from RaiderIO timed-key evidence instead of being forced into the `not found`
  bucket.
- Manual companion launches now bring the Settings window forward instead of
  silently staying in the tray/background flow.
- Re-launching the companion while it is already running now asks the existing
  instance to show Settings, which makes recovery from duplicate clicks clearer.
- Raid scoring now ignores listings with unknown raid difficulty instead of
  ranking applicants from an ambiguous context.
- Release checks now validate paired addon metadata, release-note asset names,
  release constraints, and malformed release inputs before publishing.

### Fixed

- Fixed startup backlog scanning so a fresh screenshot that is still being
  written is not decoded or deleted before the watchdog path can wait for the
  completed file.
- Fixed invalid Warcraft Logs region settings being accepted from saved config,
  environment overrides, or manual WCL fetch tooling.
- Fixed terminal Warcraft Logs states masking RaiderIO-backed M+ fit scores in
  the table and applicant sort order.
- Fixed localized Mythic+ listing names losing same-dungeon fit and target-row
  priority by falling back to the addon-emitted LFG activity ID.
- Fixed RaiderIO per-dungeon keys being shown in the hover panel but ignored by
  the M+ fit formula when the compact same-dungeon summary was missing.
- Fixed RaiderIO per-dungeon rows lowering the displayed same-dungeon key when
  the compact RaiderIO summary already had stronger same-dungeon evidence.
- Fixed lower-key Warcraft Logs evidence making an overqualified applicant's
  M+ fit cell display the lower WCL key instead of the stronger RaiderIO
  timed-key evidence.
- Fixed explicit hyphenated realm names such as `Король-лич` being split at
  the wrong dash for local RaiderIO database enrichment, which could leave RIO
  dungeon rows blank for those realms.
- Fixed WoW-normalized Russian realm names such as `Ревущийфьорд` and
  `Корольлич` falling through to invalid Warcraft Logs Cyrillic slugs or
  missing the local RaiderIO realm row.
- Fixed localized RaiderIO dungeon names splitting target-dungeon RIO and WCL
  evidence into separate hover-panel rows.
- Fixed RIO-backed fit badges being hidden in the hover panel when Warcraft Logs
  has no logs for the applicant.
- Fixed hover-panel dungeon rows showing empty placeholder RIO/WCL badges when
  only one evidence source exists for that dungeon.
- Fixed the prepared QR payload growing huge when per-dungeon RaiderIO strings
  were packed into every screenshot. The paired addon now sends only compact
  live state and the companion enriches static RIO dungeon rows locally.
- Fixed one-level-under RaiderIO completion overriding mixed lower-key WCL logs
  into a `TOP` score for the hosted key.
- Fixed RaiderIO completion floors crossing the `TOP` threshold when the
  visible fit evidence is still below the hosted key level.
- Fixed hosted-dungeon `target-1` RaiderIO evidence tying target-level evidence
  in M+ ranking, which could put a broader but less relevant applicant above a
  cleaner fit for the listed key.
- Fixed malformed decoded QR payloads with trailing bytes after the CRC being
  accepted as valid snapshots.
- Fixed several screenshot, updater, WCL, and cache data-boundary edge cases
  that could otherwise leave stale UI state or unclear runtime errors.

### Compatibility

- Requires the ApplicantScout WoW addon `0.2.0`.
- Supports ApplicantScout wire payloads through v5, keeping RaiderIO dungeon
  rows as companion-side local enrichment instead of QR transport data.
## 0.2.4 - 16-May-2026

Live Mythic+ context and Warcraft Logs retry hardening for applicant sorting.

### Improved

- Mythic+ applicant sorting now keeps using visible M+ log evidence when the
  game exposes the hosted listing as generic `Mythic+` instead of a concrete
  dungeon/key context.
- Generic Mythic+ fallback sorting now prioritizes the highest completed key
  level before parse percentile, so a small low-key spike no longer beats
  stronger high-key evidence.
- Temporary Warcraft Logs server errors now pause API calls briefly instead of
  hammering WCL and leaving applicants stuck.
- Warcraft Logs network timeouts are retryable from the overlay retry loop.

### Fixed

- Fixed hosted Mythic+ listings sometimes arriving at the companion as `+0`,
  which could make scoring and sorting fall back to the wrong signal.
- Fixed WCL HTTP 5xx responses and read timeouts sometimes leaving applicants
  with permanent `?` rows until the listing refreshed.

### Compatibility

- Requires the ApplicantScout WoW addon `0.1.6`.
- Supports ApplicantScout wire payloads through v4.
## 0.2.3 - 15-May-2026

Screenshot transport and update-flow hardening for live applicant sessions.

### Improved

- Marker-bearing screenshot decode failures now surface in the overlay footer
  as `shot failed`, with the screenshot path and parse/CRC reason in the
  tooltip.
- Settings and tray update actions now share an update-in-progress state, so
  repeated clicks cannot start duplicate installer/download workers.

### Fixed

- Fixed corrupt ApplicantScout QR screenshots being deleted after a parse
  failure without any visible companion feedback.
- Fixed stale screenshot watcher signals after changing the Screenshots folder;
  old-path snapshots and clears are ignored once a replacement watcher is
  active.
- Fixed no-system-tray sessions so the companion does not disable
  last-window-close quitting when there is no tray control surface.
- Fixed pending overlay geometry saves being lost on tray/control quit paths
  immediately after moving or resizing the window.

### Compatibility

- Requires the ApplicantScout WoW addon `0.1.5`.
- Supports ApplicantScout wire payloads through v4.
## 0.2.2 - 15-May-2026

Mythic+ fit scoring is now more honest about weak logs, sparse evidence, and
low-key farm parses, with a smoother in-app update prompt.

### Changed

- Reworked Mythic+ fit scoring to prioritize relevant Warcraft Logs bracket
  performance instead of letting key level, broad coverage, or RaiderIO carry
  weak logs into a good-looking score.
- Key level, same-dungeon evidence, profile consistency, and RaiderIO still
  contribute, but RaiderIO is now only a small nudge when WCL evidence is
  already decent or a capped fallback when WCL data is missing.
- Sparse WCL coverage is now treated as weaker evidence instead of a score
  bonus, and poor extra dungeon logs no longer reduce the sparse-evidence
  penalty.
- Low-key farm parses are capped so they cannot distort fit for much higher
  hosted keys; very high-key evidence still helps but low parses at high keys
  are bounded.
- Fit labels now line up with the visible WCL-style score bands: `RISK` below
  50, `OK` from 50, `FIT` from 70, and `TOP` from 85.

### Improved

- The update install action now uses a clearer title-bar download icon.
- When the companion starts with WoW and finds an installable update, Settings
  can open with a direct update prompt instead of staying silently hidden.
- Self-updates now pass update context into the installer so an update launched
  from the open companion can close the old process and relaunch into the
  visible Settings flow.

### Fixed

- Fixed all-grey or mostly-grey Mythic+ profiles appearing as blue or overly
  positive fit scores.
- Fixed high current or main RaiderIO from rescuing weak WCL evidence into an
  inflated Mythic+ fit.
- Fixed mixed-bracket cases where old low-key logs could beat relevant hosted
  key evidence.
- Fixed the old visual contradiction where a blue-range numeric score could
  still be labelled `RISK`.

### Compatibility

- Requires the ApplicantScout WoW addon `0.1.4`.
- Supports ApplicantScout wire payloads through v4.
## 0.2.1 - 15-May-2026

Small companion polish release for supportability.

### Improved

- Settings and first-run windows now show the running ApplicantScout Companion
  version in the title bar, so screenshots and support reports include the
  exact installed version.

### Compatibility

- Requires the ApplicantScout WoW addon `0.1.3`.
- Supports ApplicantScout wire payloads through v4.
## 0.2.0 - 15-May-2026

Overlay polish, safer updates, and clearer release compatibility for
ApplicantScout addon `0.1.3`.

### Added

- Added a small Ko-fi support heart in Settings.
- Added a compact blue update install icon that appears only when an installable
  companion release is available.

### Improved

- First-run Warcraft Logs data scope now defaults to Mythic+ only.
- Settings actions are cleaner: secondary actions moved into the footer/menu,
  the window close button hides to tray, and full quit lives in the tray menu.
- Update and support controls now use compact color-icon styling instead of
  large footer buttons.
- Mythic+ percentile colors now match Warcraft Logs buckets.
- Group applicant rows now separate package score from individual member fit so
  group and member performance are not visually mixed.
- Group Mythic+ cells use a compact centered package lane.

### Fixed

- Fixed the updater repository target so checks query the public companion repo.
- Fixed update availability so Settings shows the install icon only when the
  GitHub Release includes a complete installer plus checksum pair.
- Fixed updater error handling so installer/download failures remain visible.
- Hardened update install boundaries to avoid duplicate or unsafe installer runs.
- Hardened WCL runtime cache, quota handling, and stale worker lifecycle edges.
- Hardened group scoring and update edge cases.
- Fixed Test WCL status so a successful credential check stays visible as
  `WCL credentials are valid.` instead of being overwritten by `Saved.`

### Compatibility

- Requires the ApplicantScout WoW addon `0.1.3`.
- Supports ApplicantScout wire payloads through v4.
## 0.1.0 - 10-May-2026

Initial Windows companion build for ApplicantScout addon `0.1.0`.

### Added

- QR screenshot watcher for ApplicantScout `APS1` payloads through wire v4.
- Warcraft Logs raid and Mythic+ percentile overlay.
- RaiderIO `current [main]` display support when the WoW addon includes main
  score data.
- Settings dialog for WCL credentials, screenshots folder, data scope, logs,
  cache cleanup, and update checks.
- Windows portable ZIP and Inno Setup installer artifacts.
- In-app installer updates with matching `.exe.sha256` checksum verification.
- Devourer Demon Hunter spec display and WCL Mythic+ filtering.
- Local startup helper guidance for fresh source checkouts.
- Optional Start and stop with WoW lifecycle integration.

### Improved

- Settings and startup now reject configured Screenshots folders that do not
  look like the active WoW `_retail_\Screenshots` path.
- Settings now save automatically, can be hidden to the system tray, and have
  an explicit Quit ApplicantScout action for fully closing the companion.
- Normal launches now avoid starting a second companion watcher when another
  instance is already running.
- Enabling Start and stop with WoW now starts the watcher immediately for the
  current Windows session, not only after the next sign-in.
- Installer shutdown handling now targets the installed per-user companion
  process instead of every process named `ApplicantScout.exe`.

### Compatibility

- Requires the ApplicantScout WoW addon `0.1.0`.
- Public companion releases are published from
  `Antrakt92/ApplicantScout-Companion`.
- Windows installer builds install under
  `%LOCALAPPDATA%\Programs\ApplicantScout Companion`; unsigned builds may still
  trigger Windows trust prompts until a code-signing path is chosen.
