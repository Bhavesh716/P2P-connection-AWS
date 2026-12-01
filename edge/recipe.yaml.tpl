---
RecipeFormatVersion: "2020-01-25"
ComponentName: com.fleet.Gateway
ComponentVersion: "__VERSION__"
ComponentDescription: Edge gateway - adapters, normaliser, filter, local alerts, offline buffer
ComponentPublisher: student
ComponentConfiguration:
  DefaultConfiguration:
    Endpoint: "__ENDPOINT__"
Manifests:
  - Platform:
      os: linux
    Lifecycle:
      install:
        Script: |
          python3 -m venv {work:path}/venv && {work:path}/venv/bin/pip install --quiet awsiotsdk
        Timeout: 300
      run:
        RequiresPrivilege: true
        Script: |
          {work:path}/venv/bin/python -u {artifacts:path}/gateway.py --endpoint "{configuration:/Endpoint}" --db {work:path}/buffer.db
    Artifacts:
      - URI: s3://__BUCKET__/artifacts/com.fleet.Gateway/__VERSION__/gateway.py
