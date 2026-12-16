"""Tool-return labeling, exact inclusive anchors, and append-only originals."""

from copy import copy

import tiktoken

OMISSION_MARKER = "\n\n[... omitted original text ...]\n\n"


def text_tokens(text):
    return len(tiktoken.get_encoding("o200k_base").encode_ordinary(text))


def text_body(item):
    """One text view for a whole native result; media remains in its wire item."""
    output = item["output"]
    if isinstance(output, str):
        return output
    return "\n".join(block["text"] for block in output if block.get("type") == "input_text")


def text_projection_supported(item):
    output = item["output"]
    return isinstance(output, str) or all(block.get("type") == "input_text" for block in output)


def render_ranges(raw, ranges):
    parts, previous_end = [], None
    for interval in ranges:
        if previous_end is not None and interval["start"] > previous_end:
            parts.append(OMISSION_MARKER)
        parts.append(raw[interval["start"] : interval["end"]])
        previous_end = interval["end"]
    return "".join(parts)


def locate_spans(raw, anchors):
    """Resolve ordered, nonoverlapping inclusive pairs, requiring uniqueness.

    For each pair enumerate matches at/after the previous interval's end. Both
    full anchors must fit in the interval. More than one (start,end) is ambiguous,
    including one start with repeated end anchors. No nearest/first-match guess
    is made; later pairs do not disambiguate an earlier pair.
    """
    if not isinstance(anchors, list) or not anchors:
        return [], {"type": "invalid_anchors", "detail": "Expected nonempty anchor pairs."}
    ranges, cursor = [], 0
    for number, pair in enumerate(anchors):
        if (
            not isinstance(pair, (list, tuple))
            or len(pair) != 2
            or any(not isinstance(a, str) or not a for a in pair)
        ):
            return [], {
                "type": "invalid_anchors",
                "span": number,
                "detail": "Both anchors must be nonempty strings.",
            }
        left, right = pair
        matches = []
        a = raw.find(left, cursor)
        while a >= 0:
            b = raw.find(right, a)
            while b >= 0:
                end = b + len(right)
                if end >= a + len(left):
                    matches.append({"start": a, "end": end})
                    if len(matches) == 2:
                        return [], {
                            "type": "ambiguous_anchors",
                            "span": number,
                            "candidate_ranges": matches,
                            "detail": "Multiple ordered matches; use longer anchors.",
                        }
                b = raw.find(right, b + 1)
            a = raw.find(left, a + 1)
        if not matches:
            return [], {
                "type": "unmatched_or_out_of_order_anchors",
                "span": number,
                "search_start": cursor,
            }
        ranges.append(matches[0])
        cursor = matches[0]["end"]
    return ranges, None


def format_tool_output(item, source_id):
    """Label a return while preserving its original text and media blocks."""
    marker = f"Tool output (source: {source_id}):\n"
    changed = copy(item)
    if not text_projection_supported(item):
        changed["output"] = [{"type": "input_text", "text": marker}, *item["output"]]
        return changed
    if isinstance(item["output"], str):
        changed["output"] = marker + item["output"]
    elif item["output"]:
        changed["output"] = [
            {**item["output"][0], "text": marker + item["output"][0]["text"]},
            *item["output"][1:],
        ]
    else:
        changed["output"] = [{"type": "input_text", "text": marker}]
    return changed
