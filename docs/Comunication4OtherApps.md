# Communication for other apps (Surveyor) - POS recording control

How another program (the Surveyor extrinsic-calibration app) starts the POS PPK Processor,
makes it record the POS LV, checks it is OK before taking images, marks each image location,
and stops it. Written for the developer / agent building the Surveyor side.

Protocol version: **2** (the `hello` line says which). Version 2 adds an optional mark
`"folder"` and a summary in `mark_done` / `closed_marks`; every version 1 command and message
still works the same. Everything below was run against the real POS (ARAN, PCS at
192.168.0.40) on 2026-11-15 with a test client; the example transcripts are from those runs.

### What changed for Surveyor on 2026-11-29 (still protocol 2: no new commands)

| Change | What Surveyor sees / should do |
|---|---|
| **Window starts minimised** | Nothing to do. The crew opens it from the taskbar when needed (e.g. to copy lever arms). |
| **POS in Standby is switched to Navigate by the app** | New status field `nav_mode`; new light messages `POS in Standby`, `Starting POS navigation...`, `Could not start POS navigation`. Just wait for `ok_to_collect`. |
| **POS lever arms checked against the ARAN database (warning only)** | Status fields `lever_check`, `lever_detail`. Since 2026-12-02 a difference of 1 cm / 0.05 deg or more, or a database that cannot be read, is an **orange warning only**: recording starts and carries on, `ok_to_collect` stays true when it is the only message. Show the message to the crew. See "Lever arms" below. |
| **Log file per recording** | `app_log.txt` in the session folder: every command and reply (not heartbeats), lever-arm result and POS state at the start. Useful when something went wrong. |
| **Drive unplugged or full** | Recording does not stop: light red `Not recording - cannot write to the drive`, `warnings` says why, `ok_to_collect` false; it carries on by itself when the drive is back. Mark summaries have a new `lost_rows`. |
| **Lever-arm copy puts the POS in Standby** | While the crew copies lever arms (Record tab button), the light is orange `Changing the POS lever arms...`, then the POS realigns (`Wait - POS is aligning`, needs static then a short drive). Copy is blocked while recording. |
| **Processing finds the runs by itself** | `Process waiting recordings` (Process tab) or `POSProcessing.exe --cli --pending F:\` processes every unprocessed recording into `<session_folder>\PPK\`; `PPK\ppk_status.json` says `done` / `waiting` / `failed`. See "After post-processing" below. |

### What changed for Surveyor on 2026-12-07 / 12-08 (still protocol 2: nothing to change on the Surveyor side)

| Change | What Surveyor sees / should do |
|---|---|
| **POS files split only between records** | Each `.000/.001...` file now starts with a whole POS record and ends with one, like the POS's own USB logging (before, about 1 split in 5 cut a record in half). Files are still about 8 MB (a few bytes over). Nothing changes in the commands or status. |
| **The recordings process in POSPac MMS** (checked 2026-12-08) | Derek processed the 2026-12-07 run (`ExtrinsicAran59_20261207_135652`, files `.000-.042`) in Applanix POSPac MMS straight from these `LV_1_*` files (MMS read the IMU, GNSS, GAMS and setup; SBET out). See "Accuracy check against POSPac MMS" below. |
| **After a reconnect** | When the POS link drops and comes back, the app starts a new file at the first whole record (a few hundred bytes of a broken record are dropped). The `files` count goes up by one. |
| **`waiting` now clears by itself** (2026-12-08) | Before, a run processed on the day it was recorded could stay `waiting` in `ppk_status.json` for good (NOAA's list of the day was kept from before the day was posted). Now that list is downloaded again, so the next **Process waiting recordings** / `--pending` run after NOAA posts (usually next day) processes it. |

**Which version has this:** all of it is in the installed app on ARAN59, **2026.12.08-4f9f80b**
(installed 2026-12-08; the `hello` line reports `"version"`). Source: GitHub `main`, commit 4f9f80b
and later. File splits between records: 2026.12.07-47332f9 and later. The 2026-11-29 changes are in
2026.11.29-de3b427 and later; the lever-arm warning-only change in 2026.12.02-0ce5914 and later.

## The idea in one paragraph

Surveyor starts this app as a **child process** with **stdin/stdout pipes**. The app opens
its normal window **minimised** (Record tab, locked, "Controlled by Surveyor"; the crew can open it
from the taskbar) and **starts recording** into a new folder `<drive>\SurveyorPOS_YYYYMMDD_HHMMSS\`. The two programs exchange
**one JSON object per line**. Surveyor sends commands (`status`, `mark`, `stop`, ...); the app
replies, and also sends a **heartbeat every 60 s**. Before collecting images at a location,
Surveyor asks for `status` and **only collects when `ok_to_collect` is true** (recording and
the status light is green). At each location Surveyor sends `mark`, and the app records the
POS navigation for 5 minutes into a CSV. The POS data is post-processed later (PPK) from the
recorded `.000` files; nothing is processed during the drive.

## Starting the app

**Installed app (normal case, from `POSProcessing_Setup_<version>.exe`):**

| Item | Value |
|---|---|
| Program | `C:\Program Files\Fugro Roadware\ACSApps\POSProcessing\POSProcessing.exe` |
| Arguments | `--surveyor --out F:\` |
| Working folder | any (e.g. the program folder) |
| stdin / stdout | pipes, text, UTF-8, one line per message (output is plain ASCII JSON) |

Tested 2026-11-15 with the built exe (protocol 2 run: hello, logging, mark into a position
folder with summary, missing-folder error, quit, bye, exit 0). The exe has no console window.

**From the source folder (development PC only):** program
`E:\DP\POSProcessor\.venv\Scripts\pythonw.exe`, arguments `app.py --surveyor --out F:\`, working
folder `E:\DP\POSProcessor`. Not `launch.bat` (it uses `start`, which drops the pipes).

- `--out` is the **root** (drive or folder). The app makes `SurveyorPOS_YYYYMMDD_HHMMSS`
  inside it, exactly as when a person presses START RECORDING. The session name
  (`SurveyorPOS`) comes from the app's Settings tab.
- From source, `.venv` must exist: run `launch.bat` once by hand (it builds it). Use
  `pythonw.exe` so no console window opens. stderr is not used for messages.
- The app's saved manual "Save to" folder is **not** changed by `--out`.
- Run one controlling app at a time. (On 2026-11-15 the PCS logging port did serve two
  copies at once with full data, but two recordings of the same drive only cause confusion.)

Minimal Python (Surveyor is Python 3.12 / PySide6; `QProcess` works the same way):

```python
import json, subprocess

EXE = r"C:\Program Files\Fugro Roadware\ACSApps\POSProcessing\POSProcessing.exe"
pos = subprocess.Popen([EXE, "--surveyor", "--out", "F:\\"],
                       stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True, bufsize=1)

def send(cmd: dict):
    pos.stdin.write(json.dumps(cmd) + "\n")
    pos.stdin.flush()

# read on a background thread: for line in pos.stdout: msg = json.loads(line) ...
```

Read stdout continuously on its own thread (or `QProcess.readyReadStandardOutput`); if nobody
reads, the pipe fills up and the app blocks.

## Messages from the app (stdout)

Every message has `"type"` and `"time"` (PC local time, `YYYY-MM-DDTHH:MM:SS`). Replies also
echo `"id"` if the command had one. Unknown fields should be ignored (more may be added).

| type | When | Main fields |
|---|---|---|
| `hello` | first line after start | `protocol` (2), `version` (e.g. `2026.11.29-de3b427`), `pid`, `out`, `heartbeat_s` (60) |
| `logging` | once, when the first data is written (session folder exists) | status fields |
| `heartbeat` | every 60 s | status fields |
| `reply` | answer to a command | `cmd`, `ok`, `error` (if `ok` is false), plus fields per command |
| `mark_done` | a mark's CSV reached its time | `mark`, `label`, `file`, `seconds`, `rows`, `complete` (true) and the **mark summary** (below) |
| `stopped` | recording stopped without a `stop`/`quit` command (e.g. stdin closed) | `files`, `closed_marks`, `session_folder` |
| `error` | a line could not be understood, or recording could not start | `error`, sometimes `cmd`, `line` |
| `bye` | last line before the app exits | - |

### Status fields (in `logging`, `heartbeat`, and replies to `status`, `start`, `mark`)

| Field | Meaning |
|---|---|
| `logging` | true = connected to the PCS logging port and data is being written |
| `light` | `green`, `orange`, `red` or `grey` - the big light on the Record tab |
| `message` | the light's title, e.g. `POS ready`, `Wait - POS is aligning`, `No navigation from the POS` |
| `detail` | one plain sentence under the title |
| **`ok_to_collect`** | **`logging` and `light == "green"`. Collect images only when true.** |
| `session_folder` | full path of `...\SurveyorPOS_YYYYMMDD_HHMMSS` (empty until data is written) |
| `files` | number of `.000/.001...` files written so far (about 8 MB each, split between POS records; a reconnect starts a new file) |
| `megabytes` | data written so far (about 130 MB per hour) |
| `recording_s` | seconds since recording started |
| `warnings` | list of logging-port warnings (missing groups, no data, zero lever arms) |
| `marks_active` | marks still recording: `[{"mark", "label", "rows", "file"}]` |
| `lever_check` | POS lever arms vs the ARAN database: `ok`, `mismatch`, `no_database`, `waiting`, `off`, `bypassed` |
| `lever_detail` | plain sentence: which values differ, or why the database could not be read |
| `nav_mode` | POS navigation mode from its own report: `navigate`, `standby`, or `""` (not reported in the last few s) |
| `nav` | latest POS navigation: `time1_s`, `time_type`, `lat_deg`, `lon_deg`, `height_m`, `roll_deg`, `pitch_deg`, `heading_deg`, `speed_mps`, `align_status`, `rms_n_m`, `rms_e_m`, `rms_d_m` |

Numbers that are not available are `null`.

### What the light means

| light | message (examples) | Collect? |
|---|---|---|
| green | `POS ready` - Full navigation, GNSS 5+ satellites, position RMS under 1 m | yes |
| orange | `Wait - POS is aligning`, `Few satellites`, `Position accuracy low`, `POS lever arms not set`, `Recording, but data is missing`, `Recording, but no data` | no |
| orange | `Starting POS navigation...` (the POS was in Standby; the app told it to navigate) | no |
| orange | `POS lever arms do not match the ARAN database`, `Lever arms not checked` (the ARAN database cannot be read) - warnings only, shown when nothing else is wrong | **yes** |
| orange | `Changing the POS lever arms...` (a lever-arm copy is running) | no |
| orange | `POS clock is not GPS or UTC` (Time 1 set to POS time in POSView - data cannot be processed) | no |
| red | `Not recording - cannot write to the drive` (unplugged / full; recording carries on when it is back) | no |
| red | `No data from the POS`, `No navigation from the POS`, `Not recording`, `POS in Standby`, `Could not start POS navigation` | no |
| grey | `Looking for the POS...` (first 10 s after start) | no |

**Lever arms (changed 2026-12-02 - warning only):** the app compares the POS lever arms (IMU,
GNSS, DMI, IMU mounting angles) with the ARAN database (`PoslvConfiguration` on this PC's SQL
Server). A difference of **1 cm / 0.05 deg or more**, or a database that cannot be read, gives an
**orange warning** - recording starts and carries on, the POS is still put into Navigate, and
`ok_to_collect` stays true when the lever-arm message is the only one. The warning is written to the
recording's log. Show it to the crew: if the database is right they can open this app's window
(taskbar) and use **Copy lever arms from the ARAN database to the POS** on the Record tab (after
stopping the recording: it puts the POS in Standby, copies, checks, saves in the POS, checks again and
puts it back into Navigate; about a minute, then the POS aligns again - expect `Changing the POS lever
arms...`, then `Wait - POS is aligning`).

| `lever_check` | Meaning | Recording starts? |
|---|---|---|
| `ok` | POS matches the database (within 1 cm / 0.05 deg) | yes |
| `mismatch` | they differ; `lever_detail` lists each value, e.g. `Ref -> GNSS lever arm Z: database -3.0910, POS -3.0700 m` | yes - orange warning |
| `no_database` | the database cannot be read; `lever_detail` says why | yes - orange warning |
| `waiting` | just opened, check not finished (2-3 s) | yes - the result follows in the log |
| `off` | check turned off in Settings (bench tests only) | yes |

Before 2026-12-02 (installed version 2026.11.29-de3b427 and older) a 0.5 mm difference or an
unreadable database stopped recording from starting, with an `error` starting `Not started:`.

Tested 2026-11-29 on ARAN59 with the source app: a launch like Surveyor's waited about 3 s for
the check, then recorded (`lever_check: ok`); a 1 mm GNSS change on the POS turned the light red
with the Copy button shown; the copy (Standby, change, save, Navigate) put the database values
back and saved them. With the **installed exe 2026.11.29-de3b427**: launch, `logging` after
6.5 s with `lever_check: ok`, `quit`, `bye`, exit 0; `app_log.txt` and the daily log written.
Not yet tested end to end: a Surveyor `start` during a mismatch (covered by unit tests).

**POS in Standby (2026-11-29):** while the app is open it switches a POS in Standby to Navigate by
itself (Message 50 Navigate - the only command it sends on its own). After that the POS must align: expect
`Starting POS navigation...`, then `Wait - POS is aligning` (static, then driving helps), then
`POS ready`. Surveyor does not need to do anything; just wait for `ok_to_collect`.

If the POS goes orange or red during the run, the app **keeps recording** and reports it in
the next heartbeat / reply. Surveyor decides what to do (wait, or skip the location).

## Commands to the app (stdin)

One JSON object per line. `"id"` is optional (any number or string) and is echoed back.

| Command | Example | Reply |
|---|---|---|
| `status` | `{"cmd":"status","id":1}` | `reply` with status fields |
| `start` | `{"cmd":"start","id":2}` | starts recording if it is not running (it starts by itself at launch; use this after `stop` or a start error). `ok` false + `error` if it cannot (e.g. drive missing). Lever-arm problems never stop it (warning only) |
| `mark` | `{"cmd":"mark","label":"Position3","seconds":300,"folder":"F:\\Ext\\OldSchool\\Cam1\\Position3","id":3}` | see Marks below. `seconds` optional (default 300, max 3600). `folder` optional (protocol 2) |
| `stop` | `{"cmd":"stop","id":4}` | stops recording, closes the files cleanly, replies with `files`, `closed_marks` (each with its mark summary, `complete` false), `session_folder`. The app stays open |
| `quit` | `{"cmd":"quit","id":5}` | like `stop`, then the app closes (`bye`, exit code 0) |

A bad line gets `{"type":"error","error":"..."}` and is otherwise ignored.

**Closing:** if Surveyor exits or closes the app's stdin, the app treats that as `quit`: it
stops recording cleanly (`stopped`), sends `bye` and exits. **Do not kill the process** except
as a last resort - the last part of the current file may be lost. Allow up to ~10 s for `bye`.

## Marks (one per image location)

When Surveyor stops at a location, send `mark` with a label, and (protocol 2) the full path
of the folder where that position's photos go. The reply has the current status (check
`ok_to_collect`), and:

| Field | Meaning |
|---|---|
| `mark` | mark number in this recording (1, 2, 3 ...) |
| `label` | the label you sent |
| `file` | the CSV being written: `<folder>\NN_<label>.csv`, or `<session_folder>\marks\NN_<label>.csv` when no `folder` was given |
| `seconds` | how long it records |

**`folder` (protocol 2):** must be a full path to a folder that **already exists** (Surveyor
makes `<site>\<camera>\PositionN\` first). The app does not create it. If it is missing, not a
full path, or can't be written to, the reply is `ok: false` with a plain `error`, e.g.
`"Folder does not exist: F:\...\Position9"`, and no mark is started (the mark number is not
used up). Without `folder`, the CSV goes to `<session_folder>\marks\` as in protocol 1.

Files written:

- **The mark CSV** (`NN_<label>.csv`, in `folder` or `<session>\marks\`) - every POS
  navigation epoch (Group 1, about **50 Hz**, so 15,000 rows for 5 minutes) from the mark for
  `seconds`. Columns:
  `time1_s, time_type, lat_deg, lon_deg, height_m, roll_deg, pitch_deg, heading_deg,
  speed_mps, align_status, rms_n_m, rms_e_m, rms_d_m, light, message`.
  `light` / `message` are the Record-tab light at that moment (it updates about once a
  second). When the time is up the app sends `mark_done`. If recording stops first, the CSV
  is closed early and listed in `closed_marks` with `"complete": false`.
- **`<session_folder>\marks.csv`** - one line per mark, wherever its CSV went:
  `mark, label, file` (**full path**), `start_time1_s`, and the navigation, `light` and
  `message` at the moment of the mark.

### Mark summary (in `mark_done` and in each `closed_marks` entry)

So Surveyor can rate a position without reading the CSV:

| Field | Meaning |
|---|---|
| `rows` | readings in the CSV |
| `lost_rows` | readings that could not be written (drive unplugged / full); normally 0 |
| `complete` | true = ran its full `seconds`; false = cut short by stop/quit/recording ending |
| `green_whole_time` | true if the light was green for every reading (false if there were no readings) |
| `worst_light` | worst light seen: `red` > `grey` > `orange` > `green` |
| `worst_message` | the light's message when it was worst (first time it reached that level) |
| `max_rms_n_m`, `max_rms_e_m`, `max_rms_d_m` | largest POS position RMS north / east / down, metres |
| `roll_spread_deg`, `pitch_spread_deg`, `heading_spread_deg` | max minus min over the mark, degrees (heading is handled across north: 359.95 and 0.05 is a 0.10 spread). Near 0 = the van did not move |
| `time_type` | `UTC` or `GPS` (see below) |
| `first_time1_s`, `last_time1_s` | POS Time 1 of the first and last reading (seconds of week) |

Values that could not be worked out (no readings) are `null`. For reference, a parked van on
2026-11-15 gave about 0.01-0.02 deg spreads over 15 s and RMS 0.35 / 0.35 / 0.44 m (OmniSTAR).
Over a full 5 minutes parked: roll/pitch spread ~0.02 deg but **heading 0.10-0.21 deg** - normal
POS heading noise (heading RMS ~0.05 deg). Don't apply a 0.1 deg limit to heading.

**Tested with SurveyorCalibration, 2026-11-15:** 3 runs, 4 positions on the ARAN59 truck (source
app and installed exe): every mark complete (15,000 rows, green the whole time), mark rows 100%
found in the POS file, summaries match the CSVs.

### Answers to Surveyor's questions (2026-11-15)

- **Is `height_m` ellipsoidal height in metres?** Yes - height above the ellipsoid
  (WGS84 / ITRF), metres, from POS Group 1 (the "altitude" field). Checked: on the
  2026-11-14 recording the real-time height agreed with the post-processed *ellipsoidal*
  height to 0.2 m; an orthometric height would differ by the geoid (about 33 m there).
- **Is the position the POS reference point, or does it include a lever arm?** It is the POS
  **reference point** as set up in POSView. This app adds no lever arm to the mark values.
  Checked: post-processing adds the POS's ref->GNSS lever arm (about 7 m: -6.20, -0.81, -3.09 m) to these values to
  get the antenna, and the result agreed with PPK to 0.28 m - which only works if the values
  are at the reference point. Attitude is the POS vehicle frame as set in POSView.
- **Does `seconds: 300` always give a full 5 minutes while recording keeps running?** Yes,
  timed by the POS clock (Time 1) from the first reading after the mark - about 15,000 rows,
  then `mark_done` with `complete: true`. Two cases end it differently: if the POS stops
  sending navigation (e.g. standby), the mark still ends on time by the PC clock (5 s grace),
  with fewer rows - check `rows` and `green_whole_time`; and if recording stops first, the mark
  is cut short and comes back in `closed_marks` with `complete: false`.

Notes on the values:

- `time1_s` is the POS **Time 1, seconds of the week**. `time_type` says which clock:
  `UTC` on the ARAN trucks (as of 2026-11-15), or `GPS`. GPS = UTC + 18 s (leap seconds).
  The POS sets this in POSView, so always read `time_type`.
- Positions and attitude are the POS **real-time** solution at the POS reference point
  (OmniSTAR, about 0.35 m). They tie images to POS time; the accurate trajectory comes later
  from post-processing the `.000` files on the Process tab / `posproc.cli`.
- `label` is kept exactly in the reply and `marks.csv`; in the file name, characters other
  than letters, digits, `_ . -` become `_`.
- Several marks can run at once (each has its own CSV).

## Example: protocol 2 marks into position folders (real run, paths shortened)

```
<- {"type":"hello","protocol":2,...}
<- {"type":"logging","light":"green","message":"POS ready","ok_to_collect":true,...}
-> {"cmd":"mark","label":"Position1","seconds":15,"folder":"F:\\Ext\\OldSchool\\Cam1\\Position1","id":1}
<- {"type":"reply","cmd":"mark","id":1,"ok":true,"mark":1,"label":"Position1",
    "file":"F:\\Ext\\OldSchool\\Cam1\\Position1\\01_Position1.csv","seconds":15.0,"ok_to_collect":true,...}
-> {"cmd":"mark","label":"Position9","folder":"F:\\Ext\\missing","id":2}
<- {"type":"reply","cmd":"mark","id":2,"ok":false,"error":"Folder does not exist: F:\\Ext\\missing",...}
<- {"type":"mark_done","mark":1,"label":"Position1","file":"...\\Position1\\01_Position1.csv","rows":750,
    "complete":true,"green_whole_time":true,"worst_light":"green","worst_message":"POS ready",
    "max_rms_n_m":0.353,"max_rms_e_m":0.354,"max_rms_d_m":0.441,"roll_spread_deg":0.0095,
    "pitch_spread_deg":0.0092,"heading_spread_deg":0.0164,"time_type":"UTC",
    "first_time1_s":73090.32,"last_time1_s":73105.30,"seconds":15.0}
-> {"cmd":"mark","label":"Position2","folder":"F:\\Ext\\OldSchool\\Cam1\\Position2","id":3}
-> {"cmd":"quit","id":4}
<- {"type":"reply","cmd":"quit","id":4,"ok":true,"closed_marks":[{"mark":2,"label":"Position2",
    "rows":300,"complete":false,"green_whole_time":true,"worst_light":"green",...}],...}
<- {"type":"bye"}
```

## Example session, protocol 1 (real run, paths shortened)

```
<- {"type":"hello","protocol":1,"pid":1234,"out":"F:\\","heartbeat_s":60,...}
<- {"type":"logging","logging":true,"light":"green","message":"POS ready","ok_to_collect":true,
    "session_folder":"F:\\SurveyorPOS_20261115_144536","files":1,"megabytes":0.0,"warnings":[],
    "nav":{"time1_s":67602.998,"time_type":"UTC","lat_deg":37.6055085,"lon_deg":-77.4918355,...},...}
-> {"cmd":"status","id":1}
<- {"type":"reply","cmd":"status","id":1,"ok":true,"logging":true,"light":"green","ok_to_collect":true,...}
-> {"cmd":"mark","label":"Location 1","seconds":15,"id":3}
<- {"type":"reply","cmd":"mark","id":3,"ok":true,"mark":1,"label":"Location 1",
    "file":"F:\\SurveyorPOS_20261115_144536\\marks\\01_Location_1.csv","seconds":15.0,"ok_to_collect":true,...}
<- {"type":"mark_done","mark":1,"label":"Location 1","file":"...\\01_Location_1.csv","rows":750}
<- {"type":"heartbeat","logging":true,"light":"green","ok_to_collect":true,"megabytes":2.2,...}
-> {"cmd":"stop","id":5}
<- {"type":"reply","cmd":"stop","id":5,"ok":true,"session_folder":"F:\\SurveyorPOS_20261115_144536",
    "files":["F:\\SurveyorPOS_20261115_144536\\LV_1_202611151445.000"],
    "closed_marks":[{"mark":2,"label":"Location 2","rows":...,"complete":false}]}
-> {"cmd":"quit","id":6}
<- {"type":"reply","cmd":"quit","id":6,"ok":true,...}
<- {"type":"bye"}
```

## Suggested Surveyor flow

1. Start the app with `--out <drive>`; wait for `hello`, then `logging` (normally a few
   seconds; allow up to ~45 s). If an `error` with `"cmd":"start"` arrives, show its `error`
   text to the crew, fix it, then send `start` again and wait for `ok: true`. (Lever-arm problems
   no longer stop recording - they are an orange warning; see "Lever arms".) If
   `logging` has not come within ~45 s and there is no error, show that and stop.
2. Watch heartbeats. If none for 2-3 minutes, treat the POS app as gone.
3. At each position: make its folder, send `status`; if `ok_to_collect` is false, show
   `message` / `detail` to the crew and wait. When true, send `mark` with the label and
   `folder`, then take images. When `mark_done` arrives, rate the position from the summary
   (e.g. require `green_whole_time` and small spreads).
4. At the end: send `stop` (or `quit`). Save `session_folder` with the calibration job - it is
   the input for post-processing later.

Field plan (Derek, 2026-11-16): start logging, ~5 min static, drive 1-2 km around the block,
then 5-7 positions with a 5-minute mark each, then a 5-minute static sit and `stop`. The whole
run is one recording (45-60 min); post-processing needs that length to fix reliably
(5-11 minute recordings on 2026-11-15 did not).

## After post-processing: the mark CSVs are updated (2026-11-16)

Processing the session (next day, once NOAA has posted the base data) also updates every mark
CSV listed in `<session_folder>\marks.csv`. The easy way: **Process waiting recordings** on the
Process tab, or `POSProcessing.exe --cli --pending F:\` (2026-11-29) - it finds every recording
under F:\ not processed yet, puts the results in `<session_folder>\PPK\`, and writes
`<session_folder>\PPK\ppk_status.json` with `"state"`: `done`, `waiting` (NOAA not posted yet;
tried again next time) or `failed` (with `"message"`). Surveyor can read that file to know whether
a run's CSVs hold post-processed values yet.

- The original is renamed `<name>.csv.old` (kept once; re-processing reads from it again).
- A new `<name>.csv` is written **in the same format** (same columns, same rows, same times).
  `lat_deg`, `lon_deg`, `height_m` are post-processed (POS reference point, ellipsoidal height,
  ITRF2020 ~ WGS84). `rms_n_m`, `rms_e_m`, `rms_d_m` are the post-processed 1-sigma, never below
  the realistic base-to-base accuracy. `roll_deg`, `pitch_deg`, `heading_deg`, `speed_mps`,
  `align_status`, `light`, `message` stay the real-time values (raw IMU cannot be re-processed).
- `<name>_PPK_report.html` next to it says how good that stop is: `fixed` (90%+ of the stop
  fixed, centimetres) or `float` (decimetres, with the realistic accuracy), and the mean change
  from real-time.
- So Surveyor can tell a processed CSV by the `.csv.old` next to it. A mark outside the
  processed data is left untouched (no `.old`).
- Files are found next to the session folder first (same relative layout), so a copied run
  folder updates the copy, never the original.

### Accuracy check against POSPac MMS (2026-12-08)

The 2026-12-07 run (`F:\ExtrinsicAran59_20261207_135652`, truck parked 2.6 h, 12 marks: ROW and
ForwardRight Position1-6) was processed both ways: this app (NOAA bases LOYO / LS02 / CORB, 82%
fixed) and Applanix POSPac MMS (Trimble PP-RTX, with the IMU). Each mark CSV's mean position
compared with the MMS SBET over the same 2 minutes:

| | North | East | Height |
|---|---|---|---|
| Updated CSV (this app's PPK) - MMS | +1 to +12 cm | -6 to +2 cm | -28 to +4 cm (mean -15) |
| `.csv.old` (real-time) - MMS | +55 to +57 cm | +71 to +73 cm | -44 to -49 cm |

- Horizontal: the updated CSVs agree with MMS within 3-12 cm (mean 7 cm). The real-time values
  were ~90 cm off at every stop - **use the CSVs only after they are updated** (`.csv.old` present).
- Height: this app is ~15 cm lower than MMS on average; the 3 float stops (ROW Position1-3) were
  the lowest (-22 to -28 cm). Which one is right is **not known yet** (MMS PP-RTX is not truth
  either); a surveyed point will settle it.
- Real-time roll / pitch (kept in the CSVs) agreed with MMS within 0.02 / 0.01 deg (95% of the run);
  real-time heading within 0.15 deg at every mark.
- Parked only: driving has not been compared yet.

## Where this lives in the code

| File | What |
|---|---|
| `app.py` | `--surveyor --out` arguments (window starts minimised) |
| `posproc/control.py` | line protocol: command checking, JSON lines (no Qt; tested) |
| `posproc/marks.py` | mark CSVs, `marks.csv` and the mark summary (tested) |
| `gui/surveyor_link.py` | stdin reader thread / stdout writer |
| `gui/main_window.py` | command handling, heartbeat, status fields, clean shutdown |
| `posproc/leverarms.py` | POS lever arms vs ARAN database, copy database -> POS (tested) |
| `posproc/poscontrol.py` | Standby -> Navigate (tested) |
| `posproc/marklog.py` | after processing: mark CSVs get post-processed positions (tested) |
| `tests/test_units.py` | protocol, marks, Group 1 parsing vs the file reader |
| `tests/test_leverarms.py`, `tests/test_poscontrol.py`, `tests/test_marklog.py` | lever arms, Navigate, mark CSV updates |
