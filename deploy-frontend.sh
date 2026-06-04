#!/usr/bin/env bash
# deploy-frontend.sh — Build backend + deploy frontend SPA
# Fetches stack outputs, injects API URL, uploads to S3, invalidates CloudFront
set -euo pipefail

STACK="${STACK_NAME:-nova-content-scanner}"
REGION="${AWS_DEFAULT_REGION:-us-east-1}"
DIST_DIR="/tmp/nova-scanner-dist-$$"

echo "═══════════════════════════════════════════════"
echo "  Nova Content Scanner — Full Deploy"
echo "  Stack  : $STACK  |  Region: $REGION"
echo "═══════════════════════════════════════════════"

# ── 1. SAM build + deploy backend ──────────────────────────────────────────
echo ""
echo "▶ [1/4] Building SAM stack..."
SAM_CLI_TELEMETRY=0 sam build --template-file template.yaml

echo ""
echo "▶ [2/4] Deploying SAM stack..."
SAM_CLI_TELEMETRY=0 sam deploy --no-confirm-changeset --no-fail-on-empty-changeset

# ── 2. Fetch stack outputs ─────────────────────────────────────────────────
echo ""
echo "▶ [3/4] Fetching stack outputs..."
get_output() {
  aws cloudformation describe-stacks \
    --stack-name "$STACK" --region "$REGION" \
    --query "Stacks[0].Outputs[?OutputKey=='$1'].OutputValue" \
    --output text
}

FRONTEND_URL=$(get_output FrontendUrl)
API_URL=$(get_output ApiUrl)
FRONTEND_BUCKET=$(get_output FrontendBucket)
DIST_ID=$(get_output DistributionId)

echo "  Frontend URL     : $FRONTEND_URL"
echo "  API URL          : $API_URL"
echo "  Frontend Bucket  : $FRONTEND_BUCKET"
echo "  Distribution ID  : $DIST_ID"

# ── 3. Build frontend ──────────────────────────────────────────────────────
echo ""
echo "▶ [4/4] Building and uploading frontend..."
mkdir -p "$DIST_DIR"

# Inject API URL into index.html
sed "s|__API_URL__|${API_URL}|g" frontend/index.html > "$DIST_DIR/index.html"

# Create config.json (fallback for the SPA)
cat > "$DIST_DIR/config.json" <<EOF
{
  "apiUrl": "${API_URL}",
  "stackName": "${STACK}",
  "region": "${REGION}"
}
EOF

# Upload to S3
aws s3 sync "$DIST_DIR/" "s3://$FRONTEND_BUCKET/" \
  --delete \
  --cache-control "no-cache, no-store, must-revalidate" \
  --region "$REGION"

# Invalidate CloudFront
echo "  Invalidating CloudFront cache..."
aws cloudfront create-invalidation \
  --distribution-id "$DIST_ID" \
  --paths "/*" \
  --region "$REGION" \
  --query "Invalidation.{Id:Id,Status:Status}" \
  --output table

# Cleanup
rm -rf "$DIST_DIR"

echo ""
echo "═══════════════════════════════════════════════"
echo "  ✅  Deploy complete!"
echo ""
echo "  🌐  Frontend : $FRONTEND_URL"
echo "  🔌  API      : $API_URL"
echo "═══════════════════════════════════════════════"
