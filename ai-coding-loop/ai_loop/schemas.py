"""JSON schemas for the agents' final answers.

Written in the strict subset every CLI accepts (Codex's --output-schema uses
OpenAI strict structured outputs): every object lists all its properties as
required, sets additionalProperties to false, and uses no nullable types.
"""

SEVERITIES = ("critical", "major", "minor")

DIMENSIONS = (
    ("correctness", "Logic errors, unhandled edge cases, crashes, wrong results."),
    ("requirements", "Does the change fully implement the feature request? Anything missing, or out of scope?"),
    ("security", "Injection, unsafe input handling, secrets in code, unsafe defaults, path traversal."),
    ("tests", "Are there tests for the feature and its edge cases? Do they pass? Are they meaningful?"),
    ("performance", "Needless inefficiency that matters at realistic sizes."),
    ("maintainability", "Readability, structure, error handling, consistency with the existing codebase."),
)
DIMENSION_NAMES = tuple(name for name, _ in DIMENSIONS) + ("other",)

CRITIC_SCHEMA = {
    "type": "object",
    "additionalProperties": False,
    "required": ["summary", "verdict", "findings"],
    "properties": {
        "summary": {"type": "string", "description": "One to three sentences on the overall state of the change."},
        "verdict": {"type": "string", "enum": ["approve", "request_changes"]},
        "findings": {
            "type": "array",
            "items": {
                "type": "object",
                "additionalProperties": False,
                "required": ["severity", "dimension", "file", "line", "title", "details", "suggestion"],
                "properties": {
                    "severity": {"type": "string", "enum": list(SEVERITIES)},
                    "dimension": {"type": "string", "enum": list(DIMENSION_NAMES)},
                    "file": {"type": "string", "description": "Repository-relative path, or empty if not file-specific."},
                    "line": {"type": "integer", "description": "1-based line number, or 0 if unknown."},
                    "title": {"type": "string", "description": "Short statement of the problem."},
                    "details": {"type": "string", "description": "Why it is a problem, with a concrete failure scenario."},
                    "suggestion": {"type": "string", "description": "How to fix it."},
                },
            },
        },
    },
}

MAIN_SCHEMA = {
    "type": "object",
    "additionalProperties": False,
    "required": ["summary", "files_changed", "tests_run", "finding_responses"],
    "properties": {
        "summary": {"type": "string", "description": "What you changed in this iteration."},
        "files_changed": {"type": "array", "items": {"type": "string"}},
        "tests_run": {"type": "string", "description": "Tests you ran and their result, or 'none'."},
        "finding_responses": {
            "type": "array",
            "items": {
                "type": "object",
                "additionalProperties": False,
                "required": ["id", "status", "note"],
                "properties": {
                    "id": {"type": "string"},
                    "status": {"type": "string", "enum": ["fixed", "partially_fixed", "declined"]},
                    "note": {"type": "string", "description": "What you did, or why you declined."},
                },
            },
        },
    },
}


def validate(data: object, schema: dict, path: str = "answer") -> list:
    """Check data against the subset of JSON Schema used above. Returns a list of problems.

    Needed because an agent that skips structured output falls back to free text, and a
    JSON snippet quoted in a review must not be mistaken for the answer.
    Extra properties are tolerated; missing ones are not.
    """
    kind = schema.get("type")
    types = {"object": dict, "array": list, "string": str, "integer": int}
    if kind in types and (not isinstance(data, types[kind]) or (kind == "integer" and isinstance(data, bool))):
        return [f"{path} should be {kind}"]
    if "enum" in schema and data not in schema["enum"]:
        return [f"{path} should be one of {schema['enum']}"]
    problems = []
    if kind == "object":
        for key in schema.get("required", []):
            if key not in data:
                problems.append(f"{path}.{key} is missing")
            elif key in schema.get("properties", {}):
                problems += validate(data[key], schema["properties"][key], f"{path}.{key}")
    elif kind == "array" and "items" in schema:
        for i, item in enumerate(data):
            problems += validate(item, schema["items"], f"{path}[{i}]")
    return problems
