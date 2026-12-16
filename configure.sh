#!/bin/bash
# Interactive configurator for spe-remote's config.yaml.
#
# - On a Raspberry Pi (or anywhere /dev/serial/by-id exists) it lists the
#   stable serial-port aliases and lets you pick the right one.
# - It then asks which radio drives the orchestrated TUNE + band sweep:
#   a FlexRadio (SmartSDR), a SunSDR / ExpertSDR3 (TCI), or none.
# - With a tune radio set, it asks for the band plan (tuning ranges) the
#   band sweep keeps to: Region 1, 2 or 3, India (VU), or none.
# - Last, it offers the optional raw-TCP pass-through port for apps written
#   for a directly attached amp (AetherSDR, SmartSDR for Mac).
# - Existing values are offered as defaults: press Enter to keep them. So
#   re-running this never loses the port, the radio's IP or the TCP port
#   you set before.
# - Nothing is written until you've seen a diff and confirmed.
#
# Run it directly any time:   ./configure.sh
# setup.sh runs it on first install; install-service.sh --update runs it too.
set -e

DIR="$(cd "$(dirname "$0")" && pwd)"
cd "$DIR"

PY="$DIR/venv/bin/python"
[ -x "$PY" ] || PY="$(command -v python3 || true)"
if [ -z "$PY" ]; then
    echo "Python not found (run ./setup.sh first to create the venv)." >&2
    exit 1
fi
TOOL="$DIR/configtool.py"

# Read a current value from config.yaml (empty string if unset/missing).
cur() { "$PY" "$TOOL" get "$1" 2>/dev/null || true; }

# ask_int VAR "prompt" default lo hi
# Ask for a whole number from lo to hi; Enter keeps the default. Asks again
# on anything else, so a typo never reaches configtool.py.
ask_int() {
    local _var="$1" _prompt="$2" _def="$3" _lo="$4" _hi="$5" _ans
    while :; do
        read -rp "$_prompt [$_def]: " _ans || exit 1
        _ans="${_ans:-$_def}"
        if [[ "$_ans" =~ ^[0-9]+$ ]] && [ "$((10#$_ans))" -ge "$_lo" ] \
            && [ "$((10#$_ans))" -le "$_hi" ]; then
            printf -v "$_var" '%s' "$((10#$_ans))"
            return
        fi
        echo "    Enter a whole number from $_lo to $_hi."
    done
}

# ask_host VAR "prompt" default
# Ask for a host name or IP address (one word); Enter keeps the default.
ask_host() {
    local _var="$1" _prompt="$2" _def="$3" _ans
    while :; do
        read -rp "$_prompt [$_def]: " _ans || exit 1
        _ans="${_ans:-$_def}"
        if [ -n "$_ans" ] && [[ ! "$_ans" =~ [[:space:]\"\'] ]]; then
            printf -v "$_var" '%s' "$_ans"
            return
        fi
        echo "    Enter one host name or IP address, with no spaces or quotes."
    done
}

# ask_yn "prompt" default(true|false)  -> prints true or false
ask_yn() {
    local _prompt="$1" _def="$2" _hint="y/N" _ans
    [ "$_def" = "true" ] && _hint="Y/n"
    read -rp "$_prompt [$_hint] " _ans || exit 1
    case "${_ans:-}" in
        '') echo "$_def" ;;
        [Yy]*) echo "true" ;;
        *) echo "false" ;;
    esac
}

echo "=== spe-remote configuration ==="
echo

# ---------------------------------------------------------------------------
# Serial port
# ---------------------------------------------------------------------------
cur_port="$(cur serial.port)"
new_port="$cur_port"
# Stable per-device aliases live here on Linux/Raspberry Pi OS. Overridable
# via SPE_BYID_DIR so the flow can be exercised off-Pi.
BYID="${SPE_BYID_DIR:-/dev/serial/by-id}"

if [ -d "$BYID" ] && [ -n "$(ls -A "$BYID" 2>/dev/null)" ]; then
    echo "Serial devices found under $BYID:"
    ports=()
    while IFS= read -r p; do
        [ -n "$p" ] && ports+=("$p")
    done < <(ls -1 "$BYID" 2>/dev/null)

    i=1
    for p in "${ports[@]}"; do
        echo "  $i) $BYID/$p"
        i=$((i + 1))
    done
    echo "  m) enter a path manually"
    echo "  k) keep current  [${cur_port:-none}]"
    read -rp "Select the amplifier's serial port [k]: " sel
    case "$sel" in
        '' | k | K) new_port="$cur_port" ;;
        m | M) read -rp "  Serial port path: " new_port ;;
        *)
            if [ "$sel" -ge 1 ] 2>/dev/null && [ "$sel" -le "${#ports[@]}" ] 2>/dev/null; then
                new_port="$BYID/${ports[$((sel - 1))]}"
            else
                echo "  Invalid selection; keeping current."
                new_port="$cur_port"
            fi
            ;;
    esac
else
    # Not a Pi / no by-id aliases — accept a manual path, defaulting to current.
    echo "(No $BYID devices detected — not a Pi, or no USB serial adapter plugged in.)"
    read -rp "Serial port path [${cur_port}]: " ans
    new_port="${ans:-$cur_port}"
fi
echo "  -> serial port: ${new_port:-<unset>}"
echo

# ---------------------------------------------------------------------------
# Tune radio (optional): Flex, SunSDR/TCI or none
# ---------------------------------------------------------------------------
cur_kind="$(cur radio.kind)"
cur_flex_enabled="$(cur flex.enabled)"
if [ -z "$cur_kind" ]; then
    # A config from before radio.kind existed: an enabled Flex meant
    # kind=flex. The server reads such a file the same way.
    if [ "$cur_flex_enabled" = "true" ]; then cur_kind="flex"; else cur_kind="none"; fi
fi
case "$cur_kind" in flex | tci | none) ;; *) cur_kind="none" ;; esac

cur_flex_host="$(cur flex.host)"
cur_flex_port="$(cur flex.port)"; cur_flex_port="${cur_flex_port:-4992}"
cur_flex_slice="$(cur flex.slice_rx)"; cur_flex_slice="${cur_flex_slice:-0}"
cur_flex_power="$(cur flex.tune_power_watts)"; cur_flex_power="${cur_flex_power:-10}"

cur_tci_host="$(cur tci.host)"; cur_tci_host="${cur_tci_host:-127.0.0.1}"
cur_tci_port="$(cur tci.port)"; cur_tci_port="${cur_tci_port:-50001}"
cur_tci_trx="$(cur tci.trx)"; cur_tci_trx="${cur_tci_trx:-0}"
cur_tci_mode="$(cur tci.mode)"; cur_tci_mode="${cur_tci_mode:-CW}"
cur_tci_drive="$(cur tci.tune_drive)"; cur_tci_drive="${cur_tci_drive:-0}"

echo "Orchestrated TUNE + band sweep keys a clean carrier on one radio while"
echo "the SPE's ATU tunes. This is OPTIONAL: the amplifier works fine without"
echo "it. The web dashboard and MacExpert can also change this later."
echo "  1) FlexRadio 6000 series (SmartSDR)"
echo "  2) SunSDR / ExpertSDR3 (TCI)"
echo "  3) none"
read -rp "Tune radio [current: $cur_kind]: " ksel
case "$ksel" in
    '') new_kind="$cur_kind" ;;
    1 | flex | Flex | FLEX) new_kind="flex" ;;
    2 | tci | TCI | sunsdr | SunSDR) new_kind="tci" ;;
    3 | none | None | NONE) new_kind="none" ;;
    *)
        echo "  Invalid selection; keeping $cur_kind."
        new_kind="$cur_kind"
        ;;
esac

if [ "$new_kind" = "flex" ]; then
    echo "  (Leave the IP blank to auto-discover the radio via SmartSDR UDP broadcast.)"
    while :; do
        read -rp "  Flex radio IP [${cur_flex_host}]: " fh
        # Empty input keeps the current value; type the word 'auto' to clear it.
        if [ -z "$fh" ]; then
            new_flex_host="$cur_flex_host"
        elif [ "$fh" = "auto" ] || [ "$fh" = "AUTO" ]; then
            new_flex_host=""
        elif [[ "$fh" =~ [[:space:]\"\'] ]]; then
            echo "    Enter one IP address or host name, with no spaces or quotes."
            continue
        else
            new_flex_host="$fh"
        fi
        break
    done
    ask_int new_flex_port "  SmartSDR TCP port" "$cur_flex_port" 1 65535
    ask_int new_flex_slice "  Slice to drive (0-7)" "$cur_flex_slice" 0 7
    ask_int new_flex_power "  Tune carrier power, watts (the SPE wants 2-15)" "$cur_flex_power" 1 100
    echo "  -> Flex: host=${new_flex_host:-<auto-discover>} port=${new_flex_port}" \
        "slice=${new_flex_slice} power=${new_flex_power}W"
elif [ "$new_kind" = "tci" ]; then
    echo "  (TCI must be enabled in ExpertSDR3; give the IP of the PC it runs on.)"
    ask_host new_tci_host "  TCI host" "$cur_tci_host"
    ask_int new_tci_port "  TCI port" "$cur_tci_port" 1 65535
    ask_int new_tci_trx "  TRX to key (0 or 1)" "$cur_tci_trx" 0 1
    while :; do
        read -rp "  Mode on the tuned TRX [${cur_tci_mode}]: " tm
        tm="$(echo "${tm:-$cur_tci_mode}" | tr '[:lower:]' '[:upper:]')"
        if [[ "$tm" =~ ^[A-Z0-9]{1,10}$ ]]; then
            new_tci_mode="$tm"
            break
        fi
        echo "    Enter a mode name of up to 10 letters or digits, such as CW or AM."
    done
    ask_int new_tci_drive "  Tune drive, percent (0 = leave it to ExpertSDR)" "$cur_tci_drive" 0 100
    echo "  -> SunSDR/TCI: host=${new_tci_host} port=${new_tci_port} trx=${new_tci_trx}" \
        "mode=${new_tci_mode} drive=${new_tci_drive}%"
else
    echo "  -> no tune radio (stored Flex and TCI settings kept for later)."
fi
echo

# ---------------------------------------------------------------------------
# Band plan for the sweep (only with a tune radio: no radio, no sweep)
# ---------------------------------------------------------------------------
region_label() {
    case "$1" in
        r1) echo "IARU Region 1" ;;
        r2) echo "IARU Region 2" ;;
        r3) echo "IARU Region 3" ;;
        vu) echo "India (VU)" ;;
        *) echo "none" ;;
    esac
}
cur_region_raw="$(cur sweep.region)"
cur_region="$(echo "$cur_region_raw" | tr '[:upper:]' '[:lower:]')"
case "$cur_region" in
    r1 | 1 | region1) cur_region="r1" ;;
    r2 | 2 | region2) cur_region="r2" ;;
    r3 | 3 | region3) cur_region="r3" ;;
    vu | india | in) cur_region="vu" ;;
    *) cur_region="none" ;;
esac
new_region="$cur_region"
sweep_changes=()
if [ "$new_kind" != "none" ]; then
    cur_limits="$(cur sweep.limits_khz)"
    echo "The band sweep tunes the SPE manual's sub-band points across a band."
    echo "A band plan keeps it to the part of each band you use, so tuning is"
    echo "quicker. These are tuning ranges, not your licence: you stay"
    echo "responsible for transmitting only where you may. (kHz; the other"
    echo "bands are the same in every plan.)"
    echo "  1) IARU Region 1   160m 1810-2000  80m 3500-3800  40m 7000-7200  6m 50-54 MHz"
    echo "  2) IARU Region 2   160m 1800-2000  80m 3500-4000  40m 7000-7300  6m 50-54 MHz"
    echo "  3) IARU Region 3   160m 1800-2000  80m 3500-3900  40m 7000-7200  6m 50-54 MHz"
    echo "  4) India (VU)      160m 1800-2000  80m 3500-3700  40m 7000-7200  6m 50-54 MHz"
    echo "  5) none            full ham-band edges (80m to 4000, 40m to 7300)"
    echo "  For other ranges, add sweep.limits_khz to config.yaml"
    echo "  (README \"Band table\")."
    if [ -n "$cur_limits" ]; then
        echo "  config.yaml also has sweep.limits_khz ($cur_limits);"
        echo "  those bands keep those limits whatever you pick here."
    fi
    read -rp "Band plan [current: $(region_label "$cur_region")]: " rsel
    case "$(echo "$rsel" | tr '[:upper:]' '[:lower:]')" in
        '') new_region="$cur_region" ;;
        1 | r1) new_region="r1" ;;
        2 | r2) new_region="r2" ;;
        3 | r3) new_region="r3" ;;
        4 | vu | india) new_region="vu" ;;
        5 | none) new_region="none" ;;
        *)
            echo "  Invalid selection; keeping $(region_label "$cur_region")."
            new_region="$cur_region"
            ;;
    esac
    echo "  -> band plan: $(region_label "$new_region")"
    echo
    # Write it when it is a band plan, or when the file already has a
    # region line (to set it to none). No region line + none = nothing to
    # write: an absent region already means none.
    if [ "$new_region" != "none" ] || [ -n "$cur_region_raw" ]; then
        sweep_changes=("sweep.region=$new_region")
    fi
fi

# ---------------------------------------------------------------------------
# Raw-TCP pass-through (optional)
# ---------------------------------------------------------------------------
cur_tcp_enabled="$(cur tcp.enabled)"
cur_tcp_host="$(cur tcp.host)"; cur_tcp_host="${cur_tcp_host:-0.0.0.0}"
cur_tcp_port="$(cur tcp.port)"; cur_tcp_port="${cur_tcp_port:-4002}"
cur_tcp_off="$(cur tcp.allow_power_off)"; cur_tcp_off="${cur_tcp_off:-false}"
web_port="$(cur server.port)"; web_port="${web_port:-8888}"

echo "The raw-TCP port is OPTIONAL. It lets apps written for a directly attached"
echo "SPE (AetherSDR, SmartSDR for Mac's Amplifier tool, SPE's own software via a"
echo "virtual COM port) reach the amp through spe-remote. There is no password:"
echo "anyone who can reach the port can send amp commands. Power ON is never"
echo "possible over TCP. See README \"Raw TCP Pass-through\"."
tcp_default="false"
[ "$cur_tcp_enabled" = "true" ] && tcp_default="true"
new_tcp_enabled="$(ask_yn "Enable the raw-TCP port? (current: enabled=${cur_tcp_enabled:-false})" "$tcp_default")"

tcp_changes=()
if [ "$new_tcp_enabled" = "true" ]; then
    while :; do
        ask_int new_tcp_port "  TCP port (the LP-100A server uses 4001)" "$cur_tcp_port" 1 65535
        [ "$new_tcp_port" != "$web_port" ] && break
        echo "    $web_port is the dashboard's own port (server.port); pick another."
    done
    ask_host new_tcp_host "  Listen address (0.0.0.0 = all; 127.0.0.1 or one LAN address to narrow it)" "$cur_tcp_host"
    new_tcp_off="$(ask_yn "  Allow SWITCH OFF from TCP clients? (they can't switch it back on)" "$cur_tcp_off")"
    echo "  -> raw TCP: on, ${new_tcp_host}:${new_tcp_port}, SWITCH OFF $( [ "$new_tcp_off" = "true" ] && echo allowed || echo refused )"
    tcp_changes=(
        "tcp.enabled=true"
        "tcp.host=$new_tcp_host"
        "tcp.port=$new_tcp_port"
        "tcp.allow_power_off=$new_tcp_off"
    )
elif [ -n "$cur_tcp_enabled" ]; then
    # A tcp: section exists: switch it off and keep its other settings.
    echo "  -> raw TCP: off (stored settings kept for later)."
    tcp_changes=("tcp.enabled=false")
else
    # No tcp: section yet: leave config.yaml without one (absent means off).
    echo "  -> raw TCP: off."
fi
echo

# ---------------------------------------------------------------------------
# Diff + confirm
# ---------------------------------------------------------------------------
changes=("serial.port=$new_port" "radio.kind=$new_kind")
# flex.enabled follows radio.kind, the same rule the server applies when a
# client changes the radio live. Not added to a config with no flex: block
# unless Flex was chosen.
if [ "$new_kind" = "flex" ] || [ -n "$cur_flex_enabled" ]; then
    changes+=("flex.enabled=$([ "$new_kind" = "flex" ] && echo true || echo false)")
fi
if [ "$new_kind" = "flex" ]; then
    changes+=(
        "flex.host=$new_flex_host"
        "flex.port=$new_flex_port"
        "flex.slice_rx=$new_flex_slice"
        "flex.tune_power_watts=$new_flex_power"
    )
elif [ "$new_kind" = "tci" ]; then
    changes+=(
        "tci.host=$new_tci_host"
        "tci.port=$new_tci_port"
        "tci.trx=$new_tci_trx"
        "tci.mode=$new_tci_mode"
        "tci.tune_drive=$new_tci_drive"
    )
fi
changes+=(${sweep_changes[@]+"${sweep_changes[@]}"})
changes+=(${tcp_changes[@]+"${tcp_changes[@]}"})

echo "=== Proposed changes to config.yaml ==="
preview="$("$PY" "$TOOL" preview "${changes[@]}")"
echo "$preview"
echo

if [ "$preview" = "(no changes)" ]; then
    echo "config.yaml already matches — nothing to do."
    exit 0
fi

read -rp "Apply these changes to config.yaml? [y/N] " ap
if [[ "$ap" =~ ^[Yy] ]]; then
    "$PY" "$TOOL" write "${changes[@]}"
    echo "config.yaml updated. The running service uses it after a restart"
    echo "(sudo ./install-service.sh --update restarts it for you)."
else
    echo "No changes written."
fi
