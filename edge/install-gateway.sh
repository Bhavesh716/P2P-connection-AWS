#!/usr/bin/env bash
# Run this ON the gateway machine (EC2 Ubuntu / WSL / Raspberry Pi) after ./deploy.sh has run.
# Installs Greengrass (registers the thing "gateway-site1" in group "printer-fleet"),
# then publishes and deploys gateway v1.0.0 through a normal cloud deployment.
set -euo pipefail
cd "$(dirname "$0")"
source ../.deploy.env

for c in java python3 aws unzip curl; do
  command -v "$c" >/dev/null || { echo "missing '$c'. Run: sudo apt install -y openjdk-17-jre-headless python3-venv python3-pip unzip curl"; exit 1; }
done
python3 -c "import venv, ensurepip" 2>/dev/null || { echo "missing python venv. Run: sudo apt install -y python3-venv"; exit 1; }
aws sts get-caller-identity >/dev/null || { echo "AWS credentials not set (export AWS_ACCESS_KEY_ID / AWS_SECRET_ACCESS_KEY)"; exit 1; }

if [ ! -d /greengrass/v2/work ]; then
  TMP=$(mktemp -d)
  curl -fsSL https://d2s8p88vqu9w66.cloudfront.net/releases/greengrass-nucleus-latest.zip -o "$TMP/gg.zip"
  unzip -q "$TMP/gg.zip" -d "$TMP/GGInstaller"
  sudo -E java -Droot="/greengrass/v2" -Dlog.store=FILE -jar "$TMP/GGInstaller/lib/Greengrass.jar" \
    --aws-region "$REGION" --thing-name gateway-site1 --thing-group-name printer-fleet \
    --thing-policy-name GreengrassV2IoTThingPolicy \
    --tes-role-name GreengrassV2TokenExchangeRole --tes-role-alias-name GreengrassCoreTokenExchangeRoleAlias \
    --component-default-user ggc_user:ggc_group --provision true --setup-system-service true
  rm -rf "$TMP"
else
  echo "Greengrass already installed, skipping."
fi

./publish.sh 1.0.0
echo
echo "Give it 1-2 minutes, then follow the gateway log with:"
echo "  sudo tail -f /greengrass/v2/logs/com.fleet.Gateway.log"
