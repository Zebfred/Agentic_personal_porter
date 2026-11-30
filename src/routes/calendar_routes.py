"""
Calendar routes.

Handles Google Calendar event fetching for both direct API access
and internal consumption by the journal reflection pipeline.
"""

import logging
import re
from datetime import datetime, time
from flask import Blueprint, request, jsonify
from pydantic import ValidationError

from src.routes.auth_middleware import require_api_key
from src.integrations.google_calendar import get_calendar_service
from src.schemas.api_models import CalendarRequestSchema
from src.services.tenant_context import contains_null_bytes, resolve_request_tenant

calendar_bp = Blueprint("calendar", __name__)
logger = logging.getLogger("APP_ROUTER")
_STRICT_ISO_DATE_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$", re.ASCII)

# Lazy-initialized calendar service singleton
_calendar_service = None


def get_calendar_service_instance():
    """Get or create Google Calendar service instance."""
    global _calendar_service
    if _calendar_service is None:
        _calendar_service = get_calendar_service()
    return _calendar_service


def fetch_calendar_events_for_date(target_date_str: str, email: str | None = None):
    """
    Helper function to fetch calendar events for a date.
    Uses user-specific credentials if an email with a refresh token is provided.

    Args:
        target_date_str: Date in YYYY-MM-DD format
        email: User's email to fetch specific calendar. Defaults to None (system).

    Returns:
        List of event dictionaries or empty list if error
    """
    try:
        from src.database.mongo_storage import SovereignMongoStorage
        from src.integrations.google_calendar_authentication_helper import (
            get_calendar_credentials_for_user,
            get_calendar_credentials,
        )
        from googleapiclient.discovery import build

        if email and email != "system_script@localhost":
            mongo = SovereignMongoStorage()
            user_doc = mongo.users_col.find_one({"email": email})
            if not user_doc or "google_refresh_token" not in user_doc:
                logger.warning(
                    f"No refresh token available for user {email}. Cannot fetch personalized events."
                )
                return []

            creds = get_calendar_credentials_for_user(user_doc["google_refresh_token"])
        else:
            # Fall back to global credentials for system state
            creds = get_calendar_credentials()

        service = build("calendar", "v3", credentials=creds, cache_discovery=False)

        target_date = datetime.strptime(target_date_str, "%Y-%m-%d").date()

        time_min = datetime.combine(target_date, time.min).isoformat() + "Z"
        time_max = datetime.combine(target_date, time.max).isoformat() + "Z"

        events_result = (
            service.events()
            .list(
                calendarId="primary",
                timeMin=time_min,
                timeMax=time_max,
                singleEvents=True,
                orderBy="startTime",
            )
            .execute()
        )

        events = events_result.get("items", [])
        return events
    except Exception as e:
        logger.error(f"Error fetching calendar events internally: {e}")
        return []


@calendar_bp.route("/get_calendar_events", methods=["GET"])
@require_api_key
def get_calendar_events():
    """
    Fetches calendar events for a specific date.

    Query parameters:
        date: Date in YYYY-MM-DD format (defaults to today if not provided)

    Returns:
        JSON with events array, each event containing:
        - title: Event title/summary
        - start: Start time (ISO format)
        - end: End time (ISO format)
        - description: Event description (if available)
    """
    try:
        try:
            req = CalendarRequestSchema(date=request.args.get("date"))
        except ValidationError as e:
            return jsonify({"error": "Invalid query parameters"}), 400

        date_str = req.date
        if not date_str:
            date_str = datetime.now().strftime("%Y-%m-%d")

        # Validate date format strictly (ASCII YYYY-MM-DD, no null bytes)
        try:
            if (
                not isinstance(date_str, str)
                or contains_null_bytes(date_str)
                or not _STRICT_ISO_DATE_RE.match(date_str)
            ):
                raise ValueError("Strict ISO date validation failed")
            datetime.strptime(date_str, "%Y-%m-%d")
        except ValueError:
            return jsonify({"error": "Invalid date format. Use strict YYYY-MM-DD."}), 400

        tenant = resolve_request_tenant(request)
        if not tenant:
            return jsonify({"error": "User email context not found"}), 400

        logger.info(
            "Fetching calendar events for date=%s tenant=%s",
            date_str,
            tenant.username,
        )

        # Fetch events using helper function
        try:
            events = fetch_calendar_events_for_date(date_str, tenant.user_email)
        except FileNotFoundError as e:
            logger.error("Google Calendar credentials not found: %s", e, exc_info=True)
            return jsonify({"error": "Google Calendar credentials not found"}), 500
        except Exception as e:
            logger.error("Failed to fetch calendar events: %s", e, exc_info=True)
            return jsonify({"error": "Failed to fetch calendar events"}), 500

        # Format events for front-end
        formatted_events = []
        for event in events:
            start_obj = event.get("start") or {}
            end_obj = event.get("end") or {}
            start = start_obj.get("dateTime", start_obj.get("date"))
            end = end_obj.get("dateTime", end_obj.get("date"))

            formatted_events.append(
                {
                    "title": event.get("summary", "No Title"),
                    "start": start,
                    "end": end,
                    "description": event.get("description", ""),
                    "location": event.get("location", ""),
                    "id": event.get("id", ""),
                }
            )

        logger.info(f"Found {len(formatted_events)} events for {date_str}")

        return jsonify(
            {
                "date": date_str,
                "username": tenant.username,
                "events": formatted_events,
                "count": len(formatted_events),
            }
        )

    except Exception as e:
        logger.error(f"Error fetching calendar events: {e}", exc_info=True)
        return jsonify({"error": "An internal server error occurred"}), 500


@calendar_bp.route("/api/calendar/unverified_audits", methods=["GET"])
@require_api_key
def get_unverified_audits():
    """
    Fetches the unverified records queue for the Verification Dashboard.
    """
    try:
        tenant = resolve_request_tenant(request)
        if not tenant:
            return jsonify({"error": "User email context not found"}), 400

        from src.agents.audit_inspector import AuditInspector

        inspector = AuditInspector()
        records = inspector.batch_unverified_records(
            user_email=tenant.user_email, username=tenant.username
        )
        return jsonify({"status": "success", "username": tenant.username, "records": records})
    except Exception as e:
        logger.error(f"Error fetching unverified audits: {e}", exc_info=True)
        return jsonify({"error": "An internal server error occurred"}), 500


@calendar_bp.route("/api/calendar/verified_history", methods=["GET"])
@require_api_key
def get_verified_history():
    """
    Fetches the deeply confirmed historical audits for the Verification Dashboard.
    """
    try:
        tenant = resolve_request_tenant(request)
        if not tenant:
            return jsonify({"error": "User email context not found"}), 400

        from src.agents.audit_inspector import AuditInspector

        inspector = AuditInspector()
        records = inspector.get_recently_verified_records(
            user_email=tenant.user_email, limit=10, username=tenant.username
        )
        return jsonify({"status": "success", "username": tenant.username, "records": records})
    except Exception as e:
        logger.error(f"Error fetching verified history: {e}", exc_info=True)
        return jsonify({"error": "An internal server error occurred"}), 500


@calendar_bp.route("/api/calendar/approve_audits", methods=["POST"])
@require_api_key
def approve_audits():
    """
    Batch approves a list of record gcal_ids.
    """
    try:
        tenant = resolve_request_tenant(request)
        if not tenant:
            return jsonify({"error": "User email context not found"}), 400

        data = request.get_json(silent=True)
        if not isinstance(data, dict) or contains_null_bytes(data):
            return jsonify({"status": "error", "message": "Invalid JSON payload."}), 400
        gcal_ids = data.get("gcal_ids", [])
        if (
            not isinstance(gcal_ids, list)
            or not gcal_ids
            or not all(isinstance(gid, str) and gid.strip() for gid in gcal_ids)
        ):
            return jsonify({"status": "error", "message": "No valid gcal_ids provided."}), 400

        from src.agents.audit_inspector import AuditInspector

        inspector = AuditInspector()
        modified = inspector.approve_batch(
            gcal_ids, user_email=tenant.user_email, username=tenant.username
        )
        return jsonify(
            {"status": "success", "username": tenant.username, "modified_count": modified}
        )
    except Exception as e:
        logger.error(f"Error approving audits: {e}", exc_info=True)
        return jsonify({"error": "An internal server error occurred"}), 500


@calendar_bp.route("/api/calendar/adventure_log", methods=["GET"])
@require_api_key
def get_adventure_log():
    """
    Returns a rolling summary of Intentions vs Actual Activities, Matched Intentions,
    and week-over-week Detrimental Detour improvement.
    """
    try:
        from src.database.mongo_storage import SovereignMongoStorage

        mongo = SovereignMongoStorage()

        user_email = getattr(request, "user_email", None)
        if not user_email:
            return jsonify({"error": "User email context not found"}), 400

        metrics = mongo.calculate_hub_metrics(user_email)
        return jsonify({"status": "success", "data": metrics.model_dump(mode="json")})
    except Exception as e:
        logger.error(f"Error getting adventure log delta: {e}")
        return jsonify({"error": "An internal server error occurred"}), 500


@calendar_bp.route("/api/calendar/classification_queue", methods=["GET", "POST", "OPTIONS"])
@require_api_key
def handle_classification_queue():
    """
    GET: Fetch pending unclassified calendar events from `events_to_be_classified`.
    POST: Stage a batch of unclassified calendar events idempotently via `bulk_write`.
    """
    if request.method == "OPTIONS":
        return "", 204

    user_email = getattr(request, "user_email", None)
    if not user_email:
        return jsonify({"error": "User email context not found"}), 400

    try:
        from src.database.mongo_storage import SovereignMongoStorage
        from src.schemas.hub_models import ClassificationQueueRequestSchema

        mongo = SovereignMongoStorage()
        if request.method == "GET":
            status_filter = request.args.get("status", "pending_classification")
            try:
                limit = max(1, min(100, int(request.args.get("limit", 50))))
            except ValueError:
                return jsonify({"error": "limit must be an integer between 1 and 100"}), 400
            records = mongo.get_events_to_be_classified(
                user_email=user_email, status=status_filter, limit=limit
            )
            return (
                jsonify(
                    {
                        "status": "success",
                        "count": len(records),
                        "records": [
                            r.model_dump(mode="json") if hasattr(r, "model_dump") else r
                            for r in records
                        ],
                    }
                ),
                200,
            )

        raw_body = request.get_json(silent=True) or {}
        try:
            validated = ClassificationQueueRequestSchema.model_validate(raw_body)
        except ValidationError as exc:
            return (
                jsonify({"error": "Invalid classification queue payload", "details": exc.errors()}),
                400,
            )

        counts = mongo.stage_events_for_classification(
            user_email=user_email,
            events=validated.events,
            source=validated.source,
        )
        return (
            jsonify(
                {
                    "status": "success",
                    "staged_count": counts["upserted_count"] + counts["modified_count"],
                    "upserted_count": counts["upserted_count"],
                    "modified_count": counts["modified_count"],
                }
            ),
            200,
        )
    except Exception as e:
        logger.error(f"Error handling classification queue for {user_email}: {e}", exc_info=True)
        return jsonify({"error": "An internal server error occurred"}), 500


@calendar_bp.route("/api/calendar/user_sync", methods=["POST", "OPTIONS"])
@require_api_key
def user_sync_calendar():
    """
    Triggers the Google Calendar sync pipeline to Neo4j specifically for the calling user.
    """
    if request.method == "OPTIONS":
        return "", 204
    try:
        from src.orchestrators.sync_calendar_to_graph import run_sync_pipeline

        user_email = getattr(request, "user_email", None)
        if not user_email:
            return jsonify({"error": "User email context not found"}), 400

        run_sync_pipeline(target_user_email=user_email)
        return jsonify({"message": f"Calendar sync completed successfully for {user_email}."})
    except Exception as e:
        logger.error(f"Error syncing user calendar: {e}", exc_info=True)
        return jsonify({"error": "An internal server error occurred"}), 500


def _build_calendar_service_for_tenant(user_email: str, user_role: str):
    """Build a Google Calendar API service strictly scoped to the authenticated tenant."""
    if user_email == "system_script@localhost" and user_role == "admin":
        return get_calendar_service_instance()

    from googleapiclient.discovery import build
    from src.database.mongo_storage import SovereignMongoStorage
    from src.integrations.google_calendar_authentication_helper import (
        get_calendar_credentials_for_user,
    )

    mongo = SovereignMongoStorage()
    user_doc = mongo.users_col.find_one({"email": user_email})
    if not user_doc or not user_doc.get("google_refresh_token"):
        return None
    creds = get_calendar_credentials_for_user(user_doc["google_refresh_token"])
    return build("calendar", "v3", credentials=creds, cache_discovery=False)


@calendar_bp.route("/api/calendar/push_to_gcal", methods=["POST", "OPTIONS"])
@require_api_key
def push_to_gcal():
    """
    Bi-Directional Sync: Executes explicit overwrites (Update/Delete) natively on Google Cloud.
    """
    if request.method == "OPTIONS":
        return "", 204
    try:
        tenant = resolve_request_tenant(request)
        if not tenant:
            return jsonify({"error": "User email context not found"}), 400

        data = request.get_json(silent=True)
        if (
            not isinstance(data, dict)
            or contains_null_bytes(data)
            or "action" not in data
            or "gcal_id" not in data
            or not isinstance(data.get("gcal_id"), str)
            or not data["gcal_id"].strip()
        ):
            return jsonify({"error": "Missing or invalid required fields (action, gcal_id)"}), 400

        action = data["action"]
        gcal_id = data["gcal_id"].strip()

        service = _build_calendar_service_for_tenant(tenant.user_email, tenant.user_role)
        if service is None:
            return (
                jsonify({"error": "Google Calendar credentials not configured for this account"}),
                403,
            )

        from src.database.mongo_storage import SovereignMongoStorage

        mongo = SovereignMongoStorage()
        tenant_filter = {
            "gcal_id": gcal_id,
            "$or": [
                {"user_email": tenant.user_email},
                {"user_id": {"$in": [tenant.user_email, tenant.username]}},
            ],
        }

        if action == "delete":
            try:
                service.events().delete(calendarId="primary", eventId=gcal_id).execute()
                logger.info("Successfully deleted GCal event %s for %s", gcal_id, tenant.username)
            except Exception as e:
                # If it's already deleted on google or not found, just pass
                logger.warning("GCal deletion skipped/failed for %s: %s", gcal_id, e)

            mongo.raw_col.delete_one(tenant_filter)
            mongo.formatted_col.delete_one(tenant_filter)

            return jsonify(
                {"status": "success", "message": "Event annihilated from Google Cloud and Mongo."}
            )

        elif action == "update":
            new_title = data.get("summary")
            if new_title is not None and not isinstance(new_title, str):
                return jsonify({"error": "summary must be a string"}), 400
            try:
                event = service.events().get(calendarId="primary", eventId=gcal_id).execute()
                if new_title:
                    event["summary"] = new_title
                service.events().update(calendarId="primary", eventId=gcal_id, body=event).execute()

                if new_title:
                    mongo.raw_col.update_one(tenant_filter, {"$set": {"summary": new_title}})
                    mongo.formatted_col.update_one(tenant_filter, {"$set": {"summary": new_title}})

                return jsonify(
                    {"status": "success", "message": "Event updated successfully on Google Cloud."}
                )
            except Exception as e:
                logger.error("Failed to update GCal event %s: %s", gcal_id, e, exc_info=True)
                return jsonify({"error": "Failed to update Google Calendar event"}), 500

        else:
            return jsonify({"error": f"Unsupported action: {action}"}), 400

    except Exception as e:
        logger.error(f"Error in push_to_gcal: {e}", exc_info=True)
        return jsonify({"error": "An internal server error occurred"}), 500
