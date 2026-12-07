# POS PPK Processor

Post-processes Applanix POS LV real-time data (PCS logs `LV_1_*.000, .001 ...`) against
NOAA CORS base stations and writes a WGS84 trajectory, an RMS report, a map, and
post-processed copies of ARAN real-time CSV GPS logs. Built for extrinsic camera
calibrations where the truck collected with OmniSTAR VBS real-time corrections.

## What it does

1. **Reads the POS files** (Group 1 navigation, Group 2 RMS, Group 3 GNSS status,
   Group 99 versions, Message 20 lever arms, Group 10001 raw GNSS).
2. **Pulls out the raw GNSS stream** (Trimble BD960 RT27) and converts it to RINEX with
   **Trimble Convert to RINEX**.
3. **Downloads the nearest NOAA CORS station** (daily RINEX + broadcast orbits) from the
   NOAA open-data bucket, with the station's ITRF2020 position moved to the survey date.
4. **Runs carrier-phase PPK** with **RTKLIB rnx2rtkp** (forward + backward).
5. **Blends** the PPK antenna fixes with the real-time trajectory: the real-time position
   error is modelled as a slow drift and removed with a Kalman filter + backward smoother.
   The IMU motion already inside the real-time solution carries the trajectory between
   fixes. **Attitude is not re-processed** (raw IMU data is export-controlled and can't be
   decoded without POSPac).
6. **Writes** `<session>_PPK_trajectory_WGS84.csv`, `PPK_Report.html`, and for each CSV log
   `<name>_PPK.csv` (same columns; only Latitude, Longitude, Elevation replaced).
7. **Records on the truck:** a simple **Record** tab (status light, folder, one Start/Stop button,
   live map) logs the PCS Ethernet logging port to `.000` files on this PC.

The app has four tabs and opens on **Record**:

| Tab | For | What it does |
|---|---|---|
| **Record** | Field users | Status light, Save to folder, START / STOP RECORDING, live map |
| **Process** | Office | POS files, CSV logs, Run, then Map / Report / Log |
| **Diagnostics** | Troubleshooting | POS health rows, logging-port groups and warnings, message log (read-only) |
| **Settings** | Setup | Recording (PCS IP, port, session name) and Processing options |

While recording, **Process** and **Settings** are locked; while processing, **Record** and
**Settings** are locked. **Diagnostics** is always open.

## Setup (once per PC)

**Normal PCs: run `POSProcessing_Setup_<version>.exe`** (admin). It installs the app to
`C:\Program Files\Fugro Roadware\ACSApps\POSProcessing\` (with RTKLIB), makes
`C:\ProgramData\Fugro Roadware\POSProcessing\` for settings, the NOAA base-data cache and map
tiles (shared by all users), and installs the two Trimble tools if they are missing. No
Python needed. The Setup contains Trimble software: share it inside Fugro only, never on
GitHub. Build it with `powershell -ExecutionPolicy Bypass -File packaging\build.ps1` (needs the
committed code, Inno Setup 6 and the files in `installers\`).

The installed `POSProcessing.exe` also takes `--surveyor --out <drive>` (see
`docs/Comunication4OtherApps.md`) and `--cli --pcs ... --out ...` (processing without the window).

**Development PC (run from source):**

1. Python 3.12 from python.org (with the `py` launcher), **or** uv - if `py -3.12` is missing,
   `launch.bat` uses uv to install Python into `.uv\python` inside the app folder.
2. From `installers\` (kept on the PC/share, not in git), install in this order:
   1. `TrimbleCFGUpdate.exe` - Trimble Office Configuration Utility. **Required**: without it
      Convert to RINEX crashes at start-up ("type initializer ... threw an exception").
   2. `convertToRinex_v4_0_1_10_sign.msi` - Trimble Convert to RINEX. Installs to
      `C:\Program Files (x86)\Trimble\ConvertToRinex\convertToRinex.exe` (the default in Settings).
3. RTKLIB-EX 2.5.1 (github.com/rtklibexplorer/RTKLIB): unzip and put `rnx2rtkp.exe` in
   `tools\rtklib\` (or set its path in Settings).
4. Double-click `launch.bat` (first run builds `.venv` and installs packages).

## Use

**Recording (Record tab)**

1. Wait for the light to go green (**POS ready**).
2. Check **Save to** (e.g. `F:\`). The line below shows the folder the recording will make and the
   free space in hours.
3. Press **START RECORDING**. Press **STOP RECORDING** when done (it asks to confirm).
4. Optional: **Send this recording to the Process tab**.

**Processing (Process tab)**

1. **Add files / Add folder** for the POS files (a folder is searched with subfolders).
2. Optional: add CSV GPS logs (`FL 1.csv`, `ReviewData_*.csv` ...). Files already ending in the
   output suffix are skipped by *Add folder*.
3. Pick an output folder and trajectory rate, press **Run**.
4. Check the **Report**, **Map** and **Log** sub-tabs. Orange items in the report need a look.

Started by another app (Surveyor): `pythonw.exe app.py --surveyor --out F:\` - records at once and
is controlled over stdin/stdout. See `docs/Comunication4OtherApps.md`.

Command line (same steps, no GUI):
`.venv\Scripts\python.exe -m posproc.cli --pcs "<POS folder>" --csv "<CSV folder>" --out "<output>" --rate 10`

## Outputs

| File | Contents |
|---|---|
| `PPK_Report.html` | Before/after accuracy, PPK fix rate, base used, correction plots, CSV match table |
| `<session>\<session>_PPK_trajectory_WGS84.csv` | GPS week/seconds, lat, lon, ellipsoid height, roll/pitch/heading (real-time), sigma N/E/D, correction N/E/Up, PPK-covered flag |
| `csv\<name>_PPK.csv` | Copy of each CSV log with only Latitude, Longitude, Elevation (feet) replaced |
| `<session>\rinex\`, `<session>_<BASE>.pos`, `rtklib.conf`, `.rt27` | Working files (rover RINEX, RTKLIB result, settings, raw GNSS) |

Downloaded CORS data and map tiles are cached once in `cache\`.

## Record and Diagnostics tabs

**Status light (Record tab).** One light from the display data and the logger:

| Light | Shown when |
|---|---|
| Green **POS ready** | Full navigation, GNSS with 5+ satellites, position RMS under 1 m |
| Orange **Wait - POS is aligning** / **Few satellites** / **Position accuracy low** | Not yet in Full navigation, under 5 satellites, or RMS 1 m or more |
| Orange **Recording, but data is missing** / **but no data** | Logging port lacks group 1, 2, 3 or 10001, or nothing received for 5 s |
| Red **No data from the POS** / **Not recording** | No display data, or the logging port cannot be reached |
| Grey **Looking for the POS...** | First 10 s after start, before any data |

The light's 1 m limit is looser than the 0.5 m Diagnostics row on purpose (OmniSTAR G2 sits
near 0.5 m, so the big light would flicker). Free space is shown in hours at ~130 MB/hour.

**POS health (UDP 5600 display port, Diagnostics tab).** Starts listening when the app opens. Shows the same
~1 Hz data POSView shows: navigation/alignment status, GNSS mode and satellites, position RMS
(N/E/D), attitude RMS (roll/pitch/heading) and position, with green/orange/red dots
(position RMS green <= 0.5 m, orange <= 1 m; heading RMS green <= 0.1 deg, orange <= 0.5 deg).
The display port is a broadcast, so it runs alongside POSView and any logging.

**Live map (Record tab).** The truck's position and trail (last hour) from the display data, coloured by
position-RMS health, with a heading tick. *Follow truck* keeps it centred; *Clear trail* resets it.

**Recording (TCP 5603 Ethernet logging port).** Each START makes a new folder
`<Save to>\<session name>_YYYYMMDD_HHMMSS\` (default name `SurveyorPOS`) and writes
`LV_1_YYYYMMDDHHMM.000, .001 ...` (8 MB parts) into it - the same format as PCS USB logging. It
only listens on the logging port.

**POS in Standby -> Navigate (TCP 5601 control port).** While the app is open, if the POS reports
Standby (its Message 50 echo, once a second) the app sends Message 50 "Navigate" - the only
command it sends on its own (it never puts the POS in Standby by itself). It counts as done when the POS
reports Navigate and navigation data arrives; one more try after 60 s, then a red light "Could
not start POS navigation" and another try 10 minutes later. Settings > Recording > "Put the POS
into Navigate when it is in Standby" turns it off (do that before putting the POS in Standby on
purpose in POSView). Tested on ARAN59 2026-11-29.

**Lever arms vs the ARAN database.** The app reads the POS lever arms (Message 20: IMU, GNSS, IMU
mounting angles; Message 22: DMI) and compares them with `PoslvConfiguration` in the ARAN database
on this PC's SQL Server (read-only, Windows sign-in, via `sqlcmd`). If they differ by **1 cm /
0.05 deg or more** the light is **orange** with the values that differ - a **warning only**: recording
and the switch to Navigate carry on (changed 2026-12-02; before, 0.5 mm blocked recording). The
Record tab then shows **Copy lever arms from the ARAN database to the POS**: after a Yes/No with
both sets of values it backs up the POS setup (`ProgramData\Fugro Roadware\POSProcessing\pos_setup_backups`), puts the POS in **Standby**, sends only those values, checks, saves them in the POS (Message 54 "save"),
checks again and puts it back into Navigate (it then aligns again). If a step fails the POS is
left in Standby. Copy is blocked while recording. The database is never written. If the database
cannot be read: orange light "Lever arms not checked", recording carries on. Either warning is also
written to the recording's log. Settings > Recording can turn the check off for bench tests.

**Log file.** Everything the app's log panels show (recording, POS messages, lever-arm checks and
copies, Navigate commands, Surveyor commands in and out, processing) is written with date and
time to `ProgramData\Fugro Roadware\POSProcessing\logs\POSProcessing_YYYYMMDD.log` (kept 90
days; *Open log folder* on the Diagnostics tab). While recording, the same lines also go to
`app_log.txt` in the recording folder, so the record travels with the data.

**Drive unplugged or full while recording.** The app stays connected to the POS, the light goes
red ("Not recording - cannot write to the drive") and it tries again every second. When the
drive is back (or space is freed) it carries on in the next `.0nn` file of the same recording and
logs how many MB were lost (a gap). Mark CSV rows that could not be written are counted
(`lost_rows` in the mark summary). Unit-tested; not yet tried by pulling a real drive.

**POS clock.** If the POS logs Time 1 as POS time (time since power-on) the light is orange
("POS clock is not GPS or UTC"): such data cannot be processed. UTC or GPS are both fine.

**Process waiting recordings** (Process tab button, or `POSProcessing.exe --cli --pending F:\`).
Finds every recording folder made by this app (`<name>_YYYYMMDD_HHMMSS` with `LV_*.000`) under
the chosen folder, up to 3 levels down, and processes each one that is not done yet into
`<recording>\PPK\` (report, trajectory; the image CSVs in its `marks.csv` are updated).
`PPK\ppk_status.json` records `done`, `waiting` (NOAA has not posted that day yet - tried again
next time) or `failed` (reason; not retried - delete the `PPK` folder to retry). Recordings
changed in the last 5 minutes are skipped (still recording). The command line can be run from a
Windows scheduled task each night; the app does not create one.

**Known points** (Settings > Processing > Known points CSV, optional). CSV with columns `name,
lat_deg, lon_deg, height_m` (WGS84/ITRF2020 decimal degrees, ellipsoidal height in metres). Each
processed image stop within 30 m of a point is listed in the report: post-processed POS
reference point (mean over the stop) minus the point. Projected coordinates (state plane, feet)
must be converted first.

- The PCS address is found automatically from its display broadcast (default 192.168.0.40 if
  nothing is heard yet). PCS IP, port and session name are set on the **Settings** tab.
- Logging status (Diagnostics tab) shows data rate, current file and each group's rate; it warns if group
  1, 2, 3 or 10001 is missing.
- Groups on the logging port are chosen in POSView (Logging > Ethernet Logging). Keep the same set
  the crews log to USB (1, 2, 3, 4, 5, 9, 10, 11, 99, 10001, 10006, 10009) so POSPac MMS can also
  use it (group 5 is an event group: it only shows when an event fires). The Surveyor repo's
  `tools/pos_groups.py <recording folder>` lists the groups a recording holds.
- POSView can stay open as normal. The PCS logging port accepted **two** recorders at once on
  2026-11-15 (two copies of this app, both with full 50 Hz data), so it is not limited to one
  connection; still, record with one program at a time to keep things simple.
- If the link drops, the logger reconnects by itself and keeps writing the same log. Data sent while
  disconnected may be lost (check the log), so keep PCS USB logging on as a backup.
- **Send this recording to the Process tab** (Record tab) puts the files in the POS file list; press Run.

Command line: `.venv\Scripts\python.exe -m posproc.logger --host 192.168.0.40 --out F:\ --name SurveyorPOS`
(Ctrl+C to stop).

Test without a truck: `.venv\Scripts\python.exe tools\pcs_simulator.py --files "<folder>\LV_1_*.0*" --speed 1`
then log from host `127.0.0.1` (the simulator also sends display data to UDP 5600).

## Maps and offline use

Both maps (Record tab and Process > Map) use OpenStreetMap tiles through a small
tile cache built into the app. Leaflet is bundled, so nothing else is loaded from the internet.
Each tile is downloaded once when first viewed and saved in `cache\tiles_osm\`; after that it
works offline (e.g. in a truck with no internet). Cached tiles are refreshed after 30 days when
online. The app does not bulk-download areas - the OSM tile policy forbids that - so to have a
site available offline, look at it on the map once while online.

## How CSV rows are tied to time

The CSV has no time column. Each row's latitude, longitude, height and heading are the
real-time POS values, so the app finds the POS epoch with the same values (heading matches
to 1e-8 deg). PC time is not used. Roll/pitch in the CSV are in a different frame and are
ignored. Elevation units are detected (the ARAN logs are in **feet**). A file is flagged if
its rows match more than one visit to the same spot or match worse than the tolerance.

## Results so far and limits

**ARAN59, 2026-11-14, parked 40 min (`F:\SurveyorPOS_20261114_183242`):** recorded with this app,
processed end to end (Trimble -> NOAA LS02 39 km, 30 s -> RTKLIB -> blend): **98% fixed**; PPK
scatter 1.6 / 1.0 / 4.2 cm (N/E/U std); the installed exe gives a byte-identical trajectory.
With antenna calibrations, heights rose 2.4 cm (LS02) / 2.9 cm (CORB) and the two bases agree to
0.7 / 0.3 / 3.1 cm. Not yet tested: a **driving** recording, and a check against a known point.

**Surveyor test runs, 2026-11-15** (`F:\ExtrinsicAran59_*`): 3 runs, 4 positions, every mark a
full 5 min (15,000 rows), green the whole time, mark rows 100% found in the POS file; parked
attitude spread roll/pitch ~0.02 deg, heading 0.10-0.21 deg (normal POS heading noise).
To process when NOAA posts 2026-11-15 data (normally the next morning).

**2026-11-15 POS incident:** the POS came up with its setup cleared (lever arms all 0, GPS time,
other logging groups, no Group 3) and stuck in Fine alignment; later restored. The app now warns
for zero lever arms and for "No navigation from the POS". Recordings 12:53-13:21 that day cannot
be processed (no Group 3 / zero lever arms).

**Earlier test data:** ARAN69, 2025-05-19, Richmond VA, 175 minutes.

- Nearest working NOAA CORS is **LS02, ~39 km**; NOAA thins data older than 30 days to
  30-second spacing. Even so RTKLIB got **83% fixed / 17% float**.
- Real-time OmniSTAR accuracy (POS Group 2, median): 0.23 / 0.24 / 0.29 m N/E/D.
- Checking LS02 against a second base (LOYO, 51 km): horizontal agrees to 4.4 cm median
  (95% within 10 cm); heights differ by ~10 cm. **Realistic accuracy: ~3-5 cm horizontal,
  ~5-10 cm vertical.** Not yet checked against a surveyed point.
- The report's "After" numbers are RTKLIB's own sigmas (~7 mm) and are too optimistic.
- Antenna calibrations (NGS `ngs20.atx`, downloaded once into the cache) are applied for the
  truck (Trimble Zephyr 2, `TRM57970.00`; the POSView lever arm goes to the antenna bottom) and
  the base (type from its RINEX). On 2026-11-14 data this raised heights by 2.4 cm (LS02) and
  2.9 cm (CORB); the LS02/CORB height difference went from 3.6 to 3.1 cm.
- Attitude is not re-processed (raw IMU format is export-controlled).
- Output frame is ITRF2020 at the epoch of the data, reported as WGS84 (G2296) - same at
  the centimetre level.
- The POS on ARAN69 logs **UTC** time; the app converts to GPS time using the leap seconds
  in Group 3.
- A different base (e.g. your own receiver) can be used via *Settings tab > Processing > Manual base RINEX + XYZ*.

## Tests

`run_tests.bat` (uses the ARAN69 2025-05-19 sample data). Developer: `pytest -q` with
`POSPROC_SAMPLES` set to the Surveyor sample folder; without it the sample-data tests skip.
On ARAN59 (2026-11-15): 25 passed, 7 skipped - the sample folder and any ARAN CSV log
(`*_Processed.csv` with its POS files) are not on that PC yet, so the CSV matching has not been
tested there. One test reads `F:\SurveyorPOS_20261114_183242` when present.

## For developers

See `CLAUDE.md` (layout, conventions, verified facts, to-do list) and `docs/CONTEXT.md`
(references and data notes).
