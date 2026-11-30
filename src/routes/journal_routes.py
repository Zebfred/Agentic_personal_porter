"""
Journal and daily log routes.

Handles saving time-chunk logs, retrieving historical monthly data,
and triggering the daily AI reflection via LangGraph.
"""

import logging
import re
from datetime import datetime, timedelta, timezone
from flask import Blueprint, request, jsonify
from pydantic import ValidationError

from src.routes.auth_middleware import require_api_key
from src.database.neo4j_client import log_to_neo4j
from src.database.mongo_storage import SovereignMongoStorage
from src.schemas.api_models import JournalLogBase, DailyReflectionRequestSchema
from src.agents.porter_manager import run_porter_reflection
from src.routes.calendar_routes import fetch_calendar_events_for_date
from src.database.mongo_client.connection import MongoConnectionManager
from src.config import MongoConfig
from src.database.mongo_client.uuid_manager import UUIDGenerator
from src.utils.correlation import generate_correlation_id, generate_freeform_correlation_id
from src.events.publisher import publish_journal_event
from src.database.neo4j_client.connection import get_driver
from src.services.tenant_context import (
    TenantContext,
    contains_null_bytes,
    resolve_request_tenant,
)

journal_bp = Blueprint("journal", __name__)
logger = logging.getLogger("APP_ROUTER")
_STRICT_MONTH_RE = re.compile(r"^\d{4}-\d{2}$", re.ASCII)
_STRICT_YEAR_RE = re.compile(r"^\d{4}$", re.ASCII)
_STRICT_DATE_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$", re.ASCII)


def _resolve_journal_tenant(mongo_storage: SovereignMongoStorage) -> TenantContext | None:
    """Resolve authenticated tenant context using the active storage handle."""
    return resolve_request_tenant(request, mongo_storage=mongo_storage)


def _handle_request_data():
    """Helper to handle OPTIONS, validate JSON dict payload, and reject null bytes."""
    if request.method == "OPTIONS":
        return None, ("", 204)
    data = request.get_json(silent=True)
    if not isinstance(data, dict) or not data:
        return None, (jsonify({"error": "No JSON data received"}), 400)
    if contains_null_bytes(data):
        return None, (jsonify({"error": "Invalid control characters in payload"}), 400)
    return data, None


@journal_bp.route("/api/save_log", methods=["POST", "OPTIONS"])
@require_api_key
def save_log():
    """
    Saves a log entry to MongoDB and Neo4j without triggering AI reflection.
    """
    data, error_resp = _handle_request_data()
    if error_resp:
        return error_resp

    try:

        try:
            validated_data = JournalLogBase(**data)
            log_data_dict = (
                validated_data.model_dump()
                if hasattr(validated_data, "model_dump")
                else validated_data.dict()
            )
        except ValidationError as e:
            logger.error(f"Validation Error in save_log: {e}")
            return jsonify({"error": "Invalid data format"}), 400

        # If flat format doesn't have sync_status, initialize it
        if "sync_status" not in log_data_dict:
            log_data_dict["sync_status"] = {
                "neo4j": False,
                "mongo_actuals": False,
                "unified": False,
            }
        if "saga_status" not in log_data_dict:
            log_data_dict["saga_status"] = {
                "status": "RECEIVED",
                "timestamp": datetime.now(timezone.utc).isoformat(),
                "details": f"Journal entry received for day {log_data_dict.get('day')} chunk {log_data_dict.get('timeChunk')}",
            }

        # 1. Save pristine Frontend log to MongoDB Landing Zone
        mongo_storage = SovereignMongoStorage()
        tenant = _resolve_journal_tenant(mongo_storage)
        if not tenant:
            return jsonify({"error": "User email context not found"}), 400
        username = tenant.username

        day_str = str(log_data_dict.get("day", "unknown_date"))
        time_chunk = str(log_data_dict.get("timeChunk", "unknown_time"))

        # Generate deterministic correlation ID for cross-system lineage
        correlation_id = generate_correlation_id(
            user_id=username, day_str=day_str, time_chunk=time_chunk, entry_type="log"
        )
        logger.info(f"[LINEAGE] Generated correlation_id: {correlation_id}")

        # 1. Save pristine Frontend log to MongoDB Landing Zone (with lineage)
        mongo_doc_id = mongo_storage.save_journal_entry(
            log_data_dict, user_id=username, correlation_id=correlation_id
        )

        # 2. Save the complete log as a distinct node to Neo4j Identity Graph
        db_confirmation = "Failed"
        try:
            db_confirmation = log_to_neo4j(log_data_dict, username, correlation_id=correlation_id)
            mongo_storage.update_journal_sync_status(
                mongo_doc_id,
                day_str,
                time_chunk,
                {
                    "neo4j": True,
                    "saga_status.status": "GRAPH_INJECTED",
                    "saga_status.timestamp": datetime.now(timezone.utc).isoformat(),
                    "saga_status.details": f"Injected to Neo4j successfully: {db_confirmation}",
                },
                user_id=username,
            )
        except Exception as e_neo:
            logger.warning(f"Failed to write to Neo4j: {e_neo}")
            mongo_storage.update_journal_sync_status(
                mongo_doc_id,
                day_str,
                time_chunk,
                {
                    "neo4j": False,
                    "neo4j_error": str(e_neo),
                    "saga_status.status": "FAILED",
                    "saga_status.details": f"Neo4j Injection Failed: {e_neo}",
                },
                user_id=username,
            )

        # 3. Mach 3 Rework: Write strictly to event_actuals and unified_events as ground truth
        try:
            db = MongoConnectionManager.get_db()
            actual_col = db[MongoConfig.ACTUAL_COLLECTION]
            unified_col = db[MongoConfig.UNIFIED_EVENTS_COLLECTION]

            synthetic_gcal_id = f"manual_log_{day_str}_{time_chunk}_{mongo_doc_id}"
            event_uuid = UUIDGenerator.generate_for_event(synthetic_gcal_id, username)

            intent_payload = {
                "title": log_data_dict.get("intention", "Weekly Expectation"),
                "description": log_data_dict.get("intention", "Weekly Expectation"),
            }

            actual_payload = {
                "title": log_data_dict.get("title", "Adventure Log Entry"),
                "category": log_data_dict.get("category", "General"),
                "energy_spent": int(log_data_dict.get("energy_spent", 60)),
                "status": "Verified Log",
                "matches_intent": log_data_dict.get("matchesIntent", False),
            }

            time_slot = {"start": day_str, "end": day_str}

            actual_col.update_one(
                {"_id": event_uuid},
                {
                    "$set": {
                        "user_id": username,
                        "gcal_id": synthetic_gcal_id,
                        "time_slot": time_slot,
                        "actual": actual_payload,
                        "correlation_id": correlation_id,
                        "metadata": {
                            "source": "adventure_log",
                            "last_sync": datetime.now(timezone.utc).isoformat(),
                        },
                    }
                },
                upsert=True,
            )

            unified_col.update_one(
                {"_id": event_uuid},
                {
                    "$set": {
                        "user_id": username,
                        "time_slot": time_slot,
                        "intent": intent_payload,
                        "actual": actual_payload,
                        "correlation_id": correlation_id,
                    }
                },
                upsert=True,
            )
            mongo_storage.update_journal_sync_status(
                mongo_doc_id,
                day_str,
                time_chunk,
                {"mongo_actuals": True, "unified": True},
                user_id=username,
            )
        except Exception as e_actual:
            logger.warning(f"Failed to write to actuals/unified: {e_actual}")
            mongo_storage.update_journal_sync_status(
                mongo_doc_id,
                day_str,
                time_chunk,
                {"mongo_actuals": False, "unified": False, "mongo_error": str(e_actual)},
                user_id=username,
            )

        # 4. Publish CDC event for async VectorDB embedding (hybrid mode)
        publish_journal_event(
            correlation_id=correlation_id, entry_type="log", payload=log_data_dict, user_id=username
        )

        return jsonify(
            {
                "status": "success",
                "mongo_id": mongo_doc_id,
                "db_status": db_confirmation,
                "correlation_id": correlation_id,
            }
        )
    except Exception as e:
        logger.error(f"Error saving log: {e}", exc_info=True)
        return jsonify({"error": "An internal server error occurred"}), 500


@journal_bp.route("/api/planning", methods=["GET", "POST", "OPTIONS"])
@require_api_key
def handle_one_shot_weekly_planning():
    """
    POST /api/planning: Batch-saves a full week's intentions into `event_intentions`
    and optional `weekly_expectations` summary in a single atomic batch (`FR-005`).
    GET /api/planning: Retrieves the planned intentions and summary for `week_start_date`.
    """
    if request.method == "OPTIONS":
        return "", 204

    user_email = getattr(request, "user_email", None)
    if not user_email:
        return jsonify({"error": "User email context not found"}), 400

    try:
        from src.schemas.hub_models import WeeklyPlanningRequestSchema

        mongo_storage = SovereignMongoStorage()
        tenant = _resolve_journal_tenant(mongo_storage)
        if not tenant:
            return jsonify({"error": "User email context not found"}), 400
        username = tenant.username

        if request.method == "GET":
            week_start_date = request.args.get("week_start_date")
            query: dict = {"user_id": {"$in": [user_email, username]}}
            if week_start_date:
                query["week_start_date"] = week_start_date

            intent_proj = {
                "_id": 0,
                "week_start_date": 1,
                "time_slot": 1,
                "intent": 1,
                "correlation_id": 1,
                "updated_at": 1,
            }
            intentions = list(
                mongo_storage.db[MongoConfig.INTENT_COLLECTION]
                .find(query, intent_proj)
                .sort("time_slot.start", -1)
                .limit(50)
            )
            exp_doc = (
                mongo_storage.db["weekly_expectations"].find_one(
                    {
                        "user_id": {"$in": [user_email, username]},
                        "week_start_date": week_start_date,
                    },
                    {"_id": 0},
                )
                if week_start_date
                else None
            )
            return (
                jsonify(
                    {
                        "status": "success",
                        "data": {
                            "week_start_date": week_start_date,
                            "expectation_text": (
                                exp_doc.get("expectation_text", "") if exp_doc else ""
                            ),
                            "intentions": intentions,
                        },
                    }
                ),
                200,
            )

        raw_body = request.get_json(silent=True) or {}
        try:
            validated = WeeklyPlanningRequestSchema.model_validate(raw_body)
        except ValidationError as exc:
            return (
                jsonify({"error": "Invalid weekly planning payload", "details": exc.errors()}),
                400,
            )

        result = mongo_storage.save_weekly_intentions_batch(
            user_email=user_email,
            username=username,
            payload=validated,
        )
        return jsonify(result), 200
    except Exception as e:
        logger.error(f"Error in one-shot weekly planning for {user_email}: {e}", exc_info=True)
        return jsonify({"error": "An internal server error occurred"}), 500


@journal_bp.route("/api/planning/weekly", methods=["POST", "OPTIONS"])
@require_api_key
def save_weekly_expectation():
    """
    Saves a Weekly Expectation mapping it to the (Week) node in Neo4j.
    """
    data, error_resp = _handle_request_data()
    if error_resp:
        return error_resp

    try:

        week_start_date = data.get("week_start_date")
        expectation_text = data.get("expectation_text")

        mongo_storage = SovereignMongoStorage()
        tenant = _resolve_journal_tenant(mongo_storage)
        if not tenant:
            return jsonify({"error": "User email context not found"}), 400
        username = tenant.username

        if not week_start_date or not expectation_text:
            return jsonify({"error": "Missing week_start_date or expectation_text"}), 400

        updated_at = datetime.now(timezone.utc).isoformat()

        # Generate deterministic correlation ID for cross-system lineage
        correlation_id = generate_correlation_id(
            user_id=username, day_str=week_start_date, entry_type="weekly"
        )
        logger.info(f"[LINEAGE] Generated weekly correlation_id: {correlation_id}")

        # Save to MongoDB weekly_expectations
        db = MongoConnectionManager.get_db()
        week_col = db["weekly_expectations"]

        week_col.update_one(
            {"user_id": username, "week_start_date": week_start_date},
            {
                "$set": {
                    "expectation_text": expectation_text,
                    "updated_at": updated_at,
                    "correlation_id": correlation_id,
                }
            },
            upsert=True,
        )

        # Inject to Neo4j (Week)-[:PLANNED_AS]->(Intention)
        neo4j_status = "Failed"
        try:
            with get_driver().session() as session:
                query = """
                MERGE (u:Hero {id: $username})
                MERGE (w:Week {id: $week_start_date})
                MERGE (u)-[:EXPERIENCED]->(w)
                MERGE (i:Intention {type: "Weekly Expectation", week: $week_start_date})
                SET i.text = $expectation_text, i.updated_at = $timestamp, i.source_id = $correlation_id
                MERGE (w)-[:PLANNED_AS]->(i)
                """
                session.run(
                    query,
                    {
                        "username": username,
                        "week_start_date": week_start_date,
                        "expectation_text": expectation_text,
                        "timestamp": updated_at,
                        "correlation_id": correlation_id,
                    },
                )
                neo4j_status = "Success"
        except Exception as neo_e:
            logger.warning(f"Failed to inject weekly expectation to Neo4j: {neo_e}")
            neo4j_status = "Neo4j sync failed"

        # Publish CDC event for async VectorDB embedding (hybrid mode)
        publish_journal_event(
            correlation_id=correlation_id,
            entry_type="weekly",
            payload={"expectation_text": expectation_text, "week_start_date": week_start_date},
            user_id=username,
        )

        return jsonify(
            {"status": "success", "neo4j_status": neo4j_status, "updated_at": updated_at}
        )

    except Exception as e:
        logger.error(f"Error saving weekly expectation: {e}", exc_info=True)
        return jsonify({"error": "An internal server error occurred"}), 500


@journal_bp.route("/api/planning/weekly", methods=["GET"])
@require_api_key
def get_weekly_expectation():
    """
    Fetches the Weekly Expectation for a given week_start_date.
    """
    try:
        week_start_date = request.args.get("week_start_date")
        if not week_start_date:
            return jsonify({"error": "Missing week_start_date"}), 400

        mongo_storage = SovereignMongoStorage()
        tenant = _resolve_journal_tenant(mongo_storage)
        if not tenant:
            return jsonify({"error": "User email context not found"}), 400
        username = tenant.username

        db = MongoConnectionManager.get_db()
        week_col = db["weekly_expectations"]
        doc = week_col.find_one({"user_id": username, "week_start_date": week_start_date})

        return jsonify(
            {
                "status": "success",
                "data": {
                    "expectation_text": doc.get("expectation_text", "") if doc else "",
                    "updated_at": doc.get("updated_at") if doc else None,
                },
            }
        )
    except Exception as e:
        logger.error(f"Error fetching weekly expectation: {e}", exc_info=True)
        return jsonify({"error": "An internal server error occurred"}), 500


@journal_bp.route("/api/journal/freeform", methods=["POST", "OPTIONS"])
@require_api_key
def save_freeform_journal():
    data, error_resp = _handle_request_data()
    if error_resp:
        return error_resp
    try:
        date_str = data.get("date")
        text = data.get("text")
        if not date_str or text is None:
            return jsonify({"error": "Missing date or text"}), 400

        mongo_storage = SovereignMongoStorage()
        tenant = _resolve_journal_tenant(mongo_storage)
        if not tenant:
            return jsonify({"error": "User email context not found"}), 400
        username = tenant.username

        # Generate freeform correlation ID with HH:MM:SS timestamp
        correlation_id = generate_freeform_correlation_id(user_id=username, day_str=date_str)
        logger.info(f"[LINEAGE] Generated freeform correlation_id: {correlation_id}")

        updated_at = mongo_storage.save_freeform_journal(
            date_str, text, username, correlation_id=correlation_id
        )

        # Publish CDC event for async VectorDB embedding (hybrid mode)
        publish_journal_event(
            correlation_id=correlation_id,
            entry_type="freeform",
            payload={"text": text, "date": date_str},
            user_id=username,
        )

        return jsonify(
            {"status": "success", "updated_at": updated_at, "correlation_id": correlation_id}
        )
    except Exception as e:
        logger.error(f"Error saving freeform journal: {e}", exc_info=True)
        return jsonify({"error": "An internal server error occurred"}), 500


@journal_bp.route("/api/journal/freeform", methods=["GET"])
@require_api_key
def get_freeform_journal():
    try:
        date_str = request.args.get("date")
        if not date_str:
            return jsonify({"error": "Missing date"}), 400
        mongo_storage = SovereignMongoStorage()
        tenant = _resolve_journal_tenant(mongo_storage)
        if not tenant:
            return jsonify({"error": "User email context not found"}), 400
        username = tenant.username
        doc = mongo_storage.get_freeform_journal(date_str, username)
        # convert datetime to string if it was saved prior to the isoformat change
        updated_at = doc.get("updated_at")
        if updated_at and not isinstance(updated_at, str):
            updated_at = updated_at.isoformat()
        return jsonify(
            {"status": "success", "data": {"text": doc.get("text", ""), "updated_at": updated_at}}
        )
    except Exception as e:
        logger.error(f"Error fetching freeform journal: {e}", exc_info=True)
        return jsonify({"error": "An internal server error occurred"}), 500


@journal_bp.route("/api/journal/history", methods=["GET"])
@require_api_key
def get_journal_history():
    """
    Fetches the combined history of recent freeform journals and weekly expectations.
    """
    try:
        mongo_storage = SovereignMongoStorage()
        tenant = _resolve_journal_tenant(mongo_storage)
        if not tenant:
            return jsonify({"error": "User email context not found"}), 400
        username = tenant.username

        try:
            limit = max(1, min(100, int(request.args.get("limit", 10))))
        except ValueError:
            return jsonify({"error": "limit must be an integer between 1 and 100"}), 400
        correlation_id = request.args.get("correlation_id")

        history = mongo_storage.get_journal_and_expectation_history(
            username, limit=limit, correlation_id=correlation_id
        )

        # Convert datetime to string for json serialization if necessary
        for item in history:
            updated_at = item.get("updated_at")
            if updated_at and not isinstance(updated_at, str):
                item["updated_at"] = updated_at.isoformat()

        return jsonify({"status": "success", "data": history})
    except Exception as e:
        logger.error(f"Error fetching journal history: {e}", exc_info=True)
        return jsonify({"error": "An internal server error occurred"}), 500


@journal_bp.route("/api/logs", methods=["GET", "OPTIONS"])
@require_api_key
def get_historical_logs():
    """
    Fetches the nested monthly journal entries for the UI calendar.
    Query params:
        month: str format 'YYYY-MM'
    """
    if request.method == "OPTIONS":
        return "", 204
    try:
        month = request.args.get("month")
        if not month or not _STRICT_MONTH_RE.match(month):
            return jsonify({"error": "Invalid or missing month parameter (format: YYYY-MM)"}), 400

        mongo_storage = SovereignMongoStorage()
        tenant = _resolve_journal_tenant(mongo_storage)
        if not tenant:
            return jsonify({"error": "User email context not found"}), 400
        username = tenant.username
        month_data = mongo_storage.get_monthly_log(month, user_id=username)

        return jsonify({"status": "success", "data": month_data})
    except Exception as e:
        logger.error(f"Error fetching monthly logs: {e}", exc_info=True)
        return jsonify({"error": "An internal server error occurred"}), 500


@journal_bp.route("/api/logs/year", methods=["GET", "OPTIONS"])
@require_api_key
def get_yearly_logs_route():
    """
    Fetches all nested monthly journal entries for a given year.
    Query params:
        year: str format 'YYYY'
    """
    if request.method == "OPTIONS":
        return "", 204
    try:
        year = request.args.get("year")
        if not year or not _STRICT_YEAR_RE.match(year):
            return jsonify({"error": "Invalid or missing year parameter (format: YYYY)"}), 400

        mongo_storage = SovereignMongoStorage()
        tenant = _resolve_journal_tenant(mongo_storage)
        if not tenant:
            return jsonify({"error": "User email context not found"}), 400
        username = tenant.username
        data = mongo_storage.get_yearly_logs(year, user_id=username)

        return jsonify({"status": "success", "data": data})
    except Exception as e:
        logger.error(f"Error fetching yearly logs: {e}", exc_info=True)
        return jsonify({"error": "An internal server error occurred"}), 500


@journal_bp.route("/process_journal", methods=["POST", "OPTIONS"])
@require_api_key
def process_journal():
    """
    Generates a daily reflection based on the day's logs.
    Saves the reflection to a dedicated collection.
    """
    data, error_resp = _handle_request_data()
    if error_resp:
        return error_resp

    try:

        try:
            validated_data = DailyReflectionRequestSchema(**data)
            journal_entry = validated_data.journal_entry
            log_data = (
                validated_data.log_data.model_dump()
                if hasattr(validated_data.log_data, "model_dump")
                else validated_data.log_data.dict()
            )
            day = log_data.get("day", "Unknown")
            if not isinstance(day, str) or not day.strip() or len(day) > 64:
                return jsonify({"error": "Invalid day value in log_data"}), 400
        except ValidationError as e:
            logger.error(f"Validation Error: {e}")
            return jsonify({"error": "Invalid data format"}), 400

        mongo_storage = SovereignMongoStorage()
        tenant = _resolve_journal_tenant(mongo_storage)
        if not tenant:
            return jsonify({"error": "User email context not found"}), 400
        username = tenant.username

        logger.info("Generating daily reflection for day=%s tenant=%s...", day, username)

        try:
            # Enhance journal entry with calendar context
            enhanced_journal_entry = journal_entry

            # Try to fetch calendar events for the day
            try:
                day = log_data.get("day")
                if day:
                    # Convert day name to date (approximate - use current week)
                    today = datetime.now()
                    day_map = {
                        "monday": 0,
                        "tuesday": 1,
                        "wednesday": 2,
                        "thursday": 3,
                        "friday": 4,
                        "saturday": 5,
                        "sunday": 6,
                    }
                    day_index = day_map.get(day.lower(), 0)
                    current_day_index = today.weekday()
                    days_diff = day_index - current_day_index
                    target_date = (today + timedelta(days=days_diff)).strftime("%Y-%m-%d")

                    # Fetch calendar events using helper function
                    events = fetch_calendar_events_for_date(target_date, tenant.user_email)

                    if events:
                        logger.info(f"Added {len(events)} calendar events to journal context")
            except Exception as cal_err:
                logger.warning(f"Calendar context failed: {cal_err}")

            # Run LangGraph reflection scoped to authenticated tenant username
            result_text = run_porter_reflection(enhanced_journal_entry, log_data, username=username)

            # Save Reflection to dedicated collection
            reflection_id = mongo_storage.save_agent_reflection(
                {
                    "day": day,
                    "user_id": username,
                    "user_email": tenant.user_email,
                    "reflection_text": result_text,
                    "metadata": {"source": "daily_recon", "timestamp": datetime.now().isoformat()},
                }
            )

            return jsonify(
                {"result": result_text, "reflection_id": reflection_id, "username": username}
            )

        except Exception as e:
            logger.error(f"Backend Error during LangGraph execution: {e}", exc_info=True)
            return jsonify({"error": "An internal server error occurred"}), 500

    except Exception as e:
        logger.error(f"Error reading request data: {e}", exc_info=True)
        return jsonify({"error": "An internal server error occurred"}), 500


@journal_bp.route("/api/journal/reflection", methods=["GET", "OPTIONS"])
@require_api_key
def get_daily_reflection():
    """
    Fetches the agent reflection for a specific day.
    """
    if request.method == "OPTIONS":
        return "", 204
    try:
        date_str = request.args.get("date")
        if not date_str:
            return jsonify({"error": "Missing date parameter"}), 400

        mongo_storage = SovereignMongoStorage()
        tenant = _resolve_journal_tenant(mongo_storage)
        if not tenant:
            return jsonify({"error": "User email context not found"}), 400
        username = tenant.username

        doc = mongo_storage.get_agent_reflection(date_str, username)

        return jsonify({"status": "success", "data": doc})
    except Exception as e:
        logger.error(f"Error fetching reflection: {e}", exc_info=True)
        return jsonify({"error": "An internal server error occurred"}), 500


@journal_bp.route("/api/journal/edit_event", methods=["POST", "OPTIONS"])
@require_api_key
def edit_journal_event():
    """
    Allows the human-in-the-loop to aggressively edit the raw timeline logs.
    Includes deleting nonsense events, or rigorously mapping misclassified events.
    If mapped, natively upgrades category_mapping.json to learn from the human.
    """
    data, error_resp = _handle_request_data()
    if error_resp:
        return error_resp
    try:
        if "gcal_id" not in data or "action" not in data:
            return jsonify({"error": "Missing required fields (gcal_id, action)"}), 400

        action = data["action"]
        gcal_id = data["gcal_id"]
        mongo = SovereignMongoStorage()
        tenant = _resolve_journal_tenant(mongo)
        if not tenant:
            return jsonify({"error": "User email context not found"}), 400

        tenant_filter = {
            "gcal_id": gcal_id,
            "$or": [
                {"user_id": {"$in": [tenant.username, tenant.user_email]}},
                {"user_email": tenant.user_email},
            ],
        }

        if action == "delete":
            mongo.raw_col.delete_one(tenant_filter)
            mongo.formatted_col.delete_one(tenant_filter)
            return jsonify(
                {"status": "success", "message": "Event permanently deleted from Mongo."}
            )

        elif action == "reclassify":
            new_pillar = data.get("new_pillar")
            event_title = data.get("summary")

            if not new_pillar or not event_title:
                return jsonify({"error": "reclassify requires 'new_pillar' and 'summary'."}), 400

            # 1. Update the actual event scoped to authenticated tenant
            mongo.formatted_col.update_one(
                tenant_filter,
                {"$set": {"pillar": new_pillar, "classification_verified": True}},
            )

            # 2. Append to tenant-scoped Knowledge Base (category_mapping.json -> MongoDB)
            cat_map = mongo.get_hero_artifact("category_mapping.json", tenant.username)
            if not cat_map:
                cat_map = mongo.get_hero_artifact("category_mapping.json", "system")
            if cat_map:
                intent_map = cat_map.get("intent_to_actual_mapping", {})
                actual_target = intent_map.get(new_pillar)

                # If they used the raw name directly e.g. "Leisures_related"
                if not actual_target and new_pillar in cat_map.get(
                    "actual_categorization_with_keywords", {}
                ):
                    actual_target = new_pillar

                if actual_target:
                    target_bucket = cat_map["actual_categorization_with_keywords"].get(
                        actual_target, {}
                    )
                    if "General" in target_bucket:
                        # Append the raw event title dynamically to train the tenant's copy
                        if event_title not in target_bucket["General"]:
                            target_bucket["General"].append(event_title.lower())
                            mongo.save_hero_artifact(
                                "category_mapping.json", cat_map, tenant.username
                            )
                            logger.info(
                                "Appended '%s' to %s General Bucket for tenant=%s.",
                                event_title,
                                actual_target,
                                tenant.username,
                            )

            return jsonify(
                {
                    "status": "success",
                    "message": f"Successfully mapped '{event_title}' to {new_pillar}.",
                }
            )

        else:
            return jsonify({"error": f"Unknown action: {action}"}), 400

    except Exception as e:
        logger.error(f"Error editing journal event: {e}", exc_info=True)
        return jsonify({"error": "An internal server error occurred"}), 500


@journal_bp.route("/api/journal/review_data", methods=["GET"])
@require_api_key
def get_journal_review_data():
    """
    Returns data for the Journal Review page: Intentions (Weekly & Hero) and Actual Events (Time Chunks).
    """
    try:
        date_str = request.args.get("date")  # e.g. YYYY-MM-DD
        if not date_str or not _STRICT_DATE_RE.match(date_str):
            return jsonify({"error": "Invalid or missing date parameter (format: YYYY-MM-DD)"}), 400

        user_email = getattr(request, "user_email", None)
        if not user_email:
            return jsonify({"error": "User email context not found"}), 400

        mongo = SovereignMongoStorage()
        tenant = _resolve_journal_tenant(mongo)
        if not tenant:
            return jsonify({"error": "User email context not found"}), 400
        tenant_ids = {"$in": [tenant.user_email, tenant.username]}

        # 1. Fetch Intentions (Weekly Planning and Hero Ambition)
        active_intentions = []
        weekly_plan = mongo.db["weekly_planning"].find_one(
            {"user_id": tenant_ids}, sort=[("week_start_date", -1)]
        )
        if weekly_plan and weekly_plan.get("expectation_text"):
            active_intentions.append(f"Weekly Expectation: {weekly_plan['expectation_text']}")

        hero_ambition = mongo.get_hero_artifact("hero_ambition.json", tenant.username)
        if hero_ambition and isinstance(hero_ambition, dict):
            # Extract some high-level ambitions if available
            for k, v in hero_ambition.items():
                if isinstance(v, str):
                    active_intentions.append(f"{k.capitalize()}: {v}")
                elif isinstance(v, dict) and "description" in v:
                    active_intentions.append(f"{k.capitalize()}: {v['description']}")
                elif isinstance(v, list) and v and isinstance(v[0], str):
                    active_intentions.append(f"{k.capitalize()}: {', '.join(v)}")

        # If still empty, add a placeholder
        if not active_intentions:
            active_intentions.append("No stated weekly ambitions or Hero Intentions found.")

        # 2. Fetch Actual Events (Time Chunks from unified_events / event_actuals for the given date)
        observations = []

        query = {"user_id": tenant_ids, "time_slot.start": {"$regex": f"^{re.escape(date_str)}"}}

        unified = list(mongo.db["unified_events"].find(query))
        actuals = list(mongo.db["event_actuals"].find(query))

        for event in unified:
            # Unified events could be intents or matched actuals
            title = event.get("intent", {}).get("title", "Unknown")
            pillar = event.get("intent", {}).get("pillar_id", "Uncategorized")
            duration = event.get("intent", {}).get("duration_minutes", 0)
            status = "Aligned"
            if pillar == "Uncategorized":
                status = "Fog of War"

            # If there's an actual component in the unified event
            if "actual" in event:
                title = event["actual"].get("title", title)
                pillar = event["actual"].get("pillar_id", pillar)
                duration = event["actual"].get("duration_minutes", duration)
                if event["actual"].get("detour_type"):
                    status = (
                        "Valuable Detour"
                        if event["actual"]["detour_type"] == "valuable"
                        else "Detrimental Detour"
                    )

            observations.append(
                {"title": title, "pillar": pillar, "duration": duration, "status": status}
            )

        for event in actuals:
            title = event.get("actual", {}).get("title", "Unknown")
            pillar = event.get("actual", {}).get("pillar_id", "Uncategorized")
            duration = event.get("actual", {}).get("duration_minutes", 0)
            status = "Fog of War" if pillar == "Uncategorized" else "Valuable Detour"
            if event.get("actual", {}).get("detour_type") == "detrimental":
                status = "Detrimental Detour"

            observations.append(
                {"title": title, "pillar": pillar, "duration": duration, "status": status}
            )

        return jsonify(
            {
                "status": "success",
                "data": {"active_intentions": active_intentions, "observations": observations},
            }
        )

    except Exception as e:
        import logging

        logging.getLogger(__name__).error(f"Error fetching journal review data: {e}", exc_info=True)
        return jsonify({"error": "An internal server error occurred"}), 500
