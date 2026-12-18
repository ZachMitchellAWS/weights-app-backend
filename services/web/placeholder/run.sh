#!/bin/bash
# Lambda handler for the placeholder app (handler = run.sh, AWS_LAMBDA_EXEC_WRAPPER=/opt/bootstrap).
# Replaced on the first deploy from weights-app-web-frontend; CDK never pushes this again
# because its asset hash never changes.
exec node server.js
