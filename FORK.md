# About this fork

This repository is a fork of
[PostFader](https://github.com/synopsys0/postfader-fl-studio-mcp) 12.0.3, an
FL Studio MCP server under the Apache License 2.0. Its version is
`12.0.3+fork.1`.

This fork replaces upstream's Piano Roll script generation with a tool that
runs Piano Roll scripts the user allows. It removes plug-in preset selection
and the TCP and file transports, so the live bridge between the server and
FL Studio uses only MIDI. Everything else is unchanged except the refusals and
other changes listed below. The fork has 82 tools; upstream 12.0.3 has 85.

The fork is not published to PyPI or the MCP Registry. `server.json` keeps
upstream's registry name only because the package tests require that file to
agree with the package version.

## What changed

### Running the user's Piano Roll scripts added

- `piano_roll_run_script` and `piano_roll_get_target`
  (`fl_studio_mcp/piano_roll_scripts.py`). The server's environment names the
  scripts it may start and the folder it shares with them. See
  [Piano Roll scripts](docs/setup.md#piano-roll-scripts). Windows only.
- The FL Studio script has five new commands, `piano_roll.state`,
  `piano_roll.open`, `piano_roll.highlight_script`, `piano_roll.close_menu`
  and `piano_roll.restore_view`. All but the first need write mode. It closes a
  menu it opened after three seconds if nobody chose from it.

### Quieter bridge

- The FL Studio script no longer announces itself about once a second, which
  filled FL Studio's Debug log. The client asks for that message when it
  connects. A client from before this change can't find the new FL Studio
  script, so update both together; the new client still finds an older script.

### Piano Roll script generation removed

- The tools `piano_roll_setup`, `piano_roll_read_notes`,
  `piano_roll_write_notes` and `piano_roll_transform_notes` are gone, and so is
  `fl_studio_mcp/piano_roll.py`.
- The server functions that wrote the generated `Postfader_Apply.pyscript` or
  focused FL Studio and sent its run-last-script shortcut (Ctrl+Alt+Y, or
  Cmd+Opt+Y on macOS) raise `FeatureRemovedError`
  (`fl_studio_mcp/fork_removals.py`). The code that sent the shortcut is
  deleted.
- The Piano Roll status that creation readiness and Production Runs read
  reports upstream's Piano Roll scripting as removed.
- The FL Studio script no longer accepts `creative.prepare_piano_roll` or
  `creative.piano_roll_target`, and its `ping` reply no longer advertises
  `piano_roll_navigation`.

### Plug-in preset selection removed

- The `plugin_select_preset` tool is gone.
- `TrackBController.select_plugin_preset`, the one server path that sent
  `plugin.select_preset`, raises `FeatureRemovedError`. The command is out of
  the server's mutation allowlist and out of the FL Studio script's write list
  and command table.
- Reading presets still works: `plugin_list_presets`, `sound_get_inventory`
  and `sound_plan_palette` are unchanged. Loop Starter rerolls, which are not
  presets, still work.

### MIDI-only bridge

- The FL Studio script starts only its MIDI SysEx transport.
- `BridgeClient` builds only the MIDI transport and no longer takes `host`,
  `port` or `mailbox` arguments. It refuses to start while `FL_BRIDGE_HOST`,
  `FL_BRIDGE_PORT` or `FL_BRIDGE_MAILBOX` is set. Without
  `FL_BRIDGE_ENABLE_MIDI=1` the client has no transport, and every call
  reports that it could not reach FL Studio, naming `FL_BRIDGE_ENABLE_MIDI`
  and `FL_BRIDGE_MIDI_PORT`.
- The TCP and file mailbox transport classes stay in the code because the
  tests use them as a deterministic fake FL Studio; nothing in the package
  constructs them.
- The bridge is the only connection the fork narrows. Two tools still reach
  FL Studio another way, as in upstream: on macOS, `plugin_list_available`
  and `plugin_load` drive FL Studio's menus through System Events, which
  focuses FL Studio and sends it keystrokes, and `render_start_job` starts a
  separate FL Studio process to render a saved project.

### Clean refusals

- Production Runs refuse, at validation and before anything is written, any
  plan containing `write_note_sequence`, `transform_piano_roll`,
  `select_plugin_preset`, `select_drum_kit` or `apply_creation_revision`.
  A creation revision may produce note writes or preset or drum-kit
  selections, so the fork refuses `apply_creation_revision` inside a
  Production Run; `review_apply_revision` applies revisions that contain none
  of them.
- Validation looks at every operation in a plan, including ones already
  completed, so a run journaled by an upstream build whose plan contains one
  of those operations cannot be continued by this build.
- Creation Review refuses the revision operations that would need them:
  `transform_generated_sequence`, `create_section_note_variation` and the
  `change_section_*` operations, which rewrite notes, and
  `change_sound_assignment` and `change_drum_kit`, which select a preset or
  drum kit (`REMOVED_REVISION_OPERATION_MESSAGES` in
  `fl_studio_mcp/creation_review/revision_planner.py`). `review_plan_revision`
  refuses them without recording a plan, and `review_apply_revision` refuses
  a recorded plan holding one before recording a revision pass, so a refused
  revision never uses up the session's revision passes. The input schemas of
  `review_plan_revision` and `review_apply_revision` still list these ten
  revision kinds; they are refused at planning, so no pass is spent. The
  arrangement finding no longer suggests `create_section_note_variation`.
- `run_describe_operations` lists the five run operations as unavailable,
  and `unavailable_reasons` in its result gives the reason for every
  unavailable operation. The run tools' schemas no longer offer the five.
- The planners that change nothing (`plan_sound_palette`,
  `create_sound_palette_variation`, `plan_creation_revision`) still work.
- `sound_apply_palette` refuses a palette, before any write, if any role being
  applied would select a preset: palettes apply only roles that keep the
  current preset or reroll Loop Starter. In a Production Run, an `apply_sound_palette`
  operation that carries its palette inline is refused at validation, before
  anything in the run is written. One that applies a palette produced by an
  earlier step of the same run is refused when the run reaches it, before
  write mode is enabled or anything is dispatched for it; earlier operations
  in that run may already have applied.
- A section variation (`SoundPaletteVariationPlan`) is recorded in its base
  palette's section variations when it is planned, so one refused for a
  preset role stays recorded there. Planning the same variation again reuses
  that record, but it uses one of the base palette's bounded variation slots.

### Other

- `scripts/generate_mcp_config.py` and `fl_studio_mcp/client_config.py`
  default to the `midi` transport and refuse `automatic`, which in this build
  would produce a configuration that can never connect. `postfader setup`
  already writes MIDI configurations.
- When `FL_BRIDGE_HOST`, `FL_BRIDGE_PORT` or `FL_BRIDGE_MAILBOX` is set, tools
  return the advice to unset it and restart the MCP server, and the doctor
  reports `removed_transport_setting` with the same advice.
- The FL Studio script answers a command it has no handler for, including the
  removed ones, as an unknown command before its read-only lock check, so the
  reply never suggests that write mode would allow it.
- The MIDI port probe's child Python starts with `CREATE_NO_WINDOW` on
  Windows, so it cannot open a console window.
- `manifest.json` and `docs/tools.md` are regenerated; the other documents
  that describe removed features carry a note pointing here.
- The live acceptance scripts under `scripts/` are unchanged and still
  exercise removed features; they need FL Studio and are not part of the safe
  test suite.

## Where the removed code still is

To keep upstream releases easy to merge, the fork cuts the removed features
off instead of deleting every module. The shared data models, the FL Studio
script's handlers for the removed commands, the bodies of most refusing server
functions, and the TCP and file transport classes stay in place, unreachable.
The bodies of `_atomic_text`, which wrote the Piano Roll script, and
`_trigger_piano_roll_shortcut`, which focused FL Studio and sent the
shortcut, were deleted.

## Merging an upstream release

1. Fetch the upstream remote and merge the release tag.
2. Resolve conflicts so that each change above still holds. Search the merged
   tree for `piano_roll` (the fork's own tools and commands are the ones listed
   above), `select_preset`, `prepare_piano_roll`,
   `_SocketTransport`, `_TcpTransport` and `_FileTransport`, and check that no
   new tool, FL Studio script command, run operation or transport reaches a
   removed feature. Add any new run operation that does to
   `REMOVED_FEATURE_OPERATION_MESSAGES` in `fl_studio_mcp/production_runs.py`;
   `run_describe_operations` and the run tools' schemas follow it. Check
   `RevisionExecutor.adapt_operations` in
   `fl_studio_mcp/creation_review/revision_executor.py`, and add any revision
   kind that maps to a removed run operation to
   `REMOVED_REVISION_OPERATION_MESSAGES` in
   `fl_studio_mcp/creation_review/revision_planner.py`. If the
   merge adds a palette `selection_action`, the package refuses to import
   until `KNOWN_SELECTION_ACTIONS` and `APPLICABLE_SELECTION_ACTIONS` in
   `fl_studio_mcp/fork_removals.py` are reviewed.
3. Set the version to `<upstream version>+fork.1` in `pyproject.toml`,
   `fl_studio_mcp/__init__.py`, `server.json` (both places) and
   `manifest.json`.
4. Regenerate the tool lists with `python scripts/sync_mcpb_manifest.py` and
   `python scripts/generate_tool_reference.py`, and update the tool count in
   `README.md` and this file.
5. Run `python scripts/run_safe_tests.py`, `ruff`, `pyright` and
   `python scripts/check_public_tree.py`.
