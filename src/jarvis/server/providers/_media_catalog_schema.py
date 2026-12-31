"""Final check against the live MCP input schemas for the five supported calls."""
import math

from ..values import require


_TOOLS = ("list_canvas_workflows", "list_generation_models", "get_generation_task",
          "generate_image", "generate_video")
_META = {"title", "description", "default", "examples", "$schema", "$defs", "definitions",
         "$comment", "deprecated", "readOnly", "writeOnly"}
_SUPPORTED = _META | {"type", "$ref", "enum", "const", "anyOf", "oneOf", "allOf", "properties",
                      "required", "additionalProperties", "minLength", "maxLength",
                      "minProperties", "maxProperties", "minimum", "maximum",
                      "exclusiveMinimum", "exclusiveMaximum"}
_TYPES = {dict: "object", bool: "boolean", int: "integer", str: "string"}
_ERROR = "OmniGen 工具或参数已变化，请刷新后重新确认"


def _same(left, right):
    return type(left) is type(right) and left == right


def _bounds(schema, unit, n):
    lo, hi = schema.get("min" + unit, 0), schema.get("max" + unit, n)
    return type(lo) is int and type(hi) is int and 0 <= lo <= n <= hi


def _matches(schema, value, root, budget, depth=0):
    """Bound traversal, resolve local definitions only and fail closed on
    unsupported constraints. This compiler produces no arrays or floats."""
    budget[0] -= 1
    require(budget[0] >= 0 and depth <= 20, _ERROR)
    if type(schema) is bool:
        return schema
    require(isinstance(schema, dict) and schema.keys() <= _SUPPORTED, _ERROR)

    def check(child, v=value):
        return _matches(child, v, root, budget, depth + 1)

    if "$ref" in schema:
        ref = schema["$ref"]
        require(isinstance(ref, str), _ERROR)
        path = ref.split("/")
        require(len(path) == 3 and path[0] == "#" and path[1] in ("$defs", "definitions")
                and isinstance(root.get(path[1]), dict) and path[2] in root[path[1]], _ERROR)
        if not check(root[path[1]][path[2]]):
            return False
    for name in ("allOf", "anyOf", "oneOf"):
        if name in schema:
            branches = schema[name]
            require(isinstance(branches, list) and 0 < len(branches) <= 64, _ERROR)
            count = sum(check(branch) for branch in branches)
            if count == 0 or name == "oneOf" and count != 1 or name == "allOf" and count != len(branches):
                return False
    kind = _TYPES.get(type(value))
    if kind is None:
        return False
    if "type" in schema:
        declared = schema["type"]
        accepted = declared if isinstance(declared, list) else [declared]
        if kind not in accepted and not (kind == "integer" and "number" in accepted):
            return False
    if "const" in schema and not _same(schema["const"], value):
        return False
    if "enum" in schema:
        require(isinstance(schema["enum"], list), _ERROR)
        if not any(_same(v, value) for v in schema["enum"]):
            return False
    if kind == "string":
        return _bounds(schema, "Length", len(value))
    if kind == "integer":
        for key in ("minimum", "maximum", "exclusiveMinimum", "exclusiveMaximum"):
            if key not in schema:
                continue
            n = schema[key]
            require(type(n) is int or type(n) is float and math.isfinite(n), _ERROR)
            if not {"minimum": value >= n, "maximum": value <= n,
                    "exclusiveMinimum": value > n, "exclusiveMaximum": value < n}[key]:
                return False
    if kind == "object":
        keys, props = schema.get("required", []), schema.get("properties", {})
        require(isinstance(keys, list) and isinstance(props, dict), _ERROR)
        if not all(type(k) is str and k in value for k in keys) or not _bounds(schema, "Properties", len(value)):
            return False
        extra = schema.get("additionalProperties", True)
        return all(check(props.get(k, extra), v) for k, v in value.items())
    return True


def validate(client, tool, arguments):
    """The wire independently restricts allowed names and parameter shapes."""
    tools = getattr(client, "tools", None)
    require(isinstance(tools, dict) and tool in _TOOLS and isinstance(tools.get(tool), dict)
            and isinstance(arguments, dict), _ERROR)
    schema = tools[tool]
    require(schema.get("type") == "object" and _matches(schema, arguments, schema, [1024]), _ERROR)
