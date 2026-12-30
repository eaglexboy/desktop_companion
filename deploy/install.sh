#!/usr/bin/env bash
# One-time (and safely re-runnable) setup: checks for required binaries,
# seeds config.toml and the appearance catalogs, installs the KWin
# presence adapter, and installs the systemd units with their @REPO_ROOT@/
# @VENV_PYTHON@ placeholders substituted for real paths.
#
# Does NOT build the Python venv -- that's deploy/sync_pip.sh's own job,
# run separately (its docstring explains why: this project's venv lives
# and runs from storage.workspace_dir directly, which is commonly a
# *different* path from this repo checkout).
#
# Usage: deploy/install.sh

set -euo pipefail

REPO_ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
CONFIG_DIR="${XDG_CONFIG_HOME:-$HOME/.config}/deskmate"
CONFIG_FILE="${DESKMATE_CONFIG_FILE:-$CONFIG_DIR/config.toml}"

echo "=========================================================="
echo " Deskmate install.sh"
echo "=========================================================="

# --- 1. Dependency checks -------------------------------------------------------
#
# Error messages deliberately mirror the ones already in brain/voice/tts_local.py
# and brain/voice/lipsync.py, rather than inventing new wording for the same
# facts twice.

missing=0

check_apt_binary() {
    local bin="$1" pkg="$2"
    if command -v "$bin" >/dev/null 2>&1; then
        echo "-- found $bin: $(command -v "$bin")"
    else
        echo "!! '$bin' not found. Install it with: sudo apt install $pkg" >&2
        missing=1
    fi
}

check_apt_binary blender blender
check_apt_binary bwrap bubblewrap
check_apt_binary slirp4netns slirp4netns
check_apt_binary strace strace

config_value() {
    # Reads one dotted key (e.g. "storage.workspace_dir") out of config.toml;
    # prints nothing (not an error) if the file or key doesn't exist yet --
    # callers check for an empty result themselves.
    [ -f "$CONFIG_FILE" ] || return 0
    python3 - "$CONFIG_FILE" "$1" <<'PYEOF' 2>/dev/null || true
import sys, tomllib
with open(sys.argv[1], "rb") as f:
    data = tomllib.load(f)
for key in sys.argv[2].split("."):
    data = data.get(key, {}) if isinstance(data, dict) else {}
if isinstance(data, str):
    print(data)
PYEOF
}

# --- LLM setup (required at install time): see brain/llm_setup.py's
# own docstring for why the Admin app's first-run page is still the way to add a
# cloud provider or fix a mistake later -- but finishing a fresh install with
# config.toml still pointed at config.example.toml's placeholder [llm.local]
# values, discovered only once the Admin app is opened later, is the same class
# of silent non-functional-install gap docs/ADR_WINDOWS_PORT.md already found and
# fixed once for storage.workspace_dir/deploy_dir. brain/llm_setup_cli.py is the
# one place that actually calls test_local/save_local (the same code the Admin
# app's own page uses) -- this only wraps it for a console, and only when a
# python with `brain` importable actually exists yet (deploy/sync_pip.sh's job,
# not this script's -- see the header above), since this script's own ordering
# allows install.sh to run before that venv exists at all.
llm_brain_importable() {
    [ -n "$VENV_PYTHON" ] && "$VENV_PYTHON" -c "import brain" >/dev/null 2>&1
}

set_deskmate_local_llm() {
    if ! llm_brain_importable; then
        echo "!! no python with 'brain' importable yet -- run deploy/sync_pip.sh first, then re-run" >&2
        echo "   install.sh. The local LLM is required; it cannot be set up without one." >&2
        exit 1
    fi
    echo ""
    echo "-- Local LLM (required): deskmate needs a running OpenAI-compatible server"
    echo "   (vLLM, Ollama, LM Studio, ...) to answer anything at all."
    read -r -p "   Base URL (e.g. http://127.0.0.1:8000/v1): " LLM_BASE_URL
    if [ -z "$LLM_BASE_URL" ]; then
        echo "!! No LLM base URL given -- deskmate cannot function without one. Installation aborted;" >&2
        echo "   re-run once you have a server (or its address) ready." >&2
        exit 1
    fi
    read -r -p "   Model name (exactly as the server reports it): " LLM_MODEL
    if [ -z "$LLM_MODEL" ]; then
        echo "!! No LLM model name given -- deskmate cannot function without one. Installation aborted;" >&2
        echo "   re-run once you have this ready." >&2
        exit 1
    fi
    read -r -p "   API key (optional -- blank if the server needs none): " LLM_API_KEY

    echo "-- testing $LLM_BASE_URL ..."
    local test_args=(-m brain.llm_setup_cli test-local --base-url "$LLM_BASE_URL" --model "$LLM_MODEL")
    [ -n "$LLM_API_KEY" ] && test_args+=(--api-key "$LLM_API_KEY")
    local test_result
    test_result="$("$VENV_PYTHON" "${test_args[@]}")"
    if echo "$test_result" | python3 -c 'import json,sys; sys.exit(0 if json.load(sys.stdin)["ok"] else 1)'; then
        echo "-- the server answered; looks good"
    else
        echo "!! Could not reach/validate $LLM_BASE_URL ($(echo "$test_result" | python3 -c 'import json,sys; print(json.load(sys.stdin).get("error",""))')). Saving it anyway --" >&2
        echo "   the server may just not be running yet; fix it in the Admin app's first-run page" >&2
        echo "   once it is, or re-run this installer." >&2
    fi

    local save_args=(-m brain.llm_setup_cli save-local --config "$CONFIG_FILE" --base-url "$LLM_BASE_URL" --model "$LLM_MODEL")
    [ -n "$LLM_API_KEY" ] && save_args+=(--api-key "$LLM_API_KEY")
    local save_result
    save_result="$("$VENV_PYTHON" "${save_args[@]}")"
    if ! echo "$save_result" | python3 -c 'import json,sys; sys.exit(0 if json.load(sys.stdin)["ok"] else 1)'; then
        echo "!! Could not save the local LLM config ($(echo "$save_result" | python3 -c 'import json,sys; print(json.load(sys.stdin).get("error",""))')). Installation aborted." >&2
        exit 1
    fi
    echo "-- saved local LLM config to $CONFIG_FILE"
}

set_deskmate_classifier_llm() {
    echo ""
    echo "-- Router LLM (optional): a small/fast model used only to decide whether a"
    echo "   message needs a stronger cloud model. Blank reuses the local LLM above"
    echo "   (config.toml's own default -- see [llm.routing.classifier])."
    read -r -p "   Base URL (optional): " ROUTER_BASE_URL
    read -r -p "   Model name (optional): " ROUTER_MODEL
    if [ -z "$ROUTER_BASE_URL" ] && [ -z "$ROUTER_MODEL" ]; then
        return 0
    fi
    local save_result
    save_result="$("$VENV_PYTHON" -m brain.llm_setup_cli save-classifier --config "$CONFIG_FILE" --base-url "$ROUTER_BASE_URL" --model "$ROUTER_MODEL")"
    if echo "$save_result" | python3 -c 'import json,sys; sys.exit(0 if json.load(sys.stdin)["ok"] else 1)'; then
        echo "-- saved router LLM config to $CONFIG_FILE"
    else
        echo "!! Could not save the router LLM config; leaving it at its default (reuses the local LLM)." >&2
    fi
}

WORKSPACE_DIR="$(config_value storage.workspace_dir)"
VENV_PYTHON=""
if [ -n "$WORKSPACE_DIR" ] && [ -x "$WORKSPACE_DIR/.venv/bin/python3" ]; then
    VENV_PYTHON="$WORKSPACE_DIR/.venv/bin/python3"
fi

# Piper is the offline TTS fallback regardless of whether a remote engine is
# configured (brain/voice/tts.py's own module docstring: "Piper remains the
# offline fallback either way") -- without it, every reply silently loses
# its voice the moment the configured remote fails, or whenever none is
# configured at all (brain/pipeline.py's _speak only ever shows the text
# then; it never has anything to actually play). Installed in place when
# missing, not just warned about: sync_pip.sh only adds packages to an
# existing venv, it never wipes one, so this is safe on a re-run too (e.g.
# piper-tts was added as a dependency after this machine's venv was first
# built). Only warns, same as before, when there is no venv yet at all to
# install into -- that first build is still deploy/sync_pip.sh's own job,
# not this script's (see the header above).
if command -v piper >/dev/null 2>&1 || { [ -n "$VENV_PYTHON" ] && [ -x "$(dirname "$VENV_PYTHON")/piper" ]; }; then
    echo "-- found piper"
elif [ -z "$VENV_PYTHON" ]; then
    echo "!! 'piper' not found, and no project venv exists yet to install it into -- run:" >&2
    echo "   deploy/sync_pip.sh -e '.[dev,voice]' (builds the venv too), then re-run install.sh" >&2
    missing=1
else
    echo "-- 'piper' not found in the project venv; installing it now: deploy/sync_pip.sh -e '.[dev,voice]'"
    if DESKMATE_CONFIG_FILE="$CONFIG_FILE" "$REPO_ROOT/deploy/sync_pip.sh" -e ".[dev,voice]"; then
        if [ -x "$(dirname "$VENV_PYTHON")/piper" ]; then
            echo "-- piper installed"
        else
            echo "!! sync_pip.sh succeeded but piper is still missing afterward -- check its output above." >&2
            missing=1
        fi
    else
        echo "!! installing piper failed (see output above) -- run it yourself:" >&2
        echo "   deploy/sync_pip.sh -e '.[dev,voice]'" >&2
        missing=1
    fi
fi

RHUBARB_BIN="$(config_value voice.rhubarb_bin)"
[ -n "$RHUBARB_BIN" ] || RHUBARB_BIN="rhubarb"
if command -v "$RHUBARB_BIN" >/dev/null 2>&1 || [ -x "$RHUBARB_BIN" ]; then
    echo "-- found rhubarb: $RHUBARB_BIN"
else
    echo "!! rhubarb not found at '$RHUBARB_BIN'. No apt/pip package exists for it --" >&2
    echo "   download a release from https://github.com/DanielSWolf/rhubarb-lip-sync/releases," >&2
    echo "   extract it anywhere, and set voice.rhubarb_bin in config.toml to its path." >&2
    missing=1
fi

if [ "$missing" -ne 0 ]; then
    echo "--------------------------------------------------------------"
    echo " One or more dependencies are missing (see '!!' lines above)."
    echo " Continuing with the rest of setup regardless -- fix these"
    echo " before actually running the daemon."
    echo "--------------------------------------------------------------"
fi

# --- 2. Seed config.toml --------------------------------------------------------

mkdir -p "$CONFIG_DIR"
if [ -f "$CONFIG_FILE" ]; then
    echo "-- config already exists at $CONFIG_FILE, leaving it alone"
else
    cp "$REPO_ROOT/config.example.toml" "$CONFIG_FILE"
    echo "-- seeded $CONFIG_FILE from config.example.toml -- edit it before running the daemon"

    set_deskmate_local_llm
    set_deskmate_classifier_llm
fi

# --- 3. Seed appearance catalogs ------------------------------------------------

DEPLOY_DIR="$(config_value storage.deploy_dir)"
if [ -n "$DEPLOY_DIR" ]; then
    CATALOGS_DIR="$DEPLOY_DIR/assets/catalogs"
    mkdir -p "$CATALOGS_DIR"
    for f in templates_catalog.json wardrobe_catalog.json; do
        if [ -f "$CATALOGS_DIR/$f" ]; then
            echo "-- $CATALOGS_DIR/$f already seeded, leaving it alone"
        else
            cp "$REPO_ROOT/brain/appearance/catalogs_seed/$f" "$CATALOGS_DIR/$f"
            echo "-- seeded $CATALOGS_DIR/$f"
        fi
    done
else
    echo "!! storage.deploy_dir not resolvable from $CONFIG_FILE -- skipping catalog seeding" >&2
fi

# --- 4. Install the KWin presence adapter --------------------------------------

if command -v kpackagetool6 >/dev/null 2>&1; then
    if kpackagetool6 --type KWin/Script --show deskmate-presence >/dev/null 2>&1; then
        echo "-- KWin adapter already installed; upgrading"
        kpackagetool6 --type KWin/Script --upgrade "$REPO_ROOT/adapters/kwin/"
    else
        kpackagetool6 --type KWin/Script --install "$REPO_ROOT/adapters/kwin/"
    fi
    echo "-- enable it with:"
    echo "     kwriteconfig6 --file kwinrc --group Plugins --key deskmate-presenceEnabled true"
    echo "     busctl --user call org.kde.KWin /KWin org.kde.KWin reconfigure"
else
    echo "!! kpackagetool6 not found -- skipping KWin adapter installation (not on KDE Plasma?)" >&2
fi

# --- 5. Install systemd units, substituting placeholders -----------------------

SYSTEMD_USER_DIR="${XDG_CONFIG_HOME:-$HOME/.config}/systemd/user"
mkdir -p "$SYSTEMD_USER_DIR"

if [ -z "$VENV_PYTHON" ]; then
    echo "!! no venv python found at \$workspace_dir/.venv/bin/python3 -- deskmate-brain.service" >&2
    echo "   will be installed with an empty @VENV_PYTHON@ substitution. Run deploy/sync_pip.sh" >&2
    echo "   and re-run install.sh, or fix it by hand afterward." >&2
fi

for unit in deskmate-brain.service deskmate-overlay.service deskmate-status.service deskmate-resources-agent.service deskmate-backup.service deskmate-backup.timer; do
    SRC="$REPO_ROOT/deploy/systemd/$unit"
    if [ ! -f "$SRC" ]; then
        echo "!! $SRC missing, skipping" >&2
        continue
    fi
    sed -e "s|@REPO_ROOT@|$REPO_ROOT|g" -e "s|@VENV_PYTHON@|$VENV_PYTHON|g" "$SRC" > "$SYSTEMD_USER_DIR/$unit"
    echo "-- installed $SYSTEMD_USER_DIR/$unit"
done

# --- 6. Install the WirePlumber rule that gives the overlay its own volume ------
#
# Qt tags the overlay's audio with the shared "music" role, so its saved volume
# collided with Spotify and other music apps. See the comments in the file.

WIREPLUMBER_DROPIN_DIR="${XDG_CONFIG_HOME:-$HOME/.config}/wireplumber/wireplumber.conf.d"
mkdir -p "$WIREPLUMBER_DROPIN_DIR"
cp "$REPO_ROOT/deploy/wireplumber/50-deskmate-overlay.conf" "$WIREPLUMBER_DROPIN_DIR/50-deskmate-overlay.conf"
echo "-- installed $WIREPLUMBER_DROPIN_DIR/50-deskmate-overlay.conf"
echo "   takes effect after: systemctl --user restart wireplumber"

systemctl --user daemon-reload
echo "-- ran: systemctl --user daemon-reload"

# --- 7. Admin app URL, log tailing, and the auto-start question ----------------

STATUS_HOST="$(config_value status.host)"; STATUS_HOST="${STATUS_HOST:-127.0.0.1}"
STATUS_PORT="$(config_value status.port)"; STATUS_PORT="${STATUS_PORT:-8780}"
echo "-- Admin app: http://$STATUS_HOST:$STATUS_PORT/"
echo "-- the Admin app asks for an access token once per browser. Show it with:"
echo "     ${VENV_PYTHON:-python3} -m brain.auth"

LOG_DIR="$CONFIG_DIR/logs"
echo "-- each process logs to its own rotating file under $LOG_DIR/ (brain.log, status.log, ...)."
echo "   Tail one live, the same way journalctl -f would: tail -f $LOG_DIR/brain.log"
echo "   or follow a unit's own journal directly: journalctl --user -u deskmate-brain -f"

OVERLAY_BUILT=0
[ -x "$REPO_ROOT/overlay/build/deskmate_overlay" ] && OVERLAY_BUILT=1
RESOURCES_AGENT_READY=0
[ -f "$CONFIG_DIR/resources-agent.toml" ] && RESOURCES_AGENT_READY=1

ENABLE_NOW="n"
if [ -t 0 ]; then
    read -r -p "-- Enable auto-start at login now? [y/N] " ENABLE_NOW
fi
if [ "$ENABLE_NOW" = "y" ] || [ "$ENABLE_NOW" = "Y" ]; then
    UNITS="deskmate-brain.service deskmate-status.service deskmate-backup.timer"
    [ "$OVERLAY_BUILT" -eq 1 ] && UNITS="$UNITS deskmate-overlay.service"
    [ "$RESOURCES_AGENT_READY" -eq 1 ] && UNITS="$UNITS deskmate-resources-agent.service"
    systemctl --user enable --now $UNITS
    echo "-- enabled and started: $UNITS"
    [ "$OVERLAY_BUILT" -eq 0 ] && echo "   (deskmate-overlay.service skipped -- overlay/build/deskmate_overlay not built yet; enable it by hand once it is)"
    [ "$RESOURCES_AGENT_READY" -eq 0 ] && echo "   (deskmate-resources-agent.service skipped -- no resources-agent.toml yet: docs/SPEC_RESOURCE_SIDECAR.md)"
else
    echo "-- not enabled. Do it yourself later with:"
    echo "     systemctl --user enable --now deskmate-brain.service deskmate-status.service deskmate-backup.timer"
    echo "   (deskmate-overlay.service once overlay/build/deskmate_overlay has been built;"
    echo "    deskmate-resources-agent.service once you have written resources-agent.toml: docs/SPEC_RESOURCE_SIDECAR.md)"
fi

if [ -n "$DEPLOY_DIR" ] && compgen -G "$DEPLOY_DIR/personalities/*/personality.json" >/dev/null; then
    echo "-- personalities already exist; edit them on the Admin app's Personalities page"
else
    echo "-- a default personality is created for you the first time the brain starts. Go to the"
    echo "   Admin app's Personalities page to set its temperament, or to create another."
fi

echo "=========================================================="
echo " install.sh complete."
echo "=========================================================="
