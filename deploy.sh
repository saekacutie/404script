#!/bin/bash
# ==============================================================================
# 4N1 FAST DEPLOYER v2 - PER-ENGINE EDITION
# ENGINEERED BY SAEKA TOJIRP
# ==============================================================================
# Key change from v1: each proxy engine now lives in its own
# proxies/<engine>/Dockerfile. Choosing HAProxy here builds ONLY HAProxy's
# small Alpine image - Envoy, Caddy, H2O, Traefik and OpenResty are never
# downloaded, compiled, or added to the image. That's what makes builds
# fast now instead of the old single-Dockerfile-with-everything approach.
set -euo pipefail

BOLD='\033[1m'; RESET='\033[0m'
GREEN='\033[1;32m'; RED='\033[1;31m'; CYAN='\033[1;36m'
YELLOW='\033[1;33m'; MAGENTA='\033[1;35m'; WHITE='\033[1;37m'

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
cd "$SCRIPT_DIR"

# Region can be preset: --region, XGCPX_REGION, CLOUDSDK_COMPUTE_REGION, or
# `gcloud config set compute/region`. Otherwise regions.sh shows a live menu.
REGION_HINT="${XGCPX_REGION:-${CLOUDSDK_COMPUTE_REGION:-}}"
REGION_HINT_SOURCE=""
while [ $# -gt 0 ]; do
    case "$1" in
        --region)   [ $# -ge 2 ] || { echo "--region requires a region name." >&2; exit 1; }
                    REGION_HINT="$2"; REGION_HINT_SOURCE="--region"; shift 2;;
        --region=*) REGION_HINT="${1#--region=}"; REGION_HINT_SOURCE="--region"; shift;;
        -h|--help)  echo "Usage: $0 [--region REGION]"; exit 0;;
        *)          echo "Unknown argument: $1 (use --help)" >&2; exit 1;;
    esac
done

# ------------------------------------------------------------------------
# TERMINAL LAYOUT HELPERS
# Everything below is used to render the access screen as a centered
# "page" in the terminal: a bordered box, a random greeting drawn from a
# 100-entry pool (10 openers x 10 closers), a short feature summary, and
# a centered password prompt. Purely cosmetic - the auth logic itself is
# unchanged from v1/v2.
# ------------------------------------------------------------------------
TERM_WIDTH=$(tput cols 2>/dev/null || echo 80)
case "$TERM_WIDTH" in ''|*[!0-9]*) TERM_WIDTH=80;; esac
[ "$TERM_WIDTH" -lt 40 ] && TERM_WIDTH=80

BOX_WIDTH=64
[ "$BOX_WIDTH" -gt $((TERM_WIDTH - 2)) ] && BOX_WIDTH=$((TERM_WIDTH - 2))
BOX_INNER=$((BOX_WIDTH - 4))
BOX_PAD=$(( (TERM_WIDTH - BOX_WIDTH) / 2 ))
[ "$BOX_PAD" -lt 0 ] && BOX_PAD=0
BPAD="$(printf '%*s' "$BOX_PAD" '')"
HRULE="$(printf '─%.0s' $(seq 1 $((BOX_WIDTH - 2))))"

center_line() {
    local text="$1" color="${2:-}"
    local pad=$(( (TERM_WIDTH - ${#text}) / 2 ))
    [ "$pad" -lt 0 ] && pad=0
    if [ -n "$color" ]; then
        printf "%*s${color}%s${RESET}\n" "$pad" "" "$text"
    else
        printf "%*s%s\n" "$pad" "" "$text"
    fi
}

box_top()    { printf "%s${CYAN}┌%s┐${RESET}\n" "$BPAD" "$HRULE"; }
box_bottom() { printf "%s${CYAN}└%s┘${RESET}\n" "$BPAD" "$HRULE"; }
box_sep()    { printf "%s${CYAN}├%s┤${RESET}\n" "$BPAD" "$HRULE"; }
box_blank()  { printf "%s${CYAN}│${RESET}%*s${CYAN}│${RESET}\n" "$BPAD" "$((BOX_WIDTH - 2))" ""; }

box_line() {
    local content="$1" color="${2:-}"
    local clen=${#content}
    [ "$clen" -gt "$BOX_INNER" ] && content="${content:0:$BOX_INNER}" && clen=$BOX_INNER
    local lpad=$(( (BOX_INNER - clen) / 2 ))
    [ "$lpad" -lt 0 ] && lpad=0
    local rpad=$(( BOX_INNER - clen - lpad ))
    if [ -n "$color" ]; then
        printf "%s${CYAN}│${RESET} %*s${color}%s${RESET}%*s ${CYAN}│${RESET}\n" \
            "$BPAD" "$lpad" "" "$content" "$rpad" ""
    else
        printf "%s${CYAN}│${RESET} %*s%s%*s ${CYAN}│${RESET}\n" \
            "$BPAD" "$lpad" "" "$content" "$rpad" ""
    fi
}

GREET_OPEN=(
    "Welcome back,"      "Good to see you,"   "Hello again,"      "Systems nominal,"
    "Standing by,"       "Greetings,"         "All clear,"        "Access point live,"
    "Terminal awake,"    "Ready when you are,"
)
GREET_CLOSE=(
    "operator."          "commander."         "engineer."         "deployer."
    "let's ship something." "the grid awaits."  "your keys, please." "time to deploy."
    "stay sharp."        "no rush."
)
GREET_IDX=$(( RANDOM % 100 ))
GREETING="${GREET_OPEN[$(( GREET_IDX / 10 ))]} ${GREET_CLOSE[$(( GREET_IDX % 10 ))]}"

render_gate_screen() {
    clear
    echo ""
    center_line "4N1 FAST DEPLOYER v2" "${BOLD}${WHITE}"
    center_line "engineered by saeka tojirp" "${MAGENTA}"
    echo ""
    box_top
    box_line "$GREETING" "${GREEN}"
    box_sep
    box_line "PURPOSE" "${BOLD}${CYAN}"
    box_line "Cloud Run reverse-proxy deployer"
    box_line "for VLESS / VMess / Trojan / Shadowsocks"
    box_blank
    box_line "SUPPORTED PROXY ENGINES" "${BOLD}${CYAN}"
    box_line "HAProxy · Envoy · Caddy · H2O · Traefik · OpenResty"
    box_blank
    box_line "SUPPORTED TRANSPORTS" "${BOLD}${CYAN}"
    box_line "WebSocket · HTTPUpgrade · XHTTP · gRPC* · H2 · SSH-WS"
    box_line "(*gRPC/H2 unsupported on OpenResty)" "${YELLOW}"
    box_blank
    box_line "This tool provisions real GCP billing resources." "${YELLOW}"
    box_line "Authorized use only." "${YELLOW}"
    box_bottom
    echo ""
}

ALLOWED_HASHES=(
    "2c443ca329d2d85d093b80349ee88cc23169eaec1698dea050920836773fb7ad"
    "718052c0d0866bb03f23d3d4f2488f2aa86c435b9fd658abecbfc4c7abf2de47"
    "57141b782821c05da2e2bcb1e2fa1253bce1a817c0d14f79bc899e1171ad7bb0"
    ""  # slot 4 - paste a hash here, or leave blank to keep this slot unused
    ""  # slot 5
    ""  # slot 6
    ""  # slot 7
    ""  # slot 8
    ""  # slot 9
    ""  # slot 10
)
MAX_ATTEMPTS=3
authorized=0

render_gate_screen
for ((attempt=1; attempt<=MAX_ATTEMPTS; attempt++)); do
    printf "%s" "$BPAD"
    read -r -s -p "$(echo -e "  ${CYAN}${BOLD}ENTER PASSWORD ›${RESET} ")" INPUT_PW
    echo ""
    INPUT_HASH=$(printf '%s' "$INPUT_PW" | sha256sum | cut -d' ' -f1)
    for h in "${ALLOWED_HASHES[@]}"; do
        [ -z "$h" ] && continue
        if [ "$INPUT_HASH" == "$h" ]; then
            authorized=1
            break 2
        fi
    done
    echo ""
    center_line "Incorrect password (${attempt}/${MAX_ATTEMPTS})." "${RED}"
    echo ""
done
if [ "$authorized" -ne 1 ]; then
    echo ""
    center_line "ACCESS DENIED" "${BOLD}${RED}"
    echo ""
    exit 1
fi
clear
echo ""
center_line "ACCESS GRANTED" "${BOLD}${GREEN}"
echo ""

echo -e "  ${BOLD}${WHITE}4N1 FAST DEPLOYER v2 (PER-ENGINE)${RESET}"
echo -e "  ${MAGENTA}ENGINEERED BY SAEKA TOJIRP${RESET}"
echo ""

PROJECT_ID=$(gcloud config get-value project 2>/dev/null | tr -d '[:space:]')
if [ -z "$PROJECT_ID" ]; then
    echo -e "  ${RED}ERROR: No active GCP project detected. Please run 'gcloud init'.${RESET}"
    exit 1
fi
echo -e "  ${CYAN}PROJECT: ${GREEN}${PROJECT_ID}${RESET}"

warn() { echo -e "  ${YELLOW}$*${RESET}"; }

# ---- helpers shared by the SSH / OVPN / REALITY engines ------------------------
# (all pipefail-safe: `tr | head -c` would otherwise abort the script via SIGPIPE)
rand_alnum() { local n="${1:-16}" out; out=$(LC_ALL=C tr -dc 'A-Za-z0-9' < /dev/urandom | head -c "$n" || true); printf '%s' "$out"; }
clean_user() {  # lower-case, [a-z0-9_-], must start with a letter or _ (what Dropbear/useradd accept)
    local u; u=$(printf '%s' "${1:-}" | tr 'A-Z' 'a-z' | tr -cd 'a-z0-9_-' | cut -c1-31)
    case "$u" in ""|[0-9-]*) u="saeka${u}";; esac
    printf '%s' "$u"
}
hash_pw() { openssl passwd -6 "$1"; }
json_get() {  # json_get FILE dotted.key  -> value ('' if missing)
    python3 -I - "$1" "$2" <<'PYEOF' 2>/dev/null || true
import json, sys
d = json.load(open(sys.argv[1]))
for k in sys.argv[2].split("."):
    d = d.get(k, "") if isinstance(d, dict) else ""
print(d if not isinstance(d, (dict, list)) else "")
PYEOF
}
# Create (or reuse) the companion VM and read the result back. No SSH needed.
#   auto_vm NAME [deploy_vm.py flags...]  -> fills VM_RESULT (a JSON file path); returns 0 on success
auto_vm() {
    local name="$1"; shift
    VM_RESULT="$(mktemp)"
    echo -e "  ${CYAN}Creating the VM and configuring it (about 3 minutes)...${RESET}"
    if python3 -I "${SCRIPT_DIR}/deploy_vm.py" --auto --region "$REGION" --name "$name" --out "$VM_RESULT" "$@"; then
        return 0
    fi
    warn "Automatic VM setup did not finish (see above)."
    return 1
}
ask_ssh_users() {  # fills SSH_USER_LIST (plain, for display) and SSH_HASHED_CSV (what the container gets)
    SSH_USER_LIST=(); SSH_HASHED_CSV=""
    local add="y" first=1 uname pw
    read -r -p "$(echo -e "  ${CYAN}Create an SSH login? [Y/n]: ${RESET}")" add
    add="${add:-y}"
    while [[ "$add" =~ ^[Yy] ]]; do
        read -r -p "$(echo -e "  ${CYAN}Username [saeka]: ${RESET}")" uname
        uname=$(clean_user "${uname:-saeka}")
        read -r -p "$(echo -e "  ${CYAN}Password (blank = auto-generate): ${RESET}")" pw
        if [ -z "$pw" ]; then
            pw=$(rand_alnum 16)
            echo -e "  ${GREEN}Generated password for ${uname}: ${pw}${RESET}"
            echo -e "  ${YELLOW}(shown once - write it down now)${RESET}"
        fi
        SSH_USER_LIST+=("${uname}:${pw}")
        SSH_HASHED_CSV="${SSH_HASHED_CSV:+${SSH_HASHED_CSV},}${uname}:$(hash_pw "$pw")"
        read -r -p "$(echo -e "  ${CYAN}Add another? [y/N]: ${RESET}")" add
    done
    if [ "${#SSH_USER_LIST[@]}" -eq 0 ]; then
        uname="saeka"; pw=$(rand_alnum 16)
        echo -e "  ${GREEN}No login chosen - created ${uname} / ${pw}${RESET}"
        echo -e "  ${YELLOW}(shown once - write it down now)${RESET}"
        SSH_USER_LIST+=("${uname}:${pw}")
        SSH_HASHED_CSV="${uname}:$(hash_pw "$pw")"
    fi
    SSH_USERS_CSV=$(IFS=,; echo "${SSH_USER_LIST[*]}")
}

run_quiet() {
    local label="$1" logfile="$2"
    shift 2
    : > "$logfile"
    "$@" >"$logfile" 2>&1 &
    local pid=$!
    local spin='|/-\'
    local i=0
    while kill -0 "$pid" 2>/dev/null; do
        i=$(( (i + 1) % 4 ))
        printf "\r  ${CYAN}%s...${RESET} %s" "$label" "${spin:$i:1}"
        sleep 0.2
    done
    wait "$pid"
    local status=$?
    if [ "$status" -eq 0 ]; then
        printf "\r  ${GREEN}%s... OK${RESET}          \n" "$label"
        rm -f "$logfile"
        return 0
    else
        printf "\r  ${RED}%s... FAILED${RESET}          \n" "$label"
        echo -e "  ${RED}Last 30 log lines (full log kept at ${logfile}):${RESET}"
        tail -n 30 "$logfile"
        return "$status"
    fi
}

ACTIVE_ACCOUNT=$(gcloud config get-value account 2>/dev/null | tr -d '[:space:]' || true)
[ -z "$ACTIVE_ACCOUNT" ] || echo -e "  ${CYAN}ACCOUNT: ${GREEN}${ACTIVE_ACCOUNT}${RESET}"
echo ""

# ------------------------------------------------------------------------
# PREFLIGHT 1/3 - SCAN what this account is allowed to do, so the script picks
# a strategy that works instead of discovering each denial minutes into a
# build. Best effort: if the scan itself can't run, can() answers "yes" and
# errors are handled when they happen.
# ------------------------------------------------------------------------
SCAN_OK=0
HAVE_PERMS=""
SCAN_TOKEN=""
SCAN_PERMS=(run.services.create cloudbuild.builds.create artifactregistry.repositories.create \
            storage.buckets.create resourcemanager.projects.setIamPolicy iam.serviceAccounts.actAs \
            serviceusage.services.use serviceusage.services.enable)

_test_perms() {   # _test_perms '"perm1","perm2"' -> prints granted perms; exit 2 if the API call itself failed
    local hdr resp
    for hdr in "x-goog-user-project: ${PROJECT_ID}" "x-scan: 1"; do
        resp=$(curl -s --max-time 15 -X POST \
            -H "Authorization: Bearer ${SCAN_TOKEN}" -H "$hdr" -H "Content-Type: application/json" \
            -d "{\"permissions\":[$1]}" \
            "https://cloudresourcemanager.googleapis.com/v1/projects/${PROJECT_ID}:testIamPermissions" 2>/dev/null || true)
        if printf '%s' "$resp" | python3 -I -c '
import json, sys
try:
    d = json.load(sys.stdin)
except Exception:
    sys.exit(2)
if "error" in d:
    sys.exit(2)
print(" ".join(d.get("permissions", [])))
' 2>/dev/null; then
            return 0
        fi
    done
    return 2
}

scan_permissions() {
    local list p out any=0
    SCAN_TOKEN=$(gcloud auth print-access-token 2>/dev/null | tr -d '[:space:]' || true)
    [ -n "$SCAN_TOKEN" ] || return 0
    list=$(printf '"%s",' "${SCAN_PERMS[@]}"); list="${list%,}"
    if HAVE_PERMS=$(_test_perms "$list"); then
        SCAN_OK=1
        return 0
    fi
    # One unknown permission name fails the whole request - ask one at a time.
    HAVE_PERMS=""
    for p in "${SCAN_PERMS[@]}"; do
        if out=$(_test_perms "\"$p\""); then
            any=1
            HAVE_PERMS="$HAVE_PERMS $out"
        fi
    done
    [ "$any" -eq 1 ] && SCAN_OK=1
    return 0
}

can() { [ "$SCAN_OK" -ne 1 ] || [[ " $HAVE_PERMS " == *" $1 "* ]]; }

# By default gcloud sends the current project as the API quota project
# (X-Goog-User-Project), which needs serviceusage.services.use on it. Lab and
# student accounts usually lack that, and every storage / Cloud Build call then
# fails with "forbidden from accessing the bucket ... serviceusage.services.use".
# LEGACY mode stops sending the header (API quota is charged to gcloud's own
# client project instead). It changes quota attribution only - IAM on the actual
# resources is still enforced. Returns 1 if it was already on.
use_legacy_quota() {
    [ "${CLOUDSDK_BILLING_QUOTA_PROJECT:-}" = "LEGACY" ] && return 1
    export CLOUDSDK_BILLING_QUOTA_PROJECT=LEGACY
    warn "$1"
    warn "Switched gcloud to LEGACY quota mode (no X-Goog-User-Project header) for the rest of this run."
    return 0
}

scan_permissions
if [ "$SCAN_OK" -eq 1 ] && ! can serviceusage.services.use; then
    use_legacy_quota "This account lacks serviceusage.services.use on ${PROJECT_ID}."
fi

PROJECT_NUMBER=$(gcloud projects describe "$PROJECT_ID" --format='value(projectNumber)' 2>/dev/null | tr -d '[:space:]' || true)
DEFAULT_SA=""
[ -n "$PROJECT_NUMBER" ] && DEFAULT_SA="${PROJECT_NUMBER}-compute@developer.gserviceaccount.com"

# ------------------------------------------------------------------------
# PREFLIGHT 2/3 - APIs, verified against the project's real list of enabled
# services rather than trusting an "enable" call's exit code. Runs BEFORE the
# region menu: the menu asks Cloud Run which regions the project can use, and
# that fails until the API is on. A newly enabled API can take a short while to
# show up, so after enabling we poll the list until everything is really there.
# ------------------------------------------------------------------------
REQUIRED_APIS="run.googleapis.com cloudbuild.googleapis.com artifactregistry.googleapis.com storage.googleapis.com"

enabled_apis() { gcloud services list --enabled --project="$PROJECT_ID" --format='value(config.name)' 2>/dev/null; }

missing_apis() {   # prints the required APIs that are NOT enabled; returns 1 if the list can't be read
    local have api
    have=$(enabled_apis) || return 1
    for api in $REQUIRED_APIS; do
        printf '%s\n' "$have" | grep -qx "$api" || printf '%s ' "$api"
    done
    return 0
}

API_MISSING=""
if MISSING=$(missing_apis); then
    MISSING=${MISSING% }
    if [ -z "$MISSING" ]; then
        echo -e "  ${GREEN}APIs verified enabled: ${REQUIRED_APIS//.googleapis.com/}.${RESET}"
    else
        echo -e "  ${CYAN}Not enabled yet:${RESET} ${MISSING}"
        # shellcheck disable=SC2086
        run_quiet "Enabling APIs" preflight.log gcloud services enable $MISSING --project="$PROJECT_ID" || true
        for _ in 1 2 3 4 5 6 7 8 9 10 11 12; do
            MISSING=$(missing_apis) || break
            MISSING=${MISSING% }
            [ -z "$MISSING" ] && break
            sleep 5
        done
        if [ -z "$MISSING" ]; then
            echo -e "  ${GREEN}APIs now verified enabled.${RESET}"
        else
            API_MISSING="$MISSING"
            warn "Still NOT enabled: ${MISSING}"
            warn "An owner can run: gcloud services enable ${MISSING} --project=${PROJECT_ID}"
        fi
    fi
else
    # This account can't read the service list, so nothing can be verified.
    # shellcheck disable=SC2086
    if run_quiet "Enabling required Google APIs" preflight.log gcloud services enable $REQUIRED_APIS --project="$PROJECT_ID"; then
        warn "The enable call succeeded, but this account can't list services to double-check it."
    else
        warn "Can't verify or enable APIs from this account; assuming the lab already enabled them. Any real gap will show up as an error below."
    fi
fi
rm -f preflight.log

# ------------------------------------------------------------------------
# PREFLIGHT 3/3 - report
# ------------------------------------------------------------------------
scan_report() {
    if [ "$SCAN_OK" -ne 1 ]; then
        warn "Permission scan unavailable - continuing; any denial will be handled as it happens."
        return 0
    fi
    local blockers=0 p mark line=""
    for p in run.services.create cloudbuild.builds.create artifactregistry.repositories.create \
             storage.buckets.create resourcemanager.projects.setIamPolicy iam.serviceAccounts.actAs \
             serviceusage.services.use; do
        if can "$p"; then mark="${GREEN}ok${RESET}"; else mark="${RED}NO${RESET}"; fi
        line="${line}  ${p%%.*}:${p#*.}=${mark}"
    done
    echo -e "  ${CYAN}SCAN${RESET}${line}"
    can run.services.create || { echo -e "  ${RED}x This account can't create Cloud Run services - the deploy will fail.${RESET}"; blockers=1; }
    can cloudbuild.builds.create || { echo -e "  ${RED}x This account can't start Cloud Build builds - the build will fail.${RESET}"; blockers=1; }
    can iam.serviceAccounts.actAs || warn "! Can't act as the runtime service account - the deploy may fail with an 'actAs' error."
    can artifactregistry.repositories.create || warn "! Can't create Artifact Registry repos - will reuse an existing one, else gcr.io."
    can storage.buckets.create || warn "! Can't create buckets - visitor counters stay per-instance and the build falls back to GitHub source if uploading is blocked."
    can resourcemanager.projects.setIamPolicy || warn "! Can't change project IAM - the script won't try to; it will tell you what an owner must run."
    if [ -n "$API_MISSING" ]; then
        echo -e "  ${RED}x Required APIs are not enabled (${API_MISSING}); things that depend on them will fail.${RESET}"
        blockers=1
    fi
    if [ "$blockers" -eq 1 ] && [ -t 0 ]; then
        read -r -p "$(echo -e "  ${CYAN}Continue anyway? [y/N]: ${RESET}")" GO_ON
        [[ "$GO_ON" =~ ^[Yy] ]] || exit 1
    fi
}

scan_report
echo ""

echo -e "  ${CYAN}==================================================${RESET}"
echo -e "  ${GREEN}              CHOOSE PROXY ENGINE${RESET}"
echo -e "  ${CYAN}==================================================${RESET}"
echo -e "  ${YELLOW}1) HAProxy    - full protocol support incl. gRPC (recommended)${RESET}"
echo -e "  ${YELLOW}2) Envoy      - full protocol support incl. gRPC (fast & stable)${RESET}"
echo -e "  ${YELLOW}3) Caddy      - full protocol support incl. gRPC (fast & stable)${RESET}"
echo -e "  ${YELLOW}4) H2O        - full protocol support incl. gRPC${RESET}"
echo -e "  ${YELLOW}5) Traefik    - full protocol support incl. gRPC (recommended)${RESET}"
echo -e "  ${YELLOW}6) OpenResty  - WS/HTTPUpgrade/XHTTP/SSH-WS only, NO gRPC/H2 (nginx limitation)${RESET}"
echo -e "  ${YELLOW}7) SSH        - standalone SSH-over-WS (+ UDPGW), not the VLESS/etc stack${RESET}"
echo -e "  ${YELLOW}8) OVPN       - standalone WS relay to a REAL OpenVPN server on a VM${RESET}"
echo -e "  ${YELLOW}9) REALITY    - Cloud Run first, then an auto-created VM IP running REALITY (+ SSH-WS)${RESET}"
echo ""
read -r -p "$(echo -e "  ${CYAN}SELECT PROXY ENGINE [1-9] (Default 1): ${RESET}")" ENGINE_CHOICE

STANDALONE=0
case "$ENGINE_CHOICE" in
    2) ENGINE="Envoy";      PROXY_ENV="envoy";;
    3) ENGINE="Caddy";      PROXY_ENV="caddy";;
    4) ENGINE="H2O";        PROXY_ENV="h2o";;
    5) ENGINE="Traefik";    PROXY_ENV="traefik";;
    6) ENGINE="OpenResty";  PROXY_ENV="openresty";;
    7) ENGINE="SSH Gateway"; PROXY_ENV="ssh";        STANDALONE=1;;
    8) ENGINE="OVPN Relay";  PROXY_ENV="ovpn-relay"; STANDALONE=1;;
    9) ENGINE="REALITY Combo"; PROXY_ENV="reality";  STANDALONE=1;;
    *) ENGINE="HAProxy";    PROXY_ENV="haproxy";;
esac
DOCKERFILE="proxies/${PROXY_ENV}/Dockerfile"
if [ ! -f "$DOCKERFILE" ]; then
    echo -e "  ${RED}ERROR: ${DOCKERFILE} not found - repo layout looks wrong.${RESET}"
    exit 1
fi
echo -e "  ${GREEN}SELECTED PROXY ENGINE: ${ENGINE}${RESET}"
if [ "$PROXY_ENV" == "openresty" ]; then
    echo -e "  ${YELLOW}Note: gRPC/H2 endpoints will return 501 on this engine - nginx cannot${RESET}"
    echo -e "  ${YELLOW}multiplex HTTP/1.1 and cleartext HTTP/2 on one port. Pick another${RESET}"
    echo -e "  ${YELLOW}engine if you need those transports.${RESET}"
fi
echo ""

PANEL_KEY="${PANEL_KEY:-}"
PANEL_BUCKET=""
ADS_MODE="n/a"
if [ "$STANDALONE" -eq 0 ]; then
    echo -e "  ${CYAN}==================================================${RESET}"
    echo -e "  ${GREEN}                  ADS MODE${RESET}"
    echo -e "  ${CYAN}==================================================${RESET}"
    echo -e "  ${YELLOW}1) No ads   - blocks known ad/tracker domains via DNS${RESET}"
    echo -e "  ${YELLOW}2) Ads      - normal DNS, no blocking${RESET}"
    read -r -p "$(echo -e "  ${CYAN}CHOICE [1-2] (Default 1): ${RESET}")" ADS_CHOICE
    case "$ADS_CHOICE" in
        2) ADS_MODE="ads";;
        *) ADS_MODE="noads";;
    esac
    echo -e "  ${GREEN}ADS MODE: ${ADS_MODE}${RESET}"
    echo ""
fi

if [ -f "./regions.sh" ]; then
    source ./regions.sh
else
    echo -e "  ${RED}ERROR: regions.sh not found. Please ensure it is in the same directory.${RESET}"
    exit 1
fi

read -r -p "$(echo -e "  ${CYAN}SERVICE NAME [saeka]: ${RESET}")" INPUT_NAME
SERVICE_NAME=${INPUT_NAME:-saeka}
# Cloud Run names: lowercase letters, digits and hyphens, must start with a
# letter, max 49 chars. Anything else (e.g. "My_Service") fails the deploy.
CLEAN_NAME=$(printf '%s' "$SERVICE_NAME" | tr 'A-Z_' 'a-z-' | tr -cd 'a-z0-9-' | sed 's/^[^a-z]*//' | cut -c1-49 | sed 's/-*$//')
[ -n "$CLEAN_NAME" ] || CLEAN_NAME="saeka"
if [ "$CLEAN_NAME" != "$SERVICE_NAME" ]; then
    warn "Service name '${SERVICE_NAME}' isn't valid for Cloud Run; using '${CLEAN_NAME}'."
fi
SERVICE_NAME="$CLEAN_NAME"
IMAGE_TAG="${SERVICE_NAME}-${PROXY_ENV}"

echo ""
echo -e "  ${CYAN}SELECT MODE:${RESET}"
echo -e "  ${YELLOW}1) BROWSING      (1 vCPU / 2Gi  RAM)${RESET}"
echo -e "  ${YELLOW}2) STREAMING     (2 vCPU / 4Gi  RAM)${RESET}"
echo -e "  ${YELLOW}3) GAMING        (4 vCPU / 8Gi  RAM)${RESET}"
echo -e "  ${YELLOW}4) CUSTOM${RESET}"
echo ""
read -r -p "$(echo -e "  ${CYAN}CHOICE: ${RESET}")" MODE_CHOICE

case "$MODE_CHOICE" in
    2) CPU="2"; RAM="4Gi"; MODE="STREAMING"; MAX_INSTANCES="4";;
    3) CPU="4"; RAM="8Gi"; MODE="GAMING";    MAX_INSTANCES="4";;
    4)
        read -r -p "$(echo -e "  ${CYAN}CPU (1/2/4): ${RESET}")" CPU
        read -r -p "$(echo -e "  ${CYAN}RAM (2Gi/4Gi/8Gi): ${RESET}")" RAM
        read -r -p "$(echo -e "  ${CYAN}MAX INSTANCES (1/2/4): ${RESET}")" MAX_INSTANCES
        MODE="CUSTOM"
        case "$CPU" in 1|2|4|6|8) ;; *) warn "CPU '${CPU}' isn't valid (use 1/2/4); using 1."; CPU="1";; esac
        [[ "$RAM" =~ ^[0-9]+(Mi|Gi)$ ]] || { warn "RAM '${RAM}' isn't valid (use e.g. 2Gi); using 2Gi."; RAM="2Gi"; }
        if ! [[ "$MAX_INSTANCES" =~ ^[0-9]+$ ]] || [ "$MAX_INSTANCES" -lt 1 ]; then
            warn "MAX INSTANCES '${MAX_INSTANCES}' isn't valid; using 4."; MAX_INSTANCES="4"
        fi
        ;;
    *) CPU="1"; RAM="2Gi"; MODE="BROWSING"; MAX_INSTANCES="4";;
esac

# ------------------------------------------------------------------------
# IMAGE REPOSITORY + BUILD
#   Image repo, best option first: our own Artifact Registry repo, any Docker
#   repo already in the region (lab/student accounts often can't create one
#   but can push to what exists), a new repo, then legacy gcr.io.
#   Build source, best option first: the normal upload; our own staging bucket
#   (when Cloud Build's default "<project>_cloudbuild" bucket is off-limits,
#   which is the usual lab/student failure); building straight from GitHub.
# ------------------------------------------------------------------------
AR_REPO="saeka"

ensure_ar_repo() {
    local out="" attempt
    for attempt in 1 2 3; do
        gcloud artifacts repositories describe "$AR_REPO" --location="$REGION" --project="$PROJECT_ID" >/dev/null 2>&1 && return 0
        if out=$(gcloud artifacts repositories create "$AR_REPO" --repository-format=docker \
                    --location="$REGION" --description="404script images" --project="$PROJECT_ID" 2>&1); then
            return 0
        fi
        printf '%s' "$out" | grep -qi 'already exists' && return 0
        printf '%s' "$out" | grep -qiE 'permission|denied' && break     # retrying can't fix a denial
        sleep 5     # a just-enabled API can take a few seconds to be usable
    done
    return 1
}

pick_image_repo() {
    local existing
    gcloud artifacts repositories describe "$AR_REPO" --location="$REGION" --project="$PROJECT_ID" >/dev/null 2>&1 && return 0
    existing=$(gcloud artifacts repositories list --project="$PROJECT_ID" --location="$REGION" \
                   --filter='format=DOCKER' --format='value(name)' 2>/dev/null | head -n1 || true)
    if [ -n "$existing" ]; then
        AR_REPO="${existing##*/}"
        return 0
    fi
    can artifactregistry.repositories.create || return 1
    ensure_ar_repo
}

echo -e "  ${CYAN}Preparing the image repository in ${REGION}...${RESET}"
if pick_image_repo; then
    IMAGE_URI="${REGION}-docker.pkg.dev/${PROJECT_ID}/${AR_REPO}/${IMAGE_TAG}"
    echo -e "  ${GREEN}Using Artifact Registry repo '${AR_REPO}'.${RESET}"
else
    IMAGE_URI="gcr.io/${PROJECT_ID}/${IMAGE_TAG}"
    warn "No usable Artifact Registry repo (this account can't create one) - using ${IMAGE_URI}."
fi
echo ""

owner_hint() {
    warn "A project owner can fix Cloud Build permissions with:"
    warn "  gcloud projects add-iam-policy-binding ${PROJECT_ID} --member=serviceAccount:${DEFAULT_SA} --role=roles/cloudbuild.builds.builder"
}

# Cloud Build now runs as the project's default compute service account, which
# a new project/org may not have given build rights. Only touched when a build
# fails with a permission error, so the normal path stays fast.
heal_build_permissions() {
    if [ -z "$PROJECT_NUMBER" ] || ! can resourcemanager.projects.setIamPolicy; then
        warn "This account can't change project IAM, so Cloud Build permissions can't be fixed from here."
        owner_hint
        return 1
    fi
    local granted=0 sa role
    for sa in "$DEFAULT_SA" "${PROJECT_NUMBER}@cloudbuild.gserviceaccount.com"; do
        for role in roles/cloudbuild.builds.builder roles/artifactregistry.writer \
                    roles/logging.logWriter roles/storage.objectViewer; do
            if gcloud projects add-iam-policy-binding "$PROJECT_ID" \
                    --member="serviceAccount:${sa}" --role="$role" --condition=None --quiet >/dev/null 2>&1; then
                granted=$((granted + 1))
            fi
        done
    done
    if [ "$granted" -eq 0 ]; then
        warn "Granting Cloud Build rights failed."
        owner_hint
        return 1
    fi
    echo -e "  ${GREEN}Granted Cloud Build build/push rights (${granted} bindings).${RESET}"
    return 0
}

CB_CONFIG=$(mktemp)
CB_CONFIG_GH=""
cat > "$CB_CONFIG" <<YAML
timeout: '1200s'
steps:
  - name: 'gcr.io/cloud-builders/docker'
    args: ['build', '-f', '${DOCKERFILE}', '-t', '${IMAGE_URI}', '.']
images:
  - '${IMAGE_URI}'
options:
  logging: CLOUD_LOGGING_ONLY
YAML

STAGING_BUCKET=$(printf '%s' "${PROJECT_ID}-${SERVICE_NAME}-build" | tr 'A-Z_' 'a-z-' | tr -cd 'a-z0-9-' | cut -c1-63 | sed 's/-*$//')
prepare_staging_bucket() {
    gcloud storage buckets describe "gs://${STAGING_BUCKET}" --project="$PROJECT_ID" >/dev/null 2>&1 && return 0
    can storage.buckets.create || return 1
    gcloud storage buckets create "gs://${STAGING_BUCKET}" --project="$PROJECT_ID" --location="$REGION" \
        --uniform-bucket-level-access --public-access-prevention --quiet >/dev/null 2>&1
}

# Last resort: let Cloud Build fetch the code itself, so nothing is uploaded to
# a bucket. Needs a public https remote; builds the committed code, not local edits.
REPO_URL=""; REPO_COMMIT=""
if git -C "$SCRIPT_DIR" rev-parse --git-dir >/dev/null 2>&1; then
    REPO_URL=$(git -C "$SCRIPT_DIR" config --get remote.origin.url 2>/dev/null | sed -E 's#^(https://)[^@/]+@#\1#' || true)
    REPO_COMMIT=$(git -C "$SCRIPT_DIR" rev-parse HEAD 2>/dev/null || true)
fi
github_source_ok() {
    [[ "$REPO_URL" == https://* ]] && [ -n "$REPO_COMMIT" ] || return 1
    CB_CONFIG_GH=$(mktemp)
    cat > "$CB_CONFIG_GH" <<YAML
timeout: '1200s'
steps:
  - name: 'gcr.io/cloud-builders/git'
    args: ['clone', '${REPO_URL}', 'src']
  - name: 'gcr.io/cloud-builders/git'
    dir: 'src'
    args: ['checkout', '${REPO_COMMIT}']
  - name: 'gcr.io/cloud-builders/docker'
    dir: 'src'
    args: ['build', '-f', '${DOCKERFILE}', '-t', '${IMAGE_URI}', '.']
images:
  - '${IMAGE_URI}'
options:
  logging: CLOUD_LOGGING_ONLY
YAML
}

BUILD_MODE="upload"
BUILD_NOTE=""
build_image() {
    case "$BUILD_MODE" in
        staging) gcloud builds submit . --config "$CB_CONFIG" --project="$PROJECT_ID" \
                     --gcs-source-staging-dir="gs://${STAGING_BUCKET}/source";;
        github)  gcloud builds submit --no-source --config "$CB_CONFIG_GH" --project="$PROJECT_ID";;
        *)       gcloud builds submit . --config "$CB_CONFIG" --project="$PROJECT_ID";;
    esac
}

# gcloud's plain "builds submit" doesn't show Cloud Logging output, and we build
# with CLOUD_LOGGING_ONLY (no bucket needed), so a build that STARTS and then
# fails would otherwise look like an empty error. Ask Cloud Build why.
build_failure_details() {
    local id
    id=$(grep -ohE '[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}' build.log 2>/dev/null | head -n1 || true)
    [ -n "$id" ] || return 0
    echo -e "  ${CYAN}Cloud Build ${id:0:8} says:${RESET}"
    gcloud builds describe "$id" --project="$PROJECT_ID" \
        --format='value(status,statusDetail,failureInfo.detail)' 2>&1 | grep -v '^$' | head -n 3 | cut -c1-200 | sed 's/^/    /' || true
    gcloud logging read "resource.type=\"build\" AND resource.labels.build_id=\"${id}\"" --project="$PROJECT_ID" \
        --order=desc --limit=40 --format='value(textPayload)' 2>/dev/null | grep -v '^$' | head -n 18 | tac | cut -c1-200 | sed 's/^/    | /' || true
    return 0
}

BUCKET_ERR_RE='forbidden from accessing the bucket|serviceusage\.services\.use|_cloudbuild|storage\.objects\.|staging'
PERM_ERR_RE='permission|denied|forbidden|not have access|service account|\<iam\>'
TRIED_QUOTA=0; TRIED_STAGING=0; TRIED_GITHUB=0; TRIED_HEAL=0
build_ok=0
while :; do
    if run_quiet "Building ${ENGINE} image${BUILD_NOTE}" build.log build_image; then
        build_ok=1
        break
    fi
    # Rung 1: refused because of the API quota project (see use_legacy_quota).
    if [ "$TRIED_QUOTA" -eq 0 ] && grep -qiE 'serviceusage\.services\.use|USER_PROJECT_DENIED|forbidden from accessing the bucket' build.log; then
        TRIED_QUOTA=1
        if use_legacy_quota "Cloud Build was refused using ${PROJECT_ID} as the API quota project."; then
            continue
        fi
    fi
    # Rung 2: the default "<project>_cloudbuild" bucket is off-limits -> own staging bucket.
    # Rung 3: nothing can be uploaded -> let Cloud Build clone from GitHub.
    if [ "$BUILD_MODE" = "upload" ] && [ "$TRIED_STAGING" -eq 0 ] && grep -qiE "$BUCKET_ERR_RE" build.log; then
        TRIED_STAGING=1
        warn "Cloud Build's default source bucket isn't usable by this account - trying our own staging bucket."
        if prepare_staging_bucket; then
            BUILD_MODE="staging"; BUILD_NOTE=" (own staging bucket)"
            continue
        fi
        warn "Couldn't create a staging bucket either."
    fi
    if [ "$BUILD_MODE" != "github" ] && [ "$TRIED_GITHUB" -eq 0 ] && grep -qiE "$BUCKET_ERR_RE" build.log && github_source_ok; then
        TRIED_GITHUB=1
        BUILD_MODE="github"; BUILD_NOTE=" (from GitHub source)"
        warn "Source can't be uploaded from here - building straight from GitHub (${REPO_URL} @ ${REPO_COMMIT:0:7})."
        warn "Only committed + pushed code is built; uncommitted local edits are not included."
        continue
    fi
    if [ "$TRIED_HEAL" -eq 0 ] && grep -qiE "$PERM_ERR_RE" build.log; then
        TRIED_HEAL=1
        if heal_build_permissions; then
            echo -e "  ${YELLOW}Retrying the build once (IAM changes take a few seconds to apply)...${RESET}"
            sleep 20
            continue
        fi
    fi
    break
done
rm -f "$CB_CONFIG" "$CB_CONFIG_GH"
if [ "$build_ok" -ne 1 ]; then
    echo -e "  ${RED}BUILD FAILED.${RESET} ${YELLOW}The last error is shown above; full log: ./build.log${RESET}"
    build_failure_details
    if grep -qiE "$BUCKET_ERR_RE|$PERM_ERR_RE" build.log; then
        warn "Every route was tried (LEGACY quota mode, own staging bucket, GitHub source) and this account is still refused."
        warn "That is a limit on the account itself, which no script can grant. Use a project where you have Editor/Owner,"
        warn "or ask an owner for roles/cloudbuild.builds.editor and roles/storage.admin on ${PROJECT_ID}."
    fi
    warn "To see exactly what this account can and can't do, run:  bash doctor.sh   (then send doctor-report.txt)"
    exit 1
fi

SSH_USERS_CSV=""; SSH_HASHED_CSV=""; SSH_USER_LIST=()
OVPN_HOST=""; OVPN_PORT=1194; OVPN_PROFILE=""
# Web panel setup, shared by every engine: sets PANEL_KEY, PANEL_BUCKET, PANEL_OBJECT.
setup_panel() {
    # ------------------------------------------------------------------
    # SAEKA PANEL (served at the service root by every Xray engine above).
    #   PANEL_KEY    - access key that unlocks credentials / links in the UI.
    #                  Pre-set it with `PANEL_KEY=... ./deploy.sh`, type one
    #                  below, or let this script generate one.
    #   PANEL_BUCKET - Cloud Storage bucket holding the shared visitor counter,
    #                  so totals survive restarts and every Cloud Run instance
    #                  adds to the same number. Optional: if it can't be
    #                  created the panel still works with per-instance counters.
    # ------------------------------------------------------------------
    echo -e "  ${CYAN}==================================================${RESET}"
    echo -e "  ${GREEN}                  WEB PANEL${RESET}"
    echo -e "  ${CYAN}==================================================${RESET}"
    # No password by default: the panel is open. Lock it with `PANEL_KEY=... ./deploy.sh`.
    PANEL_KEY=$(printf '%s' "${PANEL_KEY:-}" | tr -dc 'A-Za-z0-9_-')
    if [ -z "$PANEL_KEY" ]; then
        echo -e "  ${YELLOW}Panel: no password (open). Anyone with the URL can see the credentials and create logins.${RESET}"
        echo -e "  ${YELLOW}       To lock it, run again with  PANEL_KEY=yourkey ./deploy.sh${RESET}"
    fi

    # ---- Broadcast code: lets panels in DIFFERENT projects / accounts find each other.
    # Every deploy that uses the same code publishes its URL into one shared bucket whose name is
    # derived from the code; a later deploy (new account, new project) reads it and learns the URLs.
    BROADCAST_CODE=$(printf '%s' "${BROADCAST_CODE:-}" | tr -dc 'A-Za-z0-9_-')
    # Default = the code this service already runs with (a redeploy must NOT start a new group),
    # else the code last used from this machine (so deploys in other projects join the same group).
    BC_FILE="${HOME:-.}/.saeka-broadcast-code"
    BC_DEFAULT=$(gcloud run services describe "$SERVICE_NAME" --project="$PROJECT_ID" --region "${REGION:-us-central1}" \
        --format=json 2>/dev/null | python3 -c '
import json, sys
try:
    d = json.load(sys.stdin)
    for c in d["spec"]["template"]["spec"]["containers"]:
        for e in c.get("env", []):
            if e.get("name") == "PANEL_BROADCAST_CODE":
                print("".join(ch for ch in str(e.get("value", "")) if ch.isalnum() or ch in "_-")[:64]); raise SystemExit
except SystemExit:
    pass
except Exception:
    pass' 2>/dev/null || true)
    [ -n "$BC_DEFAULT" ] || BC_DEFAULT=$(tr -dc 'A-Za-z0-9_-' < "$BC_FILE" 2>/dev/null | head -c 64 || true)
    if [ -z "$BROADCAST_CODE" ]; then
        if [ -n "$BC_DEFAULT" ]; then
            read -r -p "$(echo -e "  ${CYAN}Broadcast code - same on every deploy, any project [${BC_DEFAULT}] (Enter = keep, or type another): ${RESET}")" BC_IN
        else
            read -r -p "$(echo -e "  ${CYAN}Broadcast code - use the SAME on every deploy, any project (blank = make a new one): ${RESET}")" BC_IN
        fi
        BROADCAST_CODE=$(printf '%s' "$BC_IN" | tr -dc 'A-Za-z0-9_-')
        [ -n "$BROADCAST_CODE" ] || BROADCAST_CODE="$BC_DEFAULT"
    fi
    [ -n "$BROADCAST_CODE" ] || BROADCAST_CODE=$( (openssl rand -hex 8 2>/dev/null || date +%s%N | sha256sum) | tr -dc 'a-f0-9' | cut -c1-16 || true)
    if [ "${#BROADCAST_CODE}" -lt 8 ]; then
        warn "Broadcast code '${BROADCAST_CODE}' is short: anyone who guesses it can list and join this group. 8+ random characters is safer."
    fi
    ( umask 077; printf '%s\n' "$BROADCAST_CODE" > "$BC_FILE" ) 2>/dev/null || true
    BEACON_BUCKET="saeka-bc-$(printf '%s' "saeka-beacon/v1:${BROADCAST_CODE}" | sha256sum | cut -c1-24)"
    beacon_http() { curl -s -o /dev/null -w '%{http_code}' --max-time 10 "https://storage.googleapis.com/storage/v1/b/${BEACON_BUCKET}/o?maxResults=1" 2>/dev/null || true; }
    BEACON_STATE=$(beacon_http)
    if [ "$BEACON_STATE" = "404" ]; then
        if gcloud storage buckets create "gs://${BEACON_BUCKET}" --project="$PROJECT_ID" --location=us \
                --uniform-bucket-level-access --quiet >/dev/null 2>&1; then
            printf '%s' '{"rule":[{"action":{"type":"Delete"},"condition":{"age":30}}]}' > beacon-lifecycle.json
            gcloud storage buckets update "gs://${BEACON_BUCKET}" --lifecycle-file=beacon-lifecycle.json --quiet >/dev/null 2>&1 || true
            rm -f beacon-lifecycle.json
            for role in roles/storage.objectViewer roles/storage.objectCreator; do
                gcloud storage buckets add-iam-policy-binding "gs://${BEACON_BUCKET}" --member=allUsers --role="$role" --quiet >/dev/null 2>&1 || BEACON_STATE="noshare"
            done
            [ "$BEACON_STATE" = "noshare" ] || BEACON_STATE=$(beacon_http)
        else
            BEACON_STATE="nocreate"
        fi
    fi
    case "$BEACON_STATE" in
        200) echo -e "  ${GREEN}Broadcast: this deploy will publish its URL (code: ${BROADCAST_CODE}).${RESET}";;
        noshare) warn "Broadcast bucket gs://${BEACON_BUCKET} exists but could not be shared publicly (an organisation policy may block allUsers). Cross-project discovery will not work.";;
        nocreate) warn "Could not create the broadcast bucket gs://${BEACON_BUCKET}. The panel will try to create it itself; if that fails, cross-project discovery is off.";;
        *) warn "Broadcast bucket answered HTTP ${BEACON_STATE:-none}; the panel will keep retrying.";;
    esac
    echo ""

    # The service account the Cloud Run service actually runs as: whatever an
    # existing revision uses, else the project's default compute account.
    resolve_runtime_sa() {
        local sa
        sa=$(gcloud run services describe "$SERVICE_NAME" --region "$REGION" --project="$PROJECT_ID" \
                --format='value(spec.template.spec.serviceAccountName)' 2>/dev/null | tr -d '[:space:]' || true)
        printf '%s' "${sa:-$DEFAULT_SA}"
    }

    # Give a service account read/write on the counter bucket. Retries (a new
    # account or bucket can take a few seconds to be visible) and keeps the
    # real error in BUCKET_IAM_ERR instead of throwing it away.
    BUCKET_IAM_ERR=""
    bucket_grant() {
        local sa="$1" bkt="${2:-$PANEL_BUCKET}" out="" attempt
        [ -n "$sa" ] || { BUCKET_IAM_ERR="runtime service account unknown"; return 1; }
        for attempt in 1 2 3; do
            if out=$(gcloud storage buckets add-iam-policy-binding "gs://${bkt}" \
                        --member="serviceAccount:${sa}" --role="roles/storage.objectAdmin" --quiet 2>&1); then
                BUCKET_IAM_ERR=""
                return 0
            fi
            sleep 4
        done
        BUCKET_IAM_ERR=$(printf '%s' "$out" | grep -v '^$' | tail -n 2 | tr '\n' ' ')
        return 1
    }

    # One bucket per PROJECT (not per service): every deploy from this script
    # writes itself into panel/servers.json there, so the panel's "Find server"
    # lists them all. Each service keeps its own counter object in it.
    PANEL_BUCKET=$(printf '%s' "${PROJECT_ID}-saeka-panel" | tr 'A-Z_' 'a-z-' | tr -cd 'a-z0-9-' | cut -c1-63 | sed 's/-*$//')
    if gcloud storage buckets describe "gs://${PANEL_BUCKET}" --project="$PROJECT_ID" >/dev/null 2>&1 \
        || { can storage.buckets.create \
             && run_quiet "Creating visitor-counter bucket" panel-bucket.log \
                gcloud storage buckets create "gs://${PANEL_BUCKET}" --project="$PROJECT_ID" \
                    --location="$REGION" --uniform-bucket-level-access \
                    --public-access-prevention --quiet; }; then
        rm -f panel-bucket.log
        RUNTIME_SA=$(resolve_runtime_sa)
        if bucket_grant "$RUNTIME_SA"; then
            echo -e "  ${GREEN}Bucket access granted to ${RUNTIME_SA}.${RESET}"
        else
            warn "Couldn't grant bucket access to ${RUNTIME_SA:-the runtime service account}: ${BUCKET_IAM_ERR}"
            warn "Continuing - many projects already give that account access through the Editor role."
            warn "The check after deploy will confirm whether the counter really syncs."
        fi
        echo -e "  ${GREEN}Visitor counter store: gs://${PANEL_BUCKET}${RESET}"
    else
        PANEL_BUCKET=""
        warn "Could not create a counter bucket - the panel will count per instance only."
    fi
    echo ""
    PANEL_OBJECT="panel/state-${SERVICE_NAME}.json"
}

SSH_USERS_CSV=""
if [ "$PROXY_ENV" == "ssh" ]; then
    echo -e "  ${CYAN}==================================================${RESET}"
    echo -e "  ${GREEN}           SSH GATEWAY - TUNNEL USERS${RESET}"
    echo -e "  ${CYAN}==================================================${RESET}"
    echo -e "  ${YELLOW}Path: /saeka-ssh (fake-WS-handshake + raw passthrough, matching${RESET}"
    echo -e "  ${YELLOW}HTTP Injector / NPV Tunnel style clients - not real RFC6455 WS).${RESET}"
    echo ""
    ask_ssh_users
    echo ""
    read -r -p "$(echo -e "  ${CYAN}Add OpenVPN too (a VM is created automatically)? [y/N]: ${RESET}")" WANT_OVPN
    if [[ "${WANT_OVPN:-n}" =~ ^[Yy] ]]; then
        if auto_vm "${SERVICE_NAME}-vm" --no-reality --ovpn-port 1194; then
            OVPN_HOST=$(json_get "$VM_RESULT" ip)
            OVPN_PORT=$(json_get "$VM_RESULT" openvpn.port); OVPN_PORT=${OVPN_PORT:-1194}
            OVPN_PROFILE=$(json_get "$VM_RESULT" openvpn.profile_b64)
            echo -e "  ${GREEN}OpenVPN VM ready at ${OVPN_HOST}:${OVPN_PORT}${RESET}"
        else
            read -r -p "$(echo -e "  ${CYAN}Existing OpenVPN VM IP (blank = skip OpenVPN): ${RESET}")" OVPN_HOST
            OVPN_HOST=$(printf '%s' "$OVPN_HOST" | tr -cd 'A-Za-z0-9.-')
        fi
        rm -f "${VM_RESULT:-}"
    fi
    echo ""
    ENV_VARS="^@^SSH_USERS_HASHED=${SSH_HASHED_CSV}"
    if [ -n "$OVPN_HOST" ]; then
        ENV_VARS="${ENV_VARS}@OVPN_UPSTREAM_HOST=${OVPN_HOST}@OVPN_UPSTREAM_PORT=${OVPN_PORT}"
        [ -z "$OVPN_PROFILE" ] || ENV_VARS="${ENV_VARS}@OVPN_PROFILE_B64=${OVPN_PROFILE}"
    fi
elif [ "$PROXY_ENV" == "ovpn-relay" ]; then
    echo -e "  ${CYAN}==================================================${RESET}"
    echo -e "  ${GREEN}        OVPN - CLOUD RUN + VM IP COMBINED${RESET}"
    echo -e "  ${CYAN}==================================================${RESET}"
    echo -e "  ${YELLOW}Cloud Run is the entry; it relays /saeka-ovpn to a real OpenVPN${RESET}"
    echo -e "  ${YELLOW}server on a VM. The VM is created and configured for you, the two${RESET}"
    echo -e "  ${YELLOW}are connected automatically, and /cert serves your .ovpn profile.${RESET}"
    echo ""
    OVPN_PORT=1194
    read -r -p "$(echo -e "  ${CYAN}Create the OpenVPN VM automatically? [Y/n]: ${RESET}")" VM_AUTO
    if ! [[ "${VM_AUTO:-y}" =~ ^[Nn] ]]; then
        if auto_vm "${SERVICE_NAME}-vm" --no-reality --ovpn-port 1194; then
            OVPN_HOST=$(json_get "$VM_RESULT" ip)
            OVPN_PORT=$(json_get "$VM_RESULT" openvpn.port); OVPN_PORT=${OVPN_PORT:-1194}
            OVPN_PROFILE=$(json_get "$VM_RESULT" openvpn.profile_b64)
            echo -e "  ${GREEN}OpenVPN VM ready at ${OVPN_HOST}:${OVPN_PORT}${RESET}"
        fi
        rm -f "${VM_RESULT:-}"
    fi
    if [ -z "$OVPN_HOST" ]; then
        read -r -p "$(echo -e "  ${CYAN}OpenVPN VM static IP or hostname (blank = none yet): ${RESET}")" OVPN_HOST
        OVPN_HOST=$(printf '%s' "$OVPN_HOST" | tr -cd 'A-Za-z0-9.-')
        read -r -p "$(echo -e "  ${CYAN}OpenVPN port [1194]: ${RESET}")" OVPN_PORT
        OVPN_PORT=$(printf '%s' "${OVPN_PORT:-1194}" | tr -cd '0-9'); OVPN_PORT=${OVPN_PORT:-1194}
    fi
    if [ -z "$OVPN_HOST" ]; then
        echo -e "  ${RED}No VM address - the relay starts but every connection will fail.${RESET}"
    fi
    echo -e "  ${CYAN}Login for the profile download (/cert):${RESET}"
    ask_ssh_users
    echo ""
    ENV_VARS="^@^OVPN_UPSTREAM_HOST=${OVPN_HOST}@OVPN_UPSTREAM_PORT=${OVPN_PORT}@CERT_USERS_HASHED=${SSH_HASHED_CSV}"
    [ -z "$OVPN_PROFILE" ] || ENV_VARS="${ENV_VARS}@OVPN_PROFILE_B64=${OVPN_PROFILE}"
elif [ "$PROXY_ENV" == "reality" ]; then
    echo -e "  ${CYAN}==================================================${RESET}"
    echo -e "  ${GREEN}        REALITY COMBO - CLOUD RUN + VM IP${RESET}"
    echo -e "  ${CYAN}==================================================${RESET}"
    echo -e "  ${YELLOW}Traffic enters Cloud Run first, then it is relayed to a VM's static${RESET}"
    echo -e "  ${YELLOW}IP where Xray VLESS+REALITY listens. This script creates and${RESET}"
    echo -e "  ${YELLOW}configures that VM for you (Compute Engine, ~3 minutes).${RESET}"
    echo ""
    TCP_HOST=""; TCP_PORT=443; REALITY_LINK=""; REALITY_NAMES=""
    VM_NAME="${SERVICE_NAME}-vm"
    read -r -p "$(echo -e "  ${CYAN}Create the REALITY VM automatically? [Y/n]: ${RESET}")" VM_AUTO
    if ! [[ "${VM_AUTO:-y}" =~ ^[Nn] ]]; then
        read -r -p "$(echo -e "  ${CYAN}REALITY server name [www.microsoft.com]: ${RESET}")" R_SNI
        R_SNI=$(printf '%s' "${R_SNI:-www.microsoft.com}" | tr -cd 'A-Za-z0-9.,-')
        read -r -p "$(echo -e "  ${CYAN}Also run OpenVPN on the same VM? [y/N]: ${RESET}")" WANT_OVPN
        VM_FLAGS=(--reality-port 443 --sni "$R_SNI")
        [[ "${WANT_OVPN:-n}" =~ ^[Yy] ]] && VM_FLAGS+=(--ovpn-port 1194)
        if auto_vm "$VM_NAME" "${VM_FLAGS[@]}"; then
            TCP_HOST=$(json_get "$VM_RESULT" ip)
            TCP_PORT=$(json_get "$VM_RESULT" reality.port); TCP_PORT=${TCP_PORT:-443}
            REALITY_LINK=$(json_get "$VM_RESULT" reality.link)
            REALITY_NAMES=$(python3 -I -c 'import json,sys; print(",".join(json.load(open(sys.argv[1])).get("reality",{}).get("serverNames",[])))' "$VM_RESULT" 2>/dev/null || true)
            if [[ "${WANT_OVPN:-n}" =~ ^[Yy] ]] && [ "$(json_get "$VM_RESULT" openvpn.enabled)" = "True" ]; then
                OVPN_HOST="$TCP_HOST"; OVPN_PORT=$(json_get "$VM_RESULT" openvpn.port); OVPN_PORT=${OVPN_PORT:-1194}
                OVPN_PROFILE=$(json_get "$VM_RESULT" openvpn.profile_b64)
            fi
            echo -e "  ${GREEN}VM ready at ${TCP_HOST}:${TCP_PORT}${RESET}"
        fi
        rm -f "${VM_RESULT:-}"
    fi
    if [ -z "$TCP_HOST" ]; then
        read -r -p "$(echo -e "  ${CYAN}VM static IP or hostname (blank = none yet): ${RESET}")" TCP_HOST
        TCP_HOST=$(printf '%s' "$TCP_HOST" | tr -cd 'A-Za-z0-9.-')
        read -r -p "$(echo -e "  ${CYAN}REALITY port on the VM [443]: ${RESET}")" TCP_PORT
        TCP_PORT=$(printf '%s' "${TCP_PORT:-443}" | tr -cd '0-9'); TCP_PORT=${TCP_PORT:-443}
    fi
    echo ""
    ask_ssh_users
    if [ -z "$TCP_HOST" ]; then
        echo -e "  ${RED}No VM address - the relay starts but /saeka-tcp will not connect.${RESET}"
    fi
    echo ""
    ENV_VARS="^@^SSH_USERS_HASHED=${SSH_HASHED_CSV}@TCP_UPSTREAM_HOST=${TCP_HOST}@TCP_UPSTREAM_PORT=${TCP_PORT}"
    if [ -n "$OVPN_HOST" ]; then
        ENV_VARS="${ENV_VARS}@OVPN_UPSTREAM_HOST=${OVPN_HOST}@OVPN_UPSTREAM_PORT=${OVPN_PORT}"
        [ -z "$OVPN_PROFILE" ] || ENV_VARS="${ENV_VARS}@OVPN_PROFILE_B64=${OVPN_PROFILE}"
    fi
else
    setup_panel
    # PANEL_RANDOM_ONLY=1: the fixed deploy-time login is removed at start, so only the random logins the
    # panel generates can connect (and each one works for a single device at a time).
    ENV_VARS="ADS_MODE=${ADS_MODE}${PANEL_KEY:+,PANEL_KEY=${PANEL_KEY}},PANEL_BUCKET=${PANEL_BUCKET},PANEL_OBJECT=${PANEL_OBJECT},PANEL_BROADCAST_CODE=${BROADCAST_CODE},PANEL_RANDOM_ONLY=1"
fi
if [ "$STANDALONE" -eq 1 ]; then
    # SSH / OVPN / REALITY engines carry the panel too (run.app opens it in a browser).
    setup_panel
    ENV_VARS="${ENV_VARS}${PANEL_KEY:+@PANEL_KEY=${PANEL_KEY}}@PANEL_BUCKET=${PANEL_BUCKET}@PANEL_OBJECT=${PANEL_OBJECT}@PANEL_BROADCAST_CODE=${BROADCAST_CODE}"
fi

# --allow-unauthenticated makes the service public by granting allUsers the
# invoker role. An org policy (domain-restricted sharing) can refuse that; gcloud
# then exits non-zero even though the revision deployed. PUBLIC_FLAG is flipped to
# --no-invoker-iam-check in that case, which makes the service public without an
# IAM binding.
PUBLIC_FLAG="--allow-unauthenticated"

deploy_attempt() {
    local cpu="$1" mem="$2" maxi="$3"
    shift 3
    gcloud run deploy "$SERVICE_NAME" \
        --image "$IMAGE_URI" \
        --platform managed --region "$REGION" \
        --cpu "$cpu" --memory "$mem" --port 8080 \
        --max-instances "$maxi" \
        --timeout 3600 "$PUBLIC_FLAG" --project="$PROJECT_ID" \
        --set-env-vars "$ENV_VARS" \
        --quiet "$@"
}

deploy_tier() {
    case "$1" in
        1) deploy_attempt "$CPU" "$RAM" "$MAX_INSTANCES" --concurrency 100 --cpu-boost --no-cpu-throttling --min-instances 1;;
        2) deploy_attempt 1 2Gi 2 --concurrency 50 --no-cpu-throttling --min-instances 1;;
        *) deploy_attempt 1 2Gi 2 --concurrency 25 --min-instances 0;;
    esac
}

echo ""
DEPLOY_NOTE=""
deployed=0
for tier in 1 2 3; do
    case "$tier" in
        1) tier_label="full tier";    tier_note="full stability tuning (always-on CPU, concurrency 100)";;
        2) tier_label="reduced tier"; tier_note="reduced tier - project quota couldn't fit ${MODE} (concurrency 50)";;
        *) tier_label="minimal tier"; tier_note="minimal tier, no always-on CPU - expect cold-start delay after idle (concurrency 25)";;
    esac
    for pass in 1 2; do
        if run_quiet "Deploying to Cloud Run in ${REGION} (${tier_label})" deploy.log deploy_tier "$tier"; then
            deployed=1
            DEPLOY_NOTE="$tier_note"
            break 2
        fi
        if [ "$pass" -eq 1 ] && [ "$PUBLIC_FLAG" = "--allow-unauthenticated" ] \
                && grep -qiE 'Setting IAM policy failed|allowedPolicyMemberDomains|allUsers' deploy.log; then
            warn "An organization policy blocks public (allUsers) access - retrying with --no-invoker-iam-check."
            PUBLIC_FLAG="--no-invoker-iam-check"
            continue
        fi
        break
    done
done
if [ "$deployed" -ne 1 ]; then
    echo -e "  ${RED}DEPLOYMENT FAILED on every tier.${RESET}"
    echo -e "  ${YELLOW}The error from the last attempt is shown above; the full log is ./deploy.log.${RESET}"
    exit 1
fi

SERVICE_URL=$(gcloud run services describe "$SERVICE_NAME" --region "$REGION" --project="$PROJECT_ID" --format='value(status.url)' 2>/dev/null)
CLEAN_HOST=$(echo "$SERVICE_URL" | sed 's|https://||')

echo ""
echo -e "  ${GREEN}DEPLOYED SUCCESSFULLY WITH ${ENGINE}${RESET}"
echo ""
echo -e "  ${CYAN}RAW HOST   ${GREEN}https://${CLEAN_HOST}${RESET}"
echo -e "  ${CYAN}TIER       ${GREEN}${DEPLOY_NOTE}${RESET}"
echo -e "  ${CYAN}ENGINE     ${GREEN}${ENGINE}${RESET}"
if [ "$STANDALONE" -eq 0 ]; then
    echo -e "  ${CYAN}ADS MODE   ${GREEN}${ADS_MODE}${RESET}"
fi
echo -e "  ${CYAN}CPU / RAM  ${GREEN}${CPU} vCPU / ${RAM}${RESET}"
echo ""

# ---- standalone gateways: prove the tunnel path really answers (no silent 503) ---
GATEWAY_FAIL=0
gateway_code() {  # HTTP status of a real Upgrade handshake against $1 (101 = tunnel is open)
    curl -s -o /dev/null -w '%{http_code}' --max-time 4 --http1.1 \
        -H 'Connection: Upgrade' -H 'Upgrade: websocket' \
        -H 'Sec-WebSocket-Key: dGhlIHNhbXBsZSBub25jZQ==' -H 'Sec-WebSocket-Version: 13' \
        "https://${CLEAN_HOST}$1" 2>/dev/null || true
}
check_gateway_path() {  # check_gateway_path PATH WHAT
    local path="$1" what="$2" code="" i
    for i in $(seq 1 15); do                      # a cold start can take ~30-60s
        code=$(gateway_code "$path")
        [ "$code" = "101" ] && break
        sleep 4
    done
    if [ "$code" = "101" ]; then
        echo -e "  ${GREEN}CHECK  ${path}  -> 101 tunnel open (${what})${RESET}"
        return 0
    fi
    GATEWAY_FAIL=1
    echo -e "  ${RED}CHECK  ${path}  -> HTTP ${code:-none} (${what})${RESET}"
    case "$code" in
        502) echo -e "  ${YELLOW}         502 = Cloud Run is fine but cannot reach the target. For the VM paths that${RESET}"
             echo -e "  ${YELLOW}         means the VM port/firewall; for /saeka-ssh the container's SSH server.${RESET}";;
        503) echo -e "  ${YELLOW}         503 = Cloud Run has no healthy instance. The container log below says why.${RESET}";;
        000|"") echo -e "  ${YELLOW}         no answer at all - the service is not reachable from this shell.${RESET}";;
    esac
    return 1
}
if [ "$STANDALONE" -eq 1 ]; then
    echo -e "  ${CYAN}Verifying the tunnel paths (a real HTTP-Upgrade handshake)...${RESET}"
    for _ in $(seq 1 15); do
        [ "$(curl -s -o /dev/null -w '%{http_code}' --max-time 5 "https://${CLEAN_HOST}/health" 2>/dev/null || true)" = "200" ] && break
        sleep 4
    done
    case "$PROXY_ENV" in
        ssh)        check_gateway_path /saeka-ssh "SSH over WS" || true
                    [ -z "${OVPN_HOST:-}" ] || check_gateway_path /saeka-ovpn "OpenVPN on ${OVPN_HOST}" || true;;
        ovpn-relay) check_gateway_path /saeka-ovpn "OpenVPN on ${OVPN_HOST:-?}" || true;;
        reality)    check_gateway_path /saeka-ssh "SSH over WS" || true
                    [ -z "${TCP_HOST:-}" ] || check_gateway_path /saeka-tcp "REALITY on ${TCP_HOST}:${TCP_PORT}" || true
                    [ -z "${OVPN_HOST:-}" ] || check_gateway_path /saeka-ovpn "OpenVPN on ${OVPN_HOST}" || true;;
    esac
    if [ "$GATEWAY_FAIL" -ne 0 ]; then
        echo ""
        echo -e "  ${YELLOW}Gateway self-report (/healthz):${RESET}"
        curl -s --max-time 8 "https://${CLEAN_HOST}/healthz" 2>/dev/null | sed 's/^/    /' || true
        echo ""
        echo -e "  ${YELLOW}Last container log lines:${RESET}"
        gcloud logging read "resource.type=\"cloud_run_revision\" AND resource.labels.service_name=\"${SERVICE_NAME}\"" \
            --project="$PROJECT_ID" --limit=30 --freshness=15m --format='value(textPayload)' 2>/dev/null \
            | grep -v '^$' | head -n 30 | tac | cut -c1-200 | sed 's/^/    /' || true
    fi
    echo ""
fi

if true; then
    PANEL_URL="https://${CLEAN_HOST}"
    PANEL_UP="no"
    for _ in 1 2 3 4 5 6 7 8; do
        if [ "$(curl -s -o /dev/null -w '%{http_code}' --max-time 8 "${PANEL_URL}/api/health" 2>/dev/null || true)" = "200" ]; then
            PANEL_UP="yes"; break
        fi
        sleep 4
    done
    # Does the panel really read/write the bucket? /api/public reports
    # store=gcs + synced=true only after a successful round trip to GCS.
    counter_synced() {
        local i
        for i in 1 2 3 4 5 6; do
            if curl -s --max-time 8 "${PANEL_URL}/api/public" 2>/dev/null | python3 -I -c '
import json, sys
try:
    s = json.load(sys.stdin)["stats"]
except Exception:
    sys.exit(1)
sys.exit(0 if s.get("store") == "gcs" and s.get("synced") is True else 1)'; then
                return 0
            fi
            sleep 8
        done
        return 1
    }

    COUNTER_STATE="none"
    FINAL_SA=""
    if [ -n "$PANEL_BUCKET" ]; then
        COUNTER_STATE="unverified"
        if [ "$PANEL_UP" = "yes" ]; then
            echo -e "  ${CYAN}Checking the visitor counter can reach gs://${PANEL_BUCKET}...${RESET}"
            # The grant before deploy went to the account we predicted; now the
            # service exists, make sure the account it really runs as has it too.
            FINAL_SA=$(resolve_runtime_sa)
            if counter_synced; then
                COUNTER_STATE="shared"
            else
                warn "Counter isn't syncing yet - re-applying bucket access for ${FINAL_SA:-the runtime account} and checking again."
                bucket_grant "$FINAL_SA" || warn "Grant failed: ${BUCKET_IAM_ERR}"
                if counter_synced; then COUNTER_STATE="shared"; else COUNTER_STATE="broken"; fi
            fi
        fi
    fi

    # The panel registers itself on its first request (the health/public checks
    # above); show what this project's registry now holds.
    REGISTRY_COUNT=""
    if [ -n "$PANEL_BUCKET" ] && [ "$PANEL_UP" = "yes" ]; then
        sleep 2
        REGISTRY_COUNT=$(gcloud storage cat "gs://${PANEL_BUCKET}/panel/servers.json" 2>/dev/null \
            | python3 -I -c 'import json,sys
try: print(len(json.load(sys.stdin).get("servers",{})))
except Exception: pass' 2>/dev/null || true)
    fi

    echo -e "  ${YELLOW}------------------------------------------------------------${RESET}"
    echo -e "  ${CYAN}                      WEB PANEL${RESET}"
    echo -e "  ${YELLOW}------------------------------------------------------------${RESET}"
    echo -e "  ${CYAN}PANEL URL  ${GREEN}${PANEL_URL}${RESET}"
    if [ -n "$REGISTRY_COUNT" ]; then
        echo -e "  ${CYAN}SERVERS    ${GREEN}${REGISTRY_COUNT} panel server(s) registered in this project - use \"Find server\" in the panel${RESET}"
    fi
    echo -e "  ${CYAN}BROADCAST  ${GREEN}${BROADCAST_CODE}${RESET}   ${YELLOW}(enter this same code when you deploy in another project/account)${RESET}"
    if [ -n "$PANEL_KEY" ]; then
        echo -e "  ${CYAN}ACCESS KEY ${GREEN}${PANEL_KEY}${RESET}   ${YELLOW}(save it - needed to unlock credentials)${RESET}"
    else
        echo -e "  ${CYAN}ACCESS     ${GREEN}open - no password${RESET}   ${YELLOW}(open the panel, choose protocol and transport, and it generates a random login)${RESET}"
    fi
    if [ "$PANEL_UP" = "yes" ]; then
        echo -e "  ${CYAN}STATUS     ${GREEN}panel is answering${RESET}"
    else
        echo -e "  ${CYAN}STATUS     ${YELLOW}no answer yet - give a cold start 30s, then open the URL.${RESET}"
        echo -e "  ${YELLOW}            If it stays down: gcloud run services logs read ${SERVICE_NAME} --region ${REGION}${RESET}"
    fi
    case "$COUNTER_STATE" in
        shared)
            echo -e "  ${CYAN}COUNTERS   ${GREEN}shared in gs://${PANEL_BUCKET} (sync verified)${RESET}";;
        broken)
            echo -e "  ${CYAN}COUNTERS   ${YELLOW}bucket not writable yet - counting per instance only${RESET}"
            echo -e "  ${YELLOW}            The runtime account needs access. A project owner can run:${RESET}"
            echo -e "  ${YELLOW}            gcloud storage buckets add-iam-policy-binding gs://${PANEL_BUCKET} --member=serviceAccount:${FINAL_SA:-<runtime-service-account>} --role=roles/storage.objectAdmin${RESET}"
            echo -e "  ${YELLOW}            The exact reason is in: gcloud run services logs read ${SERVICE_NAME} --region ${REGION}${RESET}";;
        unverified)
            echo -e "  ${CYAN}COUNTERS   ${YELLOW}gs://${PANEL_BUCKET} (not verified - the panel wasn't answering yet)${RESET}";;
        *)
            echo -e "  ${CYAN}COUNTERS   ${YELLOW}per instance (no bucket)${RESET}";;
    esac
    echo ""
fi
echo -e "  ${YELLOW}------------------------------------------------------------${RESET}"
if [ "$PROXY_ENV" == "ssh" ]; then
    echo -e "  ${CYAN}                  SSH GATEWAY${RESET}"
    echo -e "  ${YELLOW}------------------------------------------------------------${RESET}"
    echo -e "  ${GREEN}Path: /saeka-ssh${RESET}  (fake-handshake WS, not real RFC6455 -"
    echo -e "  matches HTTP Injector / NPV Tunnel style clients)"
    echo -e "  ${CYAN}Users configured: ${GREEN}$(echo "$SSH_USERS_CSV" | tr ',' '\n' | cut -d: -f1 | paste -sd, -)${RESET}"
    echo -e "  ${CYAN}Point your SSH-over-WS client at:${RESET}"
    echo -e "  ${CYAN}  wss://${CLEAN_HOST}/saeka-ssh${RESET}"
    if [ -n "$OVPN_HOST" ]; then
        echo -e "  ${GREEN}Optional OpenVPN${RESET}  /saeka-ovpn -> ${OVPN_HOST}:${OVPN_PORT} (VM created by this script)"
        echo -e "  ${CYAN}  wss://${CLEAN_HOST}/saeka-ovpn${RESET}"
        [ -z "$OVPN_PROFILE" ] || echo -e "  ${CYAN}  profile: https://${CLEAN_HOST}/cert  (log in with the SSH user above)${RESET}"
    fi
elif [ "$PROXY_ENV" == "ovpn-relay" ]; then
    echo -e "  ${CYAN}                  OVPN RELAY${RESET}"
    echo -e "  ${YELLOW}------------------------------------------------------------${RESET}"
    echo -e "  ${GREEN}Path: /saeka-ovpn${RESET}  -> Cloud Run first, then ${OVPN_HOST:-<no VM>}:${OVPN_PORT} (OpenVPN)"
    echo -e "  ${CYAN}Point your client-side WS wrapper at:${RESET}"
    echo -e "  ${CYAN}  wss://${CLEAN_HOST}/saeka-ovpn${RESET}"
    if [ -n "$OVPN_PROFILE" ]; then
        echo -e "  ${CYAN}Profile download: ${GREEN}https://${CLEAN_HOST}/cert${RESET}"
        echo -e "  ${CYAN}  login: ${GREEN}$(echo "$SSH_USERS_CSV" | tr ',' '\n' | cut -d: -f1 | paste -sd, -)${RESET} (password shown earlier)"
    fi
elif [ "$PROXY_ENV" == "reality" ]; then
    echo -e "  ${CYAN}                  REALITY COMBO${RESET}"
    echo -e "  ${YELLOW}------------------------------------------------------------${RESET}"
    echo -e "  ${GREEN}Path: /saeka-tcp${RESET}   -> ${TCP_HOST:-<no VM>}:${TCP_PORT}  (REALITY on the VM)"
    echo -e "  ${GREEN}Path: /saeka-ssh${RESET}   -> SSH on Cloud Run (user $(echo "$SSH_USERS_CSV" | tr ',' '\n' | cut -d: -f1 | paste -sd, -))"
    [ -z "$OVPN_HOST" ] || echo -e "  ${GREEN}Path: /saeka-ovpn${RESET}  -> ${OVPN_HOST}:${OVPN_PORT} (OpenVPN on the VM; profile at https://${CLEAN_HOST}/cert)"
    echo -e "  ${CYAN}Entry:  wss://${CLEAN_HOST}/saeka-tcp   (Cloud Run first, then the VM IP)${RESET}"
    if [ -n "${REALITY_LINK:-}" ]; then
        echo -e "  ${CYAN}REALITY link (VM ${TCP_HOST}):${RESET}"
        echo -e "  ${GREEN}${REALITY_LINK}${RESET}"
        echo -e "  ${CYAN}Server names accepted: ${REALITY_NAMES}${RESET}"
        echo -e "  ${YELLOW}Also saved at ~/.deploy_vm/${VM_NAME}-reality.txt${RESET}"
    else
        echo -e "  ${YELLOW}Use the vless:// REALITY link printed by deploy_vm.py.${RESET}"
    fi
    echo -e "  ${YELLOW}Point your client's WS wrapper at the wss:// entry above, same as the OVPN relay.${RESET}"
else
    echo -e "  ${CYAN}                    PATHS & PROTOCOLS${RESET}"
    echo -e "  ${YELLOW}------------------------------------------------------------${RESET}"
    echo -e "  ${GREEN}VLESS${RESET}        | WS: /vless-saeka   | HU: /vless-saeka-hu   | XH: /vless-saeka-xh   | gRPC: /vless-saeka-grpc   | H2: /vless-saeka-h2"
    echo -e "  ${GREEN}VMess${RESET}        | WS: /vmess-saeka   | HU: /vmess-saeka-hu   | XH: /vmess-saeka-xh   | gRPC: /vmess-saeka-grpc   | H2: /vmess-saeka-h2"
    echo -e "  ${GREEN}TROJAN${RESET}       | WS: /saeka-tojirp  | HU: /saeka-tojirp-hu  | XH: /saeka-tojirp-xh  | gRPC: /saeka-tojirp-grpc  | H2: /saeka-tojirp-h2"
    echo -e "  ${GREEN}Shadowsocks${RESET}  | WS: /ss-saeka      | HU: /ss-saeka-hu      | XH: /ss-saeka-xh      | gRPC: /ss-saeka-grpc      | H2: /ss-saeka-h2"
    echo -e "  ${GREEN}For SSH-WS or an OpenVPN relay, deploy engines 7/8 as their own${RESET}"
    echo -e "  ${GREEN}separate service instead of mixing them into this one.${RESET}"
fi
echo -e "  ${YELLOW}------------------------------------------------------------${RESET}"
if [ "$PROXY_ENV" == "openresty" ]; then
    echo -e "  ${YELLOW}gRPC/H2 paths above will return 501 on OpenResty - see engine note.${RESET}"
fi
echo ""

FINAL_HOST="$CLEAN_HOST"

echo -e "  ${CYAN}==================================================${RESET}"
echo -e "  ${GREEN}   CUSTOM DOMAIN, UNIVERSAL SNI & GOOGLE CDN (works for every engine)${RESET}"
echo -e "  ${CYAN}==================================================${RESET}"
echo -e "  ${YELLOW}Google Managed Certs take 15-60 mins. To bypass the wait, you have options:${RESET}"
echo -e "  ${WHITE}1) Enter a Domain : ${YELLOW}Auto-generates Google cert (Stacks all past domains. Takes up to 1 hr)${RESET}"
echo -e "  ${WHITE}2) Type UNIVERSAL : ${YELLOW}Instant self-signed cert. (Use with Cloudflare 'Full' SSL for instant valid cert!)${RESET}"
echo -e "  ${WHITE}3) Type LOCAL     : ${YELLOW}Instantly uploads your own 'cert.pem' and 'key.pem' from this folder.${RESET}"
echo -e "  ${WHITE}4) Type AUTO      : ${YELLOW}Google-only, no domain needed: <ip>.sslip.io + Google cert + Cloud CDN edge.${RESET}"
echo ""
read -r -p "$(echo -e "  ${CYAN}Input (Domain / UNIVERSAL / LOCAL) or blank to skip: ${RESET}")" LB_INPUT

if [ -n "$LB_INPUT" ] && [ "$LB_INPUT" != "UNIVERSAL" ] && [ "$LB_INPUT" != "LOCAL" ] && [ "$LB_INPUT" != "AUTO" ]; then
    echo -e "  ${CYAN}Checking that ${LB_INPUT} actually resolves before touching the LB...${RESET}"
    DOMAIN_UP=0
    for _ in $(seq 1 3); do
        HTTP_CODE=$(curl -s -o /dev/null -w '%{http_code}' --max-time 6 "https://${LB_INPUT}" 2>/dev/null || echo "000")
        RESOLVES=$(getent ahostsv4 "$LB_INPUT" 2>/dev/null | head -n1)
        if [ -n "$RESOLVES" ] || [ "$HTTP_CODE" != "000" ]; then
            DOMAIN_UP=1
            break
        fi
        sleep 2
    done
    if [ "$DOMAIN_UP" -eq 0 ]; then
        echo -e "  ${RED}${LB_INPUT} isn't resolving / responding right now.${RESET}"
        read -r -p "$(echo -e "  ${CYAN}Use it anyway? [y/N]: ${RESET}")" FORCE_DOMAIN
        if [[ ! "$FORCE_DOMAIN" =~ ^[Yy] ]]; then
            LB_INPUT=""
            echo -e "  ${YELLOW}Skipping the domain/LB step.${RESET}"
        fi
    else
        echo -e "  ${GREEN}${LB_INPUT} responds - proceeding.${RESET}"
    fi
fi

FINAL_HOST="$CLEAN_HOST"
if [ -n "$LB_INPUT" ]; then
    IP_NAME="${SERVICE_NAME}-ip"
    NEG_NAME="${SERVICE_NAME}-neg"
    BACKEND_NAME="${SERVICE_NAME}-backend"
    URLMAP_NAME="${SERVICE_NAME}-urlmap"
    HTTPS_PROXY_NAME="${SERVICE_NAME}-https-proxy"
    FWD_RULE_NAME="${SERVICE_NAME}-https-fwd"
    lb_setup_failed=0

    gcloud services enable compute.googleapis.com --project="$PROJECT_ID" >/dev/null 2>&1 || true

    if ! gcloud compute addresses describe "$IP_NAME" --global --project="$PROJECT_ID" >/dev/null 2>&1; then
        run_quiet "Reserving static IP" lb.log \
            gcloud compute addresses create "$IP_NAME" --global --project="$PROJECT_ID" || lb_setup_failed=1
    fi
    STATIC_IP=$(gcloud compute addresses describe "$IP_NAME" --global --project="$PROJECT_ID" --format='value(address)' 2>/dev/null)
    if [ "$LB_INPUT" == "AUTO" ]; then
        # sslip.io resolves <a-b-c-d>.sslip.io to a.b.c.d, so Google can validate and
        # issue a managed certificate without you owning a domain.
        if [ -n "$STATIC_IP" ]; then
            LB_INPUT="${STATIC_IP//./-}.sslip.io"
            echo -e "  ${GREEN}AUTO domain: ${LB_INPUT}${RESET}"
        else
            lb_setup_failed=1; LB_INPUT="UNIVERSAL"
            warn "No static IP could be reserved - falling back to the self-signed universal cert."
        fi
    fi

    if ! gcloud compute network-endpoint-groups describe "$NEG_NAME" --region="$REGION" --project="$PROJECT_ID" >/dev/null 2>&1; then
        run_quiet "Creating serverless NEG" lb.log \
            gcloud compute network-endpoint-groups create "$NEG_NAME" \
                --region="$REGION" --network-endpoint-type=serverless \
                --cloud-run-service="$SERVICE_NAME" --project="$PROJECT_ID" || lb_setup_failed=1
    fi

    # Google Cloud CDN is switched on for the backend. USE_ORIGIN_HEADERS means only
    # responses that explicitly say "public, max-age" are cached, so tunnels, logins
    # and APIs are never cached - they simply ride Google's edge network.
    # GCP_CDN=0 ./deploy.sh keeps the long timeout but leaves Cloud CDN off.
    if [ "${GCP_CDN:-1}" = "0" ]; then CDN_FLAGS=(--no-enable-cdn --timeout=3600)
    else CDN_FLAGS=(--enable-cdn --cache-mode=USE_ORIGIN_HEADERS --timeout=3600); fi
    if ! gcloud compute backend-services describe "$BACKEND_NAME" --global --project="$PROJECT_ID" >/dev/null 2>&1; then
        run_quiet "Creating backend service (Cloud CDN on)" lb.log \
            gcloud compute backend-services create "$BACKEND_NAME" --global "${CDN_FLAGS[@]}" --project="$PROJECT_ID" || lb_setup_failed=1
        run_quiet "Attaching NEG to backend" lb.log \
            gcloud compute backend-services add-backend "$BACKEND_NAME" --global \
                --network-endpoint-group="$NEG_NAME" --network-endpoint-group-region="$REGION" \
                --project="$PROJECT_ID" || lb_setup_failed=1
    fi

    CDN_STATE="on"; [ "${GCP_CDN:-1}" = "0" ] && CDN_STATE="off (GCP_CDN=0)"
    if ! run_quiet "Enabling Cloud CDN + long timeout on the backend" lb-cdn.log \
            gcloud compute backend-services update "$BACKEND_NAME" --global "${CDN_FLAGS[@]}" --project="$PROJECT_ID"; then
        # Older gcloud / a policy may refuse a flag; fall back to CDN alone.
        gcloud compute backend-services update "$BACKEND_NAME" --global --enable-cdn --project="$PROJECT_ID" >/dev/null 2>&1 \
            && CDN_STATE="on (default cache mode)" || CDN_STATE="not enabled"
    fi
    rm -f lb-cdn.log

    if ! gcloud compute url-maps describe "$URLMAP_NAME" --global --project="$PROJECT_ID" >/dev/null 2>&1; then
        run_quiet "Creating URL map" lb.log \
            gcloud compute url-maps create "$URLMAP_NAME" --default-service="$BACKEND_NAME" \
                --global --project="$PROJECT_ID" || lb_setup_failed=1
    fi

    CERT_TEMP="${SERVICE_NAME}-tmp-$(date +%s)"
    CERT_MANAGED="${SERVICE_NAME}-mng-$(date +%s)"

    if [ "$LB_INPUT" == "UNIVERSAL" ]; then
        echo -e "  ${CYAN}Provisioning Universal SNI (Self-Signed) Certificate...${RESET}"
        run_quiet "Generating self-signed cert" lb.log \
            openssl req -x509 -nodes -days 3650 -newkey rsa:2048 \
            -keyout key.pem -out cert.pem -subj "/CN=cloudfront.net" 2>/dev/null

        run_quiet "Uploading self-managed cert to GCP" lb.log \
            gcloud compute ssl-certificates create "$CERT_TEMP" \
                --certificate=cert.pem --private-key=key.pem \
                --global --project="$PROJECT_ID" || lb_setup_failed=1

        rm -f key.pem cert.pem
        FINAL_CERTS="$CERT_TEMP"
        FINAL_HOST="$STATIC_IP"
    elif [ "$LB_INPUT" == "LOCAL" ]; then
        if [ ! -f cert.pem ] || [ ! -f key.pem ]; then
            echo -e "  ${RED}cert.pem / key.pem not found in ${SCRIPT_DIR} - aborting LB step.${RESET}"
            lb_setup_failed=1
        else
            run_quiet "Uploading your cert.pem/key.pem to GCP" lb.log \
                gcloud compute ssl-certificates create "$CERT_TEMP" \
                    --certificate=cert.pem --private-key=key.pem \
                    --global --project="$PROJECT_ID" || lb_setup_failed=1
            FINAL_CERTS="$CERT_TEMP"
            FINAL_HOST="$STATIC_IP"
        fi
    else
        echo -e "  ${CYAN}Applying Hybrid SSL (Instant Temp + Background Managed)...${RESET}"
        DOMAINS_FILE="${SCRIPT_DIR}/.domains-${SERVICE_NAME}.list"
        touch "$DOMAINS_FILE"
        grep -qxF "$LB_INPUT" "$DOMAINS_FILE" || echo "$LB_INPUT" >> "$DOMAINS_FILE"
        DOMAINS_CSV=$(paste -sd, "$DOMAINS_FILE")

        openssl req -x509 -nodes -days 365 -newkey rsa:2048 \
            -keyout key.pem -out cert.pem -subj "/CN=${LB_INPUT}" 2>/dev/null
        run_quiet "Uploading instant temporary cert" lb.log \
            gcloud compute ssl-certificates create "$CERT_TEMP" \
                --certificate=cert.pem --private-key=key.pem \
                --global --project="$PROJECT_ID" || lb_setup_failed=1
        rm -f key.pem cert.pem

        run_quiet "Requesting real managed cert for ${DOMAINS_CSV}" lb.log \
            gcloud compute ssl-certificates create "$CERT_MANAGED" \
                --domains="$DOMAINS_CSV" --global --project="$PROJECT_ID" || lb_setup_failed=1

        FINAL_CERTS="${CERT_TEMP},${CERT_MANAGED}"
        FINAL_HOST="$LB_INPUT"
    fi

    if ! gcloud compute target-https-proxies describe "$HTTPS_PROXY_NAME" --global --project="$PROJECT_ID" >/dev/null 2>&1; then
        run_quiet "Creating HTTPS proxy with cert(s)" lb.log \
            gcloud compute target-https-proxies create "$HTTPS_PROXY_NAME" \
                --url-map="$URLMAP_NAME" --ssl-certificates="$FINAL_CERTS" \
                --quic-override=ENABLE --global --project="$PROJECT_ID" || lb_setup_failed=1
    else
        run_quiet "Repointing HTTPS proxy to new cert(s)" lb.log \
            gcloud compute target-https-proxies update "$HTTPS_PROXY_NAME" \
                --ssl-certificates="$FINAL_CERTS" --global --project="$PROJECT_ID" || lb_setup_failed=1
    fi

    if ! gcloud compute forwarding-rules describe "$FWD_RULE_NAME" --global --project="$PROJECT_ID" >/dev/null 2>&1; then
        run_quiet "Creating forwarding rule" lb.log \
            gcloud compute forwarding-rules create "$FWD_RULE_NAME" \
                --global --target-https-proxy="$HTTPS_PROXY_NAME" \
                --address="$IP_NAME" --ports=443 --project="$PROJECT_ID" || lb_setup_failed=1
    fi

    if [ "$lb_setup_failed" -eq 0 ]; then
        # Tell the panel about the CDN address so "GCP CDN" appears in its Address / SNI lists.
        run_quiet "Telling the panel its CDN address" lb.log \
            gcloud run services update "$SERVICE_NAME" --region "$REGION" --project="$PROJECT_ID" \
                --update-env-vars "^@^PANEL_CDN_HOST=${FINAL_HOST}@PANEL_CDN_IP=${STATIC_IP}" --quiet \
            || warn "Could not set PANEL_CDN_HOST (the panel just won't list the CDN preset)."
        echo ""
        echo -e "  ${GREEN}Load Balancer ready.${RESET}"
        echo -e "  ${CYAN}STATIC IP: ${GREEN}${STATIC_IP}${RESET}"
        echo -e "  ${CYAN}GOOGLE CDN: ${GREEN}${CDN_STATE}${RESET}  ${YELLOW}(Google edge network; tunnels are never cached)${RESET}"
        if [ "$LB_INPUT" == "UNIVERSAL" ]; then
            echo -e "  ${YELLOW}Universal Mode active. Use ANY domain or IP directly.${RESET}"
            echo -e "  ${YELLOW}Client apps MUST have 'allowInsecure' set to true - that also means${RESET}"
            echo -e "  ${YELLOW}TLS validation is off entirely, so this connection can be intercepted${RESET}"
            echo -e "  ${YELLOW}by anyone on the network path. Fine for testing, not for real traffic.${RESET}"
        elif [ "$LB_INPUT" == "LOCAL" ]; then
            echo -e "  ${YELLOW}Using your own cert.pem/key.pem. Point DNS at the static IP above.${RESET}"
        else
            echo -e "  ${CYAN}Domains currently on the cert: ${GREEN}${DOMAINS_CSV}${RESET}"
            echo -e "  ${YELLOW}1. Point DNS A records for all these domains to the static IP.${RESET}"
            echo -e "  ${YELLOW}2. You can connect IMMEDIATELY by setting 'allowInsecure: true' in your app${RESET}"
            echo -e "  ${YELLOW}   (same MITM caveat as Universal Mode above, until the real cert lands).${RESET}"
            echo -e "  ${YELLOW}3. In ~60 mins, Google will finish the real cert. You can then disable 'allowInsecure'.${RESET}"
        fi
    else
        echo -e "  ${RED}Load balancer setup hit an error above - falling back to the raw Cloud Run host.${RESET}"
    fi
    rm -f lb.log
    echo ""
fi

echo -e "  ${CYAN}Generate client links / outbound JSON (WS + xHTTP) with:${RESET}"
echo -e "  ${GREEN}./generate-client-links.sh ${FINAL_HOST}${RESET}"
echo ""
echo -e "  ${CYAN}Behind a CDN (Cloudflare etc.)?${RESET} Proxy the domain, set SSL to Full, then:"
echo -e "  ${GREEN}CDN_ADDRESS=<edge ip or CDN domain> ./generate-client-links.sh ${FINAL_HOST}${RESET}"
echo -e "  ${YELLOW}Use the xHTTP links (mode packet-up). Cloud Run ends any single request at 3600s;${RESET}"
echo -e "  ${YELLOW}the client configs recycle connections before that so nothing is cut mid-transfer.${RESET}"
echo ""

rm -f build.log deploy.log lb.log panel-bucket.log preflight.log
echo -e "  ${GREEN}Deployer session complete.${RESET}"
