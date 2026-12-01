#!/usr/bin/env bash
# Publish a gateway version and roll it out to the "printer-fleet" thing group.
# This is the remote-update path (Greengrass deployments run on IoT Jobs under the hood).
#
#   ./publish.sh 1.0.0              first install
#   ./publish.sh 1.0.1              normal update
#   ./publish.sh 1.0.2 --broken     deliberately failing build -> proves automatic rollback
set -euo pipefail
cd "$(dirname "$0")"
VERSION="${1:?usage: ./publish.sh <version> [--broken]}"
BROKEN="${2:-}"
source ../.deploy.env   # STACK, REGION, ARTIFACT_BUCKET

ACCOUNT=$(aws sts get-caller-identity --query Account --output text)
ENDPOINT=$(aws iot describe-endpoint --endpoint-type iot:Data-ATS --query endpointAddress --output text)
WORK=$(mktemp -d)
trap 'rm -rf "$WORK"' EXIT

if [ "$BROKEN" = "--broken" ]; then
  printf 'import sys\nprint("simulated bad release", flush=True)\nsys.exit(1)\n' > "$WORK/gateway.py"
else
  cp gateway.py "$WORK/gateway.py"
fi

# Greengrass downloads artifacts with its Token Exchange Role: let it read our artifact bucket.
aws iam put-role-policy --role-name GreengrassV2TokenExchangeRole --policy-name fleet-artifacts-read \
  --policy-document "{\"Version\":\"2012-10-17\",\"Statement\":[{\"Effect\":\"Allow\",\"Action\":\"s3:GetObject\",\"Resource\":\"arn:aws:s3:::${ARTIFACT_BUCKET}/artifacts/*\"}]}"

aws s3 cp "$WORK/gateway.py" "s3://${ARTIFACT_BUCKET}/artifacts/com.fleet.Gateway/${VERSION}/gateway.py" --only-show-errors

sed -e "s|__VERSION__|${VERSION}|g" -e "s|__ENDPOINT__|${ENDPOINT}|g" -e "s|__BUCKET__|${ARTIFACT_BUCKET}|g" recipe.yaml.tpl > "$WORK/recipe.yaml"
COMPONENT_ARN=$(aws greengrassv2 create-component-version --inline-recipe "fileb://$WORK/recipe.yaml" --query arn --output text)
echo "component version created: $COMPONENT_ARN"

echo -n "waiting for component to become DEPLOYABLE "
for _ in $(seq 1 30); do
  STATE=$(aws greengrassv2 describe-component --arn "$COMPONENT_ARN" --query status.componentState --output text)
  [ "$STATE" = "DEPLOYABLE" ] && break
  [ "$STATE" = "FAILED" ] && { echo; echo "component validation FAILED"; exit 1; }
  echo -n "."; sleep 2
done
echo " $STATE"

DEPLOY_ID=$(aws greengrassv2 create-deployment \
  --target-arn "arn:aws:iot:${REGION}:${ACCOUNT}:thinggroup/printer-fleet" \
  --deployment-name "gateway-${VERSION}" \
  --components "{\"com.fleet.Gateway\":{\"componentVersion\":\"${VERSION}\"}}" \
  --deployment-policies '{"failureHandlingPolicy":"ROLLBACK","componentUpdatePolicy":{"timeoutInSeconds":60,"action":"NOTIFY_COMPONENTS"}}' \
  --query deploymentId --output text)
echo "deployment started: $DEPLOY_ID"
echo "watch it:   aws greengrassv2 get-deployment --deployment-id $DEPLOY_ID --query deploymentStatus"
echo "or console: IoT Core -> Greengrass -> Deployments, and IoT Core -> Remote actions -> Jobs"
