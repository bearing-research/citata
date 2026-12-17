"""问答: a model answers with citata's MCP tools. The agent loop, tool calls and retries are Pydantic AI's; this
module only builds the agent, records what the tools did, and checks every quotation against citata afterwards
(a rule, not a model). The model is any OpenAI-compatible endpoint (TRIAL_MODEL_BASE_URL)."""

from __future__ import annotations

import asyncio
import datetime as dt
import json
import os
from collections.abc import Awaitable, Callable
from decimal import Decimal
from typing import Any

from fastmcp.client import Client
from pydantic import BaseModel, Field
from pydantic_ai import Agent, ModelRetry, RunContext, UsageLimits
from pydantic_ai.mcp import MCPToolset, StdioTransport
from pydantic_ai.messages import (
    ERROR_OUTCOMES,
    ModelMessage,
    ModelMessagesTypeAdapter,
    ModelRequest,
    ModelResponse,
    ToolCallPart,
    ToolReturnPart,
)
from pydantic_ai.models import Model
from pydantic_ai.usage import RunUsage

from citata_trial.config import Settings
from citata_trial.kb import KB


class RunIncomplete(Exception):
    """The model run ended without an answer."""


# never the model's key; libpq's connection settings (PGPASSWORD too), so a CITATA_DSN that leaves them to the
# environment works for the MCP subprocess as it does for the app
ENV_PASSED = (
    "PATH",
    "HOME",
    "LANG",
    "LC_ALL",
    "TZ",
    "PGHOST",
    "PGPORT",
    "PGUSER",
    "PGDATABASE",
    "PGSERVICE",
    "PGPASSFILE",
    "PGPASSWORD",
    "PGSSLMODE",
    "PGSSLROOTCERT",
)
MIN_QUOTE = 4  # characters, white space aside: a shorter "quotation" is found anywhere and proves nothing
TOOLS = (
    "search_provisions",
    "expand_question",
    "read_provision",
    "list_versions",
    "list_related",
)  # the calls shown as steps
OUTPUT_RETRIES = 2  # times a refused answer is sent back to the model
# the last model calls of an answer are kept for answering (an answer and its retries): from then on the model has no
# knowledge-base tools and is told to answer from what it has read
KEPT_FOR_ANSWER = OUTPUT_RETRIES + 1


class Cite(BaseModel):
    ref: str = Field(description="the citation exactly as the tool returned it")
    quote: str = Field(description="words copied exactly from that provision's text")


class Reply(BaseModel):
    text: str = Field(description="the answer, citations marked [1], [2]")
    citations: list[Cite] = Field(default_factory=list)


def build_model(s: Settings) -> Model:
    from pydantic_ai.models.openai import OpenAIChatModel
    from pydantic_ai.providers.openai import OpenAIProvider

    provider = OpenAIProvider(base_url=s.model_base_url, api_key=s.model_api_key)
    # A profile set here is merged over the provider's own profile for the model, so only these keys change. The
    # reply limit goes as max_tokens, which every OpenAI-compatible server reads; OpenAI's newer max_completion_tokens
    # is ignored or refused by many (DeepSeek, vLLM, Ollama, OpenRouter)
    profile: dict = {"openai_chat_supports_max_completion_tokens": False}
    if not s.forced_tool_choice:
        profile["supports_forced_tool_choice"] = False
    return OpenAIChatModel(s.model, provider=provider, profile=profile)


def usage_dict(u: RunUsage, price: tuple[Decimal, Decimal] | None) -> dict:
    """What a run used: model calls, tokens, and the cost in USD as text (from price, USD per million input and
    output tokens, when given; else Pydantic AI's own estimate; absent when neither knows the model)."""
    out: dict[str, Any] = {"requests": u.requests, "input_tokens": u.input_tokens, "output_tokens": u.output_tokens}
    if price is not None:
        cost: Decimal | None = (u.input_tokens * price[0] + u.output_tokens * price[1]) / 1_000_000
    else:
        cost = u.cost
    if cost is not None:
        out["cost"] = format(cost, "f")  # never in exponent notation, which a small Decimal prints in
    return out


def toolset(s: Settings, person: str, as_of: dt.date) -> MCPToolset:
    """citata's MCP server for one answer, started as the tester for the question's date."""
    env = {k: os.environ[k] for k in ENV_PASSED if k in os.environ} | {"CITATA_DSN": s.kb_dsn}
    args = ["mcp", "--person", person, "--as-of", as_of.isoformat(), "--expand"]  # the trial tries expand_question too
    # keep_alive=False: the subprocess ends with the answer, not whenever the transport is garbage collected
    transport = StdioTransport(s.citata_cmd, args, env=env, keep_alive=False)
    return MCPToolset(Client(transport), max_retries=2)


def read_citations(messages: list[ModelMessage]) -> set[str]:
    """The provisions whose whole text a tool returned to the model: read_provision's, its context included, and the search
    and expansion hits that carry `text` (a short provision comes whole; a snippet alone is not read)."""
    out: set[str] = set()
    for m in messages:
        if not isinstance(m, ModelRequest):
            continue
        for part in m.parts:
            if not isinstance(part, ToolReturnPart) or part.outcome in ERROR_OUTCOMES:
                continue
            got = _result_dict(part.content) or {}
            if part.tool_name == "read_provision":
                whole = [got, *got.get("context", [])]
            elif part.tool_name in ("search_provisions", "expand_question"):
                found = [*got.get("hits", []), *got.get("references", [])]  # expand_question returns both
                whole = [h for h in found if isinstance(h, dict) and isinstance(h.get("text"), str)]
            else:
                continue
            for p in whole:
                if isinstance(p, dict) and isinstance(p.get("citation"), str):
                    out.add(p["citation"])
    return out


def _result_dict(content: Any) -> dict | None:
    if isinstance(content, dict):
        return content
    if isinstance(content, str):
        try:
            out = json.loads(content)
        except ValueError:
            return None
        return out if isinstance(out, dict) else None
    return None


async def run(
    s: Settings,
    model: Model,
    kb: KB,
    person: str,
    as_of: dt.date,
    prompt: str,
    history: list | None,
    on_step: Callable[[dict], Awaitable[None]],
    instructions: str,
    on_usage: Callable[[dict, str | None], Awaitable[None]] | None = None,
    answer_now_text: str = "",
) -> dict:
    """Answer one prompt. on_step gets each tool call as it happens ({tool, query|seeds|ref, hits?, error?}), on_usage
    what the run has used after each model call (usage_dict) and the model name the provider reported. Returns {text,
    citations, messages, usage, model}; each citation is checked against citata (resolves, quote_found); model is the
    name the provider gave in its last reply (it may differ from the name asked for, e.g. a dated version behind an
    undated name), None if it gave none. answer_now_text is added to the instructions for the last calls, when the
    knowledge base's tools are withdrawn."""
    agent = Agent(model, output_type=Reply, instructions=instructions, retries={"tools": 1, "output": OUTPUT_RETRIES})
    last_calls = max(1, s.max_model_calls - KEPT_FOR_ANSWER)  # from this many calls made on, the model must answer

    def answering(ctx: RunContext) -> bool:
        return ctx.usage.requests >= last_calls

    @agent.instructions
    def answer_now(ctx: RunContext) -> str | None:
        return answer_now_text if answering(ctx) else None

    sent_back = False  # whether this answer's citations have been sent back once to be read

    @agent.output_validator
    async def read_first(ctx: RunContext, reply: Reply) -> Reply:
        """Once per answer, send back citations of provisions the model has seen only in search snippets: a snippet
        is cut, and the words left out may be the exception. What is still unread after that is marked, not refused."""
        nonlocal sent_back
        if sent_back or answering(ctx):  # nothing more can be read once the tools are gone
            return reply
        read = read_citations(ctx.messages)
        unread = await asyncio.to_thread(lambda: unread_refs(kb, person, as_of, [c.ref for c in reply.citations], read))
        if unread:
            sent_back = True
            raise ModelRetry(
                "You cited provisions whose whole text you have not read: "
                + ", ".join(unread)
                + ". Read each with read_provision, then answer again, citing only what the text you read supports."
            )
        return reply

    calls: dict[str, dict] = {}
    seen_requests = 0
    async with agent.iter(
        prompt,
        message_history=ModelMessagesTypeAdapter.validate_python(history) if history else None,
        # the knowledge base's tools are withdrawn for the last calls, so a long search ends in an answer, not a failure
        toolsets=[toolset(s, person, as_of).filtered(lambda ctx, _tool: not answering(ctx))],
        usage_limits=UsageLimits(request_limit=s.max_model_calls),
        model_settings={"max_tokens": s.max_tokens} if s.max_tokens else None,
    ) as run_:
        async for node in run_:
            used = run_.usage
            if on_usage is not None and used.requests != seen_requests:  # a model call has finished
                seen_requests = used.requests
                await on_usage(usage_dict(used, s.model_price), answered_by(run_.new_messages()))
            if Agent.is_call_tools_node(node):
                for part in node.model_response.parts:
                    if isinstance(part, ToolCallPart) and part.tool_name in TOOLS:
                        args = part.args_as_dict()
                        step = {"tool": part.tool_name}
                        if args.get("as_of"):  # the model asked about another day than the question's
                            step["as_of"] = str(args["as_of"])
                        if part.tool_name == "search_provisions":
                            step["query"] = str(args.get("query", ""))
                        elif part.tool_name == "expand_question":
                            seeds = args.get("seeds")
                            seeds = [seeds] if isinstance(seeds, str) else seeds  # one seed not in a list
                            step["seeds"] = [str(x) for x in seeds] if isinstance(seeds, list) else []
                        elif "ref" in args:
                            step["ref"] = str(args["ref"])
                        calls[part.tool_call_id] = step
            elif Agent.is_model_request_node(node):
                for part in node.request.parts:
                    if not isinstance(part, ToolReturnPart) or part.tool_call_id not in calls:
                        continue
                    step = calls.pop(part.tool_call_id)
                    if (
                        part.outcome in ERROR_OUTCOMES
                    ):  # the tool refused or failed, e.g. a citation that does not exist
                        step["error"] = True
                        await on_step(step)
                        continue
                    out = _result_dict(part.content)
                    if step["tool"] == "search_provisions" and out is not None:
                        step["hits"] = [h.get("citation") for h in out.get("hits", []) if isinstance(h, dict)]
                        step["match_mode"] = out.get("match_mode")
                        step["truncated"] = out.get("truncated")
                    elif step["tool"] == "expand_question" and out is not None:
                        found = [*out.get("references", []), *out.get("hits", [])]
                        step["hits"] = [h.get("citation") for h in found if isinstance(h, dict)]
                    await on_step(step)
        result = run_.result
    if result is None:
        raise RunIncomplete("the run ended without a result")
    reply: Reply = result.output
    read = read_citations(result.all_messages())
    return {
        "text": reply.text,
        "citations": await asyncio.to_thread(
            lambda: [check(kb, person, as_of, c.ref, c.quote, read) for c in reply.citations]
        ),
        "messages": json.loads(ModelMessagesTypeAdapter.dump_json(result.all_messages())),
        "usage": usage_dict(result.usage, s.model_price),
        "model": answered_by(result.new_messages()),
    }


def answered_by(messages: list) -> str | None:
    """The model name the provider reported in the last of these replies that names one."""
    for m in reversed(messages):
        if isinstance(m, ModelResponse) and m.model_name:
            return m.model_name
    return None


def unread_refs(kb: KB, person: str, as_of: dt.date, refs: list[str], read: set[str]) -> list[str]:
    """The refs that resolve to a provision the model has not read whole (a ref that does not resolve is left to
    check, which reports it)."""
    out = []
    for ref in dict.fromkeys(refs):
        if ref in read:
            continue
        c = kb.check(person, as_of, ref, None)
        if c.get("resolves") and c.get("citation") not in read:
            out.append(ref)
    return out


def check(kb: KB, person: str, as_of: dt.date, ref: str, quote: str, read: set[str] = frozenset()) -> dict:
    """A citation as the model gave it, checked by citata: does it resolve, is the quote in the provision, and did
    the model read the provision's whole text (read_provision) or only a search snippet, and was the version cited in force
    on the question's day (the model can reach others: read_provision names the version that replaced the one it read)."""
    c = kb.check(person, as_of, ref, quote)
    found = c.get("quote_found") and len("".join(quote.split())) >= MIN_QUOTE
    out = {"ref": ref, "quote": quote, "resolves": c.get("resolves", False), "quote_found": bool(found)}
    if out["resolves"]:
        p = kb.get(person, as_of, c["citation"])
        out |= {
            "read": c["citation"] in read,
            "in_force": c.get("in_force_on", True),
            "citation": c["citation"],
            "title": p["work"]["title"],
            "heading_path": p["heading_path"],
            "text": p["text"],
        }
    else:
        out["problem"] = c.get("problem")
    return out
