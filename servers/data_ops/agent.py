"""LangChain agent that talks to the data_ops MCP server."""
import asyncio
import logging
import os
import sys
from pathlib import Path

logging.basicConfig(level=logging.INFO, stream=sys.stderr)
logger = logging.getLogger(__name__)

from langchain.agents import create_agent
from langchain_core.messages import AIMessage, ToolMessage
from langchain_mcp_adapters.client import MultiServerMCPClient
from langchain_ollama import ChatOllama
from langgraph.checkpoint.memory import InMemorySaver

DATA_OPS_DIR = Path(__file__).resolve().parent
# MacBook Air (24GB unified): 8B is the sweet spot for tool-calling agents.
# qwen3:14b / qwen2.5-coder:14b fit but are slow (long think + format turns).
# Override: DATA_OPS_OLLAMA_MODEL=phi3:mini python agent.py "..."
OLLAMA_MODEL = os.environ.get("DATA_OPS_OLLAMA_MODEL", "llama3.1:8b")
SYSTEM_PROMPT = (
    "You are an ops assistant for an Airflow/Snowflake/Salesforce data pipeline. "
    "When the user asks about DAG runs, task instances, or triggers a run "
    "without naming a DAG, omit dag_id so the configured default DAG is used "
    "— never ask the user to specify it. "
    "Use the available tools to answer questions about DAG runs, task "
    "instances, Salesforce bulk job logs, and pod health, and to trigger "
    "DAG runs or open/close the Airflow UI port-forward. When the user asks "
    "to rerun/retry/replay the last run, call rerun_last_dag (reuses that "
    "run's conf). When triggering a brand-new sync DAG run without specific "
    "entdate_from/entdate_to values, pass conf={} to use the pipeline's "
    "existing watermark. "
    "When the user asks to import Airflow configs / connections / variables, "
    "or to trigger airflow_configs_import on local minikube, call "
    "trigger_airflow_configs_import — do NOT use the EKS trigger_dag tool for that. "
    "For any other DAG on local minikube Airflow, call trigger_local_dag. "
    "When the user asks why a local DAG failed/stuck or wants error logs for a "
    "local DAG id (e.g. airflow_configs_import), call local_dag_error_logs."
)


def _progress(msg: str) -> None:
    """User-visible progress on stderr (stdout is reserved for the final answer)."""
    print(f"[data_ops] {msg}", file=sys.stderr, flush=True)


def build_llm() -> ChatOllama:
    try:
        return ChatOllama(model=OLLAMA_MODEL, validate_model_on_init=True, temperature=0)
    except Exception as e:
        sys.exit(
            f"Could not reach Ollama model '{OLLAMA_MODEL}': {e}\n"
            f"Make sure Ollama is running and the model is pulled: "
            f"ollama pull {OLLAMA_MODEL}"
        )


async def build_agent():
    _progress(f"Loading model `{OLLAMA_MODEL}` and MCP tools…")
    llm = build_llm()
    client = MultiServerMCPClient(
        {
            "data_ops": {
                "command": "uv",
                "args": ["run", "--directory", str(DATA_OPS_DIR), "python", "server.py"],
                "transport": "stdio",
                "env": dict(os.environ),
            }
        }
    )
    tools = await client.get_tools()
    _progress(f"Ready — tools: {', '.join(t.name for t in tools)}")
    return create_agent(
        model=llm,
        tools=tools,
        system_prompt=SYSTEM_PROMPT,
        checkpointer=InMemorySaver(),
    )


def _log_new_messages(messages: list, seen: int) -> int:
    for msg in messages[seen:]:
        if isinstance(msg, AIMessage):
            if msg.tool_calls:
                for tc in msg.tool_calls:
                    name = tc.get("name", "?")
                    args = tc.get("args", {})
                    _progress(f"LLM → tool `{name}`({args})")
            elif msg.content:
                _progress("LLM writing final answer…")
        elif isinstance(msg, ToolMessage):
            name = getattr(msg, "name", None) or "?"
            n = len(str(msg.content or ""))
            _progress(f"Tool `{name}` finished ({n} chars)")
    return len(messages)


async def ask(agent, thread_id: str, prompt: str) -> str:
    _progress(f"Prompt: {prompt}")
    _progress(f"Asking `{OLLAMA_MODEL}` (tool-call round)…")
    final_state = None
    seen = 0
    async for state in agent.astream(
        {"messages": [{"role": "user", "content": prompt}]},
        {"configurable": {"thread_id": thread_id}},
        stream_mode="values",
    ):
        final_state = state
        seen = _log_new_messages(state.get("messages", []), seen)
    if not final_state or not final_state.get("messages"):
        return ""
    return final_state["messages"][-1].content


async def run_one_shot(prompt: str) -> None:
    agent = await build_agent()
    print(await ask(agent, "one-shot", prompt))
    _progress("Done.")


async def run_repl() -> None:
    agent = await build_agent()
    thread_id = "repl-session"
    print("data_ops agent ready. Ctrl-C or 'exit' to quit.", flush=True)
    while True:
        try:
            prompt = input("> ").strip()
        except (EOFError, KeyboardInterrupt):
            print()
            break
        if not prompt:
            continue
        if prompt.lower() in ("exit", "quit"):
            break
        print(await ask(agent, thread_id, prompt))


def main() -> None:
    if len(sys.argv) > 1:
        asyncio.run(run_one_shot(" ".join(sys.argv[1:])))
    else:
        asyncio.run(run_repl())


if __name__ == "__main__":
    main()
