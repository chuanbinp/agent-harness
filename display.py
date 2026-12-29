"""Terminal rendering for answers, tool data, usage, and patch summaries."""

import json
import os

from rich.console import Console
from rich.markdown import Markdown

console = Console(no_color="NO_COLOR" in os.environ, markup=False, highlight=False)


def pretty_json(value):
    if isinstance(value, str):
        try:
            value = json.loads(value)
        except json.JSONDecodeError:
            return value
    return json.dumps(value, indent=2, ensure_ascii=False)


def print_tool_result(output):
    if isinstance(output, list):
        output = "\n".join(part["text"] for part in output if part["type"] == "input_text")
    console.print(f"Result:\n{pretty_json(output)}\n", soft_wrap=True)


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


def print_response(response, title, style, *, text=None):
    text = response.output_text if text is None else text
    if text:
        console.print(f"\n--- {title} ---", style=style)
        print_answer(text)
    print_usage(response)


def print_file_changes(before, after):
    print("Patch files:")
    for name in sorted(before.keys() | after.keys()):
        if name not in before:
            status = "Added"
        elif name not in after:
            status = "Deleted"
        elif after[name] != before[name]:
            status = "Modified"
        else:
            continue
        print(f"  {status:<8} {name!r}")
