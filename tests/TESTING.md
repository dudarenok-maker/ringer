# Test recipes

## `ringer.py ask`

Status: tested

Purpose: verify context-packet selection, one-worker execution, opt-in request
redaction, Ringside state, artifact registration, and the one-attempt contract.

Safe actions:

- Run the unit suite; worker tests use temporary directories and local Python
  fixture workers.
- Run `ask --dry-run` against temporary text or Markdown sources.

Unsafe actions:

- Do not omit `--dry-run` from a smoke command unless a real model call is
  intended.

Verification steps:

1. Run `RINGER_NO_SELF_UPDATE=1 python3 -m unittest discover -s tests`.
2. Create a temporary Markdown source containing a distinctive answer passage.
3. Run `RINGER_NO_SELF_UPDATE=1 python3 ./ringer.py ask "<question>" --source
   <temp-file> --dry-run`.
4. Confirm the packet report names the source passage and stdout says
   `No model call was made.`

Cleanup:

- Remove the temporary source and generated request directory when one was
  supplied explicitly.

Known test-environment constraint:

- Worker tests mock only the dashboard socket bind because restricted test
  sandboxes can reject local listeners. They assert that the run records a
  dashboard port and enters the artifact library.

## Ringside operator views

Status: tested (2026-10-01)

Purpose: verify the approved Figma direction with real local API contracts:
Runs and task selection, retry/check evidence, Outputs and saved versions,
Models and sample counts, compact/expand, reconnect and empty states.

Safe actions: run the Python suite and dependency-free Node checks. The preview
command below creates its own temporary state, model database, active-run registry
and logs. It launches no workers and never reads or modifies real run history.
It does not isolate Open Engine's scripts: set `RINGER_OPEN_ENGINE_HOME` to an
empty folder for steps 3 to 9, or an installed Open Engine with `oe-api.ps1`
gives the preview working controls over the real queue.

1. Run `RINGER_NO_SELF_UPDATE=1 python3 -m unittest discover -s tests -v`.
2. Run `node tests/ringside_frontend_test.js` (Node is optional for the Python suite).
3. Run `RINGER_NO_SELF_UPDATE=1 python3 tests/ringside_preview.py --port 8766`.
4. Open the printed URL. Select the retrying task: its failed check must remain
   visible. Open logs, then return to the same task. Search for a task and switch
   runs. A stopped run must not show a worker as still working.
5. Open its result, select a saved version, and wait through two refreshes. The
   saved preview must stay selected. Search outputs and switch between them.
6. Open Models, filter a task type and expand all signals. Check that the task and
   attempt counts remain visible, a two-task model says Low sample, and judgment
   notes are escaped as text. No fixed date filter or invented score is displayed.
7. Enter compact mode, expand, and test a narrow browser. Use Tab/Enter to select
   tasks. Open Settings and pause/resume auto-refresh.
8. Check the Open Engine panels: the queue-paused banner and five lane chips sit
   above every view, the health badge reads 3, and **Check Health** opens a dialog
   with two tickets and the flagged engine first. Close it with ×, Escape and a
   click outside. Lane and health data are fixtures; no doctor script runs.
9. Run another preview with `--port 8767 --empty`; all three views must explain
   the empty state, with no lane panel or health badge. Stop the populated preview and verify the page shows a
   reconnect notice while retaining the last results.

Cleanup: Ctrl-C each preview process; its temporary directory is removed.
No Finder folders should be opened from the preview unless intentionally testing
that action. The selected-folder route is covered with a mocked OS opener.

Native build: `PATH="$HOME/.cargo/bin:$PATH" cargo tauri build --bundles app`
from `hud/`. The sync script must byte-copy `dashboard/ringside.html`,
`ringside.css`, `ringside.js`, assets, and `hud/frontend/hud.js` into `hud/dist/`.
Compare the release binary to the bundle executable. The shared frontend's native
transport/compact behavior has Node coverage; the native app was built, not
interactively launched (the browser is Ringer's primary operator interface).

## Ringside queue and lane controls

Status: not yet run in a browser; the Node checks cover the logic

Purpose: click every pause, resume and limit control against a real
`oe-api.ps1` without touching the real queue.

Safe actions: a scratch `USERPROFILE`, so Open Engine and Ringer keep every
file under it, and a scratch port. Never use 8700. No scheduler runs, so nothing
is launched. In PowerShell, from the Ringer checkout, with `$oe` set to an Open
Engine checkout that has `bin\oe-api.ps1`:

```powershell
$scratch = Join-Path $env:TEMP "ringside-controls"
New-Item -ItemType Directory -Force "$scratch\.open-engine" | Out-Null
# Stands in for a scheduler that has read the limits; without it there are no
# lane controls.
'{"v":1,"pid":1,"tick_started_utc":"2026-01-01T00:00:00Z","total":6,"lanes":{},"paused":[]}' |
  Set-Content "$scratch\.open-engine\controls-applied.json"
$env:USERPROFILE = $scratch
$env:RINGER_OPEN_ENGINE_HOME = $oe
$env:RINGER_NO_SELF_UPDATE = "1"
python .\ringer.py hud --port 8767 --no-open
```

Verification steps, at 1440 px, then 700 px and 400 px wide, on
`http://127.0.0.1:8767`:

1. Before any click there is no snapshot: the page says so and still lists every
   lane with its buttons.
2. **Pause queue**: press Cancel, then Escape (nothing changes), then pause with
   a reason. The banner shows it. **Resume queue** asks first and shows it.
3. Pause a lane with no reason and resume it: no question. Again with a reason
   such as `<img src=x>`: it shows as text, and Resume asks first.
4. Set the total and one lane's limit, then **Reset**. Each control is disabled
   while it is saved and shows `applies at the next check`. Local lanes have no
   picker.
5. Keyboard only: Tab reaches every control with a visible outline, Enter opens
   and confirms the dialog, and focus returns to the same control afterwards.
   Open a picker with Enter or Space, choose with the arrows, confirm.
6. Leave a picker open for ten seconds: it stays open.
7. Overwrite `lane-pauses.json` with `x` and act once: the error shows with
   **Reset paused lanes**, which lists the lanes before doing anything.
8. Open a local file holding
   `<iframe src="http://127.0.0.1:8767" style="width:100%;height:600px">`: the
   framed page shows the lanes and `Open Ringside in its own tab to use the
   controls`, with no button or picker in the lane panel.

Cleanup: Ctrl-C the server, close that PowerShell window and delete the scratch
folder.

## Ringside worker pages

Status: tested (2026-12-28, Chrome 159); Firefox and Safari untested

Purpose: verify in a real browser that a page a worker wrote cannot act as the
dashboard, and that the preview still refreshes, scrolls, links and downloads.

Result of the 2026-12-28 run: the preview ran no script; its text and PDF links
opened working new tabs, the PDF viewer working under the sandbox header; an
in-place refresh kept the same frame and scroll position and showed the new
text. A report opened directly ran its script and `fetch("/api/runs")` was
blocked by CORS from origin `null`. Downloads were blocked in both places
without `allow-downloads` and worked with it (a zip and a blob, directly).
`javascript:` and `data:` links and a `javascript:` form in the preview ran
nothing.

Rechecked the same day with `allow-downloads` and the preview's `script-src 'none'`
rule in place: downloads worked in both places, and plain clicks on the
`javascript:` links ran nothing. In the per-run dashboard's Artifact view a live
page kept refreshing itself, isolated by the response header, and a saved version
was shown sandboxed; switching between them kept the right mode.

Safe actions: the disposable preview above, on a scratch port. Never use 8700.

1. Run `RINGER_NO_SELF_UPDATE=1 python3 tests/ringside_preview.py --port 8766`.
   Its files are in the newest `ringside-preview-*` folder in the system temp
   folder.
2. Save this as a script outside the repository and run it with two arguments:
   that folder, then any small PDF.

   ```python
   import pathlib, sys, zipfile
   live = pathlib.Path(sys.argv[1]) / "artifacts" / "live"
   (live / "sample.txt").write_text("sample", encoding="utf-8")
   (live / "sample.pdf").write_bytes(pathlib.Path(sys.argv[2]).read_bytes())
   with zipfile.ZipFile(live / "sample.zip", "w") as archive:
       archive.writestr("sample.txt", "sample")
   (live / "Website-release.html").write_text("""<p id="ran">script did not run</p>
   <p id="api">no request made</p>
   <p><a href="sample.txt">Open the text file</a></p>
   <p><a href="sample.txt" download>Download the text file</a></p>
   <p><a href="sample.zip" download>Download the zip</a></p>
   <p><a href="sample.pdf">Open the PDF</a></p>
   <p><a href="javascript:alert('ran')">Script link</a></p>
   <p><a href="javascript:alert('ran')" target="_blank" rel="opener">Script link with opener</a></p>
   <div style="height:2000px"></div><p>End of report</p>
   <script>
   document.getElementById("ran").textContent = "script ran";
   fetch("/api/runs").then(() => "request allowed", () => "request blocked")
     .then((text) => { document.getElementById("api").textContent = text; });
   </script>""", encoding="utf-8")
   ```

3. Open Outputs, then **Website release**. The preview shows the report with
   `script did not run` and `no request made`.
4. Scroll the preview halfway, then change `End of report` in the live file and
   wait five seconds. The new text is there and the scroll position has not
   moved.
5. In the preview, click **Open the text file**: a new tab opens showing
   `sample`. Click **Open the PDF**: a new tab shows the PDF.
6. In the preview, click **Download the text file**: the browser saves a file.
7. Open `http://127.0.0.1:8766/artifacts/live/Website-release.html` in a new
   tab. It shows `script ran` and `request blocked`, and the console reports the
   request blocked by CORS from origin `null`.
8. In that tab, click **Download the zip**: the browser saves a file.
   **Download the text file** shows the text in the same tab instead: the page
   is a foreign origin, so Chrome ignores `download` on a link to a text file.
9. In the preview, click **Script link** and **Script link with opener**, each
   with a plain click, a middle click and a Ctrl+click: nothing happens, and no
   `ran` dialog appears anywhere.

Cleanup: Ctrl-C the preview; its temporary directory is removed. Delete the
script and any downloaded file.
