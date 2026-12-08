"""Security invariants for the Stage 5 container and deployment changes."""

from __future__ import annotations

import re
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parents[1]
COMPOSE_FILES = (
    PROJECT_ROOT / "docker-compose.yml",
    PROJECT_ROOT / "docs" / "examples" / "discovery-subscription-split" / "docker-compose.yml",
)
JAEGER_GUIDE = PROJECT_ROOT / "docs" / "OPENTELEMETRY_MCP_GUIDE.md"


def _service_block(text: str, service: str) -> str:
    lines = text.splitlines()
    start = next(index for index, line in enumerate(lines) if line == f"  {service}:")
    end = next(
        (index for index in range(start + 1, len(lines)) if re.fullmatch(r"  [A-Za-z0-9_-]+:", lines[index])),
        len(lines),
    )
    return "\n".join(lines[start:end])


def test_compose_bounds_memory_for_gateway_and_jaeger() -> None:
    compose = (PROJECT_ROOT / "docker-compose.yml").read_text(encoding="utf-8")
    for service in ("i3x2ua", "jaeger"):
        block = _service_block(compose, service)
        assert re.search(r"^\s+mem_limit:\s*[1-9][0-9]*[mg]$", block, re.MULTILINE), (
            f"{service} must have an explicit Compose memory limit"
        )


def test_compose_allows_configuring_the_aggregate_bytestring_budget() -> None:
    compose = (PROJECT_ROOT / "docker-compose.yml").read_text(encoding="utf-8")
    assert "I3X_BASE64_MAX_TOTAL_DECODE_BYTES: ${I3X_BASE64_MAX_TOTAL_DECODE_BYTES:-4194304}" in compose


def test_jaeger_is_digest_pinned_and_hardened_in_compose_examples() -> None:
    for compose_path in (*COMPOSE_FILES, JAEGER_GUIDE):
        text = compose_path.read_text(encoding="utf-8")
        block = _service_block(text, "jaeger")
        assert re.search(r"^\s+image:\s+jaegertracing/all-in-one:\S+@sha256:[0-9a-f]{64}$", block, re.MULTILINE)
        assert re.search(r"^\s+read_only:\s+true$", block, re.MULTILINE)
        assert re.search(r"^\s+cap_drop:\s*$", block, re.MULTILINE)
        assert re.search(r"^\s+-\s+ALL\s*$", block, re.MULTILINE)
        assert "no-new-privileges:true" in block
        assert re.search(r"^\s+pids_limit:\s*[1-9][0-9]*$", block, re.MULTILINE)
        assert re.search(r"^\s+tmpfs:\s*$", block, re.MULTILINE)


def test_deploy_backup_restricts_directory_and_secret_file_permissions() -> None:
    script = (PROJECT_ROOT / "docs" / "deploy.sh").read_text(encoding="utf-8")
    gitignore = (PROJECT_ROOT / ".gitignore").read_text(encoding="utf-8")
    backup = script.split("backup_data() {", 1)[1].split("\n}\n", 1)[0]
    assert 'chmod 700 "$backup_dir"' in backup
    assert 'chmod 600 "$backup_dir/.env.bak"' in backup
    assert 'chmod -R go-rwx "$backup_dir"' in backup
    assert "/backups/" in gitignore


def test_production_environment_uses_settings_supported_single_instance_keys() -> None:
    example = (PROJECT_ROOT / "docs" / ".env.production.example").read_text(encoding="utf-8")
    assert re.search(r"^I3X_OPCUA_ENDPOINT=", example, re.MULTILINE)
    assert re.search(r"^I3X_OPCUA_USERNAME=", example, re.MULTILINE)
    assert re.search(r"^I3X_OPCUA_PASSWORD=", example, re.MULTILINE)
    assert not re.search(r"^I3X_OPCUA_(?:ENDPOINT|USERNAME|PASSWORD)_\d+=", example, re.MULTILINE)
    assert "NGINX_SSL_CERTIFICATE=/etc/nginx/certs/https-sample/fullchain.pem" in example
    assert "NGINX_SSL_CERTIFICATE_KEY=/etc/nginx/certs/https-sample/privkey.pem" in example
    assert "NGINX_HOST_HTTP_PORT=80" in example
    assert "NGINX_HOST_HTTPS_PORT=443" in example
    deploy_script = (PROJECT_ROOT / "docs" / "deploy.sh").read_text(encoding="utf-8")
    assert "NGINX_HOST_HTTPS_PORT:-$HTTPS_PORT" in deploy_script
    assert "NGINX_HOST_HTTP_PORT:-$HTTP_PORT" in deploy_script


def test_compose_uses_public_ports_required_by_acme_http01() -> None:
    compose = (PROJECT_ROOT / "docker-compose.yml").read_text(encoding="utf-8")
    assert '"${NGINX_HOST_HTTP_PORT:-8080}:80"' in compose
    assert '"${NGINX_HOST_HTTPS_PORT:-8443}:443"' in compose
    assert "NGINX_SERVER_NAME: ${NGINX_SERVER_NAME:-_}" in compose
    assert "NGINX_HTTPS_REDIRECT_PORT: ${NGINX_HOST_HTTPS_PORT:-8443}" in compose


def test_browse_tree_node_budget_is_available_in_environment_templates() -> None:
    env_files = (
        PROJECT_ROOT / ".env-example",
        PROJECT_ROOT / "docs" / ".env.production.example",
        PROJECT_ROOT / "docs" / "examples" / "multi-instance-path-routing" / ".env.example",
    )
    for env_file in env_files:
        assert "I3X_OPCUA_BROWSE_TREE_MAX_NODES=50000" in env_file.read_text(encoding="utf-8")

    compose_files = (
        PROJECT_ROOT / "docker-compose.yml",
        PROJECT_ROOT / "docs" / "examples" / "discovery-subscription-split" / "docker-compose.yml",
        PROJECT_ROOT / "docs" / "examples" / "multi-instance-path-routing" / "docker-compose.yml",
    )
    for compose_file in compose_files:
        assert "I3X_OPCUA_BROWSE_TREE_MAX_NODES" in compose_file.read_text(encoding="utf-8")


def test_compose_healthcheck_does_not_skip_tls_verification() -> None:
    compose = (PROJECT_ROOT / "docker-compose.yml").read_text(encoding="utf-8")
    entrypoint = (PROJECT_ROOT / "nginx" / "entrypoint.sh").read_text(encoding="utf-8")
    assert "--no-check-certificate" not in compose
    assert "/_health" in compose
    assert "location = /_health" in entrypoint
    assert "proxy_pass http://i3x2ua_backend/health;" in entrypoint


def test_nginx_serves_acme_http01_webroot_before_https_redirect() -> None:
    compose = (PROJECT_ROOT / "docker-compose.yml").read_text(encoding="utf-8")
    entrypoint = (PROJECT_ROOT / "nginx" / "entrypoint.sh").read_text(encoding="utf-8")
    deploy_script = (PROJECT_ROOT / "docs" / "deploy.sh").read_text(encoding="utf-8")
    assert "./certbot/www:/var/www/certbot:ro" in compose
    assert "location ^~ /.well-known/acme-challenge/" in entrypoint
    assert "root /var/www/certbot;" in entrypoint
    assert "${PROJECT_DIR}/certbot/www/.well-known/acme-challenge" in deploy_script
    gitignore = (PROJECT_ROOT / ".gitignore").read_text(encoding="utf-8")
    assert "certbot/www/**" in gitignore


def test_nginx_refuses_https_startup_when_cert_or_key_is_missing() -> None:
    entrypoint = (PROJECT_ROOT / "nginx" / "entrypoint.sh").read_text(encoding="utf-8")
    assert 'if [ ! -r "$cert_file" ] || [ ! -r "$key_file" ]; then' in entrypoint
    assert "certificate or key file is missing" in entrypoint
    assert "Expected key:" in entrypoint
    deploy_script = (PROJECT_ROOT / "docs" / "deploy.sh").read_text(encoding="utf-8")
    assert 'if [ ! -f "$CERT_DIR/fullchain.pem" ] || [ ! -f "$CERT_DIR/privkey.pem" ]; then' in deploy_script


def test_cert_manager_runs_renewal_and_deploys_renewed_certificates() -> None:
    manager = (PROJECT_ROOT / "docs" / "cert-manager.sh").read_text(encoding="utf-8")
    hook_path = PROJECT_ROOT / "docs" / "certbot-deploy-hook.sh"
    guide = (PROJECT_ROOT / "docs" / "PRODUCTION_HTTPS_GUIDE.md").read_text(encoding="utf-8")
    assert re.search(r"certbot\s+renew", manager)
    assert hook_path.is_file()
    hook = hook_path.read_text(encoding="utf-8")
    assert "RENEWED_LINEAGE" in hook
    assert "privkey.pem" in hook
    assert "docker compose" in hook or "docker-compose" in hook
    assert "certbot.timer" in guide


def test_docker_workflow_scans_and_gates_both_published_architectures() -> None:
    workflow = (PROJECT_ROOT / ".github" / "workflows" / "docker.yml").read_text(encoding="utf-8")
    for architecture, platform in (("amd64", "linux/amd64"), ("arm64", "linux/arm64/v8")):
        build_name = f"- name: Build image for scanning ({architecture})"
        build_block = workflow.split(build_name, 1)[1].split("\n      - name:", 1)[0]
        assert f"platforms: {platform}" in build_block
        assert f"scan-{architecture}-${{{{ github.sha }}}}" in build_block

        gate_name = f"- name: Fail on HIGH and CRITICAL vulnerabilities ({architecture})"
        gate_block = workflow.split(gate_name, 1)[1].split("\n      - name:", 1)[0]
        assert "severity: HIGH,CRITICAL" in gate_block
        assert 'exit-code: "1"' in gate_block
