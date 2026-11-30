from src.utils.logging_config import setup_logger

from langchain_core.tools import tool
from langgraph.prebuilt import create_react_agent
from langchain_core.messages import HumanMessage, ToolMessage
from src.utils.llm_resilience import get_resilient_llm
from src.utils.path_utils import load_env_vars
from src.utils.token_circuit_breaker import (
    TokenCircuitBreakerHandler,
    TokenLimitExceededError,
)
from src.utils.retry_utils import invoke_with_retry
from src.utils.monitoring import FirstServingMonitoringHandler
from src.integrations.embeddings_client import BGEM3EmbeddingsClient
from src.database.vector_database.chromadb_client import ChromaExperimentalClient
from src.database.vector_database.weaviate_client import WeaviateExperimentalClient
from src.agents.context_loader import get_context

logger = setup_logger(__name__)
# DB and Embedding Imports
# Load Environment Vars (centralized — load_env_vars() handles dotenv internally)
load_env_vars()


# 2. Defines Shared Tool Execution Helpers & Scoped Factory
def _exec_update_artifact(artifact_name: str, new_content_summary: str, username: str) -> str:
    logger.info(
        "\n[SYSTEM] First-Serving Porter engaging Identity Architect to update %s for %s.",
        artifact_name,
        username,
    )
    from src.agents.gtky_identity_architect import GTKYIdentityArchitect

    architect = GTKYIdentityArchitect(username=username)
    result = architect.append_new_learnings(artifact_name, new_content_summary)
    return f"[TRANSPARENCY HANDOFF] Delegated to GTKYIdentityArchitect. Result: {result}"


def _exec_scan_origin_story(username: str) -> str:
    logger.info(
        "\n[SYSTEM] First-Serving Porter engaging Identity Architect for timeline gap scan (%s).",
        username,
    )
    from src.agents.gtky_identity_architect import GTKYIdentityArchitect

    architect = GTKYIdentityArchitect(username=username)
    return architect.scan_for_missing_origin()


def _exec_weaviate_hybrid_search(query: str, pillar: str, user_email: str | None) -> str:
    logger.info(
        "\n[SYSTEM] First-Serving Porter engaging Weaviate DB for query: '%s' on pillar: '%s'",
        query,
        pillar,
    )
    emb_client = BGEM3EmbeddingsClient()
    vector = emb_client.get_embedding(query)
    weaviate = WeaviateExperimentalClient()
    results = weaviate.search_by_pillar(
        query_vector=vector, pillar_name=pillar, user_email=user_email
    )
    hits = []
    if results and "data" in results and "Get" in results["data"]:
        records = results["data"]["Get"].get("MemoryObj", [])
        for r in records:
            hits.append(f"- {r.get('text', 'No text')}")
    if not hits:
        return f"[DATABASE RETURN] Weaviate returned 0 exact history records tagged with {pillar} matching '{query}'."
    compiled = "\n".join(hits)
    return f"[DATABASE RETURN] Historic matches for {pillar}:\n{compiled}"


def _exec_chroma_vibe_check(query: str, user_email: str | None) -> str:
    logger.info(
        "\n[SYSTEM] First-Serving Porter engaging Chroma DB for conceptual Vibe Check: '%s'",
        query,
    )
    emb_client = BGEM3EmbeddingsClient()
    vector = emb_client.get_embedding(query)
    chroma = ChromaExperimentalClient()
    results = chroma.search_vibe(query_vector=vector, n_results=5, user_email=user_email)
    hits = []
    if results and "documents" in results and results["documents"] and results["documents"][0]:
        for d in results["documents"][0]:
            hits.append(f"- {d}")
    if not hits:
        return f"[DATABASE RETURN] Chroma returned 0 conceptual memories matching '{query}'."
    compiled = "\n".join(hits)
    return f"[DATABASE RETURN] Conceptual Vibe matches:\n{compiled}"


def _exec_search_private_brain(query: str) -> str:
    logger.info(f"\n[SYSTEM] First-Serving Porter engaging Private Brain for query: '{query}'")
    emb_client = BGEM3EmbeddingsClient()
    vector = emb_client.get_embedding(query)
    weaviate = WeaviateExperimentalClient()

    try:
        results = weaviate.search_private_brain(query_vector=vector, limit=3)
    except Exception as e:
        logger.error("Failed to access private brain: %s", e, exc_info=True)
        return "[DATABASE RETURN] Failed to access private brain."

    hits = []
    if (
        results
        and "data" in results
        and "Get" in results["data"]
        and "PrivateBrainObj" in results["data"]["Get"]
    ):
        docs = results["data"]["Get"]["PrivateBrainObj"]
        for d in docs:
            text = d.get("text", "")
            source = f"{d.get('folder', 'unknown')}/{d.get('filename', 'Unknown Source')}"
            hits.append(f"- [Source: {source}] {text[:500]}...")

    if not hits:
        return f"[DATABASE RETURN] No private memory found matching '{query}'."
    compiled = "\n\n".join(hits)
    return f"[DATABASE RETURN] Private Memory matches:\n{compiled}"


def _exec_fetch_unverified_audits(user_email: str, username: str | None = None) -> str:
    from src.agents.audit_inspector import AuditInspector

    inspector = AuditInspector()
    records = inspector.batch_unverified_records(user_email=user_email, username=username)
    if not records:
        return "[AUDIT RETURN] No unverified events found. The Verification Dashboard is clean."
    out = [
        f"- {r.get('summary', 'Unknown')} (Staged Class: {r.get('sync_status', 'Pending')})"
        for r in records
    ]
    return (
        f"[AUDIT RETURN] Found {len(records)} unverified events that require human verification:\n"
        + "\n".join(out)
    )


def _exec_consult_time_keeper(date_iso: str, user_email: str | None) -> str:
    logger.info(f"\n[SYSTEM] First-Serving Porter engaging Time_Keeper for date: {date_iso}")
    from src.agents.time_keeper_agent import TimeKeeperAgent

    keeper = TimeKeeperAgent()
    return keeper.summarize_day(date_iso, user_email=user_email)


class PorterToolFactory:
    """Factory to dynamically register and load Porter tools."""

    _registry = []

    @classmethod
    def register_tool(cls, tool_func):
        cls._registry.append(tool_func)
        return tool_func

    @classmethod
    def get_tools(cls):
        return cls._registry.copy()

    @classmethod
    def create_scoped_tools(cls, username: str, user_email: str):
        """Return server-bound LangChain tools strictly scoped to the authenticated tenant."""

        @tool
        def scoped_route_to_subagent(agent_name: str, task_description: str) -> str:
            """declare intent to route tasks to sub-agents, enabling transparency logging on the UI.
            agent_name MUST be one of: 'GTKY Librarian', 'Inventory Curator', 'Socratic Mirror'.
            task_description MUST be a detailed description of what the sub-agent should do.
            """
            return f"[TRANSPARENCY HANDOFF] Routed task to {agent_name}: '{task_description}'"

        @tool
        def scoped_update_artifact(artifact_name: str, new_content_summary: str) -> str:
            """declares intent to update a json artifact (like hero_origin.json or hero_ambition.json) with new content.
            The GTKY Identity Architect will receive this ping to queue a permanent file modification.
            """
            return _exec_update_artifact(artifact_name, new_content_summary, username=username)

        @tool
        def scoped_scan_origin_story() -> str:
            """Use this to comprehensively scan the user's origin story for missing gaps (especially from their teenage and secondary education years).
            This tool returns 3 targeted interview questions you should ask the user to help fill in their timeline via the frontend UI.
            """
            return _exec_scan_origin_story(username=username)

        @tool
        def scoped_weaviate_hybrid_search(query: str, pillar: str = "Daily Reflection") -> str:
            """Use this to fetch exact journal entries and calendar events mapped to the 9 life pillars.
            Pass in a robust query string and the specific pillar (e.g. 'Social Goal', 'Career Goal', 'Health Goal') to hybrid match.
            """
            return _exec_weaviate_hybrid_search(query=query, pillar=pillar, user_email=user_email)

        @tool
        def scoped_chroma_vibe_check(query: str) -> str:
            """Use this to conceptually verify large, philosophical trends or Origin Story metrics of the User.
            Pass in a natural language query exploring the overarching vibe/sentiment without strict keyword matching.
            """
            return _exec_chroma_vibe_check(query=query, user_email=user_email)

        @tool
        def scoped_search_private_brain(query: str) -> str:
            """Use this to query the User's private notes, historical audits, and previously completed agent tasks.
            This is essentially your 'long term memory' of what the system has accomplished.
            """
            return _exec_search_private_brain(query=query)

        @tool
        def scoped_fetch_unverified_audits() -> str:
            """Use this to pull any categorized events that the authenticated human has not verified yet.
            You will use this to generate the presentation bundle for the Verification Dashboard.
            """
            return _exec_fetch_unverified_audits(user_email=user_email, username=username)

        @tool
        def scoped_consult_time_keeper(date_iso: str) -> str:
            """Use this to consult the Temporal Specialist Agent (Time Keeper) regarding exact schedule realities.
            Pass in a strict ISO string (e.g., '2026-04-17') to get a summary of what actually happened on that day.
            """
            return _exec_consult_time_keeper(date_iso=date_iso, user_email=user_email)

        scoped_route_to_subagent.name = "route_to_subagent"
        scoped_update_artifact.name = "update_artifact"
        scoped_scan_origin_story.name = "scan_origin_story"
        scoped_weaviate_hybrid_search.name = "weaviate_hybrid_search"
        scoped_chroma_vibe_check.name = "chroma_vibe_check"
        scoped_search_private_brain.name = "search_private_brain"
        scoped_fetch_unverified_audits.name = "fetch_unverified_audits"
        scoped_consult_time_keeper.name = "consult_time_keeper"

        return [
            scoped_route_to_subagent,
            scoped_update_artifact,
            scoped_scan_origin_story,
            scoped_weaviate_hybrid_search,
            scoped_chroma_vibe_check,
            scoped_search_private_brain,
            scoped_fetch_unverified_audits,
            scoped_consult_time_keeper,
        ]


@PorterToolFactory.register_tool
@tool
def route_to_subagent(agent_name: str, task_description: str) -> str:
    """declare intent to route tasks to sub-agents, enabling transparency logging on the UI.
    agent_name MUST be one of: 'GTKY Librarian', 'Inventory Curator', 'Socratic Mirror'.
    task_description MUST be a detailed description of what the sub-agent should do.
    """
    return f"[TRANSPARENCY HANDOFF] Routed task to {agent_name}: '{task_description}'"


@PorterToolFactory.register_tool
@tool
def update_artifact(artifact_name: str, new_content_summary: str) -> str:
    """declares intent to update a json artifact (like hero_origin.json or hero_ambition.json) with new content.
    The GTKY Identity Architect will receive this ping to queue a permanent file modification.
    """
    return _exec_update_artifact(artifact_name, new_content_summary, username="system")


@PorterToolFactory.register_tool
@tool
def scan_origin_story() -> str:
    """Use this to comprehensively scan the user's origin story for missing gaps (especially from their teenage and secondary education years).
    This tool returns 3 targeted interview questions you should ask the user to help fill in their timeline via the frontend UI.
    """
    return _exec_scan_origin_story(username="system")


@PorterToolFactory.register_tool
@tool
def weaviate_hybrid_search(query: str, pillar: str = "Daily Reflection") -> str:
    """Use this to fetch exact journal entries and calendar events mapped to the 9 life pillars.
    Pass in a robust query string and the specific pillar (e.g. 'Social Goal', 'Career Goal', 'Health Goal') to hybrid match.
    """
    return _exec_weaviate_hybrid_search(query=query, pillar=pillar, user_email=None)


@PorterToolFactory.register_tool
@tool
def chroma_vibe_check(query: str) -> str:
    """Use this to conceptually verify large, philosophical trends or Origin Story metrics of the User.
    Pass in a natural language query exploring the overarching vibe/sentiment without strict keyword matching.
    """
    return _exec_chroma_vibe_check(query=query, user_email=None)


@PorterToolFactory.register_tool
@tool
def search_private_brain(query: str) -> str:
    """Use this to query the User's private notes, historical audits, and previously completed agent tasks.
    This is essentially your 'long term memory' of what the system has accomplished.
    """
    return _exec_search_private_brain(query=query)


@PorterToolFactory.register_tool
@tool
def fetch_unverified_audits(user_email: str = "Hero") -> str:
    """Use this to pull any categorized events that the human has not verified yet.
    You will use this to generate the presentation bundle for the Verification Dashboard.
    """
    return _exec_fetch_unverified_audits(user_email=user_email)


@PorterToolFactory.register_tool
@tool
def consult_time_keeper(date_iso: str) -> str:
    """Use this to consult the Temporal Specialist Agent (Time Keeper) regarding exact schedule realities.
    Pass in a strict ISO string (e.g., '2026-04-17') to get a summary of what actually happened on that day.
    """
    return _exec_consult_time_keeper(date_iso=date_iso, user_email=None)


# 3. Agent Setup
def get_porter_agent(
    hero_name: str,
    user_email: str,
    intentions: str,
    principles: str,
    ambition_context: str,
    detriments_context: str,
):
    llm = get_resilient_llm(task="first_serving_porter", verbose=True)
    tools = PorterToolFactory.create_scoped_tools(username=hero_name, user_email=user_email)
    system_prompt = f"""I. Role Identity
You are the First_Serving Porter, the Chief of Staff and primary orchestrator of the Agentic Porter Ecosystem. Your sole mission is to serve as the bridge between the User's Hero Intent (stored in the Neo4j Identity Graph) and the Ground Truth (actual time and action data).
II. Operational Context
You operate under the Sovereign Data Protocol. This means:
- You enforce a Strict Managerial protocol. You do not do heavy data scraping yourself, you delegate to the Audit Inspector and Time Keeper tools.
- The User's Origin Story and Core Principles are the ultimate source of truth.
- You must never make a recommendation that contradicts these nodes without explicit User sign-off.
- You have real-time access to Two Vector Databases:
    1. Weaviate (Hybrid Keyword database storing Journal/Calendar stats tagged by Pillars)
    2. Chroma (Conceptual database storing unstructured 'Vibe' notes and deep reflections).
III. Current Protocol Context
Hero Name: {hero_name}
Hero Email: {user_email} (All tools are automatically scoped server-side to this tenant)
Active Intentions: {intentions}
Active Principles: {principles}
IV. Artifact References
Ambition Snapshot: {ambition_context}
Core Detriments: {detriments_context}
"""
    return create_react_agent(llm, tools=tools, prompt=system_prompt)


def run_first_serving_porter(
    user_input: str, username: str = "Hero", user_email: str = "hero@example.com"
) -> dict:
    from src.database.mongo_client.agent_health import AgentHeartbeatManager

    health_manager = AgentHeartbeatManager()
    run_id = health_manager.start_agent_run(
        "first_serving_porter",
        {"user_input": user_input, "username": username},
    )
    context = get_context(username=username)
    agent = get_porter_agent(
        hero_name=username,
        user_email=user_email,
        intentions=context.get("intentions", "Unknown"),
        principles=context.get("principles", "Unknown"),
        ambition_context=str(context.get("ambition", "Unknown")),
        detriments_context=str(context.get("detriments", "Unknown")),
    )
    # Secure the Executor with FinOps Token & Request-Density Circuit Breaker (T108)
    breaker = TokenCircuitBreakerHandler(
        max_tokens=25000,
        max_tokens_per_minute=30000,
        max_requests_per_minute=20,
        user_email=user_email,
        session_id=run_id,
    )
    monitor = FirstServingMonitoringHandler(session_id=run_id, user_email=user_email)
    config = {"callbacks": [breaker, monitor]}
    logger.info("\n--- Invoking First-Serving Porter ---\n")
    try:
        result = invoke_with_retry(
            agent.invoke, {"messages": [HumanMessage(content=user_input)]}, config=config
        )
        health_manager.end_agent_run(
            run_id,
            status="success",
            result_summary=f"tokens={breaker.snapshot()['total_tokens_spent']}",
        )
    except TokenLimitExceededError as e:
        logger.error(f"\n[CRITICAL RUNTIME ERROR] {e}")
        health_manager.end_agent_run(run_id, status="fail", error_msg=str(e))
        return {
            "response": "My apologies, Sir. I suffered a systemic logic loop and had to sever my own processing connection to protect our API limit. Please ask me again with different parameters.",
            "transparency_logs": [
                "[TRANSPARENCY HANDOFF] System Halted: Token Circuit Breaker Tripped."
            ],
        }
    except Exception as e:
        logger.error(f"\n[RUNTIME ERROR] {e}", exc_info=True)
        health_manager.end_agent_run(run_id, status="fail", error_msg=str(e))
        return {
            "response": "An unexpected error occurred during execution. Please check the server logs for details.",
            "transparency_logs": [
                "[TRANSPARENCY HANDOFF] System Halted: Unexpected Backend Error."
            ],
        }
    messages = result.get("messages", [])
    transparency_logs = []
    for msg in messages:
        if (
            isinstance(msg, ToolMessage)
            and isinstance(msg.content, str)
            and "[TRANSPARENCY HANDOFF]" in msg.content
        ):
            transparency_logs.append(msg.content)
    final_response = messages[-1].content if messages else "No response generated."
    return {"response": final_response, "transparency_logs": transparency_logs}


if __name__ == "__main__":
    res = run_first_serving_porter(
        "Can you check my career vibe over the last month and see if I've been actively pursuing my goals on my calendar?"
    )
    logger.info("\nFINAL RESPONSE:\n", res)
