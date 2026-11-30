import logging
from dataclasses import dataclass
from typing import Literal

import sqlglot
from sqlglot import exp
from sqlglot.errors import ParseError, SqlglotError
from sqlglot.optimizer.scope import Scope, traverse_scope

from retail_agent.domain.policy import AllBrands, Brands, Policy
from retail_agent.domain.schema import (
    CATALOG,
    DATASET,
    HIDDEN_FROM_BRAND_SCOPE,
    PII_COLUMNS,
    VISIBLE_COLUMNS,
    visible_columns,
)

logger = logging.getLogger(__name__)
logging.getLogger("sqlglot").addFilter(
    lambda record: "Falling back to parsing as a 'Command'" not in record.getMessage()
)

DIALECT = "bigquery"
BUILTIN_NAMESPACES = frozenset({"HLL_COUNT"})
# Anything else attached to a table node (PIVOT, TABLESAMPLE, a parenthesised join) would be
# lost when the node is replaced.
PLAIN_TABLE_ARGS = frozenset({"this", "db", "catalog", "alias"})
GUARDED = "guarded"
CTE_REFERENCE = "cte_reference"


RejectCode = Literal[
    "sql_error",
    "multiple_statements",
    "not_select",
    "pii_column",
    "hidden_column",
    "function_not_allowed",
    "table_function",
    "table_not_allowed",
    "unsupported_construct",
    "guard_error",
]
UNPARSABLE = "The query could not be parsed as BigQuery SQL"


@dataclass(frozen=True)
class AllowedQuery:
    sql: str


@dataclass(frozen=True)
class Rejected:
    code: RejectCode
    message: str


class _Reject(Exception):
    def __init__(self, code: RejectCode, message: str) -> None:
        super().__init__(message)
        self.verdict = Rejected(code, message)


def check(sql: str, policy: Policy) -> AllowedQuery | Rejected:
    try:
        query = _parse(sql)
        _check_columns(query, policy)
        _check_functions(query)
        _replace_tables(query, policy)
        _drop_dataset_path_from_columns(query)
        _require_no_other_tables(query)
        _apply_row_limit(query, policy.row_limit)
        # BigQuery runs the checked tree and nothing else, so the model's comments are left out.
        return AllowedQuery(query.sql(dialect=DIALECT, comments=False))
    except _Reject as reject:
        return reject.verdict
    except Exception:
        logger.exception("sql_guard failed on a query it could not handle")
        return Rejected(
            "guard_error",
            "The query uses a construct that cannot be verified. Rewrite it in a simpler form.",
        )


def _parse(sql: str) -> exp.Query:
    unparsable = _Reject("sql_error", f"{UNPARSABLE}.")
    try:
        statements = [s for s in sqlglot.parse(sql, read=DIALECT) if s is not None]
    except ParseError as error:
        place = error.errors[0]
        where = f"near line {place['line']}, column {place['col']}"
        raise _Reject("sql_error", f"{UNPARSABLE} {where}.") from None
    except SqlglotError:
        raise unparsable from None

    if not statements:
        raise unparsable
    if len(statements) > 1:
        raise _Reject("multiple_statements", "Send exactly one SELECT statement.")

    statement = statements[0]
    if not isinstance(statement, exp.Query) or statement.find(exp.Into):
        raise _Reject("not_select", "Only SELECT statements are allowed.")
    if isinstance(statement, exp.Select) and not statement.expressions:
        raise unparsable

    return statement


def _check_columns(query: exp.Query, policy: Policy) -> None:
    names = {column.name.lower() for column in query.find_all(exp.Column)}
    pii = sorted(names & PII_COLUMNS)
    if pii:
        subject = f"Column {pii[0]} is" if len(pii) == 1 else f"Columns {', '.join(pii)} are"
        raise _Reject("pii_column", f"{subject} not available. Identify customers by id.")

    hidden = sorted(names & HIDDEN_FROM_BRAND_SCOPE)
    if isinstance(policy.scope, Brands) and hidden:
        raise _Reject(
            "hidden_column",
            f"Column {hidden[0]} is not available for a brand scope. "
            "Count rows in order_items instead.",
        )


def _check_functions(query: exp.Query) -> None:
    for node in query.find_all(exp.SessionUser, exp.Parameter, exp.Dot, exp.Anonymous):
        if forbidden := _forbidden_name(node):
            raise _Reject("function_not_allowed", f"{forbidden} is not available.")


def _forbidden_name(node: exp.Expr) -> str | None:
    if isinstance(node, exp.SessionUser):
        return "SESSION_USER"
    if _is_system_variable(node):
        return "System variables (@@)"
    if _is_foreign_function(node):
        return f"Function {node.sql(dialect=DIALECT).split('(')[0]}"
    return None


def _is_system_variable(node: exp.Expr) -> bool:
    return isinstance(node, exp.Parameter) and isinstance(node.this, exp.Parameter)


def _is_foreign_function(node: exp.Expr) -> bool:
    if isinstance(node, exp.Anonymous):
        return "." in node.name
    return (
        isinstance(node, exp.Dot)
        and isinstance(node.expression, exp.Func)
        and node.this.sql(dialect=DIALECT).upper() not in BUILTIN_NAMESPACES
    )


def _replace_tables(query: exp.Query, policy: Policy) -> None:
    for table in _mark_cte_references(query):
        name = _permitted_name(table)
        table.replace(_guarded_table(name, table.alias_or_name, policy.scope))


def _mark_cte_references(query: exp.Query) -> list[exp.Table]:
    """Mark the tables that name a CTE and return the rest.

    _require_no_other_tables relies on the mark.
    """
    real: list[exp.Table] = []
    for scope in traverse_scope(query):
        for table in scope.tables:
            if isinstance(scope.sources.get(table.alias_or_name), Scope):
                table.meta[CTE_REFERENCE] = True
            else:
                real.append(table)
    return real


def _permitted_name(table: exp.Table) -> str:
    if not isinstance(table.this, exp.Identifier):
        raise _Reject("table_function", "Table functions are not available.")

    parts = [part.name for part in table.parts]
    name = parts[-1].lower()
    if name not in VISIBLE_COLUMNS or tuple(parts[:-1]) not in ((), (DATASET,), (CATALOG, DATASET)):
        raise _Reject(
            "table_not_allowed",
            f"Table {'.'.join(parts)} is not available. "
            f"Available tables: {', '.join(VISIBLE_COLUMNS)}.",
        )

    alias = table.args.get("alias")
    has_extras = any(value for key, value in table.args.items() if key not in PLAIN_TABLE_ARGS)
    if has_extras or (alias is not None and alias.args.get("columns")):
        raise _Reject(
            "unsupported_construct",
            f"Select from {name} in a subquery before applying PIVOT, TABLESAMPLE, "
            "FOR SYSTEM_TIME, column aliases or a parenthesised join.",
        )

    return name


def _guarded_table(name: str, alias: str, scope: AllBrands | Brands) -> exp.Subquery:
    select = exp.select(*visible_columns(name, scope)).from_(_dataset_table(name))
    if isinstance(scope, Brands):
        select = select.where(_brand_filter(name, scope.names))
    for table in select.find_all(exp.Table):
        table.meta[GUARDED] = True
    return select.subquery(alias=alias)


def _dataset_table(name: str) -> exp.Table:
    return exp.table_(name, db=DATASET, catalog=CATALOG)


def _brand_filter(table: str, brands: frozenset[str]) -> exp.Condition:
    if not brands:
        return exp.false()

    match table:
        case "products":
            return _is_brand(brands)
        case "order_items":
            return _has_brand_product(brands)
        case "orders":
            return _in_brand_items("order_id", "order_id", brands)
        case "users":
            return _in_brand_items("id", "user_id", brands)
        case _:
            raise ValueError(f"no brand filter for table {table}")


def _is_brand(brands: frozenset[str]) -> exp.Condition:
    return exp.column("brand").isin(*(exp.Literal.string(brand) for brand in sorted(brands)))


def _has_brand_product(brands: frozenset[str]) -> exp.Condition:
    products = exp.select("id").from_(_dataset_table("products")).where(_is_brand(brands))
    return exp.column("product_id").isin(query=products)


def _in_brand_items(column: str, item_column: str, brands: frozenset[str]) -> exp.Condition:
    order_items = _dataset_table("order_items")
    items = exp.select(item_column).from_(order_items).where(_has_brand_product(brands))
    return exp.column(column).isin(query=items)


def _drop_dataset_path_from_columns(query: exp.Query) -> None:
    for column in query.find_all(exp.Column):
        if column.db == DATASET and column.catalog in ("", CATALOG):
            column.set("db", None)
            column.set("catalog", None)


def _require_no_other_tables(query: exp.Query) -> None:
    # The scope walk misses tables in some places, for example a subquery inside
    # IN UNNEST(...). Whatever it missed is still a plain table here and gets rejected.
    cte_names = {cte.alias.lower() for cte in query.find_all(exp.CTE)}

    for table in query.find_all(exp.Table):
        if table.meta.get(GUARDED):
            continue
        # A name with a dataset or with dots is never a CTE, even if a CTE is named like it.
        is_cte_reference = (
            table.meta.get(CTE_REFERENCE)
            and not table.db
            and table.name.isidentifier()
            and table.name.lower() in cte_names
        )
        if not is_cte_reference:
            raise _Reject(
                "unsupported_construct",
                "A table is used in a place that cannot be verified. "
                "Move the subquery into a WITH clause or a JOIN.",
            )


def _apply_row_limit(query: exp.Query, row_limit: int) -> None:
    current = query.args.get("limit")
    if current is not None:
        count = current.expression
        if isinstance(count, exp.Literal) and count.is_int and int(count.name) <= row_limit:
            return
    query.limit(row_limit + 1, copy=False)
