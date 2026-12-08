#!/usr/bin/env bash
# MIUI14 / HyperOS (1-4) -> OnePlus, OPPO and Realme auto-porter.
#   ./port.sh --stock <stock-rom> --hyperos <hyperos-rom> [--device <profile>]
# Inputs: URL, zip (payload/raw/super), payload.bin, super.img or an unpacked directory.
# Extracted trees require config/*_fs_config and config/*_file_contexts.
# SDK33 retains donor APEX; --apex-stock supplies SDK34/35/36 system_ext APEX.
# SDK34 GMS donors also use the verified Android 14 my_bigball Google bundle.
# SDK33/34/35 keep SELinux enforcing and enable no-auth boot ADB (shell UID2000).
# Ace 3V SDK33-36 and HyperOS 4 SDK37 use donor-derived no-auth boot ADB with shell UID2000.
# --assemble-only performs assembly and policy compilation, skipping image packing.

set -euo pipefail
HERE="$(cd "$(dirname "$0")" && pwd)"
EROFS_BIN="$HERE/bin/Linux/x86_64"
MKFS="$EROFS_BIN/mkfs.erofs"
EXTRACT="$EROFS_BIN/extract.erofs"
FIXES="$HERE/fixes"
PY="${PYTHON:-python3}"
SIG="palaziks"
# Default camera package for device profiles that use the shared replacement.
DEFAULT_CAMERA_GDRIVE_ID="125kqJ-vq_7pM85MRbny6lFazYHMUn0Yh"

PACK_PARTS=(system system_ext product vendor odm)

log() { printf '%s\n' "$*"; }
die() { printf 'ERROR: %s\n' "$*" >&2; exit 1; }
run() { log "+ $*"; "$@"; }
notify_stage() {
    [ -f "$HERE/scripts/notify.py" ] || return 0
    (cd "$HERE" && "$PY" "$HERE/scripts/notify.py" "$1") || true
}
# run a noisy tool quietly: swallow its output, but dump it if it fails
quiet_run() {
    local lf; lf="$(mktemp)"
    if "$@" >"$lf" 2>&1; then
        rm -f "$lf"
    else
        local rc=$?; cat "$lf"; rm -f "$lf"; return $rc
    fi
}

# args
DEVICE=""; STOCK=""; HOS4=""; WORK="work"; OUT="out"; RES="$HERE/RES"
NAME=""; KEEP_WORK=0; APEX_STOCK=""; ADB_KEY=""; FORCE_ADB="${FORCE_ADB:-0}"; ASSEMBLE_ONLY=0
while [ $# -gt 0 ]; do
    case "$1" in
        --device) DEVICE="$2"; shift 2;;
        --stock) STOCK="$2"; shift 2;;
        --hos4|--hyperos) HOS4="$2"; shift 2;;
        --work) WORK="$2"; shift 2;;
        --out) OUT="$2"; shift 2;;
        --res) RES="$2"; shift 2;;
        --name) NAME="$2"; shift 2;;
        --keep-work) KEEP_WORK=1; shift;;
        --apex-stock) APEX_STOCK="$2"; shift 2;;
        --force-adb) FORCE_ADB=1; shift;;
        --adb-key) ADB_KEY="$2"; shift 2;;
        --assemble-only) ASSEMBLE_ONLY=1; shift;;
        -h|--help) grep '^#' "$0" | sed 's/^# \{0,1\}//'; exit 0;;
        *) die "unknown arg: $1";;
    esac
done
# --device is optional. If absent, an exact stock model/codename selects a profile.
if [ -n "$DEVICE" ]; then
    [ "$DEVICE" != "_template" ] || die "_template is documentation, not a buildable device"
    case "$DEVICE" in
        *[!A-Za-z0-9_-]*) die "invalid device profile name: $DEVICE" ;;
    esac
    [ -f "$HERE/devices/$DEVICE/device.conf" ] || die "unknown device: $DEVICE (see devices/)"
fi
[ -n "$STOCK" ] || die "--stock is required (OnePlus, OPPO or Realme stock ROM)"
[ -n "$HOS4" ] || die "--hyperos is required (HyperOS 1-4 ROM)"
[ -x "$MKFS" ] || die "missing $MKFS"
[ -x "$EXTRACT" ] || die "missing $EXTRACT"

WORK="$(mkdir -p "$WORK" && cd "$WORK" && pwd)"
OUT="$(mkdir -p "$OUT" && cd "$OUT" && pwd)"
[ "$WORK" != "/" ] && [ "$WORK" != "$HERE" ] || die "--work must be a dedicated build directory"
DL="$WORK/_inputs"; mkdir -p "$DL"

# input resolution
decrypt_oplus_link() { # OPlus Android 16 downloadCheck URL -> signed CDN URL
    local url="$1" result attempt
    [[ "$url" == *"downloadCheck"* ]] || { printf '%s\n' "$url"; return 0; }
    for attempt in 1 2 3 4 5; do
        if result="$(DECRYPT_URL="$url" "$PY" - <<'PY'
import os
import sys
import urllib.error
import urllib.request

url = os.environ.get("DECRYPT_URL", "")
headers = {
    "User-Agent": "okhttp/3.12.12",
    "Accept": "*/*",
    "Accept-Encoding": "identity",
    "Connection": "Keep-Alive",
    "Cache-Control": "no-cache",
    "userId": "oplus-ota|16002018",
}

class NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, request, fp, code, msg, headers, new_url):
        return None

try:
    request = urllib.request.Request(url, headers=headers)
    opener = urllib.request.build_opener(NoRedirect)
    try:
        opener.open(request, timeout=15)
    except urllib.error.HTTPError as error:
        location = error.headers.get("location", "").strip()
        if error.code in (301, 302, 303, 307, 308) and location.startswith("http"):
            print(location)
            sys.exit(0)
except Exception:
    pass
sys.exit(1)
PY
)"; then :; else result=""; fi
        result="$(printf '%s' "$result" | tr -d '\r\n' | xargs)"
        [ -n "$result" ] && { printf '%s\n' "$result"; return 0; }
        log "OPlus link decryption attempt $attempt/5 failed; retrying" >&2
        sleep 2
    done
    die "could not decrypt OPlus downloadCheck link"
}

download() {   # url dstdir label -> echoes path
    local url="$1" dst="$2" label="$3" out
    out="$dst/${label}_download"
    case "${url%%\?*}" in
        *.zip) out="$out.zip";; *.bin) out="$out.bin";; *) out="$out.zip";;
    esac
    log "downloading $label ROM: $url" >&2
    if [[ "${url%%\?*}" == *.download.json ]]; then
        "$PY" "$HERE/lib/release_download.py" "$url" "$out" >&2 || return $?
    elif "$PY" "$HERE/lib/gdrive.py" --is-drive-url "$url"; then
        "$PY" "$HERE/lib/gdrive.py" "$url" "$out" >&2 || return $?
    elif command -v aria2c >/dev/null; then
        run aria2c -x16 -s16 -o "$(basename "$out")" -d "$dst" "$url" >&2 || return $?
    elif command -v curl >/dev/null; then
        run curl -L --fail -o "$out" "$url" >&2 || return $?
    elif command -v wget >/dev/null; then
        run wget -O "$out" "$url" >&2 || return $?
    else
        die "no downloader (need aria2c, curl or wget)"
    fi
    printf '%s\n' "$out"
}

resolve_input() {   # src dstdir label -> echoes local path (zip/bin/dir, as-is)
    local src="$1" dst="$2" label="$3"
    mkdir -p "$dst"
    case "$src" in
        http://*|https://*)
            if [[ "$src" == *"downloadCheck"* ]]; then
                log "detected OPlus protected OTA link; resolving CDN URL" >&2
                src="$(decrypt_oplus_link "$src")"
            fi
            download "$src" "$dst" "$label"
            ;;
        *) printf '%s\n' "$src";;
    esac
}

find_dumper() {   # echoes payload-dumper-rust binary if available
    command -v payload_dumper >/dev/null && { echo payload_dumper; return; }
    if [ -x "$EROFS_BIN/payload_dumper" ]; then echo "$EROFS_BIN/payload_dumper"; fi
    return 0
}

# Detect payload/raw/super before invoking a payload dumper; echoes image dir.
dump_payload() {   # input outdir label parts...
    local inp="$1" outdir="$2" label="$3"; shift 3
    local parts="$*"; parts="${parts// /,}"
    local optional=() part
    mkdir -p "$outdir"
    local tool; tool="$(find_dumper)"
    local args=()
    [ -z "$tool" ] || args+=(--payload-tool "$tool")
    # MIUI14/SDK33 packages can omit mi_ext. Require it again after SDK detection
    # for newer donors, so missing mandatory images never pass silently.
    for part in "$@"; do
        case "$part" in mi_ext|my_manifest|my_product|my_stock) optional+=("$part");; esac
    done
    if [ "${#optional[@]}" -gt 0 ]; then
        args+=(--optional-parts "$(IFS=,; printf '%s' "${optional[*]}")")
    fi
    log "extracting $parts from $(basename "$inp") (payload/raw/super auto-detection)" >&2
    quiet_run "$PY" "$HERE/lib/rom_input.py" "$inp" -o "$outdir" -p "$parts" "${args[@]}" >&2 || return $?
    printf '%s\n' "$outdir"
}

get_images() {   # resolved outdir label parts... ; sets IMG_<part> vars
    local resolved="$1" outdir="$2" label="$3"; shift 3
    local p imgdir
    if [ -d "$resolved" ] && [ -f "$resolved/config/${1}_fs_config" ] && [ -f "$resolved/config/${1}_file_contexts" ]; then
        imgdir="$resolved"
    else
        imgdir="$(dump_payload "$resolved" "$outdir" "$label" "$@")" || return $?
    fi
    for p in "$@"; do
        if [ -d "$imgdir/$p" ] && [ -f "$imgdir/config/${p}_fs_config" ] && [ -f "$imgdir/config/${p}_file_contexts" ]; then
            printf -v "IMG_$p" '%s' "$imgdir/$p"
        else
            if [ ! -f "$imgdir/$p.img" ]; then
                case "$p" in
                    mi_ext|my_manifest|my_product|my_stock)
                        printf -v "IMG_$p" '%s' ""
                        continue
                        ;;
                esac
            fi
            [ -f "$imgdir/$p.img" ] || die "$label: $p.img or extracted $p + config metadata not produced"
            printf -v "IMG_$p" '%s' "$imgdir/$p.img"
        fi
    done
}

unpack_erofs() {
    log "unpacking $(basename "$1")"
    if [ -d "$1" ]; then
        local pname; pname="$(basename "$1")"
        mkdir -p "$2/config"
        [ ! -e "$2/$pname" ] || die "refusing to reuse unpacked $2/$pname; choose a fresh --work"
        cp -a "$1" "$2/$pname"
        cp "$(dirname "$1")/config/${pname}_fs_config" "$2/config/"
        cp "$(dirname "$1")/config/${pname}_file_contexts" "$2/config/"
    else
        [ ! -e "$2/$(basename "$1" .img)" ] || die "choose a fresh --work; partition tree already exists"
        quiet_run "$EXTRACT" -i "$1" -x -s -f -o "$2"
    fi
}

load_device_config() {
    local line k v
    while IFS= read -r line || [ -n "$line" ]; do
        case "$line" in ""|\#*) continue;; esac
        case "$line" in *=*) : ;; *) continue;; esac
        k="${line%%=*}"; v="${line#*=}"
        k="$(printf '%s' "$k" | tr -d '[:space:]')"
        v="$(printf '%s' "$v" | sed 's/^[[:space:]]*//;s/[[:space:]]*$//')"
        [[ "$k" =~ ^[A-Za-z0-9_]+$ ]] || continue
        printf -v "DEV_$k" '%s' "$v"
    done < "${1:-$HERE/devices/$DEVICE/device.conf}"
}

# build.prop helpers
prop_append() {   # file header line...
    local file="$1" header="$2"; shift 2
    [ -f "$file" ] || : > "$file"
    local added=0 l
    local tmp; tmp="$(mktemp)"; cp "$file" "$tmp"
    for l in "$@"; do
        grep -qxF "$l" "$tmp" || { added=1; }
    done
    if [ "$added" -eq 1 ]; then
        { printf '\n%s\n' "$header"; for l in "$@"; do grep -qxF "$l" "$file" || printf '%s\n' "$l"; done; } >> "$file"
    fi
    rm -f "$tmp"
}
prop_remove_prefix() {   # file prefix
    local file="$1" pfx="$2"
    [ -f "$file" ] || return 0
    grep -v "^[[:space:]]*${pfx}" "$file" > "$file.tmp" || true
    mv "$file.tmp" "$file"
}
tag_incremental() {   # file
    local file="$1"
    [ -f "$file" ] || return 0
    awk -v sig="$SIG" '
        /^ro\.mi\.os\.version\.incremental=/ && $0 !~ (" \\| " sig "$") { print $0 " | " sig; next }
        { print }' "$file" > "$file.tmp"
    mv "$file.tmp" "$file"
}
# append a fixes/ block (comments/blanks stripped) under a header, idempotently
apply_fix() {   # target header fixfile
    local target="$1" header="$2" fixfile="$FIXES/$3"
    [ -f "$fixfile" ] || return 0
    local lines=()
    mapfile -t lines < <(grep -v '^[[:space:]]*#' "$fixfile" | grep -v '^[[:space:]]*$' || true)
    [ ${#lines[@]} -gt 0 ] && prop_append "$target" "$header" "${lines[@]}"
}
prop_set() {   # file key value ; replace key=... (append if absent)
    local file="$1" key="$2" val="$3"
    [ -f "$file" ] && [ -n "$val" ] || return 0
    local esc replacement
    esc="$(printf '%s' "$key" | sed 's/[.[\*^$/]/\\&/g')"
    replacement="$(printf '%s' "$val" | sed 's/[\/&\\]/\\&/g')"
    if grep -q "^${esc}=" "$file"; then
        sed -i "s/^${esc}=.*/${key}=${replacement}/" "$file"
    else
        printf '%s=%s\n' "$key" "$val" >> "$file"
    fi
}

INFO="$HERE/build_info"
mkdir -p "$INFO"
rm -f "$INFO/output_zip.txt" "$INFO/output_url.txt" "$INFO/rom_version.txt" \
    "$INFO/device_name.txt" "$INFO/device_model.txt" "$INFO/device_code.txt" \
    "$INFO/stock_probe.json" "$INFO/stock_probe.txt" "$INFO/donor_identity.json" \
    "$INFO/donor_code.txt" "$INFO/port_compat.json"

log "== resolving inputs =="
notify_stage download
STOCK_SRC="$(resolve_input "$STOCK" "$DL" stock)"

log "== extracting stock vendor/odm and device metadata =="
notify_stage unpack
STOCK_PARTS=(vendor odm my_manifest my_product my_stock)
get_images "$STOCK_SRC" "$DL/stock_img" stock "${STOCK_PARTS[@]}"
unpack_erofs "$IMG_vendor" "$WORK"
unpack_erofs "$IMG_odm" "$WORK"
if [ -d "$IMG_vendor" ]; then
    # An extracted input can provide all stock metadata without extra copies.
    PROBE_ROOT="$STOCK_SRC"
else
    PROBE_ROOT="$WORK/_stock_identity"
    mkdir "$PROBE_ROOT"
    ln -s "$WORK/vendor" "$WORK/odm" "$PROBE_ROOT/"
    for part in my_manifest my_product my_stock; do
        variable="IMG_$part"
        image="${!variable}"
        [ -n "$image" ] || continue
        if ! (unpack_erofs "$image" "$PROBE_ROOT"); then
            log "    WARNING: could not unpack optional stock $part metadata"
        fi
    done
fi
PROBE_DIR="$WORK/_stock_probe"
mkdir "$PROBE_DIR"
PROBE_ARGS=("$PROBE_ROOT" --out-dir "$PROBE_DIR" --profiles "$HERE/devices" --shell)
[ -z "$DEVICE" ] || PROBE_ARGS+=(--device "$DEVICE")
"$PY" "$HERE/scripts/probe_unpacked.py" "${PROBE_ARGS[@]}" > "$PROBE_DIR/probe.env"
source "$PROBE_DIR/probe.env"
cp "$PROBE_DIR/probe.json" "$INFO/stock_probe.json"
cp "$PROBE_DIR/probe_report.txt" "$INFO/stock_probe.txt"
printf '%s\n' "$PROBE_MARKET_NAME" > "$INFO/device_name.txt"
printf '%s\n' "$PROBE_MODEL" > "$INFO/device_model.txt"
printf '%s\n' "$PROBE_DEVICE" > "$INFO/device_code.txt"
AUTO_PROFILE=0
DEVICE="$PROBE_PROFILE"
if [ -n "$DEVICE" ]; then
    load_device_config
else
    AUTO_PROFILE=1
    DEVICE="Auto-${PROBE_MODEL:-${PROBE_DEVICE:-OPlus}}"
    load_device_config "$PROBE_DIR/device.conf.generated"
fi
log "== target: $PROBE_MARKET_NAME (model: ${PROBE_MODEL:-unknown}, codename: ${PROBE_DEVICE:-unknown}, profile: $DEVICE) =="
if [ "$KEEP_WORK" -eq 0 ] && [ "$PROBE_ROOT" = "$WORK/_stock_identity" ]; then
    rm -rf "$PROBE_ROOT" "$DL/stock_img"
fi

LEGACY_PROFILE=0
case "$DEVICE" in OnePlus13|OnePlus15|OnePlusAce3V) LEGACY_PROFILE=1;; esac
HOS4_SRC="$(resolve_input "$HOS4" "$DL" hyperos)"
get_images "$HOS4_SRC" "$DL/hyperos_img" hyperos system system_ext product mi_ext
log "== unpacking remaining images =="
unpack_erofs "$IMG_system" "$WORK"
unpack_erofs "$IMG_system_ext" "$WORK"
unpack_erofs "$IMG_product" "$WORK"
MIEXT="$WORK/mi_ext"
DONOR_SDK="$("$PY" "$HERE/lib/port_compat.py" sdk "$WORK")"
if [ -n "$IMG_mi_ext" ]; then
    unpack_erofs "$IMG_mi_ext" "$WORK"
elif [ "$DONOR_SDK" = "33" ]; then
    mkdir -p "$MIEXT"
    printf '/ 0 0 0755\nmi_ext 0 0 0755\n' > "$WORK/config/mi_ext_fs_config"
    printf '/ u:object_r:system_file:s0\n/mi_ext u:object_r:system_file:s0\n' > "$WORK/config/mi_ext_file_contexts"
else
    die "donor SDK $DONOR_SDK requires mi_ext.img or an extracted mi_ext tree"
fi
ACE_FULL=0
APEX_ROOT=""
if [ "$DEVICE" = "OnePlusAce3V" ] && [[ "$DONOR_SDK" = "33" || "$DONOR_SDK" = "34" || "$DONOR_SDK" = "35" || "$DONOR_SDK" = "36" ]]; then
    ACE_FULL=1
    load_device_config "$HERE/devices/$DEVICE/android-$DONOR_SDK/device.conf"
    command -v secilc >/dev/null || die "Ace 3V SDK33/34/35/36 requires secilc (run requirements.sh)"
    if [ "$DONOR_SDK" != "36" ]; then
        command -v seinfo >/dev/null || die "Android 13/14/15 requires seinfo to verify zero permissive domains (run requirements.sh)"
    fi
fi
if [ "$ACE_FULL" -eq 1 ] && [ "$DONOR_SDK" != "33" ]; then
    # system_ext APEX comes from matching stock; system mainline modules stay
    # with the donor. Vendor/odm keep the requested hardware base.
    APEX_SRC="$STOCK_SRC"
    [ -z "$APEX_STOCK" ] || APEX_SRC="$(resolve_input "$APEX_STOCK" "$DL" apex_stock)"
    APEX_PARTS=(system_ext)
    if [ "$DONOR_SDK" = "34" ] && [ -f "$WORK/product/priv-app/GmsCore/GmsCore.apk" ]; then
        # SDK34 login was blocked by the donor's invalid Chimera module set.
        # The tested stock Google bundle resides in Ace 3V's my_bigball.
        APEX_PARTS+=(my_bigball)
    fi
    get_images "$APEX_SRC" "$DL/apex_stock_img" apex_stock "${APEX_PARTS[@]}"
    APEX_ROOT="$WORK/_stock_apex"
    mkdir -p "$APEX_ROOT"
    unpack_erofs "$IMG_system_ext" "$APEX_ROOT"
    if [ "${#APEX_PARTS[@]}" -gt 1 ]; then
        unpack_erofs "$IMG_my_bigball" "$APEX_ROOT"
    fi
    [ "$("$PY" "$HERE/lib/port_compat.py" sdk "$APEX_ROOT")" = "$DONOR_SDK" ] || die "stock APEX SDK does not match donor SDK $DONOR_SDK; supply a matching --apex-stock"
    command -v secilc >/dev/null || die "Ace 3V SDK34/35/36 requires secilc (run requirements.sh)"
    if [[ "$DONOR_SDK" = "34" || "$DONOR_SDK" = "35" ]]; then
        command -v seinfo >/dev/null || die "Android 14/15 requires seinfo to verify zero permissive domains (run requirements.sh)"
    fi
fi
NAME="$("$PY" "$HERE/lib/rom_identity.py" "$WORK" "$INFO" --sdk "$DONOR_SDK" --name "$NAME")"
notify_stage build

# 12-step assembly
PRODUCT="$WORK/product"; SYS="$WORK/system/system"
SYSEXT="$WORK/system_ext"; VENDOR="$WORK/vendor"; ODM="$WORK/odm"
PROD_BP="$PRODUCT/etc/build.prop"
VENDOR_BP="$VENDOR/build.prop"
[ -f "$VENDOR_BP" ] || VENDOR_BP="$VENDOR/etc/build.prop"

log "[1-2] assembling mi_ext and preserving source metadata"
run "$PY" "$HERE/lib/port_compat.py" assemble "$WORK" --device "$DEVICE"

log "[3] system/system/build.prop: dexopt"
if [[ ( "$DONOR_SDK" == 35 || "$DONOR_SDK" == 36 ) && $(cat "$INFO/rom_version.txt") == OS3.* ]]; then
    prop_append "$SYS/build.prop" "# $SIG" 'pm.dexopt.shared=verify'
else
    apply_fix "$SYS/build.prop" "# $SIG" system.build.prop
fi

log "[4] tagging ro.mi.os.version.incremental with | $SIG"
tag_incremental "$PROD_BP"

# Pangu was moved with its metadata by port_compat.py.

if [ "$LEGACY_PROFILE" -eq 1 ]; then
    log "[7] odm/build.prop: Xiaomi attestation block"
    apply_fix "$ODM/build.prop" "# $SIG" odm.build.prop
    if [ "$DEVICE" != "OnePlusAce3V" ] || [ "$DONOR_SDK" != "33" ]; then
        log "[8] odm/build.prop: removing import lines"
        prop_remove_prefix "$ODM/build.prop" "import"
    fi
    log "[9] removing ro.vendor.oplus.sensor.high_pwm_rgb"
    prop_remove_prefix "$VENDOR_BP" "ro.vendor.oplus.sensor.high_pwm_rgb"
    prop_remove_prefix "$ODM/build.prop" "ro.vendor.oplus.sensor.high_pwm_rgb"
fi

if [ "$LEGACY_PROFILE" -eq 1 ]; then
    log "[10] product/etc/build.prop: profile density + status bar tint"
    apply_fix "$PROD_BP" "# $SIG" product.build.prop
else
    prop_set "$PROD_BP" debug.layered.strategy.phone 99
fi

log "[11] removing system_ext/priv-app/qcrilmsgtunnel"
[ "$ACE_FULL" -eq 1 ] || rm -rf "$SYSEXT/priv-app/qcrilmsgtunnel"

# SHARED_DEVICE_CAMERA_SOURCE
CAMERA_SOURCE="${DEV_camera_source:-donor}"
if [ -z "${DEV_camera_source:-}" ] && [ -n "${DEV_camera_gdrive_id:-}" ]; then
    CAMERA_SOURCE=gdrive
fi
case "$CAMERA_SOURCE" in
    donor)
        log "[12] keeping HyperOS donor MiuiCamera for $DEVICE"
        ;;
    gdrive|"")
        log "[12] removing product/priv-app/MiuiCamera (replaced from RES)"
        rm -rf "$PRODUCT/priv-app/MiuiCamera"

        # fetch MiuiCamera into RES if missing (too big for git)
        CAM="$RES/product/priv-app/MiuiCamera/MiuiCamera.apk"
        if [ ! -f "$CAM" ]; then
            log "[RES] MiuiCamera not present; downloading from Google Drive"
            mkdir -p "$RES/product/priv-app"
            run "$PY" "$HERE/lib/gdrive.py" "${DEV_camera_gdrive_id:-$DEFAULT_CAMERA_GDRIVE_ID}" "$RES/_MiuiCamera.zip"
            run unzip -o -q "$RES/_MiuiCamera.zip" -d "$RES/product/priv-app/"
            rm -f "$RES/_MiuiCamera.zip"
            [ -f "$CAM" ] || die "camera zip did not contain MiuiCamera/MiuiCamera.apk"
        fi
        ;;
    *)
        die "unsupported camera_source '$CAMERA_SOURCE' (expected donor or gdrive)"
        ;;
esac

# RES overlay
log "[RES] overlaying RES files"
# Keep camera_source=donor effective even if RES has a cached generic camera.
if [ "$CAMERA_SOURCE" = "donor" ] && [ -d "$PRODUCT/priv-app/MiuiCamera" ]; then
    mv "$PRODUCT/priv-app/MiuiCamera" "$WORK/_donor_camera"
fi
if [ -d "$RES" ]; then
    for part in "$RES"/*/; do
        [ -d "$part" ] || continue
        pname="$(basename "$part")"
        if [ "$LEGACY_PROFILE" -eq 0 ] && [ "$RES" = "$HERE/RES" ] && [ "$pname" = "vendor" ]; then
            continue
        fi
        mkdir -p "$WORK/$pname"
        cp -a --remove-destination "$part". "$WORK/$pname/"
    done
fi
if [ "$CAMERA_SOURCE" = "donor" ]; then
    rm -rf "$PRODUCT/priv-app/MiuiCamera"
    [ ! -d "$WORK/_donor_camera" ] || mv "$WORK/_donor_camera" "$PRODUCT/priv-app/MiuiCamera"
fi

# vendor line-based fixes
if [ "$LEGACY_PROFILE" -eq 1 ]; then
    log "[FIX] vendor build.prop + property_contexts fixes"
    apply_fix "$VENDOR_BP" "# OP13 vendor props + FOD ($SIG)" vendor.build.prop
    PC="$VENDOR/etc/selinux/vendor_property_contexts"
    if [ -f "$PC" ]; then
        apply_fix "$PC" "# FOD / status-bar / face prop contexts ($SIG)" vendor.property_contexts
    else
        log "    WARNING: vendor_property_contexts missing; FOD props unreadable"
    fi
fi

# device folder: displayconfig + device_features overlay, then scalar overrides
DDIR="$HERE/devices/$DEVICE"
[ "$ACE_FULL" -eq 0 ] || DDIR="$DDIR/android-$DONOR_SDK"
[ "$AUTO_PROFILE" -eq 0 ] || DDIR=""
log "[DEVICE] $PROBE_MARKET_NAME ($DEVICE)"
if [ -n "$DDIR" ] && [ -d "$DDIR/displayconfig" ]; then
    mkdir -p "$WORK/product/etc/displayconfig"
    cp -a "$DDIR/displayconfig/." "$WORK/product/etc/displayconfig/"
elif [ "$AUTO_PROFILE" -eq 1 ] && [ -d "$VENDOR/etc/displayconfig" ]; then
    # Prefer the stock panel definition over a generic one when it is present.
    mkdir -p "$WORK/product/etc/displayconfig"
    cp -a "$VENDOR/etc/displayconfig/." "$WORK/product/etc/displayconfig/"
fi
DEVNAME="$PROBE_DEVICE"
if [ "$LEGACY_PROFILE" -eq 1 ]; then
    # Existing profiles use the device code consumed by the vendor display stack.
    VENDOR_DEVICE="$(grep -m1 -E '^ro\.product\.(vendor\.)?device=' "$VENDOR_BP" 2>/dev/null | cut -d= -f2 | tr -d '[:space:]' || true)"
    if [[ "$VENDOR_DEVICE" =~ ^[A-Za-z0-9][A-Za-z0-9_-]*$ ]]; then DEVNAME="$VENDOR_DEVICE"; fi
fi
if [ -n "$DDIR" ] && [ "$ACE_FULL" -eq 0 ] && [ -f "$DDIR/device_features.xml" ] && [ -n "$DEVNAME" ]; then
    mkdir -p "$WORK/product/etc/device_features"
    cp "$DDIR/device_features.xml" "$WORK/product/etc/device_features/$DEVNAME.xml"
    log "    device_features -> $DEVNAME.xml"
elif [ "$AUTO_PROFILE" -eq 1 ] && [ -n "$DEVNAME" ] && [ ! -f "$WORK/product/etc/device_features/$DEVNAME.xml" ]; then
    DONOR_DEVICE="$(cat "$INFO/donor_code.txt")"
    FEATURE_TEMPLATE="$WORK/product/etc/device_features/$DONOR_DEVICE.xml"
    if [ -n "$DONOR_DEVICE" ] && [ -f "$FEATURE_TEMPLATE" ]; then
        cp "$FEATURE_TEMPLATE" "$WORK/product/etc/device_features/$DEVNAME.xml"
        log "    device_features donor fallback -> $DEVNAME.xml"
    fi
fi
# SHARED_DEVICE_FEATURE_OVERRIDES
if [ -n "${DEV_fod_solution:-}" ] && [ -n "$DEVNAME" ]; then
    FEATURE_FILE="$WORK/product/etc/device_features/$DEVNAME.xml"
    if [ -f "$FEATURE_FILE" ]; then
        if grep -q '<integer name="fod_solution">' "$FEATURE_FILE"; then
            sed -i -E "s#<integer name=\"fod_solution\">[^<]*</integer>#<integer name=\"fod_solution\">${DEV_fod_solution}</integer>#" "$FEATURE_FILE"
            log "    device_features: fod_solution=${DEV_fod_solution}"
        else
            sed -i "s#</features>#    <integer name=\"fod_solution\">${DEV_fod_solution}</integer>\n</features>#" "$FEATURE_FILE"
            log "    device_features: added fod_solution=${DEV_fod_solution}"
        fi
    fi
fi
prop_set "$VENDOR_BP" "persist.vendor.sys.fp.fod.location.X_Y" "${DEV_fod_location:-}"
prop_set "$VENDOR_BP" "persist.vendor.sys.fp.fod.size.width_height" "${DEV_fod_size:-}"
prop_set "$VENDOR_BP" "persist.vendor.sys.fp.fod.us.target" "${DEV_fod_target:-}"
prop_set "$VENDOR_BP" "persist.sys.miui_resolution" "${DEV_miui_resolution:-}"
# SHARED_DEVICE_PANEL_POLICY
if [ "${DEV_ltpo:-}" = "false" ]; then
    log "    panel policy: fixed-mode/non-LTPO (${DEV_refresh_rates:-120,90,60})"
    prop_set "$VENDOR_BP" "ro.vendor.mi_sf.ltpo.support" "false"
    # Some Xiaomi SF versions OR this flag with ltpo.support and then parse
    # primary_idle_refresh_rate as a brightness/FPS table, not a scalar.
    prop_set "$VENDOR_BP" "ro.vendor.display.idle_default_fps.support" "false"
    prop_set "$VENDOR_BP" "ro.vendor.mi_sf.support_gradient_idleframerate" "false"
    prop_set "$VENDOR_BP" "ro.vendor.mi_sf.aod_mode_ddic_refresh_rate" "60"
    prop_set "$VENDOR_BP" "ro.vendor.display.primary_idle_refresh_rate" "60"
    prop_set "$VENDOR_BP" "ro.vendor.display.idle_default_fps" "60"
    prop_set "$VENDOR_BP" "ro.vendor.display.dynamic_refresh_rate" "${DEV_refresh_rates:-120,90,60}"
fi
prop_set "$PROD_BP" "persist.miui.density_v2" "${DEV_density:-}"
prop_set "$PROD_BP" "ro.sf.lcd_density" "${DEV_density:-}"
if [ "$AUTO_PROFILE" -eq 0 ]; then
    ODM_BP="$ODM/build.prop"
    [ -f "$ODM_BP" ] || ODM_BP="$ODM/etc/build.prop"
    prop_set "$ODM_BP" "ro.product.odm.marketname" "${DEV_marketname:-}"
fi

# Shared, version-aware finishing pass; no device-side test/log wrappers.
COMPAT_ARGS=(finish "$WORK" --device "$DEVICE")
[ -z "$APEX_ROOT" ] || COMPAT_ARGS+=(--apex-stock "$APEX_ROOT")
[ -z "$ADB_KEY" ] || COMPAT_ARGS+=(--adb-key "$ADB_KEY")
case "$FORCE_ADB" in 1|true|yes|on) COMPAT_ARGS+=(--force-adb);; esac
run "$PY" "$HERE/lib/port_compat.py" "${COMPAT_ARGS[@]}"
cp "$WORK/port_compat.json" "$INFO/port_compat.json"

# SELinux config synthesis (delegated to Python helper)
log "== syncing SELinux config =="
for part in "${PACK_PARTS[@]}"; do
    run "$PY" "$HERE/lib/erofs_config.py" sync "$WORK" "$part"
done
# pin vendor permission xmls to vendor_configs_file (the FOD label fix)
PERMISSION_DIR="$VENDOR/etc/permissions"
if [ "$LEGACY_PROFILE" -eq 0 ]; then
    PERMISSION_DIR="$RES/vendor/etc/permissions"
    [ "$RES" != "$HERE/RES" ] || PERMISSION_DIR=""
fi
if [ -n "$PERMISSION_DIR" ]; then
    for f in "$PERMISSION_DIR"/*.xml; do
        [ -e "$f" ] || continue
        run "$PY" "$HERE/lib/erofs_config.py" set "$WORK" vendor \
            "etc/permissions/$(basename "$f")" vendor_configs_file 0644
    done
fi

# pack
if [ "$ASSEMBLE_ONLY" -eq 1 ]; then
    log "assembled: $WORK (images were not packed)"
    exit 0
fi
log "== packing images =="
notify_stage pack
TS="$(date +%s)"
IMGS=()
for part in "${PACK_PARTS[@]}"; do
    img="$OUT/$part.img"
    log "packing $part.img"
    quiet_run "$MKFS" -zlz4hc,0 -T "$TS" \
        "--mount-point=/$part" \
        "--product-out=$WORK" \
        "--fs-config-file=$WORK/config/${part}_fs_config" \
        "--file-contexts=$WORK/config/${part}_file_contexts" \
        "$img" "$WORK/$part"
    log "  -> $(du -h "$img" | cut -f1)"
    IMGS+=("$img")
    # The image now owns the complete tree. Free intermediate space before
    # the next image/ZIP; --keep-work retains trees for inspection.
    [ "$KEEP_WORK" -eq 1 ] || rm -rf "$WORK/$part"
done

# uncompressed zip
ZIP="$OUT/$NAME.zip"
log "packing uncompressed zip: $ZIP"
rm -f "$ZIP"
( cd "$OUT" && zip -0 -X -j "$ZIP" "${IMGS[@]##*/}" >/dev/null )
printf '%s\n' "$(basename "$ZIP")" > "$INFO/output_zip.txt"
log "done: $ZIP"

[ "$KEEP_WORK" -eq 1 ] || rm -rf "$DL"
