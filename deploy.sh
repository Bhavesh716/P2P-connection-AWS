#!/usr/bin/env bash
# One-command cloud deploy: CloudFormation stack + dashboard upload + login user.
#   ./deploy.sh you@example.com
# Optional env: STACK (default fleet-mvp), ENABLE_CLOUDTRAIL=false, PUBLIC_SITE=false
set -euo pipefail
cd "$(dirname "$0")"

EMAIL="${1:?usage: ./deploy.sh your@email.com}"
STACK="${STACK:-fleet-mvp}"
REGION="${AWS_DEFAULT_REGION:-ap-south-1}"
export AWS_DEFAULT_REGION="$REGION"

ACCOUNT=$(aws sts get-caller-identity --query Account --output text)
ARTIFACT_BUCKET="fleet-mvp-artifacts-${ACCOUNT}-${REGION}"

if ! aws s3api head-bucket --bucket "$ARTIFACT_BUCKET" 2>/dev/null; then
  echo "creating artifact bucket $ARTIFACT_BUCKET"
  if [ "$REGION" = "us-east-1" ]; then
    aws s3api create-bucket --bucket "$ARTIFACT_BUCKET" >/dev/null
  else
    aws s3api create-bucket --bucket "$ARTIFACT_BUCKET" --create-bucket-configuration "LocationConstraint=$REGION" >/dev/null
  fi
  aws s3api put-public-access-block --bucket "$ARTIFACT_BUCKET" \
    --public-access-block-configuration BlockPublicAcls=true,IgnorePublicAcls=true,BlockPublicPolicy=true,RestrictPublicBuckets=true
fi

echo "packaging lambdas"
aws cloudformation package --template-file template.yaml --s3-bucket "$ARTIFACT_BUCKET" \
  --s3-prefix cfn --output-template-file .packaged.yaml >/dev/null

echo "deploying stack '$STACK' (3-5 minutes)"
aws cloudformation deploy --template-file .packaged.yaml --stack-name "$STACK" \
  --capabilities CAPABILITY_IAM --no-fail-on-empty-changeset \
  --parameter-overrides "AlertEmail=$EMAIL" "EnableCloudTrail=${ENABLE_CLOUDTRAIL:-true}" "PublicSite=${PUBLIC_SITE:-true}"

out() { aws cloudformation describe-stacks --stack-name "$STACK" \
  --query "Stacks[0].Outputs[?OutputKey=='$1'].OutputValue" --output text; }

API_URL=$(out ApiUrl); POOL=$(out UserPoolId); CLIENT=$(out UserPoolClientId)
SITE_BUCKET=$(out SiteBucketName); SITE_URL=$(out SiteUrl)

cat > dashboard/config.js <<EOF
window.FLEET_CONFIG = {apiUrl: "${API_URL}", region: "${REGION}", clientId: "${CLIENT}"};
EOF
aws s3 cp dashboard/index.html "s3://${SITE_BUCKET}/index.html" --content-type text/html --only-show-errors
aws s3 cp dashboard/config.js "s3://${SITE_BUCKET}/config.js" --content-type application/javascript --only-show-errors

cat > .deploy.env <<EOF
STACK=${STACK}
REGION=${REGION}
ARTIFACT_BUCKET=${ARTIFACT_BUCKET}
EOF

if aws cognito-idp admin-get-user --user-pool-id "$POOL" --username "$EMAIL" >/dev/null 2>&1; then
  echo "dashboard user $EMAIL already exists (password unchanged)"
  PASS="(unchanged)"
else
  PASS="Fleet$(openssl rand -hex 5)A1"
  aws cognito-idp admin-create-user --user-pool-id "$POOL" --username "$EMAIL" --message-action SUPPRESS >/dev/null
  aws cognito-idp admin-set-user-password --user-pool-id "$POOL" --username "$EMAIL" --password "$PASS" --permanent
  umask 077; printf 'email: %s\npassword: %s\n' "$EMAIL" "$PASS" > .dashboard-login.txt
fi

echo
echo "================ DONE ================"
echo "1. Open your inbox and CONFIRM the SNS subscription email (needed for fault alerts)."
if [ "${PUBLIC_SITE:-true}" = "true" ]; then
  echo "2. Dashboard: ${SITE_URL}"
else
  echo "2. Dashboard (local): cd dashboard && python3 -m http.server 8080  ->  http://localhost:8080"
fi
echo "   Login: ${EMAIL}   Password: ${PASS}   (saved in .dashboard-login.txt)"
echo "3. Next, on the gateway machine: ./edge/install-gateway.sh"
