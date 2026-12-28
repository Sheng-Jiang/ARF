#!/usr/bin/env bash
#
# setup_batch_schedulers.sh — Idempotently configure GCP Cloud Scheduler jobs
# for the ARF 4-tier batch strategy (reusing the single `arf-pipeline` Cloud Run Job).
#
# Jobs managed:
#   - arf-daily-asia   Mon-Fri 16:45 CST (08:45 UTC)  --mode daily-mtm --leg China
#   - arf-daily-us     Tue-Sat 06:30 CST (Mon-Fri 22:30 UTC) --mode daily-mtm --leg US
#   - arf-weekly-run   Default Sun 12:00 CST (04:00 UTC); optional --move-weekly-to-saturday
#
# Usage:
#   scripts/setup_batch_schedulers.sh --dry-run
#   scripts/setup_batch_schedulers.sh
#   scripts/setup_batch_schedulers.sh --move-weekly-to-saturday
#
set -euo pipefail

PROJECT_ID="${PROJECT_ID:-ai-rf-497701}"
REGION="${REGION:-asia-east1}"
RUN_JOB="${RUN_JOB:-arf-pipeline}"
SCHEDULER_SA="${SCHEDULER_SA:-arf-pipeline-scheduler@${PROJECT_ID}.iam.gserviceaccount.com}"
RUN_URI="https://run.googleapis.com/v2/projects/${PROJECT_ID}/locations/${REGION}/jobs/${RUN_JOB}:run"
DRY_RUN=0
MOVE_WEEKLY_TO_SATURDAY=0

for arg in "$@"; do
    case "${arg}" in
        --dry-run)
            DRY_RUN=1
            ;;
        --move-weekly-to-saturday)
            MOVE_WEEKLY_TO_SATURDAY=1
            ;;
        --help|-h)
            sed -n '2,15p' "$0"
            exit 0
            ;;
        *)
            echo "Unknown option: ${arg}" >&2
            exit 1
            ;;
    esac
done

GCLOUD_ENV='CLOUDSDK_METRICS_ENVIRONMENT="${CLOUDSDK_METRICS_ENVIRONMENT:+$CLOUDSDK_METRICS_ENVIRONMENT }datacloud.antigravity"'

run_gcloud() {
    if [[ "${DRY_RUN}" -eq 1 ]]; then
        printf '[dry-run] %s gcloud' "${GCLOUD_ENV}"
        printf ' %q' "$@"
        printf '\n'
        return 0
    fi
    CLOUDSDK_METRICS_ENVIRONMENT="${CLOUDSDK_METRICS_ENVIRONMENT:+$CLOUDSDK_METRICS_ENVIRONMENT }datacloud.antigravity" \
        gcloud "$@"
}

upsert_http_job() {
    local job_name="$1"
    local schedule="$2"
    local body="$3"
    local description="$4"

    local action="create"
    local header_flag="--headers"
    if [[ "${DRY_RUN}" -eq 0 ]]; then
        if CLOUDSDK_METRICS_ENVIRONMENT="${CLOUDSDK_METRICS_ENVIRONMENT:+$CLOUDSDK_METRICS_ENVIRONMENT }datacloud.antigravity" \
            gcloud scheduler jobs describe "${job_name}" \
                --project="${PROJECT_ID}" \
                --location="${REGION}" >/dev/null 2>&1; then
            action="update"
            header_flag="--update-headers"
        fi
    else
        echo "[dry-run] upsert ${job_name} (${schedule} Etc/UTC) -> ${body}"
    fi

    run_gcloud scheduler jobs "${action}" http "${job_name}" \
        --project="${PROJECT_ID}" \
        --location="${REGION}" \
        --schedule="${schedule}" \
        --time-zone="Etc/UTC" \
        --uri="${RUN_URI}" \
        --http-method="POST" \
        "${header_flag}=Content-Type=application/json" \
        --message-body="${body}" \
        --oauth-service-account-email="${SCHEDULER_SA}" \
        --oauth-token-scope="https://www.googleapis.com/auth/cloud-platform" \
        --attempt-deadline="180s" \
        --description="${description}"
}

upsert_http_job \
    "arf-daily-asia" \
    "45 8 * * 1-5" \
    '{"overrides":{"containerOverrides":[{"args":["--mode","daily-mtm","--leg","China"]}]}}' \
    "Daily Asia post-close MTM, technical/CYQ, and Watchdog (Mon-Fri 16:45 CST)"

upsert_http_job \
    "arf-daily-us" \
    "30 22 * * 1-5" \
    '{"overrides":{"containerOverrides":[{"args":["--mode","daily-mtm","--leg","US"]}]}}' \
    "Daily US post-close MTM, technicals, Watchdog, and WSJ/NYT press sync (Tue-Sat 06:30 CST)"

upsert_http_job \
    "arf-monthly-rotate" \
    "0 2 1 * *" \
    '{"overrides":{"containerOverrides":[{"args":["--mode","monthly-rotate"]}]}}' \
    "Monthly pool rotation with expandable newcomer/hotspot lanes (1st of month 10:00 CST)"

if [[ "${MOVE_WEEKLY_TO_SATURDAY}" -eq 1 ]]; then
    run_gcloud scheduler jobs update http "arf-weekly-run" \
        --project="${PROJECT_ID}" \
        --location="${REGION}" \
        --schedule="0 4 * * SAT" \
        --time-zone="Etc/UTC"
    echo "Updated arf-weekly-run to Saturday 12:00 CST (04:00 UTC)."
else
    echo "Keeping arf-weekly-run schedule unchanged (pass --move-weekly-to-saturday to move to Sat 12:00 CST)."
fi

echo "Done."

