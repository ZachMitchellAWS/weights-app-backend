"""Web Stack — Next.js server on Lambda behind CloudFront, plus the web portal's session store.

    Browser ──► CloudFront ─┬─ /assets/*        ──► S3 assets bucket   (OAC, cached, immutable)
                            ├─ /email-assets/*  ──► same bucket/origin (images in sent emails)
                            └─ default          ──► Lambda Function URL (OAC + AWS_IAM, uncached)
                                                Next.js standalone, run by the vendored Lambda Web Adapter

THE DEPLOY CONTRACT — read before changing anything about the function's code.
This stack owns the function's *configuration* (env, IAM, layer, memory, URL). The web repo
(`weights-app-web-frontend/`) owns its *code* and the static assets, deploying them with
`aws lambda update-function-code` and `aws s3 sync`. That split only holds because CDK deploys
the function with a fixed placeholder (`services/web/placeholder/`) whose asset hash never
changes, so CloudFormation never re-pushes code on later deploys. Edit the placeholder and the
next `cdk deploy` overwrites the live site with it. The web repo finds everything it needs
through the SSM parameters under `/liftthebull/{env}/web/`, never through CDK outputs.

THE FUNCTION URL IS PRIVATE. AuthType AWS_IAM; only this distribution may invoke it (CloudFront
signs each origin request with SigV4 via Origin Access Control). The price: Lambda will not
accept an unsigned POST/PUT body, and CloudFront does not hash bodies, so the *browser* must send
`x-amz-content-sha256` on every request with a body. The web app therefore has no Server Actions
and no native form posts — every mutation goes through its `postJson()` helper.

Phase 1 creates the session table, KMS key and web API key without anything using them yet;
the web app's login/session code arrives in a later phase.

This stack adds no API Gateway routes, so it is deliberately not in
`auth_stack.consolidate_auth_permissions(...)`.
"""

from pathlib import Path

from aws_cdk import (
    Stack,
    CfnOutput,
    Duration,
    RemovalPolicy,
    aws_apigateway as apigateway,
    aws_cloudfront as cloudfront,
    aws_cloudfront_origins as origins,
    aws_dynamodb as dynamodb,
    aws_kms as kms,
    aws_lambda as lambda_,
    aws_s3 as s3,
    aws_secretsmanager as secretsmanager,
    aws_ssm as ssm,
)
from constructs import Construct

from config import base

SERVICE_DIR = Path(__file__).resolve().parent.parent

# Port the Next.js server (or placeholder) listens on inside the Lambda; the adapter proxies to it.
APP_PORT = "3000"

# Throttle for the web server's own API key. iOS keeps its unthrottled key; this one bounds what
# a single compromised or runaway web deployment can do to the shared API.
WEB_API_THROTTLE_RATE = 50
WEB_API_THROTTLE_BURST = 100


class WebStack(Stack):
    def __init__(
        self,
        scope: Construct,
        construct_id: str,
        project_name: str,
        env_name: str,
        config,
        api: apigateway.RestApi,
        web_acl_arn: str = None,
        **kwargs,
    ) -> None:
        super().__init__(scope, construct_id, **kwargs)

        self.project_name = project_name
        self.env_name = env_name
        self.config = config
        self.api = api
        self.prefix = f"{project_name}-{env_name}"
        self.ssm_prefix = f"/{project_name}/{env_name}/web"

        self.assets_bucket = self._create_assets_bucket()
        self.sessions_key = self._create_sessions_key()
        self.sessions_table = self._create_sessions_table()
        self.api_key_secret = self._create_web_api_key()
        self.adapter_layer = self._create_adapter_layer()
        self.server_function = self._create_server_function()
        self.function_url = self.server_function.add_function_url(
            auth_type=lambda_.FunctionUrlAuthType.AWS_IAM,
            invoke_mode=lambda_.InvokeMode.RESPONSE_STREAM,
        )
        self.distribution = self._create_distribution(web_acl_arn)
        self._grant_cloudfront_invoke()
        self._publish_parameters()

    # ------------------------------------------------------------------ storage

    def _create_assets_bucket(self) -> s3.Bucket:
        """Static assets under `assets/`, deploy artifacts (rollback store) under `artifacts/`.

        Only `assets/*` and `email-assets/*` are reachable through CloudFront. Hashed `_next/static` files are never
        deleted on deploy (in-flight users may still need the previous build's chunks); the web
        repo prunes them. Artifacts expire on their own.
        """
        return s3.Bucket(
            self,
            "AssetsBucket",
            bucket_name=f"{self.prefix}-web-assets",
            block_public_access=s3.BlockPublicAccess.BLOCK_ALL,
            enforce_ssl=True,
            removal_policy=self.config.REMOVAL_POLICY,
            auto_delete_objects=(self.config.REMOVAL_POLICY == RemovalPolicy.DESTROY),
            lifecycle_rules=[
                s3.LifecycleRule(
                    id="ExpireOldArtifacts",
                    prefix="artifacts/",
                    expiration=Duration.days(180),
                ),
                s3.LifecycleRule(
                    id="AbortIncompleteUploads",
                    abort_incomplete_multipart_upload_after=Duration.days(1),
                ),
            ],
        )

    def _create_sessions_key(self) -> kms.Key:
        """Encrypts the refresh token inside each session row (field-level, not table-level).

        Only the refresh token is encrypted: it is long-lived and is decrypted only when the
        access token needs refreshing, so KMS cost and latency stay negligible.
        """
        return kms.Key(
            self,
            "SessionsKey",
            alias=f"alias/{self.prefix}-web-sessions",
            description=f"Encrypts web-session refresh tokens ({self.env_name})",
            enable_key_rotation=True,
            removal_policy=self.config.REMOVAL_POLICY,
        )

    def _create_sessions_table(self) -> dynamodb.Table:
        """Server-side cookie sessions. The browser holds only an opaque random id.

        Keyed by the SHA-256 of the cookie value, so reading the table never yields a usable
        cookie. `userId-index` serves sign-out-everywhere and account deletion. Sessions are
        disposable, so no PITR in either environment.
        """
        table = dynamodb.Table(
            self,
            "SessionsTable",
            table_name=f"{self.prefix}-web-sessions",
            partition_key=dynamodb.Attribute(name="sessionIdHash", type=dynamodb.AttributeType.STRING),
            billing_mode=self.config.DYNAMODB_BILLING_MODE,
            time_to_live_attribute="expiresAt",
            removal_policy=self.config.REMOVAL_POLICY,
        )
        table.add_global_secondary_index(
            index_name="userId-index",
            partition_key=dynamodb.Attribute(name="userId", type=dynamodb.AttributeType.STRING),
            projection_type=dynamodb.ProjectionType.KEYS_ONLY,
        )
        return table

    # ------------------------------------------------------------------ API access

    def _create_web_api_key(self) -> secretsmanager.Secret:
        """The web server's own API Gateway key, separate from the iOS key.

        The value is generated into Secrets Manager and handed to API Gateway by dynamic
        reference, so it never appears in a template or in client config. Its usage plan is
        throttled and can be revoked without touching iOS.
        """
        secret = secretsmanager.Secret(
            self,
            "WebApiKeySecret",
            secret_name=f"{self.ssm_prefix}/api-key",
            description=f"API Gateway key value used by the web server ({self.env_name})",
            generate_secret_string=secretsmanager.SecretStringGenerator(
                exclude_punctuation=True,
                password_length=40,
            ),
        )
        api_key = apigateway.ApiKey(
            self,
            "WebApiKey",
            api_key_name=f"{self.prefix}-web-api-key",
            description=f"API key for the web server ({self.env_name})",
            value=secret.secret_value.unsafe_unwrap(),
        )
        usage_plan = apigateway.UsagePlan(
            self,
            "WebUsagePlan",
            name=f"{self.prefix}-web-usage-plan",
            description=f"Web server usage plan ({self.env_name}) — throttled, separate from iOS",
            throttle=apigateway.ThrottleSettings(
                rate_limit=WEB_API_THROTTLE_RATE,
                burst_limit=WEB_API_THROTTLE_BURST,
            ),
            api_stages=[apigateway.UsagePlanPerApiStage(api=self.api, stage=self.api.deployment_stage)],
        )
        usage_plan.add_api_key(api_key)
        return secret

    # ------------------------------------------------------------------ compute

    def _create_adapter_layer(self) -> lambda_.LayerVersion:
        """The vendored Lambda Web Adapter, published as our own layer (no third-party ARN).

        Contents are pinned and checksummed in services/web/adapter/ — update them only with
        `make update-lambda-adapter VERSION=x.y.z`.
        """
        return lambda_.LayerVersion(
            self,
            "LambdaWebAdapterLayer",
            layer_version_name=f"{self.prefix}-lambda-web-adapter",
            code=lambda_.Code.from_asset(str(SERVICE_DIR / "adapter" / "layer")),
            compatible_architectures=[lambda_.Architecture.ARM_64],
            description="AWS Lambda Web Adapter (vendored) — see services/web/adapter/VERSION",
            license="Apache-2.0",
        )

    def _create_server_function(self) -> lambda_.Function:
        api_base_url = f"https://{self.config.API_SUBDOMAIN}.{base.DOMAIN_NAME}"
        fn = lambda_.Function(
            self,
            "ServerFunction",
            function_name=f"{self.prefix}-web-server",
            description="Next.js web server (code deployed by weights-app-web-frontend, not CDK)",
            runtime=lambda_.Runtime.NODEJS_22_X,
            architecture=lambda_.Architecture.ARM_64,
            # Placeholder only. Must stay byte-stable — see the module docstring.
            code=lambda_.Code.from_asset(str(SERVICE_DIR / "placeholder")),
            handler="run.sh",
            layers=[self.adapter_layer],
            memory_size=self.config.WEB_LAMBDA_MEMORY_SIZE,
            # Just under CloudFront's 30s origin read timeout, so Lambda times out first and the
            # failure is visible in its own logs rather than as an opaque CloudFront 504.
            timeout=Duration.seconds(29),
            environment={
                # Lambda Web Adapter
                "AWS_LAMBDA_EXEC_WRAPPER": "/opt/bootstrap",
                "AWS_LWA_PORT": APP_PORT,
                "PORT": APP_PORT,
                "AWS_LWA_INVOKE_MODE": "response_stream",
                # App configuration
                "NODE_ENV": "production",
                "ENVIRONMENT": self.env_name,
                "API_BASE_URL": api_base_url,
                "API_KEY_SECRET_ARN": self.api_key_secret.secret_arn,
                "SESSIONS_TABLE_NAME": self.sessions_table.table_name,
                "SESSIONS_KMS_KEY_ID": self.sessions_key.key_arn,
                "WEB_REFRESH_TOKEN_EXPIRATION_MINUTES": str(self.config.WEB_REFRESH_TOKEN_EXPIRATION_MINUTES),
            },
        )
        self.sessions_table.grant_read_write_data(fn)
        self.sessions_key.grant_encrypt_decrypt(fn)
        self.api_key_secret.grant_read(fn)
        return fn

    # ------------------------------------------------------------------ edge

    def _create_distribution(self, web_acl_arn: str = None) -> cloudfront.Distribution:
        server_origin = origins.FunctionUrlOrigin.with_origin_access_control(
            self.function_url,
            read_timeout=Duration.seconds(30),
        )
        assets_origin = origins.S3BucketOrigin.with_origin_access_control(self.assets_bucket)

        return cloudfront.Distribution(
            self,
            "Distribution",
            comment=f"{self.prefix} web (Next.js on Lambda)",
            default_behavior=cloudfront.BehaviorOptions(
                origin=server_origin,
                viewer_protocol_policy=cloudfront.ViewerProtocolPolicy.REDIRECT_TO_HTTPS,
                allowed_methods=cloudfront.AllowedMethods.ALLOW_ALL,
                # Session-bearing origin: never cache. Revisit for public pages only with a
                # cache key that excludes cookies.
                cache_policy=cloudfront.CachePolicy.CACHING_DISABLED,
                # The Function URL rejects a foreign Host header; Next sees the original host via
                # x-forwarded-host and the viewer IP via x-forwarded-for.
                origin_request_policy=cloudfront.OriginRequestPolicy.ALL_VIEWER_EXCEPT_HOST_HEADER,
                response_headers_policy=cloudfront.ResponseHeadersPolicy.SECURITY_HEADERS,
            ),
            additional_behaviors={
                "/assets/*": cloudfront.BehaviorOptions(
                    origin=assets_origin,
                    viewer_protocol_policy=cloudfront.ViewerProtocolPolicy.REDIRECT_TO_HTTPS,
                    allowed_methods=cloudfront.AllowedMethods.ALLOW_GET_HEAD,
                    cache_policy=cloudfront.CachePolicy.CACHING_OPTIMIZED,
                    compress=True,
                    response_headers_policy=cloudfront.ResponseHeadersPolicy.SECURITY_HEADERS,
                ),
                # Images in emails already sitting in inboxes, hardcoded as
                # https://liftthebull.io/email-assets/<template>/vN/<file>. After domain cutover
                # those URLs land here, so they must keep resolving: same origin object (and so
                # the same OAC and bucket-policy grant, which already covers every key in the
                # bucket) and the same settings as /assets/*. The web repo uploads them to
                # `email-assets/` (`make sync-email-assets`, then deploy.sh); the source of truth
                # stays WeightApp-backend/website/public/email-assets/.
                "/email-assets/*": cloudfront.BehaviorOptions(
                    origin=assets_origin,
                    viewer_protocol_policy=cloudfront.ViewerProtocolPolicy.REDIRECT_TO_HTTPS,
                    allowed_methods=cloudfront.AllowedMethods.ALLOW_GET_HEAD,
                    cache_policy=cloudfront.CachePolicy.CACHING_OPTIMIZED,
                    compress=True,
                    response_headers_policy=cloudfront.ResponseHeadersPolicy.SECURITY_HEADERS,
                ),
            },
            web_acl_id=web_acl_arn,
            # The staging WAF is an IPv4-only allow-list (`make whitelist-ip-staging` records the
            # IPv4 from checkip.amazonaws.com). A dual-stack client would reach a dual-stack
            # distribution over IPv6 and be blocked, so IPv6 is off wherever the WAF is attached.
            enable_ipv6=web_acl_arn is None,
            price_class=cloudfront.PriceClass.PRICE_CLASS_100,
            http_version=cloudfront.HttpVersion.HTTP2_AND_3,
        )

    def _grant_cloudfront_invoke(self) -> None:
        """Second half of the Function URL permission pair.

        `FunctionUrlOrigin.with_origin_access_control` grants `lambda:InvokeFunctionUrl`. Function
        URLs created since late 2025 also require `lambda:InvokeFunction` (scoped to invocations
        through the URL), which this CDK version does not add — without it every request is a 403.
        """
        lambda_.CfnPermission(
            self,
            "CloudFrontInvokeFunction",
            action="lambda:InvokeFunction",
            function_name=self.server_function.function_arn,
            principal="cloudfront.amazonaws.com",
            source_arn=f"arn:aws:cloudfront::{self.account}:distribution/{self.distribution.distribution_id}",
            invoked_via_function_url=True,
        )

    # ------------------------------------------------------------------ discovery

    def _publish_parameters(self) -> None:
        """What the web repo's deploy reads. Its only coupling to this stack."""
        params = {
            "assets-bucket": (self.assets_bucket.bucket_name, "S3 bucket for static assets and deploy artifacts"),
            "function-name": (self.server_function.function_name, "Lambda function running the Next.js server"),
            "distribution-id": (self.distribution.distribution_id, "CloudFront distribution serving the web app"),
            "url": (f"https://{self.distribution.distribution_domain_name}", "Base URL of the web app"),
        }
        for name, (value, description) in params.items():
            ssm.StringParameter(
                self,
                f"Param{''.join(part.title() for part in name.split('-'))}",
                parameter_name=f"{self.ssm_prefix}/{name}",
                string_value=value,
                description=description,
            )
            CfnOutput(self, f"Out{''.join(part.title() for part in name.split('-'))}", value=value)
