# Open Skydive clients for Windows and Linux

Rust workspace: `core` (shared, OS-neutral), `windows`, `linux`, and the shared
`desktop` task window for Windows and Linux. The macOS
client is the Swift package in `app/` (moving to `clients/macos/`). Layout,
technology choice and first tasks: `MONOREPO.md`.

```
make test-clients       # every Rust test, plus end-to-end runs against the real brain with the fake model
make test-windows       # Windows crate only
make check-windows      # type-check the real Windows backends from any OS (needs the msvc target in rustup)
make test-linux         # Linux crate only
make check-linux        # type-check the Linux backends for x86_64 Linux from any OS (rustup target)
make e2e-linux          # Linux only: real backends against Xvfb, at-spi2-core and GTK windows
make appimage-linux     # Linux x86_64 only: AppImage with the bundled brain (never published)
make build-clients      # release binaries
make desktop            # run the Windows/Linux desktop task window
```

The Windows client's real backends, its fixture app, end-to-end test and MSI
packaging: `windows/README.md`. The MSI adds a Start Menu shortcut to the
desktop task window. The Linux AppImage opens the same window from its desktop
entry and starts its bundled brain for the app's lifetime.

Every test runs on any OS: the OS seams (`core/src/backend.rs`: capture,
accessibility, input, process identity) have fakes (`core/src/fakes.rs`) that
never capture the real screen or touch the real pointer or keyboard. The
end-to-end tests start the brain with the scripted fake model
(`scripts/fake_brain.py`, loopback only, no key) when `OPENSKYDIVE_PYTHON` points
at a Python with the brain installed; `make test-clients` sets it.

Try a client against a local brain, with the fakes:

```
cargo run --manifest-path clients/Cargo.toml -p openskydive-linux -- --fake --text "show me a dry run"
```

Modes: dry-run (the default), background, guide (explain, point and draw;
the client refuses every acting command itself) and drive (needs the app's
consent flow, so the headless binaries refuse it).

## Windows and Linux desktop task window

The shared `desktop` crate builds `openskydive-desktop` with native windows
for Windows and Linux. It provides a task editor, brain connection status,
Dry run / Background / Guide selection, an app target field, live output and a
Stop button. The MSI adds it to the Start menu. The AppImage desktop entry
opens it and keeps the bundled brain running until the window closes.

On a source checkout, start the brain in one terminal with `make brain`, then
run `make desktop`. The default is Dry run. Background mode requires an app
target and stays within that app's windows. The client currently denies steps
that require a confirmation; the desktop window does not yet offer interactive
approval or Drive mode. macOS continues to use its native SwiftUI app.

## Linux client

```
openskydive-linux [--brain URL] [--text TEXT] [--mode dry-run|background|guide] [--private NAME|pid:N]
```

| Part | X11 | Wayland |
|---|---|---|
| Full screen (default) | root window, RandR monitors | ScreenCast portal, monitor source, PipeWire (`pipewire` feature) |
| Private mode (fail closed) | the target's own window pixmaps (Composite) on a black frame; windows by `_NET_WM_PID` plus /proc start time; a window shows only after Damage reports the app redrew all of it since its pixmap was made (first redirect, map, resize) | ScreenCast portal, window source (the compositor streams that one window) |
| Accessibility (Private mode only) | AT-SPI over zbus, only connections whose pid (and start time) is the target, checked again for every bus name met while walking; password text never read; full-screen runs never touch AT-SPI | same |
| Background mode | AT-SPI Action (a press-like action only, never "action 0"), EditableText, Component.GrabFocus; pointer and keyboard untouched; coordinate input refused | same |
| Drive mode | XTest (refused while the user holds a modifier) | RemoteDesktop portal |
| Esc twice | XInput2 raw events; XTest input is tagged as the agent's | GlobalShortcuts portal stop shortcut (default Super+Esc), stops everything at once; counts only when the compositor reports the keys it bound |

Background mode needs a working stop monitor: without one (no XInput2, or a
stop shortcut the compositor did not bind) only dry-run and guide run.
Portal calls time out (10 s for a call, 120 s for a dialog answer).

`--private NAME` matches /proc comm, the executable name, X11 WM_CLASS or the
AT-SPI application name; two running instances are refused (use `pid:N`).
The client sends `platform: "linux"` in session.create (the core derives it
from the client name).

### GNOME Wayland runtime smoke

The automated Linux E2E currently runs on X11 under Xvfb. To exercise the real
Wayland portal and PipeWire path, log into a GNOME Wayland desktop and run:

```sh
bash clients/linux/scripts/wayland-smoke.sh
```

It needs Rust/Cargo, clang, `pkg-config`, `libpipewire-0.3-dev`, `python3-gi`,
`gir1.2-gtk-3.0`, `xdg-desktop-portal`, and GNOME's ScreenCast and
GlobalShortcuts portal interfaces. The script starts a disposable GTK fixture
and runs three interactive checks. Approve full-screen capture in GNOME's
picker; the Private check asks you to choose the fixture window and confirm
the stop shortcut. When asked, press that shortcut once. The Drive check asks
for keyboard/pointer access; after those dialogs close, focus the fixture's
Name field. The tests assert a PipeWire JPEG arrives, the Private frame is
bound to the fixture, AT-SPI exposes the Name/button but not the secure
Password control or its value, a Background press reaches the fixture, the
stop shortcut reaches the client, and Drive-mode keyboard input reaches the
focused fixture only after portal consent. A declined portal request or
missing capability is a failed check.

This smoke does not validate RemoteDesktop pointer input, multi-monitor
selection, behavior after disconnecting a monitor, portal-denial behavior, or
AppImage startup. Record those manually on the same GNOME machine before
marking P0 complete:

1. Record distro/version, GNOME Shell version, portal backend/version, and
   whether the session is Wayland.
2. Run the AppImage from `make appimage-linux` and confirm its window opens;
   close it and confirm its bundled brain also exits.
3. With two displays attached, grant screen sharing and verify the selected
   display and its dimensions; repeat with the other display and disconnect
   one display during a session. Confirm capture stops safely if the stream
   disappears.
4. In Drive mode, grant RemoteDesktop access and perform one harmless pointer
   action in the fixture. Confirm it is delivered only after portal consent.
   Test cancellation and confirm no action is sent.
5. In Private mode, verify the picker selection, button press, secure-field
   omission, and confirmed stop shortcut. Decline each portal prompt once and
   confirm the run exits without capture or input.
6. Save the command output and the observations above alongside the runtime
   validation record. Do not record screenshot contents or fixture secrets.

What has run where:

- macOS: every pure part (pixels and JPEG, window ownership, paint tracking,
  the AT-SPI walk over a scripted bus, key maps, XInput2 mapping, portal
  parsing, target resolution, the stop-monitor rule) is unit-tested;
  `make check-linux` type-checks and clippy-checks all Linux code except the
  `pipewire` module.
- Real Linux (Ubuntu 24.04, Xvfb, throwaway machine): `scripts/e2e.sh`
  passes, and `pw.rs` type-checks against libpipewire. The opt-in
  `scripts/wayland-smoke.sh` now exercises real GNOME Wayland portals, but has
  not yet run on a real GNOME desktop. RemoteDesktop pointer, multi-monitor,
  portal denial, and AppImage desktop launch still need the manual checks above.
- Wayland Private mode: the portal does not say which process owns the
  window the user picked, so the binding is the user's pick in the dialog.

The AppImage script remaps build paths in the binary (`--remap-path-prefix`),
drops pip's `direct_url.json`, and fails if the home or repo path appears in
the client, the brain or its metadata.

Dependencies are pinned exactly in `Cargo.toml` and fixed with checksums in
`Cargo.lock`; build with `--locked`. Add one only pinned, with a reason.
Linux: `x11rb` 0.13.2, `zbus` 5.13.2 (pure Rust), `jpeg-encoder` 0.6.1 (pure
Rust, all OSes), `pipewire` 0.9.2 (optional, needs libpipewire-0.3 and clang).
