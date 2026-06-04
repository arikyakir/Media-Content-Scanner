#!/usr/bin/env bash
# deploy.sh — Build and deploy the Nova Content Scanner SAM stack
set -euo pipefail

STACK_NAME="${STACK_NAME:-nova-content-scanner}"
REGION="${AWS_DEFAULT_REGION:-us-east-1}"
ENV="${ENV:-poc}"
ALERT_EMAIL="${ALERT_EMAIL:-}"
ACCOUNT_ID=$(aws sts get-caller-identity --query Account --output text)

echo "═══════════════════════════════════════════════"
echo "  Nova Content Scanner — Deploy"
echo "  Stack  : $STACK_NAME"
echo "  Region : $REGION"
echo "  Account: $ACCOUNT_ID"
echo "  Env    : $ENV"
echo "═══════════════════════════════════════════════"

# Create SAM artifacts bucket if it doesn't exist
ARTIFACTS_BUCKET="sam-artifacts-${ACCOUNT_ID}-${REGION}"
if ! aws s3 ls "s3://${ARTIFACTS_BUCKET}" &>/dev/null; then
  echo "▶ Creating SAM artifacts bucket: $ARTIFACTS_BUCKET"
  if [ "$REGION" = "us-east-1" ]; then
    aws s3api create-bucket --bucket "$ARTIFACTS_BUCKET" --region "$REGION"
  else
    aws s3api create-bucket --bucket "$ARTIFACTS_BUCKET" --region "$REGION" \
      --create-bucket-configuration LocationConstraint="$REGION"
  fi
  aws s3api put-bucket-versioning --bucket "$ARTIFACTS_BUCKET" \
    --versioning-configuration Status=Enabled
  aws s3api put-public-access-block --bucket "$ARTIFACTS_BUCKET" \
    --public-access-block-configuration \
    "BlockPublicAcls=true,IgnorePublicAcls=true,BlockPublicPolicy=true,RestrictPublicBuckets=true"
  echo "✅ Artifacts bucket created"
fi

# Build
echo ""
echo "▶ Building Lambda packages..."
sam build --template-file template.yaml

# Deploy
echo ""
echo "▶ Deploying stack..."
PARAMS="Environment=${ENV}"
if [ -n "$ALERT_EMAIL" ]; then
  PARAMS="${PARAMS} AlertEmail=${ALERT_EMAIL}"
fi

sam deploy \
  --template-file .aws-sam/build/template.yaml \
  --stack-name "$STACK_NAME" \
  --s3-bucket "$ARTIFACTS_BUCKET" \
  --s3-prefix "$STACK_NAME" \
  --region "$REGION" \
  --capabilities CAPABILITY_IAM \
  --parameter-overrides "$PARAMS" \
  --no-fail-on-empty-changeset \
  --confirm-changeset

echo ""
echo "✅ Deployment complete!"
echo ""
echo "─── Stack Outputs ───────────────────────────────"
aws cloudformation describe-stacks \
  --stack-name "$STACK_NAME" \
  --region "$REGION" \
  --query "Stacks[0].Outputs" \
  --output table
