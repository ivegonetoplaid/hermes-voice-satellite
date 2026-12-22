# Check classic and continuous audio offline

Run these commands at the root of a Linux checkout with Git, `cc` with C11 support,
GNU `timeout`, and Python 3.11 or 3.13. Use a separate test environment.

```sh
python3 -m venv .venv
.venv/bin/python -m pip install -r test-bed/requirements.txt
./check.sh
```

For offline installation, add `--no-index --find-links <wheel-directory>` to the pip command.
If the checkout has no `origin/main`, set `BASE` to a local commit.
In another worktree, activate the test environment first if that worktree has no `.venv`.

- `test-bed/quick --base <ref>` checks that the base shares history with `HEAD`.
  It tests every [protected path](cant-fail.md) on every run, even if only tests changed.
  `./check.sh` runs this command with `BASE` or `origin/main`.
- `test-bed/full` requires a clean commit. It also runs mutmut on the rest of
  `satellite_gateway/satellite.py`. Survivors outside the listed methods, including
  untested mutations, appear in the report but do not block the check.
  The JSON result goes to `${TEST_BED_STATE:-$HOME/.local/state/test-bed}/<repository>/<commit>.json`.
  Linked worktrees use the main checkout's directory name.

Both commands return 0 on success, 1 for a failed check or protected survivor, and 2 if the run could not finish.
`TEST_BED_QUICK_TIMEOUT` sets the quick timeout in seconds. It defaults to 1800.

The runner copies tracked source files into a temporary directory. Stage new files before testing.
It runs selected upstream host tests and the lease checks, then plants one C or Python fault
at a time and runs mutmut against the Python client. A fault that no longer matches its source stops the run.

The tests use generated samples, a socket pair, a loopback registry on an ephemeral port,
and the host build of the ESP32 session and supervisor. The framing test imports Piper but replaces synthesis.
The continuous tests use the bundled Silero model for idle detection and a local WebSocket
server with a dummy key. A loopback Chat Completions endpoint returns scripted decisions
for synthetic transcript fragments. The tests exercise the gateway and C session, including
the opt-in hangup path, late replies, mute status changes, and transport loss. They do not
test model judgment, a paid provider, a physical mute button, wake recognition, or the
sound from a speaker.
