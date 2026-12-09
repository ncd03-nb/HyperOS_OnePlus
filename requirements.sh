#!/usr/bin/env bash
# Installs deps for Arch/Debian/Ubuntu/Fedora and fetches payload-dumper-rust
# (optional; the porter has a built-in fallback). Run before ./port.sh.

set -euo pipefail
HERE="$(cd "$(dirname "$0")" && pwd)"

# packages, by role, resolved per distro below
PKGS_COMMON="python3 unzip zip tar coreutils findutils"

need_sudo() { if [ "$(id -u)" -ne 0 ]; then echo "sudo"; fi; }
SUDO="$(need_sudo)"

detect_distro() {
    if [ -r /etc/os-release ]; then
        . /etc/os-release
        echo "${ID:-unknown} ${ID_LIKE:-}"
    else
        echo "unknown"
    fi
}

install_packages() {
    local id_line; id_line="$(detect_distro)"
    echo "== detected: $id_line =="
    case "$id_line" in
        *arch*|*manjaro*|*cachyos*|*endeavour*)
            $SUDO pacman -Sy --needed --noconfirm python aria2 curl unzip zip tar secilc setools e2fsprogs erofs-utils
            ;;
        *debian*|*ubuntu*|*mint*|*pop*)
            $SUDO apt-get -o Acquire::Retries=3 -o APT::Update::Error-Mode=any update
            $SUDO apt-get -o Acquire::Retries=3 install -y python3 aria2 curl unzip zip tar secilc setools e2fsprogs erofs-utils
            ;;
        *fedora*|*rhel*|*centos*)
            $SUDO dnf install -y python3 aria2 curl unzip zip tar secilc setools-console e2fsprogs erofs-utils
            ;;
        *)
            echo "unsupported distro; install manually: python3 aria2 curl unzip zip tar secilc seinfo (setools) e2fsprogs erofs-utils"
            return 1
            ;;
    esac
}

check_selinux_tools() (
    local tool probe
    for tool in secilc seinfo; do
        if ! command -v "$tool"; then
            echo "Missing SELinux build tool: $tool" >&2
            return 1
        fi
    done

    probe="$(mktemp -d)"
    trap 'rm -rf -- "$probe"' EXIT
    cat > "$probe/probe.cil" <<'CIL'
(class file (read))
(classorder (file))
(sid kernel)
(sidorder (kernel))
(user system_u)
(role system_r)
(type probe_t)
(userrole system_u system_r)
(roletype system_r probe_t)
(sensitivity s0)
(sensitivityorder (s0))
(userlevel system_u (s0))
(userrange system_u ((s0) (s0)))
(sidcontext kernel (system_u system_r probe_t ((s0) (s0))))
(allow probe_t self (file (read)))
CIL
    echo "== checking SELinux toolchain =="
    if ! secilc -o "$probe/policy" -f /dev/null "$probe/probe.cil"; then
        echo "secilc failed to compile the test policy" >&2
        return 1
    fi
    if ! seinfo "$probe/policy" --permissive; then
        echo "seinfo failed to read the compiled test policy" >&2
        return 1
    fi
)

# rhythmcache/payload-dumper-rust — reads payload.bin or a ROM zip directly.
PDR_TAG="payload-dumper-rust-v0.8.4"
PDR_ASSET="payload_dumper-linux-x86_64.zip"
install_payload_dumper() {
    local dest="$HERE/bin/Linux/x86_64/payload_dumper"
    if [ -x "$dest" ] || command -v payload_dumper >/dev/null 2>&1; then
        echo "== payload_dumper already present =="
        return 0
    fi
    local url="https://github.com/rhythmcache/payload-dumper-rust/releases/download/${PDR_TAG}/${PDR_ASSET}"
    local tmp; tmp="$(mktemp -d)"
    echo "== fetching payload-dumper-rust ${PDR_TAG} =="
    if curl -fsSL "$url" -o "$tmp/pdr.zip"; then
        unzip -o -q "$tmp/pdr.zip" -d "$tmp"
        local bin; bin="$(find "$tmp" -name 'payload_dumper' -type f | head -n1)"
        if [ -n "$bin" ]; then
            mkdir -p "$(dirname "$dest")"
            install -m 0755 "$bin" "$dest"
            echo "   installed -> $dest"
        fi
    else
        echo "   download failed; the porter will use the built-in Python extractor"
    fi
    rm -rf "$tmp"
}

install_packages
check_selinux_tools
install_payload_dumper
chmod +x "$HERE/bin/Linux/x86_64/mkfs.erofs" "$HERE/bin/Linux/x86_64/extract.erofs" 2>/dev/null || true
echo "== requirements installed. now run:  ./port.sh --stock <op13-rom> --hyperos <hyperos-rom> =="
