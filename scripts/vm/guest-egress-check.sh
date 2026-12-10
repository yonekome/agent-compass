#!/bin/sh
# Root-side check used by sshd. The report command emits a candidate only.
set -eu
PATH=/usr/sbin:/usr/bin:/sbin:/bin
export PATH
config=/etc/agent-compass-vm
app=/opt/agent-compass-vm
units=/etc/systemd/system
approved=$config/approved-egress.manifest

root_owned() {
    test ! -L "$1"
    case "$(stat -c '%u:%a' "$1")" in
        0:600|0:644|0:700|0:755) ;;
        *) return 1 ;;
    esac
}

report() {
    test "$(id -u agy)" = 1001
    uid=$(id -u compass-proxy)
    test "$uid" -gt 0 && test "$uid" -ne 1001
    for directory in "$config" "$config/egress" "$app" "$app/egress" "$units"; do
        root_owned "$directory"
    done
    for unit in compass-egress-nft.service compass-egress-proxy.service; do
        test "$(timeout 3 systemctl show -p FragmentPath --value "$unit")" = "$units/$unit"
        test -z "$(timeout 3 systemctl show -p DropInPaths --value "$unit")"
        test "$(timeout 3 systemctl show -p NeedDaemonReload --value "$unit")" = no
        timeout 3 systemctl is-active --quiet "$unit"
    done
    root_owned "$config/egress/allowlist"
    allow_hash=$(sha256sum "$config/egress/allowlist")
    loaded=$(timeout 3 systemctl show -p StatusText --value compass-egress-proxy.service)
    test "$loaded" = "allowlist-sha256 ${allow_hash%% *}"
    rules=$(timeout 3 nft -s list ruleset)
    table=$(timeout 3 nft -s list table inet compass_egress)
    test -n "$rules" && test -n "$table"
    stateless=$(printf '%s\n' "$rules" | sha256sum)
    printf 'nft-stateless %s\n' "${stateless%% *}"
    printf 'proxy-uid %s\n' "$uid"
    for file in "$config/egress/allowlist" "$config/egress/output.nft" \
        "$app/egress/proxy.py" "$app/egress-check" \
        "$units/compass-egress-nft.service" "$units/compass-egress-proxy.service"; do
        root_owned "$file"
        sha256sum "$file"
    done
    # Compare the effective route to every pin without including cache fields.
    pins=$(awk 'NF && $1 !~ /^#/ {print $2}' "$config/egress/allowlist")
    test -n "$pins"
    for address in $pins; do
        route=$(timeout 3 ip -o -4 route get "$address")
        path=$(printf '%s\n' "$route" | awk '{
            for (i = 1; i < NF; i++) {
                if ($i == "via") gateway = $(i+1)
                if ($i == "dev") device = $(i+1)
                if ($i == "src") source = $(i+1)
            }
            if (!gateway || !device || device == "lo" || !source) exit 1
            print device, gateway, source
        }')
        test -n "$path"
        printf 'route %s %s\n' "$address" "$path"
    done
}

case "${1:-}" in
    report)
        test "$(id -u)" -eq 0
        report
        ;;
    '')
        test -s "$approved"
        root_owned "$approved"
        current=$("$0" report)
        test "$current" = "$(cat "$approved")"
        ;;
    *) exit 1 ;;
esac
