"""User handler for user properties endpoints."""

import json
import os
from decimal import Decimal
from typing import Dict, Any
from zoneinfo import ZoneInfo
import traceback
import boto3
from boto3.dynamodb.conditions import Key

# Import from parent directory (Lambda function structure)
import sys
from pathlib import Path
sys.path.insert(0, str(Path(__file__).parent.parent))

from utils.response import create_response, get_current_datetime_iso
from utils.sentry_init import init_sentry, set_sentry_user
import sentry_sdk

init_sentry()

# Initialize DynamoDB client
dynamodb = boto3.resource('dynamodb')


def handler(event: Dict[str, Any], context: Any) -> Dict[str, Any]:
    """
    Handle user service requests.

    Routes based on the API Gateway path and method:
    - GET /user/properties: Get user properties for authenticated user
    - POST /user/properties: Update user properties for authenticated user

    Both endpoints require authentication via Lambda Authorizer.
    The user ID is extracted from the authorizer context.

    Args:
        event: API Gateway event containing the request
        context: Lambda context object

    Returns:
        API Gateway response
    """
    try:
        # Get the path and HTTP method from the API Gateway event
        path = event.get("path", "")
        http_method = event.get("httpMethod", "")
        print(f"Handling request: {http_method} {path}")

        # Set Sentry user context
        user_id_from_auth = event.get("requestContext", {}).get("authorizer", {}).get("userId")
        if user_id_from_auth:
            set_sentry_user(user_id_from_auth)

        # Route to appropriate handler based on path and method
        if path.endswith("/user/feedback"):
            if http_method == "POST":
                return handle_submit_feedback(event)
            else:
                return create_response(
                    status_code=405,
                    body={
                        "error": "Method not allowed",
                        "message": f"Method {http_method} not supported for {path}"
                    }
                )
        elif path.endswith("/user/ad-attribution"):
            if http_method == "POST":
                return handle_ad_attribution(event)
            else:
                return create_response(
                    status_code=405,
                    body={
                        "error": "Method not allowed",
                        "message": f"Method {http_method} not supported for {path}"
                    }
                )
        elif path.endswith("/user/delete-account"):
            if http_method == "POST":
                return handle_delete_account_request(event)
            else:
                return create_response(
                    status_code=405,
                    body={
                        "error": "Method not allowed",
                        "message": f"Method {http_method} not supported for {path}"
                    }
                )
        elif path.endswith("/user/properties"):
            if http_method == "GET":
                return handle_get_properties(event)
            elif http_method == "POST":
                return handle_update_properties(event)
            else:
                return create_response(
                    status_code=405,
                    body={
                        "error": "Method not allowed",
                        "message": f"Method {http_method} not supported for {path}"
                    }
                )
        else:
            return create_response(
                status_code=404,
                body={
                    "error": "Not Found",
                    "message": f"Unknown path: {path}"
                }
            )

    except Exception as e:
        sentry_sdk.capture_exception(e)
        # Log the full error for debugging
        print(f"Unexpected error in user handler: {str(e)}")
        print(traceback.format_exc())

        return create_response(
            status_code=500,
            body={
                "error": "Internal server error",
                "message": "An unexpected error occurred"
            }
        )


def handle_get_properties(event: Dict[str, Any]) -> Dict[str, Any]:
    """
    Handle GET /user/properties requests.

    Retrieves user properties for the authenticated user.
    The user ID is extracted from the Lambda Authorizer context.

    Response:
        {
            "userId": "user-uuid",
            "availableChangePlates": [2.5, 5, 10, 25, 35, 45],
            "bodyweight": 185.5,
            "createdDatetime": "2024-01-17T19:30:45.123",
            "lastModifiedDatetime": "2024-01-17T19:35:22.456"
        }

    Args:
        event: API Gateway event

    Returns:
        API Gateway response
    """
    try:
        # Get user ID from authorizer context
        request_context = event.get("requestContext", {})
        authorizer = request_context.get("authorizer", {})
        user_id = authorizer.get("userId")

        if not user_id:
            return create_response(
                status_code=401,
                body={
                    "error": "Unauthorized",
                    "message": "User ID not found in authorization context"
                }
            )

        # Get table name from environment
        table_name = os.environ.get("USER_PROPERTIES_TABLE_NAME")
        if not table_name:
            raise ValueError("USER_PROPERTIES_TABLE_NAME environment variable not set")

        table = dynamodb.Table(table_name)

        # Get user properties from DynamoDB
        response = table.get_item(Key={"userId": user_id})
        user_properties = response.get("Item")

        if not user_properties:
            return create_response(
                status_code=404,
                body={
                    "error": "Not found",
                    "message": "User properties not found"
                }
            )

        print(f"Retrieved properties for user: {user_id}")

        # Return user properties
        return create_response(
            status_code=200,
            body=user_properties
        )

    except Exception as e:
        print(f"Error in handle_get_properties: {str(e)}")
        print(traceback.format_exc())

        return create_response(
            status_code=500,
            body={
                "error": "Internal server error",
                "message": "Failed to retrieve user properties"
            }
        )


def _sync_apns_token(user_id: str, action: tuple) -> None:
    """Mirror a token registration (or a logout) into the `apns-tokens` table.

    Registration CLEARS `invalid`/`loggedOut` as well as setting the timestamps: a device
    re-registering is telling us the token is live again, which genuinely happens after a
    reinstall, and a token retired earlier should come back rather than stay muted forever.

    A clear marks EVERY token this user holds as logged out, because the request that clears
    `apnsDeviceToken` does not say which device it came from. That is safe precisely because
    registration un-sets the flag: the next sign-in on any device revives that pairing, and the
    others stay muted, which is what signing out is supposed to mean.

    `loggedOut` rather than `invalid` on purpose — the token is still perfectly good for
    whoever signs in on that device next; it is this pairing that ended.
    """
    table_name = os.environ.get("APNS_TOKENS_TABLE_NAME")
    if not table_name:
        raise ValueError("APNS_TOKENS_TABLE_NAME environment variable not set")
    table = dynamodb.Table(table_name)
    now = get_current_datetime_iso()

    kind, payload = action
    if kind == "register":
        token, environment = payload
        # Writes a COMPLETE row: every attribute the table ever carries is set, with False for
        # the flags and NULL for the not-yet-known timestamps. Nothing is left absent, so a
        # reader never has to decide whether a missing `loggedOut` means "no" or "unknown".
        # Mirrors `_write` in services/notifications/lambda/utils/tokens.py — the two services
        # cannot share code, so they must agree by convention; change both together.
        #
        # Registration RESETS the invalidation state rather than preserving it: a device
        # re-registering is telling us the token is live again, which is what happens after a
        # reinstall.
        table.update_item(
            Key={"userId": user_id, "apnsToken": token},
            UpdateExpression=(
                "SET lastRegisteredUtc = :now, apnsEnvironment = :env, "
                "lastModifiedDatetime = :now, "
                "createdDatetime = if_not_exists(createdDatetime, :now), "
                "invalid = :false, invalidatedAt = :null, invalidReason = :null, "
                "loggedOut = :false, "
                "lastDeliveredUtc = if_not_exists(lastDeliveredUtc, :null), "
                "backfilledFrom = if_not_exists(backfilledFrom, :null)"
            ),
            ExpressionAttributeValues={
                ":now": now, ":env": environment, ":false": False, ":null": None,
            },
        )
        return

    resp = table.query(
        KeyConditionExpression=Key("userId").eq(user_id),
        ProjectionExpression="apnsToken",
    )
    for row in resp.get("Items", []):
        table.update_item(
            Key={"userId": user_id, "apnsToken": row["apnsToken"]},
            UpdateExpression="SET loggedOut = :true, lastModifiedDatetime = :now",
            ExpressionAttributeValues={":true": True, ":now": now},
        )


def handle_update_properties(event: Dict[str, Any]) -> Dict[str, Any]:
    """
    Handle POST /user/properties requests.

    Updates user properties for the authenticated user.
    The user ID is extracted from the Lambda Authorizer context.
    Only provided fields are updated (partial update supported).

    Request body (all fields optional, at least one required):
        {
            "bodyweight": 185.5,
            "availableChangePlates": [2.5, 5, 10, 25, 35, 45]
        }

    Response:
        {
            "userId": "user-uuid",
            "bodyweight": 185.5,
            "availableChangePlates": [2.5, 5, 10, 25, 35, 45],
            "createdDatetime": "2024-01-17T19:30:45.123",
            "lastModifiedDatetime": "2024-01-17T19:35:22.456"
        }

    Args:
        event: API Gateway event

    Returns:
        API Gateway response
    """
    try:
        # Get user ID from authorizer context
        request_context = event.get("requestContext", {})
        authorizer = request_context.get("authorizer", {})
        user_id = authorizer.get("userId")

        if not user_id:
            return create_response(
                status_code=401,
                body={
                    "error": "Unauthorized",
                    "message": "User ID not found in authorization context"
                }
            )

        # Parse request body
        body = json.loads(event.get("body", "{}"))
        print(f"Parsed body keys: {list(body.keys())}")

        # Build update expression dynamically based on provided fields
        update_parts = []
        remove_parts = []
        expression_values = {}
        # ('register', (token, environment)) or ('clear', None); applied to the
        # apns-tokens table after the properties write succeeds.
        apns_token_action = None
        expression_names = {}  # For DynamoDB reserved keywords

        # Handle bodyweight (nullable - can be set or removed)
        if "bodyweight" in body:
            bodyweight = body.get("bodyweight")
            if bodyweight is None:
                # Remove bodyweight if explicitly set to null
                remove_parts.append("bodyweight")
            elif isinstance(bodyweight, (int, float)):
                update_parts.append("bodyweight = :bodyweight")
                # Convert to Decimal for DynamoDB
                expression_values[":bodyweight"] = Decimal(str(bodyweight))
            else:
                return create_response(
                    status_code=400,
                    body={
                        "error": "Invalid field type",
                        "message": "bodyweight must be a number or null"
                    }
                )

        # Handle availableChangePlates
        if "availableChangePlates" in body:
            available_change_plates = body.get("availableChangePlates")
            if not isinstance(available_change_plates, list):
                return create_response(
                    status_code=400,
                    body={
                        "error": "Invalid field type",
                        "message": "availableChangePlates must be a list"
                    }
                )
            # Validate all items are numbers
            for item in available_change_plates:
                if not isinstance(item, (int, float)):
                    return create_response(
                        status_code=400,
                        body={
                            "error": "Invalid field type",
                            "message": "availableChangePlates must contain only numbers"
                        }
                    )
            update_parts.append("availableChangePlates = :availableChangePlates")
            # Convert floats to Decimal for DynamoDB
            expression_values[":availableChangePlates"] = [
                Decimal(str(item)) for item in available_change_plates
            ]

        # Handle minReps
        if "minReps" in body:
            min_reps = body.get("minReps")
            if not isinstance(min_reps, int) or min_reps < 1:
                return create_response(
                    status_code=400,
                    body={
                        "error": "Invalid field type",
                        "message": "minReps must be a positive integer"
                    }
                )
            update_parts.append("minReps = :minReps")
            expression_values[":minReps"] = min_reps

        # Handle maxReps
        if "maxReps" in body:
            max_reps = body.get("maxReps")
            if not isinstance(max_reps, int) or max_reps < 1:
                return create_response(
                    status_code=400,
                    body={
                        "error": "Invalid field type",
                        "message": "maxReps must be a positive integer"
                    }
                )
            update_parts.append("maxReps = :maxReps")
            expression_values[":maxReps"] = max_reps

        # Handle activeSetPlanId (nullable string - can be set or removed)
        if "activeSetPlanId" in body:
            active_set_plan = body.get("activeSetPlanId")
            if active_set_plan is None:
                remove_parts.append("activeSetPlanId")
            elif isinstance(active_set_plan, str):
                update_parts.append("activeSetPlanId = :activeSetPlanId")
                expression_values[":activeSetPlanId"] = active_set_plan
            else:
                return create_response(
                    status_code=400,
                    body={
                        "error": "Invalid field type",
                        "message": "activeSetPlanId must be a string or null"
                    }
                )

        # Handle stepsGoal (nullable integer - can be set or removed)
        if "stepsGoal" in body:
            steps_goal = body.get("stepsGoal")
            if steps_goal is None:
                remove_parts.append("stepsGoal")
            elif isinstance(steps_goal, int) and steps_goal > 0:
                update_parts.append("stepsGoal = :stepsGoal")
                expression_values[":stepsGoal"] = steps_goal
            else:
                return create_response(
                    status_code=400,
                    body={
                        "error": "Invalid field type",
                        "message": "stepsGoal must be a positive integer or null"
                    }
                )

        # Handle proteinGoal (nullable integer - can be set or removed)
        if "proteinGoal" in body:
            protein_goal = body.get("proteinGoal")
            if protein_goal is None:
                remove_parts.append("proteinGoal")
            elif isinstance(protein_goal, int) and protein_goal > 0:
                update_parts.append("proteinGoal = :proteinGoal")
                expression_values[":proteinGoal"] = protein_goal
            else:
                return create_response(
                    status_code=400,
                    body={
                        "error": "Invalid field type",
                        "message": "proteinGoal must be a positive integer or null"
                    }
                )

        # Handle bodyweightTarget (nullable number - can be set or removed)
        if "bodyweightTarget" in body:
            bw_target = body.get("bodyweightTarget")
            if bw_target is None:
                remove_parts.append("bodyweightTarget")
            elif isinstance(bw_target, (int, float)) and bw_target > 0:
                update_parts.append("bodyweightTarget = :bodyweightTarget")
                expression_values[":bodyweightTarget"] = Decimal(str(bw_target))
            else:
                return create_response(
                    status_code=400,
                    body={
                        "error": "Invalid field type",
                        "message": "bodyweightTarget must be a positive number or null"
                    }
                )

        # Handle timezone (nullable string - can be set or removed)
        if "timezone" in body:
            tz_val = body.get("timezone")
            if tz_val is None:
                expression_names["#tz"] = "timezone"
                remove_parts.append("#tz")
            elif isinstance(tz_val, str):
                try:
                    ZoneInfo(tz_val)
                except (KeyError, ValueError):
                    return create_response(
                        status_code=400,
                        body={
                            "error": "Invalid field value",
                            "message": f"timezone must be a valid IANA timezone identifier, got '{tz_val}'"
                        }
                    )
                expression_names["#tz"] = "timezone"
                update_parts.append("#tz = :timezone")
                expression_values[":timezone"] = tz_val
            else:
                return create_response(
                    status_code=400,
                    body={
                        "error": "Invalid field type",
                        "message": "timezone must be a string or null"
                    }
                )

        # Handle utcOffsetSeconds (nullable number - can be set or removed)
        #
        # No ExpressionAttributeName alias needed: `utcOffsetSeconds` is a single
        # identifier and not a DynamoDB reserved word. (`timezone` and `language` both
        # were, which is why they use #tz / #lang above — one bad name fails the whole
        # UpdateItem, so check any new attribute before wiring it directly.)
        #
        # This is a CACHE of the device's current offset, not a source of truth: it does
        # not move when DST does, so `timezone` above stays authoritative for resolving
        # "what is this user's offset right now".
        if "utcOffsetSeconds" in body:
            offset_val = body.get("utcOffsetSeconds")
            if offset_val is None:
                remove_parts.append("utcOffsetSeconds")
            elif isinstance(offset_val, int) and not isinstance(offset_val, bool):
                # Real-world offsets span UTC-12:00 to UTC+14:00.
                if not (-43200 <= offset_val <= 50400):
                    return create_response(
                        status_code=400,
                        body={
                            "error": "Invalid field value",
                            "message": f"utcOffsetSeconds must be between -43200 and 50400, got {offset_val}"
                        }
                    )
                update_parts.append("utcOffsetSeconds = :utcOffsetSeconds")
                expression_values[":utcOffsetSeconds"] = offset_val
            else:
                return create_response(
                    status_code=400,
                    body={
                        "error": "Invalid field type",
                        "message": "utcOffsetSeconds must be an integer or null"
                    }
                )

        # Handle biologicalSex (nullable string - "male" or "female")
        if "biologicalSex" in body:
            bio_sex = body.get("biologicalSex")
            if bio_sex is None:
                remove_parts.append("biologicalSex")
            elif isinstance(bio_sex, str) and bio_sex in ("male", "female"):
                update_parts.append("biologicalSex = :biologicalSex")
                expression_values[":biologicalSex"] = bio_sex
            else:
                return create_response(
                    status_code=400,
                    body={
                        "error": "Invalid field value",
                        "message": "biologicalSex must be 'male', 'female', or null"
                    }
                )

        # Handle weightUnit (non-nullable string - "lbs" or "kg")
        if "weightUnit" in body:
            weight_unit = body.get("weightUnit")
            if isinstance(weight_unit, str) and weight_unit in ("lbs", "kg"):
                update_parts.append("weightUnit = :weightUnit")
                expression_values[":weightUnit"] = weight_unit
            else:
                return create_response(
                    status_code=400,
                    body={
                        "error": "Invalid field value",
                        "message": "weightUnit must be 'lbs' or 'kg'"
                    }
                )

        # Handle hasMetStrengthTierConditions (boolean)
        if 'hasMetStrengthTierConditions' in body:
            val = body['hasMetStrengthTierConditions']
            if isinstance(val, bool):
                update_parts.append('hasMetStrengthTierConditions = :hmstc')
                expression_values[':hmstc'] = val
            else:
                return create_response(
                    status_code=400,
                    body={
                        "error": "Invalid field type",
                        "message": "hasMetStrengthTierConditions must be a boolean"
                    }
                )

        # Handle apnsDeviceToken (nullable string - can be set or removed)
        #
        # PHASE-OUT, DELIBERATE. The dedicated `apns-tokens` table is now the real home for
        # device tokens — it carries validity, environment, last-delivered and logged-out
        # state, none of which fit as loose user-properties fields. This write is kept only so
        # that the notifications service's transitional fallback (tokens table first,
        # user-properties second) keeps working for users who have not re-registered since the
        # table shipped.
        #
        # TO FINISH THE MIGRATION, in this order:
        #   1. one-time backfill: copy any `apnsDeviceToken` present here but absent from
        #      `apns-tokens` (sends already backfill lazily, so this only catches users who
        #      never received one)
        #   2. delete this block and the `apnsDeviceToken` field from the client request
        #   3. delete the fallback in `services/notifications/lambda/utils/tokens.py`
        #      (`usable_tokens`, the `_fallback` branch)
        # Until then BOTH writes must happen, or a token registered after step 2 is invisible
        # to the sender.
        if "apnsDeviceToken" in body:
            apns_token = body.get("apnsDeviceToken")
            if apns_token is None:
                remove_parts.append("apnsDeviceToken")
                apns_token_action = ("clear", None)
            elif isinstance(apns_token, str) and len(apns_token) <= 200:
                update_parts.append("apnsDeviceToken = :apnsDeviceToken")
                expression_values[":apnsDeviceToken"] = apns_token
                # Environment is NOT stored on user-properties — it belongs to the token, and
                # a user can hold a sandbox token from Xcode and a production one from
                # TestFlight at the same time. Absent means production, which is what every
                # TestFlight and App Store build produces.
                env_value = body.get("apnsEnvironment")
                if env_value not in ("sandbox", "production"):
                    env_value = "production"
                apns_token_action = ("register", (apns_token, env_value))
            else:
                return create_response(
                    status_code=400,
                    body={
                        "error": "Invalid field type",
                        "message": "apnsDeviceToken must be a string (max 200 chars) or null"
                    }
                )

        # Handle locale (nullable string - e.g. "en_US"; push-only client metadata)
        if "locale" in body:
            locale_val = body.get("locale")
            if locale_val is None:
                remove_parts.append("locale")
            elif isinstance(locale_val, str) and len(locale_val) <= 40:
                update_parts.append("locale = :locale")
                expression_values[":locale"] = locale_val
            else:
                return create_response(
                    status_code=400,
                    body={
                        "error": "Invalid field type",
                        "message": "locale must be a string (max 40 chars) or null"
                    }
                )

        # Handle language (nullable string - e.g. "en"; push-only client metadata)
        # "language" is a DynamoDB reserved keyword, so it must go through an
        # ExpressionAttributeNames placeholder (same as timezone above).
        if "language" in body:
            language_val = body.get("language")
            if language_val is None:
                expression_names["#language"] = "language"
                remove_parts.append("#language")
            elif isinstance(language_val, str) and len(language_val) <= 16:
                expression_names["#language"] = "language"
                update_parts.append("#language = :language")
                expression_values[":language"] = language_val
            else:
                return create_response(
                    status_code=400,
                    body={
                        "error": "Invalid field type",
                        "message": "language must be a string (max 16 chars) or null"
                    }
                )

        # Handle latestAppVersion (nullable string, e.g. "1.4.2"; push-only client metadata)
        if "latestAppVersion" in body:
            version_val = body.get("latestAppVersion")
            if version_val is None:
                remove_parts.append("latestAppVersion")
            elif isinstance(version_val, str) and len(version_val) <= 32:
                update_parts.append("latestAppVersion = :latestAppVersion")
                expression_values[":latestAppVersion"] = version_val
            else:
                return create_response(
                    status_code=400,
                    body={
                        "error": "Invalid field type",
                        "message": "latestAppVersion must be a string (max 32 chars) or null"
                    }
                )

        # There is deliberately no firstAppVersion branch here, and adding one would be a bug.
        # That field is written exactly once, by the auth handler, in the same put_item that
        # creates this row. Leaving it off this allowlist is the entire mechanism that makes it
        # immutable: an unrecognised key is silently ignored, so no client — current, old, or
        # malicious — can revise the version a user came through the door on.

        # Handle hasCompletedOnboarding (boolean; push-only client metadata)
        if "hasCompletedOnboarding" in body:
            val = body["hasCompletedOnboarding"]
            if isinstance(val, bool):
                update_parts.append("hasCompletedOnboarding = :hasCompletedOnboarding")
                expression_values[":hasCompletedOnboarding"] = val
            else:
                return create_response(
                    status_code=400,
                    body={
                        "error": "Invalid field type",
                        "message": "hasCompletedOnboarding must be a boolean"
                    }
                )

        # Handle firstLiftTabSeenAt (UTC timestamp string; push-only client metadata).
        # When a NEW user first reached the Lift tab, i.e. got past the post-onboarding paywall
        # (1.2.2+). WRITE-ONCE via if_not_exists: a retry, a reinstall or a second device keeps the
        # first arrival. Null is rejected rather than treated as a removal — no client has a reason
        # to un-arrive, and a removable field would not be write-once.
        if "firstLiftTabSeenAt" in body:
            seen_val = body["firstLiftTabSeenAt"]
            if isinstance(seen_val, str) and 0 < len(seen_val) <= 40:
                update_parts.append(
                    "firstLiftTabSeenAt = if_not_exists(firstLiftTabSeenAt, :firstLiftTabSeenAt)"
                )
                expression_values[":firstLiftTabSeenAt"] = seen_val
            else:
                return create_response(
                    status_code=400,
                    body={
                        "error": "Invalid field type",
                        "message": "firstLiftTabSeenAt must be a non-empty string (max 40 chars)"
                    }
                )

        # Require at least one field to update
        if not update_parts and not remove_parts:
            return create_response(
                status_code=400,
                body={
                    "error": "Missing fields",
                    "message": "At least one field must be provided to update"
                }
            )

        # Get table name from environment
        table_name = os.environ.get("USER_PROPERTIES_TABLE_NAME")
        if not table_name:
            raise ValueError("USER_PROPERTIES_TABLE_NAME environment variable not set")

        table = dynamodb.Table(table_name)

        # Get current datetime for lastModifiedDatetime
        current_datetime = get_current_datetime_iso()

        # Add lastModifiedDatetime to update
        update_parts.append("lastModifiedDatetime = :datetime")
        expression_values[":datetime"] = current_datetime

        # Build final update expression
        update_expression = "SET " + ", ".join(update_parts)
        if remove_parts:
            update_expression += " REMOVE " + ", ".join(remove_parts)

        # Update user properties in DynamoDB
        update_kwargs = {
            "Key": {"userId": user_id},
            "UpdateExpression": update_expression,
            "ExpressionAttributeValues": expression_values,
            "ReturnValues": "ALL_NEW",
        }
        if expression_names:
            update_kwargs["ExpressionAttributeNames"] = expression_names
        response = table.update_item(**update_kwargs)

        updated_properties = response.get("Attributes")

        # Mirror into `apns-tokens`. Deliberately after the properties write and deliberately
        # non-fatal: this is the secondary store during the migration, and a failure here must
        # not turn a successful properties update into a 500 the client will retry forever.
        if apns_token_action is not None:
            try:
                _sync_apns_token(user_id, apns_token_action)
            except Exception as e:  # noqa: BLE001
                print(f"apns-tokens mirror failed for user {user_id}: {e}")

        print(f"Updated properties for user: {user_id}, update_expression: {update_expression}, values: {expression_values}")

        # Return updated user properties
        return create_response(
            status_code=200,
            body=updated_properties
        )

    except json.JSONDecodeError:
        return create_response(
            status_code=400,
            body={
                "error": "Invalid JSON",
                "message": "Request body must be valid JSON"
            }
        )
    except Exception as e:
        print(f"Error in handle_update_properties: {str(e)}")
        print(traceback.format_exc())

        return create_response(
            status_code=500,
            body={
                "error": "Internal server error",
                "message": "Failed to update user properties"
            }
        )


def handle_delete_account_request(event: Dict[str, Any]) -> Dict[str, Any]:
    """
    Handle POST /user/delete-account requests.

    Records an account deletion request for the authenticated user.
    No actual data deletion is performed — requests are stored for manual processing.
    """
    try:
        request_context = event.get("requestContext", {})
        authorizer = request_context.get("authorizer", {})
        user_id = authorizer.get("userId")

        if not user_id:
            return create_response(
                status_code=401,
                body={
                    "error": "Unauthorized",
                    "message": "User ID not found in authorization context"
                }
            )

        table_name = os.environ.get("DELETION_REQUESTS_TABLE_NAME")
        if not table_name:
            raise ValueError("DELETION_REQUESTS_TABLE_NAME environment variable not set")

        table = dynamodb.Table(table_name)

        table.put_item(Item={
            "userId": user_id,
            "requestedDatetime": get_current_datetime_iso(),
            "status": "pending",
        })

        print(f"Account deletion request recorded for user: {user_id}")

        return create_response(
            status_code=200,
            body={"message": "Account deletion request received"}
        )

    except Exception as e:
        print(f"Error in handle_delete_account_request: {str(e)}")
        print(traceback.format_exc())

        return create_response(
            status_code=500,
            body={
                "error": "Internal server error",
                "message": "Failed to process account deletion request"
            }
        )


# Apple's AdServices payload, and the only keys we keep. Copied field by field rather than
# stored as a blob, so a change at Apple's end cannot quietly reshape our rows — a new key
# is ignored until someone decides it belongs here.
#
# All are optional: Apple omits campaign fields entirely for an organic install, and this
# endpoint accepts that rather than 400-ing on it.
AD_ATTRIBUTION_STRING_FIELDS = ["conversionType", "clickDate", "countryOrRegion"]
AD_ATTRIBUTION_NUMBER_FIELDS = ["orgId", "campaignId", "adGroupId", "keywordId", "adId"]


def handle_ad_attribution(event: Dict[str, Any]) -> Dict[str, Any]:
    """Handle POST /user/ad-attribution requests.

    Records which Apple Ads campaign produced this install, against the user who signed up
    from it. The client posts this at most once per install and never reads it back.

    Deliberately forgiving: a malformed or partial payload is recorded as far as it can be
    rather than rejected. The alternative is losing an attribution permanently because one
    field arrived in an unexpected shape, and the client has no retry path once it has
    marked itself resolved.
    """
    try:
        request_context = event.get("requestContext", {})
        authorizer = request_context.get("authorizer", {})
        user_id = authorizer.get("userId")

        if not user_id:
            return create_response(
                status_code=401,
                body={
                    "error": "Unauthorized",
                    "message": "User ID not found in authorization context"
                }
            )

        body = json.loads(event.get("body", "{}"))

        item = {
            "userId": user_id,
            "createdDatetime": get_current_datetime_iso(),
            # Whether Apple said this install came from an ad. Present even in production,
            # where only attributed installs are sent, so a row is self-describing.
            "attribution": bool(body.get("attribution", False)),
        }

        for field in AD_ATTRIBUTION_STRING_FIELDS:
            value = body.get(field)
            if isinstance(value, str) and value.strip():
                item[field] = value.strip()[:200]

        for field in AD_ATTRIBUTION_NUMBER_FIELDS:
            value = body.get(field)
            # Apple sends these as numbers, but they are identifiers rather than
            # quantities — stored as strings so nothing downstream does arithmetic on a
            # campaign id or loses precision on a large one.
            if isinstance(value, (int, float)) and not isinstance(value, bool):
                item[field] = str(int(value))
            elif isinstance(value, str) and value.strip():
                item[field] = value.strip()[:64]

        table_name = os.environ.get("AD_ATTRIBUTIONS_TABLE_NAME")
        if not table_name:
            raise ValueError("AD_ATTRIBUTIONS_TABLE_NAME environment variable not set")

        table = dynamodb.Table(table_name)
        try:
            table.put_item(
                Item=item,
                # Same idiom as entitlements.py:424. The sort key is a timestamp so a
                # collision is near-impossible, but a duplicate costs nothing to prevent
                # and a retried request should not create a second row.
                ConditionExpression="attribute_not_exists(userId) AND attribute_not_exists(createdDatetime)"
            )
        except dynamodb.meta.client.exceptions.ConditionalCheckFailedException:
            print(f"Ad attribution already recorded for user {user_id} at {item['createdDatetime']}")

        print(f"Recorded ad attribution for user {user_id} (attribution={item['attribution']})")
        return create_response(
            status_code=200,
            body={"message": "Attribution recorded"}
        )

    except json.JSONDecodeError:
        return create_response(
            status_code=400,
            body={
                "error": "Invalid JSON",
                "message": "Request body is not valid JSON"
            }
        )
    except Exception as e:
        print(f"Error recording ad attribution: {str(e)}")
        print(traceback.format_exc())
        return create_response(
            status_code=500,
            body={
                "error": "Internal server error",
                "message": "Failed to record attribution"
            }
        )


def handle_submit_feedback(event: Dict[str, Any]) -> Dict[str, Any]:
    """Handle POST /user/feedback requests."""
    try:
        request_context = event.get("requestContext", {})
        authorizer = request_context.get("authorizer", {})
        user_id = authorizer.get("userId")

        if not user_id:
            return create_response(
                status_code=401,
                body={
                    "error": "Unauthorized",
                    "message": "User ID not found in authorization context"
                }
            )

        body = json.loads(event.get("body", "{}"))
        message = body.get("message")

        if not isinstance(message, str) or len(message.strip()) == 0:
            return create_response(
                status_code=400,
                body={
                    "error": "Invalid field",
                    "message": "message is required and must be a non-empty string"
                }
            )

        if len(message) > 2000:
            return create_response(
                status_code=400,
                body={
                    "error": "Invalid field",
                    "message": "message must be 2000 characters or fewer"
                }
            )

        table_name = os.environ.get("FEEDBACK_TABLE_NAME")
        if not table_name:
            raise ValueError("FEEDBACK_TABLE_NAME environment variable not set")

        table = dynamodb.Table(table_name)

        table.put_item(Item={
            "userId": user_id,
            "createdDatetime": get_current_datetime_iso(),
            "message": message.strip(),
        })

        print(f"Feedback submitted by user: {user_id}")

        return create_response(
            status_code=200,
            body={"message": "Feedback received"}
        )

    except json.JSONDecodeError:
        return create_response(
            status_code=400,
            body={
                "error": "Invalid JSON",
                "message": "Request body must be valid JSON"
            }
        )
    except Exception as e:
        print(f"Error in handle_submit_feedback: {str(e)}")
        print(traceback.format_exc())

        return create_response(
            status_code=500,
            body={
                "error": "Internal server error",
                "message": "Failed to submit feedback"
            }
        )
