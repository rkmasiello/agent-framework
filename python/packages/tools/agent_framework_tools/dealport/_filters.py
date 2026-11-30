# Copyright (c) Microsoft. All rights reserved.

"""Safe AST filter parser and parameter normalization for Dealport company queries."""

from __future__ import annotations

import ast
import math
import re
import textwrap
from collections.abc import Callable, Sequence
from inspect import getsourcelines
from typing import Any, Final
from urllib.parse import unquote_plus

from ._types import DealportSearchError

QUERY_PARAMETERS: Final[frozenset[str]] = frozenset({
    "state",
    "city",
    "cities",
    "county",
    "counties",
    "naics",
    "domain",
    "min_employees",
    "max_employees",
    "min_revenue",
    "max_revenue",
    "independent",
})
BOOLEAN_PARAMETERS: Final[frozenset[str]] = frozenset({"independent"})
INTEGER_PARAMETERS: Final[frozenset[str]] = frozenset({"min_employees", "max_employees"})
NUMBER_PARAMETERS: Final[frozenset[str]] = frozenset({"min_revenue", "max_revenue"})
LIST_PARAMETERS: Final[dict[str, str]] = {
    "city": "cities",
    "cities": "cities",
    "county": "counties",
    "counties": "counties",
    "naics": "naics",
}


def extract_callable_ast(filter_fn: Callable[..., Any]) -> ast.AST:
    """Extract a single filter expression AST from an inline/assigned lambda or function."""
    lines, start_lineno = getsourcelines(filter_fn)
    raw_source = "".join(lines)
    dedented = textwrap.dedent(raw_source)
    first_raw = next((line for line in lines if line.strip()), "")
    first_dedented = next((line for line in dedented.splitlines(True) if line.strip()), "")
    indent_offset = len(first_raw) - len(first_dedented)
    stripped = dedented.strip()

    tree: ast.AST
    try:
        eval_tree = ast.parse(stripped, mode="eval")
        if isinstance(eval_tree.body, ast.Lambda):
            return eval_tree.body
        tree = eval_tree
    except SyntaxError:
        try:
            tree = ast.parse(dedented, mode="exec")
        except SyntaxError:
            tree = ast.parse(f"_wrap({stripped})", mode="eval")

    if isinstance(tree, ast.Module) and len(tree.body) == 1 and isinstance(tree.body[0], ast.FunctionDef):
        fn_def = tree.body[0]
        stmts = [
            stmt
            for stmt in fn_def.body
            if not (
                isinstance(stmt, ast.Expr)
                and isinstance(stmt.value, ast.Constant)
                and isinstance(stmt.value.value, str)
            )
        ]
        if len(stmts) == 1 and isinstance(stmts[0], ast.Return) and stmts[0].value is not None:
            return stmts[0].value
        raise ValueError("Only single-expression filter functions are supported.")

    lambdas = [node for node in ast.walk(tree) if isinstance(node, ast.Lambda)]
    if len(lambdas) == 1:
        return lambdas[0]
    code_obj = getattr(filter_fn, "__code__", None)
    if len(lambdas) > 1 and code_obj is not None:
        positions = [
            (lineno, col)
            for lineno, _end_lineno, col, _end_col in code_obj.co_positions()
            if lineno is not None and col is not None
        ]
        matches = [
            node
            for node in lambdas
            if positions
            and all(
                (node.lineno + start_lineno - 1, node.col_offset + indent_offset)
                <= pos
                <= (
                    (node.end_lineno or node.lineno) + start_lineno - 1,
                    (node.end_col_offset or node.col_offset) + indent_offset,
                )
                for pos in positions
            )
        ]
        if matches:
            matches.sort(
                key=lambda node: (
                    (node.end_lineno or node.lineno) - node.lineno,
                    (node.end_col_offset or 0) - node.col_offset,
                )
            )
            return matches[0]
    raise ValueError("Unable to extract a unique filter lambda expression.")


def _extract_constant_value(node: ast.AST) -> str | int | float | bool:
    if isinstance(node, ast.Constant) and isinstance(node.value, (str, int, float, bool)):
        return node.value
    if (
        isinstance(node, ast.UnaryOp)
        and isinstance(node.op, (ast.USub, ast.UAdd))
        and isinstance(node.operand, ast.Constant)
        and isinstance(node.operand.value, (int, float))
        and not isinstance(node.operand.value, bool)
    ):
        return -node.operand.value if isinstance(node.op, ast.USub) else +node.operand.value
    raise ValueError(f"Unsupported literal value in filter expression: {type(node).__name__}.")


def _collect_equality_pairs(node: ast.AST, param_name: str | None) -> list[tuple[str, str | int | float | bool]]:
    if isinstance(node, ast.Lambda):
        if len(node.args.args) != 1:
            raise ValueError("Filter lambda must accept exactly one record parameter.")
        return _collect_equality_pairs(node.body, node.args.args[0].arg)

    if isinstance(node, ast.BoolOp) and isinstance(node.op, ast.And):
        pairs: list[tuple[str, str | int | float | bool]] = []
        for child in node.values:
            pairs.extend(_collect_equality_pairs(child, param_name))
        return pairs

    if isinstance(node, ast.Compare) and len(node.ops) == 1 and isinstance(node.ops[0], ast.Eq):
        left = node.left
        right = node.comparators[0]
        if isinstance(left, ast.Attribute) and isinstance(left.value, ast.Name):
            if param_name is not None and left.value.id != param_name:
                raise ValueError(f"Unexpected variable '{left.value.id}' in filter expression.")
            field_name = left.attr
            literal_val = _extract_constant_value(right)
        elif isinstance(right, ast.Attribute) and isinstance(right.value, ast.Name):
            if param_name is not None and right.value.id != param_name:
                raise ValueError(f"Unexpected variable '{right.value.id}' in filter expression.")
            field_name = right.attr
            literal_val = _extract_constant_value(left)
        else:
            raise ValueError("Filter comparison must reference a record attribute such as x.state == 'OH'.")

        if field_name not in QUERY_PARAMETERS:
            raise ValueError(f"Unsupported Dealport filter field: '{field_name}'.")
        return [(field_name, literal_val)]

    raise ValueError(f"Unsupported filter expression node: {type(node).__name__}.")


def parse_filter_item(
    filter_item: Callable[..., Any] | str,
    *,
    decode_url_encoded: bool = False,
) -> list[tuple[str, str | int | float | bool]]:
    """Parse a string lambda or Python callable into validated ``(field, value)`` pairs."""
    if isinstance(filter_item, str):
        expr = filter_item.strip()
        if not expr:
            raise ValueError("Filter expression cannot be empty.")
        expr_node: ast.AST = ast.parse(expr, mode="eval").body
    elif callable(filter_item):
        expr_node = extract_callable_ast(filter_item)
    else:
        raise TypeError(f"Unsupported filter type: {type(filter_item).__name__}.")

    pairs = _collect_equality_pairs(expr_node, param_name=None)
    if not pairs:
        raise ValueError("Filter expression did not produce any query conditions.")
    if not decode_url_encoded:
        return pairs
    return [(field, unquote_plus(value) if isinstance(value, str) else value) for field, value in pairs]


def coerce_scalar_filter_value(field: str, raw_value: str | int | float | bool) -> str | int | float | bool:
    """Validate and normalize a scalar filter value against Dealport OpenAPI types."""
    if field in BOOLEAN_PARAMETERS:
        if isinstance(raw_value, bool):
            return raw_value
        if isinstance(raw_value, str):
            lowered = raw_value.strip().lower()
            if lowered in {"1", "true", "yes"}:
                return True
            if lowered in {"0", "false", "no"}:
                return False
        raise ValueError(f"Invalid boolean value for '{field}': {raw_value!r}.")

    if field in INTEGER_PARAMETERS:
        if isinstance(raw_value, bool):
            raise ValueError(f"Invalid integer value for '{field}': {raw_value!r}.")
        parsed_int = int(raw_value.strip()) if isinstance(raw_value, str) else int(raw_value)
        if isinstance(raw_value, float) and not raw_value.is_integer():
            raise ValueError(f"'{field}' must be an integer.")
        if parsed_int < 0:
            raise ValueError(f"'{field}' must be greater than or equal to 0.")
        return parsed_int

    if field in NUMBER_PARAMETERS:
        if isinstance(raw_value, bool):
            raise ValueError(f"Invalid numeric value for '{field}': {raw_value!r}.")
        if isinstance(raw_value, str):
            cleaned_num = raw_value.strip()
            parsed_num: int | float = int(cleaned_num) if re.fullmatch(r"[+-]?\d+", cleaned_num) else float(cleaned_num)
        else:
            parsed_num = raw_value
        if not math.isfinite(parsed_num) or parsed_num < 0:
            raise ValueError(f"'{field}' must be a finite non-negative number.")
        return parsed_num

    text_val = str(raw_value).strip()
    if not text_val:
        raise ValueError(f"Filter value for '{field}' cannot be empty.")
    if field == "state":
        return text_val.upper()
    return text_val


def apply_filters(
    params: dict[str, Any],
    filters: Callable[..., Any] | str | Sequence[Callable[..., Any] | str] | None,
    *,
    decode_url_encoded: bool = False,
) -> None:
    """Parse and merge filter expressions into ``params`` or raise :class:`DealportSearchError`."""
    if filters is None:
        return
    if isinstance(filters, str) or callable(filters):
        filter_list: Sequence[Callable[..., Any] | str] = [filters]
    elif isinstance(filters, Sequence):
        filter_list = filters
    else:
        raise DealportSearchError(f"Unsupported filter type: {type(filters).__name__}.")
    for item in filter_list:
        try:
            for field, raw_val in parse_filter_item(item, decode_url_encoded=decode_url_encoded):
                if field in LIST_PARAMETERS:
                    target_field = LIST_PARAMETERS[field]
                    text = str(raw_val).strip()
                    splitter = r"[\s,]+" if target_field == "naics" else r","
                    entries = [part.strip() for part in re.split(splitter, text) if part.strip()]
                    if not entries:
                        raise ValueError(f"Filter value for '{field}' cannot be empty.")
                    existing: list[str] = list(params.get(target_field, []))
                    for entry in entries:
                        if entry not in existing:
                            existing.append(entry)
                    params[target_field] = existing
                else:
                    params[field] = coerce_scalar_filter_value(field, raw_val)
        except Exception as exc:
            raise DealportSearchError(f"Invalid filter expression {item!r}: {exc}") from exc
