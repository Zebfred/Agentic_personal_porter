from src.utils.logging_config import setup_logger

logger = setup_logger(__name__)
from typing import List, Dict

from src.database.mongo_client.connection import MongoConnectionManager
from src.config import MongoConfig


class TimeKeeperAgent:
    """
    The Temporal Specialist Agent.
    Queries native MongoDB time-series arrays to answer time-based constraints,
    historical rolling facts, and calendar boundaries.
    """

    def __init__(self):
        self.db = MongoConnectionManager.get_db()
        self.ts_col = self.db[MongoConfig.RAW_TIMESERIES_COLLECTION]

    def get_events_in_range(
        self, start_date_iso: str, end_date_iso: str, user_email: str | None = None
    ) -> List[Dict]:
        """
        Query the rolling historical timeseries block within a specific window,
        scoped by tenant user_email when provided.
        """
        from dateutil import parser

        try:
            start_dt = parser.parse(start_date_iso)
            end_dt = parser.parse(end_date_iso)
        except Exception as e:
            logger.info(f"TimeKeeper Date Parsing Error: {e}")
            return []

        match_clause: Dict = {"start_time": {"$gte": start_dt, "$lte": end_dt}}
        if user_email:
            match_clause["$or"] = [{"metadata.user_email": user_email}, {"user_email": user_email}]

        pipeline = [
            {"$match": match_clause},
            {"$sort": {"start_time": 1}},
            {"$limit": 50},
        ]

        records = list(self.ts_col.aggregate(pipeline))

        for r in records:
            if "_id" in r:
                r["_id"] = str(r["_id"])
        return records

    def summarize_day(self, date_iso: str, user_email: str | None = None) -> str:
        """
        Retrieves a high-level summary of a specific day to feed the Porter.
        """
        from datetime import timedelta
        from dateutil import parser
        from src.database.mongo_client.agent_health import AgentHeartbeatManager

        health_manager = AgentHeartbeatManager()
        run_id = health_manager.start_agent_run(
            "time_keeper_agent",
            {"action": "summarize_day", "date_iso": date_iso, "user_email": user_email},
        )

        try:
            start_dt = parser.parse(date_iso).replace(hour=0, minute=0, second=0)
            end_dt = start_dt + timedelta(days=1)

            events = self.get_events_in_range(
                start_dt.isoformat(), end_dt.isoformat(), user_email=user_email
            )
            if not events:
                health_manager.end_agent_run(
                    run_id, status="success", result_summary="No events found."
                )
                return f"No temporal events resolved for {date_iso}."

            summaries = [
                f"- {e.get('raw_data', {}).get('summary', 'Unknown Event')} at {e.get('start_time')}"
                for e in events
            ]
            health_manager.end_agent_run(
                run_id, status="success", result_summary=f"Found {len(events)} events."
            )
            return f"TimeKeeper Summary for {date_iso}:\n" + "\n".join(summaries)
        except Exception as e:
            logger.error("TimeKeeper failed summarizing %s: %s", date_iso, e, exc_info=True)
            health_manager.end_agent_run(run_id, status="fail", error_msg=str(e))
            return "TimeKeeper encountered an internal error."
