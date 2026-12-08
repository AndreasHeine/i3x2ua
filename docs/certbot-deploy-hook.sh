#!/bin/sh
set -eu

if [ -z "${RENEWED_LINEAGE:-}" ] || [ ! -r "$RENEWED_LINEAGE/fullchain.pem" ] || [ ! -r "$RENEWED_LINEAGE/privkey.pem" ]; then
    echo "Certbot deploy hook requires a readable renewed fullchain.pem and privkey.pem" >&2
    exit 1
fi

# Resolve the repository from the hook target so a symlink in Certbot's deploy-hook directory
# still finds the Compose file and certificate destination next to this script.
script_path=$(readlink -f "$0")
script_dir=$(CDPATH= cd -- "$(dirname -- "$script_path")" && pwd)
project_dir=$(CDPATH= cd -- "$script_dir/.." && pwd)
env_file="${I3X2UA_ENV_FILE:-$project_dir/.env}"
cert_dir="${I3X2UA_CERT_DIR:-$project_dir/certs/https-sample}"
compose_file="${I3X2UA_COMPOSE_FILE:-$project_dir/docker-compose.yml}"

server_name="${I3X2UA_CERTBOT_DOMAIN:-}"
if [ -z "$server_name" ] && [ -r "$env_file" ]; then
    server_name=$(awk -F= '
        $1 == "NGINX_SERVER_NAME" {
            value = $2
            sub(/[[:space:]]+#.*/, "", value)
            gsub(/[[:space:]\"]/, "", value)
            print value
            exit
        }
    ' "$env_file")
fi
if [ -z "$server_name" ] || [ "$server_name" = "_" ]; then
    echo "Set NGINX_SERVER_NAME (or I3X2UA_CERTBOT_DOMAIN) before installing the Certbot deploy hook" >&2
    exit 1
fi

case " ${RENEWED_DOMAINS:-} " in
    *" $server_name "*) ;;
    *)
        echo "Skipping renewed certificate unrelated to NGINX_SERVER_NAME=$server_name"
        exit 0
        ;;
esac

umask 077
mkdir -p "$cert_dir"
tmp_dir="$cert_dir/.cert-renew.$$"
mkdir "$tmp_dir"
trap 'rm -rf "$tmp_dir"' EXIT HUP INT TERM
install -m 644 "$RENEWED_LINEAGE/fullchain.pem" "$tmp_dir/fullchain.pem"
install -m 600 "$RENEWED_LINEAGE/privkey.pem" "$tmp_dir/privkey.pem"
mv -f "$tmp_dir/fullchain.pem" "$cert_dir/fullchain.pem"
mv -f "$tmp_dir/privkey.pem" "$cert_dir/privkey.pem"
rmdir "$tmp_dir"
trap - EXIT HUP INT TERM

if command -v docker-compose >/dev/null 2>&1; then
    docker-compose -f "$compose_file" restart nginx
else
    docker compose -f "$compose_file" restart nginx
fi
