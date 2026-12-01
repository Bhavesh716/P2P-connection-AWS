#!/usr/bin/env bash
# Remove everything this project created in AWS (best effort). Run it when the lab is over.
# It does NOT delete your EC2 instance or IAM lab user - do those in the console.
set -uo pipefail
cd "$(dirname "$0")"
source .deploy.env
export AWS_DEFAULT_REGION="$REGION"

echo "This will DELETE stack '$STACK', its buckets and data, and the Greengrass thing 'gateway-site1'."
read -r -p "Type DELETE to continue: " ok
[ "$ok" = "DELETE" ] || { echo "aborted"; exit 1; }

out() { aws cloudformation describe-stacks --stack-name "$STACK" \
  --query "Stacks[0].Outputs[?OutputKey=='$1'].OutputValue" --output text 2>/dev/null; }
TRAIL=$(aws cloudformation describe-stack-resources --stack-name "$STACK" \
  --query "StackResources[?LogicalResourceId=='TrailBucket'].PhysicalResourceId" --output text 2>/dev/null)

for b in "$(out ArchiveBucketName)" "$(out SiteBucketName)" "$TRAIL" "$ARTIFACT_BUCKET"; do
  [ -n "$b" ] && [ "$b" != "None" ] && aws s3 rm "s3://$b" --recursive --only-show-errors
done

aws cloudformation delete-stack --stack-name "$STACK"
echo "waiting for stack deletion..."
aws cloudformation wait stack-delete-complete --stack-name "$STACK" && echo "stack deleted"
aws s3api delete-bucket --bucket "$ARTIFACT_BUCKET" 2>/dev/null && echo "artifact bucket deleted"

# Greengrass / IoT device registration
aws greengrassv2 delete-core-device --core-device-thing-name gateway-site1 2>/dev/null
for arn in $(aws iot list-thing-principals --thing-name gateway-site1 --query principals --output text 2>/dev/null); do
  cid="${arn##*/}"
  aws iot detach-thing-principal --thing-name gateway-site1 --principal "$arn"
  aws iot detach-policy --policy-name GreengrassV2IoTThingPolicy --target "$arn" 2>/dev/null
  aws iot update-certificate --certificate-id "$cid" --new-status INACTIVE
  aws iot delete-certificate --certificate-id "$cid" --force-delete 2>/dev/null
done
aws iot delete-thing --thing-name gateway-site1 2>/dev/null
aws iot delete-thing-group --thing-group-name printer-fleet 2>/dev/null
for v in $(aws greengrassv2 list-component-versions --arn "arn:aws:greengrass:${REGION}:$(aws sts get-caller-identity --query Account --output text):components:com.fleet.Gateway" --query "componentVersions[].arn" --output text 2>/dev/null); do
  aws greengrassv2 delete-component --arn "$v" 2>/dev/null
done
echo "done. Also: stop/terminate the EC2 instance and delete the IAM lab user's access key in the console."
