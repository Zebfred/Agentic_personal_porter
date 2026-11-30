"""
Inventory and artifact routes.

Handles Neo4j graph data retrieval, hero inventory,
and hero artifact CRUD (with MongoDB as source of truth).
"""

import logging
from flask import Blueprint, request, jsonify

from src.routes.auth_middleware import require_api_key
from src.database.mongo_storage import SovereignMongoStorage
from src.services.tenant_context import contains_null_bytes, resolve_request_tenant

inventory_bp = Blueprint("inventory", __name__)
logger = logging.getLogger("APP_ROUTER")


@inventory_bp.route("/graph_data", methods=["GET"])
@require_api_key
def get_graph_data():
    """
    Fetches the simplified graph topology for visualization.
    """
    try:
        from src.database.neo4j_client.read_operations import get_full_graph_topology

        tenant = resolve_request_tenant(request)
        if not tenant:
            return jsonify({"error": "User email context not found"}), 400

        raw_limit = request.args.get("limit", "500")
        try:
            limit = max(1, min(1000, int(raw_limit)))
        except ValueError:
            return jsonify({"error": "limit must be an integer between 1 and 1000"}), 400

        if tenant.user_role == "admin":
            graph_data = get_full_graph_topology(limit=limit)
        else:
            graph_data = get_full_graph_topology(
                limit=limit, username=tenant.username, user_email=tenant.user_email
            )
        return jsonify(graph_data)
    except Exception as e:
        logger.error(f"Error fetching graph data: {e}", exc_info=True)
        return jsonify({"error": "An internal server error occurred"}), 500


@inventory_bp.route("/inventory", methods=["GET"])
@require_api_key
def get_inventory():
    """
    Fetches the 'Valuable Detours' and skills acquired by the user from Neo4j.
    """
    try:
        from src.database.neo4j_client import get_all_detours

        mongo_storage = SovereignMongoStorage()
        tenant = resolve_request_tenant(request, mongo_storage=mongo_storage)
        if not tenant:
            return jsonify({"error": "User email context not found"}), 400

        detours = get_all_detours(username=tenant.username)

        response_data = {
            "valuable_detours": detours,
            "quests": [],
            "skills": [],
            "equipment": [],
            "stats": {"level": 5, "strength": 10, "intelligence": 15, "charisma": 12},
            "finances": {"gold": 1500, "investment_growth": "+5%"},
        }
        return jsonify(response_data)
    except Exception as e:
        logger.error(f"Error fetching inventory: {e}", exc_info=True)
        return jsonify({"error": "An internal server error occurred"}), 500


@inventory_bp.route("/artifacts/scan", methods=["GET"])
@require_api_key
def scan_artifacts():
    """
    Triggers the Identity Architect to scan hero_origin.json and hero_ambition.json
    for missing epochs, milestones, or empty descriptions.
    """
    try:
        from src.agents.gtky_identity_architect import GTKYIdentityArchitect

        mongo_storage = SovereignMongoStorage()
        tenant = resolve_request_tenant(request, mongo_storage=mongo_storage)
        if not tenant:
            return jsonify({"error": "User email context not found"}), 400

        architect = GTKYIdentityArchitect(username=tenant.username)
        report = architect.scan_missing_artifacts()
        return jsonify(report.model_dump(mode="json")), 200
    except Exception as e:
        logger.error(f"Error scanning artifacts: {e}", exc_info=True)
        return jsonify({"error": "An internal server error occurred"}), 500


@inventory_bp.route("/artifacts/<artifact_name>", methods=["GET", "POST", "OPTIONS"])
@require_api_key
def manage_artifact(artifact_name):
    """
    Fetch or update a JSON artifact.
    """
    if request.method == "OPTIONS":
        return "", 204

    allowed_artifacts = [
        "hero_origin.json",
        "hero_ambition.json",
        "hero_detriments.json",
        "category_mapping.json",
    ]
    if artifact_name not in allowed_artifacts:
        return jsonify({"error": "Invalid artifact name"}), 400

    if request.method == "GET":
        try:
            mongo_storage = SovereignMongoStorage()
            tenant = resolve_request_tenant(request, mongo_storage=mongo_storage)
            if not tenant:
                return jsonify({"error": "User email context not found"}), 400
            username = tenant.username

            data = mongo_storage.get_hero_artifact(artifact_name, username)

            # If not in MongoDB yet, return an empty template based on the file name
            if not data:
                if "hero_origin" in artifact_name:
                    data = {
                        "origin_story": {
                            "epochs": [
                                {
                                    "name": "Update your hero origin! Proper Instructions coming soon.",
                                    "timeframe": "TBD",
                                    "experiences": [],
                                    "experience candidate": [],
                                }
                            ]
                        }
                    }
                else:
                    data = {
                        "message": f"Update your {artifact_name.replace('.json', '')}! Proper Instructions coming soon.",
                        "data": {},
                    }

                # Save the new template for the user so it persists
                mongo_storage.save_hero_artifact(artifact_name, data, username)

            return jsonify(data)
        except Exception as e:
            logger.error(f"Error fetching artifact {artifact_name}: {e}", exc_info=True)
            return jsonify({"error": "An internal server error occurred"}), 500

    elif request.method == "POST":
        try:
            data = request.get_json(silent=True)
            if not isinstance(data, dict) or not data or contains_null_bytes(data):
                return jsonify({"error": "Invalid JSON data provided"}), 400

            mongo_storage = SovereignMongoStorage()
            tenant = resolve_request_tenant(request, mongo_storage=mongo_storage)
            if not tenant:
                return jsonify({"error": "User email context not found"}), 400
            username = tenant.username

            # Update Mongo as Source of Truth
            mongo_storage.save_hero_artifact(artifact_name, data, username)

            return jsonify(
                {
                    "status": "success",
                    "message": f"{artifact_name} updated successfully in MongoDB for user {username}",
                }
            )
        except Exception as e:
            logger.error(f"Error saving artifact {artifact_name}: {e}", exc_info=True)
            return jsonify({"error": "An internal server error occurred"}), 500
