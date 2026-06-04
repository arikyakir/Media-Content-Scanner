#!/usr/bin/env bash
# list-results.sh — List recent scan results from DynamoDB
# Usage: ./scripts/list-results.sh [stack-name] [--flagged]
set -euo pipefail

STACK="${1:-nova-content-scanner}"
FLAGGED="${2:-}"
REGION="${AWS_DEFAULT_REGION:-us-east-1}"

TABLE=$(aws cloudformation describe-stacks \
  --stack-name "$STACK" \
  --region "$REGION" \
  --query "Stacks[0].Outputs[?OutputKey=='ResultsTable'].OutputValue" \
  --output text)

echo "▶ Table: $TABLE"

if [ "$FLAGGED" = "--flagged" ]; then
  echo "▶ Showing FLAGGED items only"
  aws dynamodb query \
    --table-name "$TABLE" \
    --index-name flagged-gsi \
    --key-condition-expression "flagged = :f" \
    --expression-attribute-values '{":f":{"S":"yes"}}' \
    --scan-index-forward false \
    --limit 20 \
    --region "$REGION" \
    --query "Items[*].{ID:scan_id.S, Key:s3_key.S, Safe:overall_safe.BOOL, Flags:flags.L, Summary:content_summary.S}" \
    --output table
else
  echo "▶ Showing last 20 scans"
  aws dynamodb scan \
    --table-name "$TABLE" \
    --limit 20 \
    --region "$REGION" \
    --query "Items[*].{ID:scan_id.S, Date:created_at.S, Key:s3_key.S, Safe:overall_safe.BOOL, Flags:flags.L}" \
    --output table
fi
