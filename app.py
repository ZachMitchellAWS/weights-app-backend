#!/usr/bin/env python3
"""
CDK Application Entry Point

This is the main entry point for the CDK application. It:
1. Loads environment-specific configuration (staging or production)
2. Creates CDK stacks for each microservice
3. Applies global tags to all resources
4. Synthesizes CloudFormation templates

Usage:
    # Deploy to staging (default)
    cdk deploy

    # Deploy to production
    cdk deploy -c env=production

    # Synthesize staging templates
    cdk synth -c env=staging
"""

import aws_cdk as cdk
from aws_cdk import Tags

# Import configuration modules
from config import base, staging, production

# Import service stacks
from services.auth.infrastructure.auth_stack import AuthStack
from services.user.infrastructure.user_stack import UserStack
from services.email.infrastructure.email_stack import EmailStack
from services.checkin.infrastructure.checkin_stack import CheckinStack
from services.entitlements.infrastructure.entitlements_stack import EntitlementsStack
from services.insights.infrastructure.insights_stack import InsightsStack
from services.notifications.infrastructure.notifications_stack import NotificationsStack
from services.sessions.infrastructure.sessions_stack import SessionsStack
from services.website.infrastructure.website_cert_stack import WebsiteCertStack
from services.website.infrastructure.website_stack import WebsiteStack
from services.web.infrastructure.web_stack import WebStack
from services.monitoring.infrastructure.monitoring_stack import MonitoringStack


def main():
    """
    Main application function.

    This function:
    1. Creates the CDK App instance
    2. Determines which environment to deploy (staging or production)
    3. Loads the appropriate configuration
    4. Creates all service stacks
    5. Applies global tags
    6. Synthesizes the CloudFormation templates
    """
    # Create CDK app
    app = cdk.App()

    # Get environment from context (default to staging)
    # This allows: cdk deploy -c env=production
    env_name = app.node.try_get_context("env")
    if env_name is None:
        env_name = "staging"
        print(f"No environment specified, defaulting to: {env_name}")

    # Validate environment
    if env_name not in ["staging", "production"]:
        raise ValueError(f"Invalid environment: {env_name}. Must be 'staging' or 'production'")

    # Load configuration module based on environment
    config = staging if env_name == "staging" else production

    # Get project name from base configuration
    project_name = base.PROJECT_NAME

    print(f"Deploying to environment: {env_name}")
    print(f"Project: {project_name}")
    print(f"Account: {config.ACCOUNT_ID}, Region: {config.REGION}")

    # Create CDK environment object
    # This specifies which AWS account and region to deploy to
    env = cdk.Environment(
        account=config.ACCOUNT_ID,
        region=config.REGION
    )

    # Create Auth service stack
    # Stack naming pattern: {project_name}-{env_name}-{service_name}
    auth_stack = AuthStack(
        app,
        f"{project_name}-{env_name}-auth",
        project_name=project_name,
        env_name=env_name,
        config=config,
        env=env,
        description=f"Auth service stack for {env_name} environment",
    )

    # Apply global tags to all resources in the stack
    # Tags help with cost allocation, resource organization, and automation
    for key, value in config.TAGS.items():
        Tags.of(auth_stack).add(key, value)

    # Add service-specific tag
    Tags.of(auth_stack).add("Service", "auth")

    # Create Email service stack
    # This stack provides email sending functionality via SES
    email_stack = EmailStack(
        app,
        f"{project_name}-{env_name}-email",
        project_name=project_name,
        env_name=env_name,
        config=config,
        env=env,
        description=f"Email service stack for {env_name} environment",
    )

    # Apply global tags to email stack
    for key, value in config.TAGS.items():
        Tags.of(email_stack).add(key, value)

    # Add service-specific tag
    Tags.of(email_stack).add("Service", "email")

    # Grant auth Lambda permission to invoke email Lambda
    # This allows the auth service to send password reset emails
    email_stack.email_function.grant_invoke(auth_stack.auth_function)

    # Add email Lambda ARN to auth Lambda environment
    # This allows the auth service to invoke the email Lambda
    auth_stack.auth_function.add_environment(
        "EMAIL_LAMBDA_ARN",
        email_stack.email_function.function_arn
    )

    # Create User service stack
    # This stack depends on the auth stack because it needs the API and authorizer
    user_stack = UserStack(
        app,
        f"{project_name}-{env_name}-user",
        project_name=project_name,
        env_name=env_name,
        config=config,
        api=auth_stack.api,
        authorizer=auth_stack.authorizer,
        env=env,
        description=f"User service stack for {env_name} environment",
    )

    # Apply global tags to user stack
    for key, value in config.TAGS.items():
        Tags.of(user_stack).add(key, value)

    # Add service-specific tag
    Tags.of(user_stack).add("Service", "user")

    # Grant auth Lambda write permissions to user_properties table
    # This allows the auth service to create user_properties items when creating users
    user_stack.user_properties_table.grant_write_data(auth_stack.auth_function)

    # Add user_properties table name to auth Lambda environment
    # This allows the auth service to create user_properties items during user creation
    auth_stack.auth_function.add_environment(
        "USER_PROPERTIES_TABLE_NAME",
        user_stack.user_properties_table.table_name
    )

    # Create Checkin service stack
    # This stack depends on the auth stack because it needs the API and authorizer
    checkin_stack = CheckinStack(
        app,
        f"{project_name}-{env_name}-checkin",
        project_name=project_name,
        env_name=env_name,
        config=config,
        api=auth_stack.api,
        authorizer=auth_stack.authorizer,
        env=env,
        description=f"Checkin service stack for {env_name} environment",
    )

    # Apply global tags to checkin stack
    for key, value in config.TAGS.items():
        Tags.of(checkin_stack).add(key, value)

    # Add service-specific tag
    Tags.of(checkin_stack).add("Service", "checkin")

    # Create Entitlements service stack
    # This stack manages subscription entitlements via Apple App Store Server API
    # Must be created before Insights (insights needs entitlement_grants_table)
    entitlements_stack = EntitlementsStack(
        app,
        f"{project_name}-{env_name}-entitlements",
        project_name=project_name,
        env_name=env_name,
        config=config,
        api=auth_stack.api,
        authorizer=auth_stack.authorizer,
        users_table_name=f"{project_name}-{env_name}-users",
        env=env,
        description=f"Entitlements service stack for {env_name} environment",
    )

    # Apply global tags to entitlements stack
    for key, value in config.TAGS.items():
        Tags.of(entitlements_stack).add(key, value)

    # Add service-specific tag
    Tags.of(entitlements_stack).add("Service", "entitlements")

    # Entitlements invokes the email Lambda (SEND_ONCE "welcome-premium") when a user's first
    # grant is created. Same wiring as auth above. No cycle: the email stack reads entitlement-grants
    # by constructed name, so only this direction is a real reference.
    email_stack.email_function.grant_invoke(entitlements_stack.entitlements_function)
    entitlements_stack.entitlements_function.add_environment(
        "EMAIL_LAMBDA_ARN",
        email_stack.email_function.function_arn
    )

    # Create Insights service stack
    # This stack reads from checkin tables, user-properties, and entitlement-grants
    # to generate GPT-powered training insights
    insights_stack = InsightsStack(
        app,
        f"{project_name}-{env_name}-insights",
        project_name=project_name,
        env_name=env_name,
        config=config,
        api=auth_stack.api,
        authorizer=auth_stack.authorizer,
        lift_sets_table=checkin_stack.lift_sets_table,
        exercises_table=checkin_stack.exercises_table,
        accessory_goal_checkins_table=checkin_stack.accessory_goal_checkins_table,
        estimated_1rm_table=checkin_stack.estimated_1rm_table,
        set_plans_table=checkin_stack.set_plans_table,
        user_properties_table=user_stack.user_properties_table,
        entitlement_grants_table=entitlements_stack.entitlement_grants_table,
        groups_table=checkin_stack.groups_table,
        env=env,
        description=f"Insights service stack for {env_name} environment",
    )

    # Apply global tags to insights stack
    for key, value in config.TAGS.items():
        Tags.of(insights_stack).add(key, value)

    # Add service-specific tag
    Tags.of(insights_stack).add("Service", "insights")

    # NOTE: checkin used to async-invoke the insights Lambda after each lift set, to schedule
    # Weekly Progress Narratives generation. Smart Sessions replaced narratives, so that wiring
    # (INSIGHTS_LAMBDA_ARN + the lambda:InvokeFunction grant) is gone. Nothing invokes insights
    # except API Gateway and its own self-invokes for TTS.

    # Create Sessions service stack
    # Reads checkin tables, user-properties, and entitlement-grants to generate today's
    # recommended session. Owns no tables and persists nothing.
    sessions_stack = SessionsStack(
        app,
        f"{project_name}-{env_name}-sessions",
        project_name=project_name,
        env_name=env_name,
        config=config,
        api=auth_stack.api,
        authorizer=auth_stack.authorizer,
        lift_sets_table=checkin_stack.lift_sets_table,
        exercises_table=checkin_stack.exercises_table,
        estimated_1rm_table=checkin_stack.estimated_1rm_table,
        user_properties_table=user_stack.user_properties_table,
        entitlement_grants_table=entitlements_stack.entitlement_grants_table,
        env=env,
        description=f"Sessions service stack for {env_name} environment",
    )

    for key, value in config.TAGS.items():
        Tags.of(sessions_stack).add(key, value)
    Tags.of(sessions_stack).add("Service", "sessions")

    # Website certificate stack (us-east-1 required for CloudFront)
    website_cert_stack = WebsiteCertStack(
        app,
        f"{project_name}-{env_name}-website-cert",
        project_name=project_name,
        env_name=env_name,
        config=config,
        cross_region_references=True,
        env=cdk.Environment(account=config.ACCOUNT_ID, region="us-east-1"),
        description=f"Website ACM certificate stack for {env_name} environment",
    )

    for key, value in config.TAGS.items():
        Tags.of(website_cert_stack).add(key, value)
    Tags.of(website_cert_stack).add("Service", "website")

    # Website stack (S3, CloudFront, Route53, DynamoDB, Lambda, API route)
    website_stack = WebsiteStack(
        app,
        f"{project_name}-{env_name}-website",
        project_name=project_name,
        env_name=env_name,
        config=config,
        api=auth_stack.api,
        web_acl_arn=website_cert_stack.web_acl_arn,
        # Serves the public /email/* unsubscribe routes — see WebsiteStack._create_email_routes.
        email_function=email_stack.email_function,
        cross_region_references=True,
        env=env,
        description=f"Website service stack for {env_name} environment",
    )

    for key, value in config.TAGS.items():
        Tags.of(website_stack).add(key, value)
    Tags.of(website_stack).add("Service", "website")

    # Monitoring dashboard (CloudWatch)
    monitoring_stack = MonitoringStack(
        app,
        f"{project_name}-{env_name}-monitoring",
        project_name=project_name,
        env_name=env_name,
        config=config,
        env=env,
        description=f"CloudWatch monitoring dashboard for {env_name} environment",
    )

    for key, value in config.TAGS.items():
        Tags.of(monitoring_stack).add(key, value)
    Tags.of(monitoring_stack).add("Service", "monitoring")

    # Consolidate auth Lambda permissions to avoid 20KB resource policy limit.
    # Create Notifications service stack
    # Sharded task queue + APNs delivery. Owns notification-tasks and notification-log.
    #
    # ORDERING MATTERS. This must come after user_stack, because it takes REAL CDK references
    # to both user-properties (read, for the send-time precondition) and apns-tokens
    # (read/write, to stamp deliveries and retire dead tokens). The apns-tokens table lives in
    # the user stack for exactly this reason: owning it here would force notifications to be
    # created first, which would turn the user-properties reference into a constructed ARN
    # string — the same circular-dependency workaround already carried above for the insights
    # ARN. One convention break (a service not owning a table it writes) buys two real refs.
    notifications_stack = NotificationsStack(
        app,
        f"{project_name}-{env_name}-notifications",
        project_name=project_name,
        env_name=env_name,
        config=config,
        api=auth_stack.api,
        authorizer=auth_stack.authorizer,
        user_properties_table=user_stack.user_properties_table,
        apns_tokens_table=user_stack.apns_tokens_table,
        env=env,
        description=f"Notifications service stack for {env_name} environment",
    )

    for key, value in config.TAGS.items():
        Tags.of(notifications_stack).add(key, value)

    Tags.of(notifications_stack).add("Service", "notifications")

    # Web stack: Next.js server on Lambda behind CloudFront, plus the web portal's session store.
    # Infra only — the function's code and static assets are deployed by the separate
    # weights-app-web-frontend repo, which discovers this stack through SSM (/{project}/{env}/web/*).
    # Takes the staging WAF (IP allow-list) from the website cert stack via cross-region reference.
    # Adds no API Gateway routes (only a throttled API key + usage plan), so it is intentionally
    # NOT in the consolidate_auth_permissions list below.
    #
    # NOT IN PRODUCTION UNLESS ASKED FOR (2026-12-14). The web portal is still R&D, so a blanket
    # `make deploy-production` (`cdk deploy --all`) must not create it. Staging always has it.
    # Production gets it only with `-c web=true`, which `make deploy-web-infra-production` passes.
    # Leaving it out of the app never deletes a deployed stack; CDK only touches what it synthesizes.
    include_web = env_name != "production" or app.node.try_get_context("web") in ("true", True)
    if include_web:
        web_stack = WebStack(
            app,
            f"{project_name}-{env_name}-web",
            project_name=project_name,
            env_name=env_name,
            config=config,
            api=auth_stack.api,
            web_acl_arn=website_cert_stack.web_acl_arn,
            cross_region_references=True,
            env=env,
            description=f"Web (Next.js on Lambda) stack for {env_name} environment",
        )

        for key, value in config.TAGS.items():
            Tags.of(web_stack).add(key, value)
        Tags.of(web_stack).add("Service", "web")

    auth_stack.consolidate_auth_permissions(all_stacks=[
        auth_stack, user_stack, checkin_stack, entitlements_stack, insights_stack,
        sessions_stack, notifications_stack,
    ])

    # Synthesize CloudFormation templates
    app.synth()


if __name__ == "__main__":
    main()
