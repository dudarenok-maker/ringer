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

## Ringside worker pages

Status: untested (2026-12-28)

Purpose: verify in a real browser that a page a worker wrote cannot act as the
dashboard, and that the preview still refreshes, scrolls, links and downloads.

Safe actions: the disposable preview above, on a scratch port. Never use 8700.

1. Run `RINGER_NO_SELF_UPDATE=1 python3 tests/ringside_preview.py --port 8766`.
   Its files are in the newest `ringside-preview-*` folder in the system temp
   folder.
2. Save this as a script outside the repository and run it with that folder as
   its argument:

   ```python
   import pathlib, sys
   live = pathlib.Path(sys.argv[1]) / "artifacts" / "live"
   (live / "sample.txt").write_text("sample", encoding="utf-8")
   (live / "sample.pdf").write_bytes(pathlib.Path(sys.argv[2]).read_bytes())
   (live / "Website-release.html").write_text("""<p id="ran">script did not run</p>
   <p id="api">no request made</p>
   <p><a href="sample.txt">Open the text file</a></p>
   <p><a href="sample.txt" download>Download the text file</a></p>
   <p><a href="sample.pdf">Open the PDF</a></p>
   <div style="height:2000px"></div><p>End of report</p>
   <script>
   document.getElementById("ran").textContent = "script ran";
   fetch("/api/runs").then(() => "request allowed", () => "request blocked")
     .then((text) => { document.getElementById("api").textContent = text; });
   </script>""", encoding="utf-8")
   ```

   The second argument is any small PDF.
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
8. In that tab, click **Download the text file**: the browser saves a file.
9. In that tab, click **Open the text file** and **Open the PDF**: each shows in
   the same tab.

If step 6 or 8 saves nothing (the console says the download is disallowed in a
sandboxed frame or page), add `allow-downloads` to the preview iframe's
`sandbox` attribute in `dashboard/ringside.js` (step 6) or to the
`Content-Security-Policy` header in `serve_artifact_path` (step 8), and update
the test that pins that value.

If the PDF in step 5 or 9 shows a blank or blocked page, record it: the sandbox
header applies to every worker file, and some browsers will not run their PDF
viewer under it.

Cleanup: Ctrl-C the preview; its temporary directory is removed. Delete the
script and any downloaded file.
