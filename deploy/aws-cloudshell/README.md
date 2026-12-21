# ARME v2 — AWS CloudShell Launch Guide

AWS CloudShell gives you **1 GB of persistent `$HOME`** and has **no local Docker daemon**. This kit supports both an instant zero-Docker preview inside CloudShell and a one-command production deploy to a free-tier-friendly `t3.micro` EC2 host.

## 1. Quick Smoke Test Inside AWS CloudShell (Zero AWS Spend)

```bash
cd ~/arme-v2/deploy/aws-cloudshell
./bootstrap.sh --local-preview
```

- Installs Python dependencies into `/tmp/arme-v2-venv` (never fills your 1 GB `$HOME`).
- Prints an ephemeral Bearer token and launches ARME v2 on `http://127.0.0.1:8000`.
- In a second CloudShell tab, test health:
  ```bash
  curl -s http://127.0.0.1:8000/health | python3 -m json.tool
  ```

## 2. Deploy the Always-On AWS Stack (`t3.micro`)

```bash
export AWS_REGION=us-west-2
export ARME_ALLOWED_CIDR="$(curl -s https://checkip.amazonaws.com)/32"
export ARME_REPO_URL="https://github.com/<your-user>/arme-v2.git"

cd ~/arme-v2/deploy/aws-cloudshell
./bootstrap.sh --deploy-aws
```

## 3. Store Runtime Secrets in AWS SSM Parameter Store

Never hardcode API keys in `.env` files or shell history. Store them in SSM under `/arme-v2/`:

```bash
aws ssm put-parameter --region us-west-2 --name /arme-v2/ARME_API_TOKEN --type SecureString --value "$(openssl rand -hex 24)" --overwrite
# Optional live integrations (keep unset for safe dry-run/mock mode):
# aws ssm put-parameter --region us-west-2 --name /arme-v2/GOOGLE_PLACES_API_KEY --type SecureString --value "..." --overwrite
# aws ssm put-parameter --region us-west-2 --name /arme-v2/STRIPE_SECRET_KEY --type SecureString --value "..." --overwrite
# aws ssm put-parameter --region us-west-2 --name /arme-v2/STRIPE_WEBHOOK_SECRET --type SecureString --value "..." --overwrite
# aws ssm put-parameter --region us-west-2 --name /arme-v2/NOWPAYMENTS_API_KEY --type SecureString --value "..." --overwrite
# aws ssm put-parameter --region us-west-2 --name /arme-v2/NOWPAYMENTS_IPN_SECRET --type SecureString --value "..." --overwrite
# aws ssm put-parameter --region us-west-2 --name /arme-v2/ARME_PUBLIC_BASE_URL --type String --value "https://your-host.example" --overwrite
# Optional Module 9 / scale-out settings (safe defaults need no extra services on t3.micro):
# aws ssm put-parameter --region us-west-2 --name /arme-v2/POSTIZ_API_KEY --type SecureString --value "..." --overwrite
# aws ssm put-parameter --region us-west-2 --name /arme-v2/POSTIZ_BASE_URL --type String --value "https://api.postiz.com" --overwrite
# aws ssm put-parameter --region us-west-2 --name /arme-v2/POSTIZ_DEFAULT_INTEGRATION_ID --type String --value "..." --overwrite
# aws ssm put-parameter --region us-west-2 --name /arme-v2/POSTIZ_PINTEREST_BOARD_ID --type String --value "..." --overwrite
# aws ssm put-parameter --region us-west-2 --name /arme-v2/POSTIZ_DEFAULT_PLATFORM --type String --value "pinterest" --overwrite
# aws ssm put-parameter --region us-west-2 --name /arme-v2/REDIS_URL --type SecureString --value "redis://..." --overwrite
# aws ssm put-parameter --region us-west-2 --name /arme-v2/ARME_QUEUE_DEPTH_ALERT_THRESHOLD --type String --value "25" --overwrite
```

## 4. Manage the EC2 Host from CloudShell (No SSH Keys Needed)

```bash
aws ssm start-session --target <InstanceId-from-stack-output>
sudo systemctl status arme-v2
sudo docker logs -f arme-v2
```
