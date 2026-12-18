"""Staging environment configuration."""

from aws_cdk import RemovalPolicy, Duration
from aws_cdk.aws_dynamodb import BillingMode
from .base import PROJECT_NAME, ACCOUNT_ID, REGION

# Environment Name
ENVIRONMENT = "staging"

# Custom Domain
API_SUBDOMAIN = "api-staging"

# Website
WEBSITE_SUBDOMAIN = "staging"
CLOUDFRONT_CERT_ARN = "arn:aws:acm:us-east-1:569134947863:certificate/04f56f59-62aa-46ae-b1ee-ffb9a2cf6331"

# Removal Policy - DESTROY for staging allows easy cleanup
REMOVAL_POLICY = RemovalPolicy.DESTROY

# CloudWatch Logs Configuration
# Log retention is set via `make set-log-retention-staging` (30 days)
LOG_LEVEL = "INFO"

# DynamoDB Configuration
DYNAMODB_BILLING_MODE = BillingMode.PAY_PER_REQUEST  # On-demand pricing
DYNAMODB_POINT_IN_TIME_RECOVERY = False  # Not needed for staging

# Lambda Configuration
LAMBDA_MEMORY_SIZE = 512  # MB
LAMBDA_TIMEOUT = Duration.seconds(29)  # Match API Gateway timeout
LAMBDA_RUNTIME_VERSION = "3.12"

# Auth Token Configuration
ACCESS_TOKEN_EXPIRATION_MINUTES = 15  # 15 minutes
REFRESH_TOKEN_EXPIRATION_MINUTES = 10080  # 7 days (7 * 24 * 60)

# Web (Next.js on Lambda — services/web/)
WEB_LAMBDA_MEMORY_SIZE = 1024  # MB; Next.js server, more memory also means more CPU for SSR
# Absolute cap on a web login (refresh token + session row). Far shorter than the iOS refresh
# token on purpose: web sessions are revocable server-side, and this bounds a session-table leak.
WEB_REFRESH_TOKEN_EXPIRATION_MINUTES = 20160  # 14 days (14 * 24 * 60)

# Tags applied to all resources
TAGS = {
    "Project": PROJECT_NAME,
    "Environment": "staging",
    "ManagedBy": "CDK",
    "CostCenter": "development",
}

# How many workers the notification fan-out splits its shard space across, sent in the
# EventBridge payload every 15 minutes. THE DIAL: the shard count (100) is fixed in the task
# table's keys, and this decides how many concurrent Lambdas divide it. 1 means one worker
# sweeps all 100 shards, which takes well under a second at current volume. Raise it only when
# a single worker starts running long — more workers at zero volume is just more cold starts.
NOTIFICATION_FANOUT_CONCURRENCY = 1

# Email queue sweep workers (services/email). Same dial as the notifications one above.
EMAIL_FANOUT_CONCURRENCY = 1
