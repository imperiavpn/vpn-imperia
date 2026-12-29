#!/bin/bash
# Build a release from explicit node runtime files only.
set -euo pipefail

REPO_DIR="${REPO_DIR:-/opt/vpn-billing}"
PUBLISH_DIR="${PUBLISH_DIR:?Задай PUBLISH_DIR — каталог, который отдаёт nginx}"
BASE_URL="${BASE_URL:?Задай BASE_URL — как ноды видят PUBLISH_DIR (https://host/appaz-deploy/TOKEN)}"
PULL="${PULL:-1}"
SUBDIR="appaz-vpn"
BASE_URL="${BASE_URL%/}"   # без завершающего слэша

GREEN='\033[0;32m'; RED='\033[0;31m'; YELLOW='\033[0;33m'; NC='\033[0m'
log(){ echo -e "${GREEN}[publish]${NC} $*"; }
err(){ echo -e "${RED}[publish]${NC} $*" >&2; }
# warn — НЕфатальное предупреждение (pubkey не найден и т.п.). Без него `warn ...`
# падал «command not found» → под set -e publish.sh крашился (exit 127) ещё ДО печати
# «Опубликовано», хотя тарбол уже собран — админская «Опубликовать все» показывала провал.
warn(){ echo -e "${YELLOW}[publish]${NC} $*" >&2; }

SELF_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
TEMPLATE="$SELF_DIR/bootstrap-node.sh.template"

[ -d "$REPO_DIR/$SUBDIR" ] || { err "$REPO_DIR/$SUBDIR не найден — сначала склонируй монорепу в $REPO_DIR"; exit 1; }
[ -f "$TEMPLATE" ]         || { err "Шаблон $TEMPLATE не найден"; exit 1; }

if [ "$PULL" = "1" ]; then
    log "git pull в $REPO_DIR"
    git -C "$REPO_DIR" pull --ff-only
fi

# Целостность deploy.sh (тот же контроль, что и на ноде) — не публикуем битое
EXP="$(tr -d '[:space:]' < "$REPO_DIR/$SUBDIR/deploy/deploy.sh.sha256")"
ACT="$(sha256sum "$REPO_DIR/$SUBDIR/deploy/deploy.sh" | awk '{print $1}')"
[ "$EXP" = "$ACT" ] || { err "SHA256 deploy.sh не совпал — кто-то правил deploy.sh без пересчёта хеша? Прерываю."; exit 1; }


[[ "$BASE_URL" =~ ^https://[a-zA-Z0-9.-]+(:[0-9]+)?(/[a-zA-Z0-9._~-]+)+$ ]] || { err "Требуется HTTPS URL"; exit 1; }
[[ "${MASTER_API_HOST:-}" =~ ^([a-zA-Z0-9.-]+(:[0-9]+)?)?$ ]] || exit 1
[[ ! -L "$PUBLISH_DIR" ]] || exit 1
mkdir -p "$PUBLISH_DIR"
exec 9<"$PUBLISH_DIR"
flock -w 15 9
stage=$(mktemp -d "$PUBLISH_DIR/.release-XXXXXXXX")
trap 'rm -f "$stage"/{appaz-vpn.tar.gz,appaz-vpn.tar.gz.sha256,bootstrap.sh,backend_node_key.pub}; rmdir "$stage"' EXIT
files=(
    deploy/{apply-templates,bind-nginx-ip,deploy,disk-audit,enable-exit-relay,finalize-node,fix-hysteria-hopping,hide-behind-nginx,hold-session,init-server,install-backend-key}.sh
    deploy/{mask-hysteria-ip,migrate-unix-sockets,net-stabilize,net-tune,node-agent,node-doctor,node-stability,patch-nginx-node,set-egress-ip,setup-egress,update-agent}.sh
    deploy/lib/{enroll,notify,presets,report,ssh-harden,xui-db,xui-tls}.sh deploy/deploy.sh.sha256
    nginx/{appaz,nginx}.conf proxy/{3proxy.cfg.template,3proxy.service,render-3proxy.sh,tls.py,imperia-proxy-tls.service}
    security/{99-appaz-hardening.conf,fail2ban-jail.local,logrotate-xray,logrotate-x-ui,nginx-badbots.conf,nginx-tlsjunk.conf,nginx-authabuse.conf}
    website/index.html
)
paths=()
for f in "${files[@]}"; do
    src="$REPO_DIR/$SUBDIR/$f"
    [[ -f "$src" && "$(realpath "$src")" == "$src" ]] || { err "Недоступен $f"; exit 1; }
    paths+=("$SUBDIR/$f")
done
tar --no-recursion -czf "$stage/appaz-vpn.tar.gz" -C "$REPO_DIR" "${paths[@]}"
diff -q <(printf '%s\n' "${paths[@]}") <(tar -tzf "$stage/appaz-vpn.tar.gz") >/dev/null
hash=$(sha256sum "$stage/appaz-vpn.tar.gz" | cut -d' ' -f1)
printf '%s\n' "$hash" >"$stage/appaz-vpn.tar.gz.sha256"
pub=none
key="${BACKEND_NODE_PUBKEY_FILE:-/root/backend_node_key.pub}"
if [[ ${PUBLISH_PUBKEY:-1} == 1 ]]; then
    [[ -s "$key" ]] && grep -Eq '^(ssh-ed25519|ssh-rsa|ecdsa-sha2-[^ ]+) ' "$key" &&
        [[ $(awk 'END{print NR}' "$key") == 1 ]] || { err "Публичный ключ не найден или невалиден"; exit 1; }
    install -m0644 "$key" "$stage/backend_node_key.pub"
    pub=$(sha256sum "$stage/backend_node_key.pub" | cut -d' ' -f1)
fi
sed -e "s|@BASE_URL@|$BASE_URL|g" -e "s|@MASTER_API_HOST@|${MASTER_API_HOST:-}|g" \
    -e "s|@ARCHIVE_HASH@|$hash|g" -e "s|@PUBLIC_HASH@|$pub|g" "$TEMPLATE" >"$stage/bootstrap.sh"
bash -n "$stage/bootstrap.sh"
chmod 0644 "$stage"/*
if [[ "$pub" == none ]]; then rm -f "$PUBLISH_DIR/backend_node_key.pub"
else mv -f "$stage/backend_node_key.pub" "$PUBLISH_DIR/"; fi
for f in appaz-vpn.tar.gz appaz-vpn.tar.gz.sha256 bootstrap.sh; do mv -f "$stage/$f" "$PUBLISH_DIR/$f"; done
log "Опубликован проверенный комплект установки."
