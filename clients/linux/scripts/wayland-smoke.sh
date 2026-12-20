#!/usr/bin/env bash
set -euo pipefail

repo_root="$(cd "$(dirname "${BASH_SOURCE[0]}")/../../.." && pwd)"
cd "$repo_root"

if [[ "$(uname -s)" != Linux ]]; then
    echo "error: run this from a Linux desktop session" >&2
    exit 2
fi
if [[ "${XDG_SESSION_TYPE:-}" != wayland || -z "${WAYLAND_DISPLAY:-}" ]]; then
    echo "error: log into a Wayland session first (XDG_SESSION_TYPE=wayland and WAYLAND_DISPLAY are required)" >&2
    exit 2
fi
if [[ "${XDG_CURRENT_DESKTOP:-}" != *GNOME* && "${XDG_CURRENT_DESKTOP:-}" != *gnome* ]]; then
    echo "error: P0 runtime validation requires a GNOME desktop session; got ${XDG_CURRENT_DESKTOP:-unset}" >&2
    exit 2
fi
for command in cargo python3 gdbus pkg-config clang; do
    command -v "$command" >/dev/null || { echo "error: missing command: $command" >&2; exit 2; }
done
python3 -c 'import gi; gi.require_version("Gtk", "3.0")' || {
    echo "error: install python3-gi and gir1.2-gtk-3.0" >&2
    exit 2
}
pkg-config --exists libpipewire-0.3 || {
    echo "error: install libpipewire-0.3-dev and pkg-config" >&2
    exit 2
}
gdbus introspect --session --dest org.freedesktop.portal.Desktop \
    --object-path /org/freedesktop/portal/desktop >/dev/null || {
    echo "error: xdg-desktop-portal is not available on the session bus" >&2
    exit 2
}
portal_interfaces="$(gdbus introspect --session --dest org.freedesktop.portal.Desktop \
    --object-path /org/freedesktop/portal/desktop)"
for interface in ScreenCast GlobalShortcuts; do
    if ! grep -q "org.freedesktop.portal.$interface" <<<"$portal_interfaces"; then
        echo "error: this portal backend does not expose $interface" >&2
        exit 2
    fi
done

tmp_dir="$(mktemp -d)"
fixture_pid=""
cleanup() {
    if [[ -n "$fixture_pid" ]]; then
        kill "$fixture_pid" 2>/dev/null || true
        wait "$fixture_pid" 2>/dev/null || true
    fi
    rm -rf "$tmp_dir"
}
trap cleanup EXIT INT TERM

status_file="$tmp_dir/fixture.json"
GDK_BACKEND=wayland GTK_A11Y=atspi NO_AT_BRIDGE=0 \
    python3 clients/linux/fixtures/gtk_fixture.py "$status_file" \
    --name openskydive-wayland-fixture >"$tmp_dir/fixture.log" 2>&1 &
fixture_pid=$!

for _ in $(seq 1 100); do
    if [[ -s "$status_file" ]]; then
        break
    fi
    if ! kill -0 "$fixture_pid" 2>/dev/null; then
        cat "$tmp_dir/fixture.log" >&2
        echo "error: GTK Wayland fixture exited before becoming ready" >&2
        exit 1
    fi
    sleep 0.1
done
if [[ ! -s "$status_file" ]]; then
    cat "$tmp_dir/fixture.log" >&2
    echo "error: timed out waiting for the GTK Wayland fixture" >&2
    exit 1
fi

echo "The tests open real GNOME portal dialogs. Approve the full-screen source, then the fixture window."
echo "When prompted, confirm the displayed global stop shortcut; after Private-mode checks, press it once."
echo "For the Drive check, approve keyboard/pointer access and focus the fixture Name field when prompted."
echo "The tests check portal capture, window ownership, AT-SPI privacy, Background and Drive actions, and stop delivery."
export OPENSKYDIVE_WAYLAND_E2E=1
export OPENSKYDIVE_WAYLAND_FIXTURE_STATUS="$status_file"
cargo test --locked --manifest-path clients/Cargo.toml \
    -p openskydive-linux --features pipewire --test wayland_e2e \
    gnome_wayland_full_screen_portal_returns_a_jpeg -- --exact --nocapture
cargo test --locked --manifest-path clients/Cargo.toml \
    -p openskydive-linux --features pipewire --test wayland_e2e \
    gnome_wayland_private_window_background_action_and_stop_shortcut_work -- --exact --nocapture
cargo test --locked --manifest-path clients/Cargo.toml \
    -p openskydive-linux --features pipewire --test wayland_e2e \
    gnome_wayland_remote_desktop_types_only_after_portal_consent -- --exact --nocapture

echo "Wayland runtime smoke passed. Complete the manual checklist in clients/README.md for multi-monitor and AppImage coverage."
