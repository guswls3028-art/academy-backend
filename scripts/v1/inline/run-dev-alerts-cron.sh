#!/bin/sh
# AWS-RunShellScript supplies the region, verified image digest and workflow flags.
set -eu
umask 077
region=$1
image=$2
dry_run=$3
full_rules=$4

# Refresh the host's runtime settings even when reusing the local image.
env_json=$(aws ssm get-parameter --name /academy/api/env --with-decryption \
    --query Parameter.Value --output text --region "$region")
env_tmp=$(mktemp /opt/api.env.XXXXXX)
trap 'rm -f "$env_tmp"' EXIT
printf '%s' "$env_json" | python3 -c 'import json, sys
for key, value in json.load(sys.stdin).items():
    print(f"{key}={value}")' > "$env_tmp"
test -s "$env_tmp"
mv "$env_tmp" /opt/api.env

if ! docker image inspect "$image" >/dev/null 2>&1; then
    aws ecr get-login-password --region "$region" |
        docker login --username AWS --password-stdin "${image%%/*}" >/dev/null
    docker pull "$image" >/dev/null
fi

docker run --rm -i --env-file /opt/api.env --network container:academy-api \
    "$image" sh -s -- "$dry_run" "$full_rules" <<'TASKS'
set -eu
dry_run=$1
full_rules=$2
failed=0
run_management() {
    python manage.py "$@" || {
        echo "Failed management command: $1" >&2
        failed=1
    }
}

recover_progress=false
if [ "$dry_run" = false ]; then
    # The last promoted image may predate either maintenance command.
    if commands=$(python manage.py help --commands); then
        if printf '%s\n' "$commands" | grep -Fxq cleanup_failed_wrong_note_pdfs; then
            run_management cleanup_failed_wrong_note_pdfs --silent --limit 50
        fi
        if printf '%s\n' "$commands" | grep -Fxq recover_homework_progress; then
            recover_progress=true
        fi
    else
        echo "Could not list management commands for scheduled maintenance" >&2
        failed=1
    fi
    run_management dispatch_platform_push --silent
fi

set -- check_dev_alerts --silent
if [ "$full_rules" = false ]; then
    set -- "$@" --rule user_incidents --rule messaging_delivery_health
fi
if [ "$dry_run" = true ]; then
    set -- "$@" --dry-run
elif printf '%s\n' "${commands:-}" | grep -Fxq developer_mail; then
    set -- "$@" --queue-mail
fi
run_management "$@"
if [ "$recover_progress" = true ]; then
    run_management recover_homework_progress
fi
exit "$failed"
TASKS
