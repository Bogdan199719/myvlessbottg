#!/usr/bin/env bash
# Run repository checks on the assembled image, offline and with disposable state.
set -euo pipefail

image="${1:?Usage: scripts/run_release_checks.sh IMAGE}"
root="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
docker run --rm --network none --read-only --tmpfs /tmp:rw,exec,size=256m \
    --cpus "${RELEASE_CHECK_CPUS:-1}" --memory 400m --pids-limit 96 --cap-drop ALL \
    --mount "type=bind,src=$root,dst=/release-input,readonly" \
    --workdir /tmp --entrypoint sh "$image" -ec '
        mkdir /tmp/candidate
        cp -R /app/project/src /app/project/scripts /release-input/docs /tmp/candidate/
        cp /release-input/.env.example /release-input/pyproject.toml /release-input/constraints.txt \
           /release-input/README.md /release-input/Dockerfile /release-input/docker-compose.yml \
           /release-input/install.sh /tmp/candidate/
        cd /tmp/candidate
        export PYTHONPATH=/tmp/candidate/src ISOLATED_ADMIN_TEST=1 HOME=/tmp
        export PYTHONPYCACHEPREFIX=/tmp/bytecode
        python -m compileall -q src scripts
        python -m pip check
        for path in scripts/check_*.py; do
            case "$path" in
                */check_recovery_bundle.py|*/check_xui_real_panel_isolated.py|*/check_host_cleanup.py|*/check_subscription_consistency.py) continue ;;
                */check_admin_performance.py) set -- --profiles 24 --samples 1 ;;
                *) set -- ;;
            esac
            if ! timeout 180 python "$path" "$@" >/tmp/check.log 2>&1; then
                cat /tmp/check.log
                exit 1
            fi
            printf "PASS %s\n" "$path"
        done
        export DB_PATH=/tmp/candidate/synthetic.db
        python -c "from shop_bot.data_manager.database import initialize_db; initialize_db()"
        for path in scripts/check_host_cleanup.py scripts/check_subscription_consistency.py; do
            python "$path" --db "$DB_PATH" >/tmp/check.log 2>&1 || { cat /tmp/check.log; exit 1; }
            printf "PASS %s\n" "$path"
        done
    '
