"""Email service CDK stack.

What it owns:
  * the templates bucket
  * SES configuration sets — `password-reset` and `welcome` (transactional, unchanged names, so
    their CloudWatch history continues) and `content` (every content category)
  * one SES FEEDBACK TOPIC per environment, which every config set publishes BOUNCE and COMPLAINT
    to, and which the email Lambda subscribes to
  * the email queue (`email-tasks`), the send log (`email-log`), `email-suppressions` and
    `email-preferences`
  * the email Lambda and its 15-minute EventBridge sweep

What it does NOT own, and why:
  * THE PUBLIC `/email/*` API ROUTES live in the website stack. This stack is created before
    auth (auth invokes it), so it cannot take the API; the website stack already receives the API
    and already hosts the other public, unauthenticated routes.
  * `users`, `user-properties` and `entitlement-grants` are read by CONSTRUCTED NAME — a real reference would make
    email depend on auth/user, which already depend on email. Same workaround the insights ARN
    uses in `app.py`.
  * The unsubscribe signing key is an SSM SecureString created by hand
    (`/liftthebull/<env>/email/unsubscribe-key`): CloudFormation cannot create SecureStrings, and
    the key must never change once links are out.
"""

import os
from pathlib import Path

from aws_cdk import (
    CfnOutput,
    Duration,
    RemovalPolicy,
    Stack,
    aws_dynamodb as dynamodb,
    aws_events as events,
    aws_events_targets as targets,
    aws_iam as iam,
    aws_lambda as lambda_,
    aws_lambda_event_sources as event_sources,
    aws_logs as logs,
    aws_s3 as s3,
    aws_ses as ses,
    aws_sns as sns,
)
from constructs import Construct

from config import base


class EmailStack(Stack):
    def __init__(
        self,
        scope: Construct,
        construct_id: str,
        project_name: str,
        env_name: str,
        config: any,
        **kwargs
    ) -> None:
        super().__init__(scope, construct_id, **kwargs)

        self.project_name = project_name
        self.env_name = env_name
        self.config = config

        self.templates_bucket = self._create_templates_bucket()
        self.feedback_topic = self._create_feedback_topic()
        self._create_ses_configuration_sets()
        self.tasks_table = self._create_tasks_table()
        self.log_table = self._create_log_table()
        self.suppressions_table = self._create_suppressions_table()
        self.preferences_table = self._create_preferences_table()
        self.dependencies_layer = self._create_dependencies_layer()
        self.email_function = self._create_email_lambda()
        self._create_eventbridge_rule()

        self._create_outputs()

    def _name(self, suffix: str) -> str:
        return f"{self.project_name}-{self.env_name}-{suffix}"

    # ---------------------------------------------------------------- bucket
    def _create_templates_bucket(self) -> s3.Bucket:
        """Private, versioned bucket of `<template>.html` files, synced from `email-templates/`."""
        return s3.Bucket(
            self,
            "EmailTemplatesBucket",
            bucket_name=self._name("email-templates"),
            versioned=True,
            encryption=s3.BucketEncryption.S3_MANAGED,
            block_public_access=s3.BlockPublicAccess.BLOCK_ALL,
            removal_policy=self.config.REMOVAL_POLICY,
            auto_delete_objects=(self.config.REMOVAL_POLICY == RemovalPolicy.DESTROY),
        )

    # ------------------------------------------------------------------- SES
    def _create_feedback_topic(self) -> sns.Topic:
        """Bounces and complaints from every config set, for the Lambda to record.

        ONE PER ENVIRONMENT, not one per config set: the handler is the same for all of them, and
        the email type and category travel on the event as message tags.

        SES needs explicit permission to publish. Scoped to this account, so another account's SES
        cannot inject fake bounces that would suppress real users.
        """
        topic = sns.Topic(
            self,
            "EmailFeedbackTopic",
            topic_name=self._name("email-feedback"),
            display_name=f"SES bounces and complaints ({self.env_name})",
        )
        topic.add_to_resource_policy(iam.PolicyStatement(
            actions=["sns:Publish"],
            principals=[iam.ServicePrincipal("ses.amazonaws.com")],
            resources=[topic.topic_arn],
            conditions={"StringEquals": {"AWS:SourceAccount": self.account}},
        ))
        return topic

    def _create_ses_configuration_sets(self) -> None:
        """Three config sets, each with two event destinations.

        CLOUDWATCH — send, delivery, open, bounce, complaint, reject. The metrics in the SES and
        CloudWatch consoles, and what `scripts/system_snapshot.py` reads. NO CLICK TRACKING:
        SES would rewrite every link through its own redirect domain, which breaks universal
        links (`liftthebull.io/app?...` would open Safari, not the app) and looks like phishing to
        some filters.

        SNS — bounce and complaint only, to the feedback topic. What feeds `email-suppressions`.

        The two transactional sets keep their logical ids, names and CloudWatch destination ids,
        so this is an in-place update for them, not a replacement.
        """
        # Pre-dates this file's rewrite and kept as it was (retention only).
        logs.LogGroup(
            self,
            "SESEventLogGroup",
            log_group_name=f"/aws/ses/{self.project_name}-{self.env_name}",
            retention=logs.RetentionDays.THREE_MONTHS,
            removal_policy=self.config.REMOVAL_POLICY,
        )

        config_sets = [
            ("PasswordResetConfigSet", self._name("password-reset")),
            ("WelcomeConfigSet", self._name("welcome")),
            ("ContentConfigSet", self._name("content")),
        ]
        self.password_reset_config_set_name = config_sets[0][1]
        self.welcome_config_set_name = config_sets[1][1]
        self.content_config_set_name = config_sets[2][1]

        for logical_id, name in config_sets:
            config_set = ses.CfnConfigurationSet(self, logical_id, name=name)

            cloudwatch = ses.CfnConfigurationSetEventDestination(
                self,
                f"{logical_id}EventDestination",
                configuration_set_name=config_set.name,
                event_destination=ses.CfnConfigurationSetEventDestination.EventDestinationProperty(
                    name=f"{name}-events",
                    enabled=True,
                    matching_event_types=["send", "delivery", "open", "bounce", "complaint", "reject"],
                    cloud_watch_destination=ses.CfnConfigurationSetEventDestination.CloudWatchDestinationProperty(
                        dimension_configurations=[
                            ses.CfnConfigurationSetEventDestination.DimensionConfigurationProperty(
                                dimension_name="ses:configuration-set",
                                dimension_value_source="messageTag",
                                default_dimension_value=name,
                            ),
                            ses.CfnConfigurationSetEventDestination.DimensionConfigurationProperty(
                                dimension_name="ses:from-domain",
                                dimension_value_source="messageTag",
                                # Was "anthroverse-io", copied from another project.
                                default_dimension_value="liftthebull-io",
                            ),
                        ] + (
                            # PER-EMAIL METRICS ON THE SHARED CONTENT SET (2026-12-14). Every
                            # content email shares this set, so without a split Last Call,
                            # Welcome to Premium and Meet the New would be one pooled number. The
                            # value is the `emailType` message tag the sender already attaches.
                            # Only this set: welcome and password-reset have a set each already.
                            [ses.CfnConfigurationSetEventDestination.DimensionConfigurationProperty(
                                dimension_name="emailType",
                                dimension_value_source="messageTag",
                                default_dimension_value="unknown",
                            )] if logical_id == "ContentConfigSet" else []
                        )
                    ),
                ),
            )
            cloudwatch.add_dependency(config_set)

            feedback = ses.CfnConfigurationSetEventDestination(
                self,
                f"{logical_id}FeedbackDestination",
                configuration_set_name=config_set.name,
                event_destination=ses.CfnConfigurationSetEventDestination.EventDestinationProperty(
                    name=f"{name}-feedback",
                    enabled=True,
                    matching_event_types=["bounce", "complaint"],
                    sns_destination=ses.CfnConfigurationSetEventDestination.SnsDestinationProperty(
                        topic_arn=self.feedback_topic.topic_arn,
                    ),
                ),
            )
            feedback.add_dependency(config_set)
            feedback.node.add_dependency(self.feedback_topic)

    # ---------------------------------------------------------------- tables
    def _table(self, logical_id: str, suffix: str, pk: tuple, sk: tuple | None = None,
               ttl: str | None = None) -> dynamodb.Table:
        return dynamodb.Table(
            self,
            logical_id,
            table_name=self._name(suffix),
            partition_key=dynamodb.Attribute(name=pk[0], type=pk[1]),
            sort_key=dynamodb.Attribute(name=sk[0], type=sk[1]) if sk else None,
            billing_mode=self.config.DYNAMODB_BILLING_MODE,
            point_in_time_recovery=self.config.DYNAMODB_POINT_IN_TIME_RECOVERY,
            removal_policy=self.config.REMOVAL_POLICY,
            time_to_live_attribute=ttl,
        )

    def _create_tasks_table(self) -> dynamodb.Table:
        """The queue — same shape as `notification-tasks`. `userId-index` is for dedupe and for
        deleting a user's pending mail."""
        table = self._table(
            "EmailTasksTable", "email-tasks",
            pk=("shard", dynamodb.AttributeType.NUMBER),
            sk=("dueAtTaskId", dynamodb.AttributeType.STRING),
            ttl="ttl",
        )
        table.add_global_secondary_index(
            index_name="userId-index",
            partition_key=dynamodb.Attribute(name="userId", type=dynamodb.AttributeType.STRING),
            projection_type=dynamodb.ProjectionType.ALL,
        )
        return table

    def _create_log_table(self) -> dynamodb.Table:
        """Every send attempt, including the ones that deliberately sent nothing."""
        return self._table(
            "EmailLogTable", "email-log",
            pk=("userId", dynamodb.AttributeType.STRING),
            sk=("sentAtTaskId", dynamodb.AttributeType.STRING),
            ttl="ttl",
        )

    def _create_suppressions_table(self) -> dynamodb.Table:
        """Hard-bounced and complained addresses. No TTL: undeliverable stays undeliverable until
        someone deliberately removes the row."""
        table = self._table(
            "EmailSuppressionsTable", "email-suppressions",
            pk=("emailAddress", dynamodb.AttributeType.STRING),
        )
        # Sparse — only rows that know their user. For "is this user suppressed?" and deletion.
        table.add_global_secondary_index(
            index_name="userId-index",
            partition_key=dynamodb.Attribute(name="userId", type=dynamodb.AttributeType.STRING),
            projection_type=dynamodb.ProjectionType.ALL,
        )
        return table

    def _create_preferences_table(self) -> dynamodb.Table:
        """Per-user category opt-outs. Absence means subscribed to everything."""
        return self._table(
            "EmailPreferencesTable", "email-preferences",
            pk=("userId", dynamodb.AttributeType.STRING),
        )

    # ---------------------------------------------------------------- lambda
    def _create_dependencies_layer(self) -> lambda_.LayerVersion:
        layer_path = Path(__file__).parent.parent / "layer"
        return lambda_.LayerVersion(
            self,
            "DependenciesLayer",
            layer_version_name=self._name("email-deps"),
            code=lambda_.Code.from_asset(str(layer_path)),
            compatible_runtimes=[lambda_.Runtime.PYTHON_3_13],
            description="Python dependencies for email service",
        )

    def _create_email_lambda(self) -> lambda_.Function:
        lambda_code_path = Path(__file__).parent.parent / "lambda"
        function_name = self._name("email-processing")

        website_host = (f"{self.config.WEBSITE_SUBDOMAIN}.{base.DOMAIN_NAME}"
                        if self.config.WEBSITE_SUBDOMAIN else base.DOMAIN_NAME)
        users_table = self._name("users")
        user_properties_table = self._name("user-properties")
        entitlement_grants_table = self._name("entitlement-grants")
        unsubscribe_key_param = f"/{self.project_name}/{self.env_name}/email/unsubscribe-key"

        function = lambda_.Function(
            self,
            "EmailProcessingFunction",
            function_name=function_name,
            runtime=lambda_.Runtime.PYTHON_3_13,
            handler="handlers.email_processor.handler",
            code=lambda_.Code.from_asset(str(lambda_code_path)),
            layers=[self.dependencies_layer],
            memory_size=self.config.LAMBDA_MEMORY_SIZE,
            # A shard worker sweeps up to 100 shards and paces its sends. Also serves the public
            # preferences routes, which return in well under a second.
            timeout=Duration.seconds(300),
            environment={
                "TEMPLATES_BUCKET": self.templates_bucket.bucket_name,
                "SENDER_EMAIL": "noreply@liftthebull.io",
                "PASSWORD_RESET_CONFIG_SET": self.password_reset_config_set_name,
                "WELCOME_CONFIG_SET": self.welcome_config_set_name,
                "CONTENT_CONFIG_SET": self.content_config_set_name,
                "EMAIL_TASKS_TABLE_NAME": self.tasks_table.table_name,
                "EMAIL_LOG_TABLE_NAME": self.log_table.table_name,
                "EMAIL_SUPPRESSIONS_TABLE_NAME": self.suppressions_table.table_name,
                "EMAIL_PREFERENCES_TABLE_NAME": self.preferences_table.table_name,
                "USERS_TABLE_NAME": users_table,
                "USER_PROPERTIES_TABLE_NAME": user_properties_table,
                "ENTITLEMENT_GRANTS_TABLE_NAME": entitlement_grants_table,
                "UNSUBSCRIBE_KEY_PARAM": unsubscribe_key_param,
                "API_BASE_URL": f"https://{self.config.API_SUBDOMAIN}.{base.DOMAIN_NAME}",
                "WEBSITE_BASE_URL": f"https://{website_host}",
                "SELF_FUNCTION_NAME": function_name,
                "ENVIRONMENT": self.config.ENVIRONMENT,
                "SENTRY_DSN": os.environ.get("SENTRY_DSN", ""),
                "LOG_LEVEL": self.config.LOG_LEVEL,
            },
        )

        self.templates_bucket.grant_read(function)
        for table in (self.tasks_table, self.log_table, self.suppressions_table, self.preferences_table):
            table.grant_read_write_data(function)

        # Read-only, by constructed ARN — see the module docstring.
        function.add_to_role_policy(iam.PolicyStatement(
            actions=["dynamodb:GetItem"],
            resources=[
                f"arn:aws:dynamodb:{self.region}:{self.account}:table/{users_table}",
                f"arn:aws:dynamodb:{self.region}:{self.account}:table/{user_properties_table}",
            ],
        ))
        # The premium check (`stores.is_premium`) queries entitlement-grants' userId-endUtc-index.
        # Constructed for the same reason: entitlements is created after this stack.
        function.add_to_role_policy(iam.PolicyStatement(
            actions=["dynamodb:Query"],
            resources=[
                f"arn:aws:dynamodb:{self.region}:{self.account}:table/{entitlement_grants_table}",
                f"arn:aws:dynamodb:{self.region}:{self.account}:table/{entitlement_grants_table}/index/*",
            ],
        ))

        function.add_to_role_policy(iam.PolicyStatement(
            actions=["ses:SendEmail", "ses:SendRawEmail"],
            resources=["*"],  # SES doesn't support resource-level permissions here
        ))

        function.add_to_role_policy(iam.PolicyStatement(
            actions=["ssm:GetParameter"],
            resources=[f"arn:aws:ssm:{self.region}:{self.account}:parameter{unsubscribe_key_param}"],
        ))

        function.add_to_role_policy(iam.PolicyStatement(
            actions=["lambda:InvokeFunction"],
            resources=[f"arn:aws:lambda:{self.region}:{self.account}:function:{function_name}"],
        ))

        function.add_event_source(event_sources.SnsEventSource(self.feedback_topic))
        return function

    def _create_eventbridge_rule(self) -> None:
        """The sweep, every 15 minutes — the queue's bin width. Concurrency is in the payload, so
        it is a config change, not a code change (same as notifications)."""
        rule = events.Rule(
            self,
            "EmailScheduleFanoutRule",
            rule_name=self._name("email-fanout"),
            schedule=events.Schedule.rate(Duration.minutes(15)),
            description="Fan out email task processing across shard ranges",
        )
        rule.add_target(targets.LambdaFunction(
            self.email_function,
            event=events.RuleTargetInput.from_object({
                "invocationType": "SCHEDULE_FANOUT",
                "concurrency": self.config.EMAIL_FANOUT_CONCURRENCY,
            }),
        ))

    # --------------------------------------------------------------- outputs
    def _create_outputs(self) -> None:
        CfnOutput(self, "EmailTemplatesBucketName", value=self.templates_bucket.bucket_name)
        CfnOutput(self, "EmailProcessingFunctionArn", value=self.email_function.function_arn)
        CfnOutput(self, "PasswordResetConfigurationSetName", value=self.password_reset_config_set_name)
        CfnOutput(self, "WelcomeConfigurationSetName", value=self.welcome_config_set_name)
        CfnOutput(self, "ContentConfigurationSetName", value=self.content_config_set_name)
        CfnOutput(self, "EmailFeedbackTopicArn", value=self.feedback_topic.topic_arn)
