"""Chat with an OpenRouter model using the OpenAI SDK."""

import argparse
import json
import os

from openai import APIError, OpenAI
from rich.console import Console
from rich.markdown import Markdown

from tools import execute_tool, tool_definitions

TOOL_LIMIT = 20
console = Console(no_color="NO_COLOR" in os.environ, markup=False, highlight=False)


class ToolLimitReached(RuntimeError):
    """Stop the current reply while keeping the chat available."""


def pretty_json(value):
    if isinstance(value, str):
        try:
            value = json.loads(value)
        except json.JSONDecodeError:
            return value
    return json.dumps(value, indent=2, ensure_ascii=False)


def print_answer(text):
    if not console.is_terminal:
        print(pretty_json(text), end="\n\n")
        return

    try:
        data = json.loads(text)
    except json.JSONDecodeError:
        console.print(Markdown(text))
    else:
        console.print_json(data=data)
    console.print()


def reply(client, model, messages, prompt):
    # conversation is the current conversation
    # we only update the messages when we are done with the model turn
    conversation = [*messages, {"role": "user", "content": prompt}]

    # run the loop until we get a response without any tool calls or we reach the tool limit
    tool_count = 0
    while True:
        response = client.responses.create(
            model=model,
            input=conversation.copy(),
            tools=tool_definitions(),
            tool_choice="none" if tool_count >= TOOL_LIMIT else "auto",
            store=False,
        )
        conversation.extend(response.output)
        calls = [item for item in response.output if item.type == "function_call"]
        if not calls:
            messages[:] = conversation
            if tool_count and response.output_text:
                console.print("\nSynthesizing tool results...\n", style="magenta")
            return response

        print_usage(response)
        limit_exceeded = False
        for call in calls:
            if tool_count >= TOOL_LIMIT:
                console.print(f"\n--- Tool skipped: {call.name} ---", style="bold red")
                output = json.dumps({"error": f"Tool-call limit reached ({TOOL_LIMIT})"})
                limit_exceeded = True
            else:
                tool_count += 1
                console.print(f"\n--- Tool {tool_count}: {call.name} ---", style="bold yellow")
                console.print(f"Arguments:\n{pretty_json(call.arguments)}", soft_wrap=True)
                output = execute_tool(call.name, call.arguments)
            console.print(f"Result:\n{pretty_json(output)}\n", soft_wrap=True)
            conversation.append({
                "type": "function_call_output",
                "call_id": call.call_id,
                "output": output,
            })
        messages[:] = conversation
        if limit_exceeded:
            raise ToolLimitReached(f"Tool-call limit reached ({TOOL_LIMIT})")


def print_usage(response):
    usage = response.usage.model_dump(exclude_none=True) if response.usage else {}
    input_details = usage.get("input_tokens_details", {})
    output_details = usage.get("output_tokens_details", {})
    cost = usage.get("cost")
    cost_text = f"${cost:.8f}" if cost is not None else "N/A"

    summary = (
        f"Input: {usage.get('input_tokens', 'N/A')} | "
        f"Output: {usage.get('output_tokens', 'N/A')} | "
        f"Reasoning: {output_details.get('reasoning_tokens', 'N/A')} | "
        f"Cached: {input_details.get('cached_tokens', 'N/A')} | "
        f"Cost: {cost_text}"
    )
    console.print(summary, style="dim", soft_wrap=True)


def chat(client, model):
    messages = []
    turn = 1
    #todo: add a system message to set the assistant's behavior
    
    console.print(f"Chatting with {model}. Type 'exit' or 'quit' to leave.\n")
    try:
        while True:
            console.print(f"\n{'=' * 20} Turn {turn} {'=' * 20}\n", style="dim")
            prompt = console.input("[bold cyan]You:[/] ").strip()
            if prompt.lower() in {"exit", "quit"}:
                break
            if not prompt:
                continue

            turn += 1
            console.print()
            try:
                response = reply(client, model, messages, prompt)
            except (APIError, ToolLimitReached) as error:
                console.print(f"Reply stopped: {error}\n", style="bold red")
                continue
            if response.output_text:
                console.print("\n--- Assistant ---", style="bold green")
                print_answer(response.output_text)
            print_usage(response)
            console.print()
    except (EOFError, KeyboardInterrupt):
        console.print()
    console.print("Goodbye.")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--model", default=os.getenv("OPENROUTER_MODEL"))
    args = parser.parse_args()

    api_key = os.getenv("OPENROUTER_API_KEY")
    if not api_key:
        parser.error("Set OPENROUTER_API_KEY in your environment or .env file")
    if not args.model:
        parser.error("Set OPENROUTER_MODEL or pass --model author/model")

    try:
        with OpenAI(
            api_key=api_key,
            base_url="https://openrouter.ai/api/v1",
            timeout=60,
        ) as client:
            chat(client, args.model)
    except (APIError, RuntimeError, OSError) as error:
        raise SystemExit(f"Chat stopped: {error}") from error


if __name__ == "__main__":
    main()
