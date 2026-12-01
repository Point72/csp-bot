"""Parse a command's arguments into a pydantic model, and describe the model for /help.

A command opts in by setting ``args_model``. Its fields are filled from the
argument tokens in three ways, which can be mixed:

- positionally, in the order the fields are declared;
- as ``name=value``;
- as ``--name value``, ``--name=value``, or a bare ``--name`` for a ``bool`` field.

A ``list`` field takes every remaining positional token, or one value per
``--name``. Underscores in field names may be written as dashes.
"""

from types import NoneType, UnionType
from typing import Any, Literal, Union, get_args, get_origin

from pydantic import BaseModel, ValidationError
from pydantic.fields import FieldInfo

__all__ = ("ArgumentError", "describe_arguments", "parse_arguments", "usage_from_model")


class ArgumentError(ValueError):
    """Arguments that do not fit a command's model, one message per problem."""

    def __init__(self, errors: list[str]):
        super().__init__("; ".join(errors))
        self.errors = errors


def _base(annotation: Any) -> Any:
    """Return the annotation without ``| None``."""
    if get_origin(annotation) in (Union, UnionType):
        members = [member for member in get_args(annotation) if member is not NoneType]
        if len(members) == 1:
            return members[0]
    return annotation


def _is_list(field: FieldInfo) -> bool:
    return get_origin(_base(field.annotation)) in (list, tuple, set)


def _is_flag(field: FieldInfo) -> bool:
    return _base(field.annotation) is bool


def _label(name: str) -> str:
    return name.replace("_", "-")


def parse_arguments(model: type[BaseModel], tokens: tuple[str, ...] | list[str]) -> BaseModel:
    """Fill ``model`` from argument tokens.

    Raises:
        ArgumentError: For an unknown option, a missing option value, extra
            tokens, or any validation error from the model.
    """
    fields = model.model_fields
    names = {_label(name): name for name in fields} | {name: name for name in fields}
    values: dict[str, Any] = {}
    positional: list[str] = []
    errors: list[str] = []

    def put(name: str, value: Any) -> None:
        if _is_list(fields[name]):
            values.setdefault(name, []).append(value)
        else:
            values[name] = value

    remaining = list(tokens)
    while remaining:
        token = remaining.pop(0)
        if token.startswith("--") and len(token) > 2:
            key, has_value, value = token[2:].partition("=")
            name = names.get(key)
            if name is None:
                errors.append(f"Unknown option --{key}")
            elif has_value:
                put(name, value)
            elif _is_flag(fields[name]):
                values[name] = True
            elif remaining:
                put(name, remaining.pop(0))
            else:
                errors.append(f"--{key} needs a value")
            continue
        key, has_value, value = token.partition("=")
        if has_value and key in names:
            put(names[key], value)
        else:
            positional.append(token)

    for name, field in fields.items():
        if not positional:
            break
        if name in values or _is_flag(field):
            continue
        if _is_list(field):
            values[name], positional = positional, []
        else:
            values[name] = positional.pop(0)
    if positional:
        errors.append(f"Unexpected argument{'s' if len(positional) > 1 else ''}: {' '.join(positional)}")
    if errors:
        raise ArgumentError(errors)

    try:
        return model.model_validate(values)
    except ValidationError as exc:
        raise ArgumentError([_describe_error(error) for error in exc.errors()]) from None


def _describe_error(error: Any) -> str:
    location = [str(part) for part in error["loc"]]
    where = _label(location[0]) + "".join(f"[{part}]" for part in location[1:]) if location else "arguments"
    # A validator's own ValueError reads better without pydantic's "Value error, " prefix.
    raised = error.get("ctx", {}).get("error") if error.get("type") == "value_error" else None
    return f"{where}: {raised if raised is not None else error['msg']}"


def usage_from_model(command: str, model: type[BaseModel]) -> str:
    """Return a usage line such as ``/convert <value> <unit> [<to>] [--precise]``."""
    parts = [f"/{command}"]
    for name, field in model.model_fields.items():
        label = _label(name)
        if _is_flag(field):
            parts.append(f"[--{label}]")
            continue
        text = f"<{label}>..." if _is_list(field) else f"<{label}>"
        parts.append(text if field.is_required() else f"[{text}]")
    return " ".join(parts)


def _type_name(annotation: Any) -> str:
    annotation = _base(annotation)
    origin = get_origin(annotation)
    if origin is Literal:
        return "one of " + ", ".join(str(value) for value in get_args(annotation))
    if origin in (list, tuple, set):
        members = [member for member in get_args(annotation) if member is not Ellipsis]
        return "list of " + (_type_name(members[0]) if members else "values")
    return getattr(annotation, "__name__", str(annotation))


def describe_arguments(model: type[BaseModel]) -> list[tuple[str, str, str]]:
    """Return ``(name, details, description)`` for each field, for help text."""
    described = []
    for name, field in model.model_fields.items():
        if _is_flag(field):
            described.append((f"--{_label(name)}", "flag", field.description or ""))
            continue
        details = [_type_name(field.annotation)]
        if isinstance(field.default, (str, int, float)) and field.default != "":
            details.append(f"default {field.default}")
        elif not field.is_required():
            details.append("optional")
        described.append((_label(name), ", ".join(details), field.description or ""))
    return described
