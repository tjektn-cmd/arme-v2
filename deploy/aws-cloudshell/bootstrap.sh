#!/usr/bin/env bash
set -euo pipefail

# ARME v2 — AWS CloudShell Bootstrap & Deploy Script
# Respects CloudShell's 1 GB persistent $HOME limit and lack of a local Docker daemon.

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
PROJECT_ROOT="$(cd "${SCRIPT_DIR}/../.." && pwd)"
STACK_NAME="${ARME_STACK_NAME:-arme-v2-stack}"
AWS_REGION="${AWS_REGION:-${AWS_DEFAULT_REGION:-us-west-2}}"

usage() {
  cat <<EOF
Usage: ./bootstrap.sh [--local-preview | --deploy-aws]

Modes:
  --local-preview   Run ARME v2 directly inside AWS CloudShell using an ephemeral /tmp venv
                    (keeps your 1 GB CloudShell $HOME clean; no Docker daemon required).
  --deploy-aws      Validate AWS identity and deploy the ARME v2 CloudFormation stack
                    (t3.micro Amazon Linux 2023 + Docker Compose + SSM/Secrets IAM + cron cleanup).

Environment overrides:
  ARME_STACK_NAME   CloudFormation stack name (default: arme-v2-stack)
  AWS_REGION        AWS region (default: us-west-2)
  ARME_ALLOWED_CIDR CIDR for port 8000 ingress (default: 0.0.0.0/0)
  ARME_REPO_URL     Optional Git repo URL to clone onto EC2 during boot
EOF
}

check_aws_identity() {
  echo "[1/3] Checking AWS caller identity..."
  if ! command -v aws >/dev/null 2>&1; then
    echo "ERROR: aws CLI not found. Run this inside AWS CloudShell or install AWS CLI v2." >&2
    exit 1
  fi
  aws sts get-caller-identity --output table
}

run_local_preview() {
  echo "[ARME v2] Starting CloudShell local preview (using /tmp to preserve 1 GB $HOME)..."
  local VENV_DIR="/tmp/arme-v2-venv"
  local DATA_DIR="/tmp/arme-v2-data"
  mkdir -p "${DATA_DIR}"

  if [ ! -d "${VENV_DIR}" ]; then
    python3 -m venv "${VENV_DIR}"
  fi
  "${VENV_DIR}/bin/pip" install --quiet --no-cache-dir -r "${PROJECT_ROOT}/requirements.txt"

  export ARME_DATA_DIR="${DATA_DIR}"
  export ARME_DB_PATH="${DATA_DIR}/arme_v2.db"
  export ARME_HOST="127.0.0.1"
  export ARME_PORT="${ARME_PORT:-8000}"

  if [ -z "${ARME_API_TOKEN:-}" ]; then
    ARME_API_TOKEN="$(python3 -c 'import secrets; print(secrets.token_urlsafe(24))')"
    export ARME_API_TOKEN
    echo "Generated preview Bearer token: ${ARME_API_TOKEN}"
  fi

  echo "Launching ARME v2 on http://127.0.0.1:${ARME_PORT}/console (Ctrl+C to stop)..."
  cd "${PROJECT_ROOT}"
  exec "${VENV_DIR}/bin/uvicorn" arme_v2.main:app --host "${ARME_HOST}" --port "${ARME_PORT}"
}

deploy_aws_stack() {
  check_aws_identity

  local ALLOWED_CIDR="${ARME_ALLOWED_CIDR:-0.0.0.0/0}"
  local REPO_URL="${ARME_REPO_URL:-}"

  echo "[2/3] Deploying CloudFormation stack '${STACK_NAME}' in ${AWS_REGION}..."
  aws cloudformation deploy \
    --region "${AWS_REGION}" \
    --stack-name "${STACK_NAME}" \
    --template-file "${SCRIPT_DIR}/cloudformation.yaml" \
    --capabilities CAPABILITY_IAM \
    --parameter-overrides \
      AllowedCidr="${ALLOWED_CIDR}" \
      RepoUrl="${REPO_URL}"

  echo "[3/3] Stack outputs:"
  aws cloudformation describe-stacks \
    --region "${AWS_REGION}" \
    --stack-name "${STACK_NAME}" \
    --query "Stacks[0].Outputs" \
    --output table

  echo ""
  echo "Next: Store your ARME_API_TOKEN in SSM Parameter Store:"
  echo "  aws ssm put-parameter --region ${AWS_REGION} --name /arme-v2/ARME_API_TOKEN --type SecureString --value "$(openssl rand -hex 24)" --overwrite"
}

case "${1:-}" in
  --local-preview)
    check_aws_identity || true
    run_local_preview
    ;;
  --deploy-aws)
    deploy_aws_stack
    ;;
  *)
    usage
    exit 1
    ;;
esac
