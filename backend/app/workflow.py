"""The path every question takes: four fixed steps joined with LangGraph.

    parse_route ──> sql_tool ──> number_checker_synthesize        route SQL
    parse_route ──> hybrid_rag ──> number_checker_synthesize      route RAG
    parse_route ──> sql_tool ──> hybrid_rag ──> number_checker_synthesize   route HYBRID

The order is decided by ordinary `if` statements on the route. The language model is called at
most twice, never chooses a step and never calls a tool, so a question cannot loop.

Each step is a function that takes the state so far and returns the keys it adds.
"""

import logging
import operator
from datetime import datetime
from functools import partial
from typing import Annotated, TypedDict

from langgraph.graph import END, START, StateGraph

from app import answers, extraction, queries, tools
from app.checker import check
from app.clock import last_completed_day, today_in_india
from app.gateway import Gateway, GatewayError, Reply
from app.schemas import AQI_SOURCE, WEATHER_SOURCE

logger = logging.getLogger("uvicorn.error")

MAX_ANSWER_CHARS = 600


class State(TypedDict, total=False):
    # Given by the caller.
    question: str
    user: str  # for the gateway's rate limit
    now: datetime
    # Added by parse_route.
    form: extraction.Extraction | None
    # Added by any step that finds the question cannot be answered. A key of FIXED_ANSWERS.
    reason: str | None
    # Added by sql_tool: the only numbers and dates an answer may use.
    facts: dict | None
    # Added by hybrid_rag: passages quoted from the official document.
    passages: list[str]
    # Added by number_checker_synthesize.
    answer: str
    written_by: str  # "llm", "template" or "fixed"
    rejected: list[str]  # what the checker found wrong with the model's sentence
    # These two grow as the steps run: each step's list is added to the end.
    steps: Annotated[list[str], operator.add]
    llm_calls: Annotated[list[dict], operator.add]


def build_workflow(db, gateway: Gateway):
    """Join the four steps. Called once at start-up; the result is used for every question."""
    graph = StateGraph(State)
    graph.add_node("parse_route", partial(parse_route, db=db, gateway=gateway))
    graph.add_node("sql_tool", partial(sql_tool, db=db))
    graph.add_node("hybrid_rag", hybrid_rag)
    graph.add_node(
        "number_checker_synthesize", partial(number_checker_synthesize, db=db, gateway=gateway)
    )

    graph.add_edge(START, "parse_route")
    graph.add_conditional_edges(
        "parse_route", after_parse_route, ["sql_tool", "hybrid_rag", "number_checker_synthesize"]
    )
    graph.add_conditional_edges(
        "sql_tool", after_sql_tool, ["hybrid_rag", "number_checker_synthesize"]
    )
    graph.add_edge("hybrid_rag", "number_checker_synthesize")
    graph.add_edge("number_checker_synthesize", END)
    return graph.compile()


def after_parse_route(state: State) -> str:
    if state.get("reason"):
        return "number_checker_synthesize"
    return "hybrid_rag" if state["form"].route == "RAG" else "sql_tool"


def after_sql_tool(state: State) -> str:
    if state["form"].route == "HYBRID" and not state.get("reason"):
        return "hybrid_rag"
    return "number_checker_synthesize"


# --- Step 1: understand the question --------------------------------------------------------


async def parse_route(state: State, *, db, gateway: Gateway) -> dict:
    """Ask the model to fill in the form. A reply that is not exactly the form is refused."""
    today = today_in_india(state["now"])
    cities = [city["slug"] for city in await queries.list_cities(db)]
    reply = await gateway.complete(
        extraction.messages(state["question"], today, cities),
        user=state["user"],
        cache_key=extraction.cache_key(state["question"], today),
        json_mode=True,
    )
    update = {"steps": ["parse_route"], "llm_calls": [_call("parse_route", reply)]}
    try:
        return update | {"form": extraction.parse(reply.text)}
    except ValueError as error:
        logger.warning("Extraction refused: %s", error)
        return update | {"form": None, "reason": "extraction_invalid"}


# --- Step 2: fetch the facts ----------------------------------------------------------------


async def sql_tool(state: State, *, db) -> dict:
    try:
        facts = await tools.run(db, state["form"], last_completed_day(state["now"]))
    except tools.CannotAnswer as cannot:
        return {"steps": ["sql_tool"], "reason": cannot.reason}
    return {"steps": ["sql_tool"], "facts": facts}


# --- Step 3: search the official document ---------------------------------------------------


async def hybrid_rag(state: State) -> dict:
    """Milestone 4 will search the CPCB document here, using `state["form"].search_query`.

    Until then nothing is ever found, so a document question gets "Not found in official
    documents" and never an answer from the model's memory.
    """
    return {"steps": ["hybrid_rag"], "passages": []}


# --- Step 4: write the answer and check it --------------------------------------------------


async def number_checker_synthesize(state: State, *, db, gateway: Gateway) -> dict:
    """The model's sentence if it passes the checker, else the template, else a fixed sentence."""
    update = {"steps": ["number_checker_synthesize"]}
    facts, passages = state.get("facts"), state.get("passages", [])
    reason = state.get("reason")
    if reason is None and facts is None:
        reason = "not_in_documents"  # route RAG, and the search found nothing
    if reason:
        return update | await _fixed(db, state, reason)

    sentence, written_by, rejected = answers.template(facts), "template", []
    try:
        reply = await gateway.complete(
            answers.phrase_messages(facts),
            user=state["user"],
            cache_key=answers.phrase_cache_key(facts),
        )
    except GatewayError as error:
        # The facts are already here, so a model that is down or rate limited costs nothing
        # but the wording.
        logger.warning("Phrasing skipped, using the template: %r", error)
    else:
        update["llm_calls"] = [_call("number_checker_synthesize", reply)]
        # A stored reply is checked exactly like a fresh one: the data may have changed since.
        rejected = check(reply.text, facts, passages)
        if len(reply.text) > MAX_ANSWER_CHARS:
            rejected.append("the answer is too long")
        if rejected:
            logger.warning("Checker rejected the model's sentence: %s", rejected)
        else:
            sentence, written_by = reply.text.strip(), "llm"

    # The template is checked too. If it ever fails, that is a bug, and we still do not guess.
    if written_by == "template" and check(sentence, facts, passages):
        return update | await _fixed(db, state, "checker_failed") | {"rejected": rejected}

    return update | {
        "answer": sentence + answers.notes(facts, state["form"].route, bool(passages)),
        "written_by": written_by,
        "rejected": rejected,
    }


async def _fixed(db, state: State, reason: str) -> dict:
    cities = [city["name"] for city in await queries.list_cities(db)]
    answer = answers.fixed_answer(reason, cities, last_completed_day(state["now"]))
    return {"answer": answer, "written_by": "fixed", "reason": reason, "facts": None}


def _call(step: str, reply: Reply) -> dict:
    return {
        "step": step,
        "provider": reply.provider,
        "model": reply.model,
        "cached": reply.cached,
        "input_tokens": reply.input_tokens,
        "output_tokens": reply.output_tokens,
        "cost_usd": reply.cost_usd,
        "latency_ms": reply.latency_ms,
    }


def source_for(facts: dict | None) -> str | None:
    if facts is None:
        return None
    return AQI_SOURCE if facts["tool"].startswith("aqi") else WEATHER_SOURCE
