"""
Aquilia Query Builder -- chainable, immutable, async-terminal Q object.

Every chain method returns a NEW Q instance (immutable cloning), and
terminal methods (all, first, count, etc.) are async and execute the query.

Key API:
    - .query()    starts a chain
    - .order()    for ordering
    - .where()    raw parameterized WHERE clauses
    - .one()      strict get -- raises if != 1 result
    - .apply_q()  composable QNode filter objects
    - All terminal methods are async (await qs.all(), await qs.count())

Usage:
    users = await User.objects.filter(active=True).order("-id").limit(10).all()
    count = await User.objects.filter(age__gt=18).count()
    result = await User.objects.aggregate(avg_age=Avg("age"))
"""

from __future__ import annotations

import contextlib
import logging
import re
from typing import TYPE_CHECKING, Any, Generic, TypeVar

from aquilia.db.engine import current_model_var, get_database
from aquilia.faults.domains import ModelNotFoundFault, QueryFault, SecurityFault
from aquilia.models._native_plan import row_plan_for
from aquilia.models.fields.lookups import _escape_like, lookup_registry, resolve_lookup

logger = logging.getLogger("aquilia.models.query")

# Regex for validating field names in order() to prevent injection
_SAFE_FIELD_RE = re.compile(r"^[a-zA-Z_][a-zA-Z0-9_]*$")

# Keywords/markers that make a raw .where()/.having() clause dangerous when
# a caller has slipped unparameterized user input into it. Word-boundary
# matched so identifiers like "updated_at" don't false-positive on "UPDATE".
_UNSAFE_SQL_RE = re.compile(
    r"\b(DROP|ALTER|TRUNCATE|EXEC|EXECUTE|DELETE|INSERT|UPDATE|MERGE)\b|--|/\*|\*/|;",
    re.IGNORECASE,
)


def _reject_unsafe_clause(clause: str, *, code: str, context: str) -> None:
    """Raise ``SecurityFault`` if *clause* contains a dangerous SQL keyword or comment marker.

    This is a secondary guardrail, not the actual injection defense --
    parameter binding is. It only catches unparameterized raw clauses.
    """
    match = _UNSAFE_SQL_RE.search(clause)
    if match:
        raise SecurityFault(
            code=code,
            message=f"Potentially unsafe {context} clause rejected: contains '{match.group(0).strip()}'. "
            f"Use parameterized values (?) for user-supplied data.",
        )


def _validate_field_name(name: str, *, context: str = "query") -> None:
    """Validate a field name to prevent identifier injection.

    Raises QueryFault if *name* does not match ``_SAFE_FIELD_RE``.
    """
    if not _SAFE_FIELD_RE.match(name):
        raise QueryFault(
            model="<query>",
            operation=context,
            reason=f"Invalid field name: {name!r}. Field names must contain only letters, digits, and underscores.",
        )


# Module-level cached lookup registry -- initialized at import time for thread safety.
_cached_lookup_registry = lookup_registry()

# Pre-built operator map for Expression-based filter comparisons
_EXPR_OP_MAP = {
    "exact": "=",
    "gt": ">",
    "gte": ">=",
    "lt": "<",
    "lte": "<=",
    "ne": "!=",
}

if TYPE_CHECKING:
    from aquilia.db.engine import AquiliaDatabase
    from aquilia.models.base import Model

#: Bound to Model -- parametrizes Q so chained/terminal methods keep the
#: concrete model type (e.g. Q[UserModel]) instead of widening to the bare
#: Model base, which is what let IDEs/mypy lose field-name autocomplete
#: after any chained call (.filter(), .select_related(), etc.).
TModel = TypeVar("TModel", bound="Model")

__all__ = ["Q", "QNode", "QCombination", "Prefetch"]


# ── Q Combinator (for AND/OR composition) ────────────────────────────────────


class QNode:
    """
    Composable filter node for complex WHERE clauses.

    Named QNode to avoid confusion with Aquilia's Q (QuerySet) class.

    Usage:
        from aquilia.models.query import QNode as QF

        # OR
        q = QF(name="Alice") | QF(name="Bob")
        users = await User.objects.filter(q).all()

        # AND + OR
        q = (QF(active=True) & QF(role="admin")) | QF(is_superuser=True)

        # Negation
        q = ~QF(banned=True)
    """

    AND = "AND"
    OR = "OR"

    def __init__(self, **kwargs: Any):
        """Create a leaf filter node from field-lookup kwargs (same syntax as ``Q.filter()``).

        ``QNode(name="Alice", age__gt=18)`` builds a leaf node whose own
        filters are AND-ed together when rendered. Combine leaf nodes with
        ``&``/``|``/``~`` to build composite trees (see ``__and__``,
        ``__or__``, ``__invert__``).
        """
        self.filters: dict[str, Any] = kwargs
        self.negated: bool = False
        self.children: list[QNode] = []
        self.connector: str = self.AND

    def __and__(self, other: QNode) -> QNode:
        """Combine two nodes with AND, returning a new composite node (does not mutate either operand)."""
        node = QNode()
        node.connector = self.AND
        node.children = [self, other]
        return node

    def __or__(self, other: QNode) -> QNode:
        """Combine two nodes with OR, returning a new composite node (does not mutate either operand)."""
        node = QNode()
        node.connector = self.OR
        node.children = [self, other]
        return node

    def __invert__(self) -> QNode:
        """Return a negated copy of this node (``NOT (...)`` when rendered to SQL); does not mutate ``self``."""
        clone = QNode(**self.filters)
        clone.negated = not self.negated
        clone.children = self.children[:]
        clone.connector = self.connector
        return clone

    def _build_sql(
        self,
        resolve_item: Any | None = None,
    ) -> tuple[str, list[Any]]:
        """Build SQL WHERE clause fragment from this node.

        Recursively renders this node's own ``filters`` (AND-ed together via
        ``_build_filter_clause``) plus any ``children`` (each parenthesized
        and joined by ``self.connector``), wrapping the whole result in
        ``NOT (...)`` if ``self.negated`` is set. Returns ``("", [])`` for an
        empty node (no filters, no children) so callers can skip emitting an
        empty clause.
        """
        parts: list[str] = []
        params: list[Any] = []

        # Own filters
        for key, value in self.filters.items():
            items = resolve_item(key, value) if resolve_item is not None else [(key, value)]
            for eff_key, eff_value in items:
                clause, clause_params = _build_filter_clause(eff_key, eff_value)
                parts.append(clause)
                params.extend(clause_params)

        # Child nodes
        for child in self.children:
            child_sql, child_params = child._build_sql(resolve_item=resolve_item)
            if child_sql:
                parts.append(f"({child_sql})")
                params.extend(child_params)

        if not parts:
            return "", []

        joiner = f" {self.connector} "
        sql = joiner.join(parts)

        if self.negated:
            sql = f"NOT ({sql})"

        return sql, params

    def __repr__(self) -> str:
        """Debug string -- shows connector + child count for composite nodes, or the raw filters for a leaf."""
        if self.children:
            return f"QNode({self.connector}, children={len(self.children)})"
        return f"QNode({self.filters})"


# Alias for convenience
QCombination = QNode


# ── Prefetch Object ──────────────────────────────────────────────────────────


class Prefetch:
    """
    Custom prefetch descriptor for prefetch_related().

    Allows specifying a custom queryset for the prefetch.

    Usage:
        from aquilia.models.query import Prefetch

        users = await User.objects.prefetch_related(
            Prefetch("orders", queryset=Order.objects.filter(total__gt=500))
        ).all()
    """

    def __init__(
        self,
        lookup: str,
        queryset: Q | None = None,
        to_attr: str | None = None,
    ):
        """Describe one ``prefetch_related()`` lookup with an optional custom queryset/target attribute.

        Args:
            lookup: Name of the FK/M2M field on the model being queried to prefetch.
            queryset: Optional pre-filtered/ordered queryset to use instead of fetching
                all related rows (e.g. ``Order.objects.filter(total__gt=500)``).
            to_attr: Optional attribute name to stash the prefetched results under on
                each instance. Defaults to *lookup* itself.
        """
        self.lookup = lookup
        self.queryset = queryset
        self.to_attr = to_attr or lookup

    def __repr__(self) -> str:
        """Debug string showing the prefetch lookup name."""
        return f"Prefetch({self.lookup!r})"


def _build_filter_clause(key: str, value: Any) -> tuple[str, list[Any]]:
    """Convert a key=value filter pair to SQL clause + params.

    Delegates to the Lookup registry from fields.lookups for all
    recognised suffixes, falling back to legacy handling for
    ``ne`` and ``ilike`` which have no dedicated Lookup class.

    Supports F() expressions and Subquery as the comparison value:
        filter(balance__gt=F("min_balance"))  → "balance" > "min_balance"
        filter(dept_id__in=Subquery(...))     → "dept_id" IN (SELECT ...)

    Security: All field names are validated against ``_SAFE_FIELD_RE`` to
    prevent SQL injection through dict-key controlled identifier positions.
    """
    from aquilia.models.expression import Expression

    def _render_value(val: Any) -> tuple[str, list[Any]]:
        """Render a value -- returns (sql_fragment, params)."""
        if isinstance(val, Expression):
            return val.as_sql("sqlite")
        return "?", [val]

    if "__" in key:
        field, op = key.rsplit("__", 1)

        # Validate field name to prevent identifier injection
        _validate_field_name(field, context="filter")

        # If value is an F()/Expression, handle comparisons directly
        # This MUST come before the lookup registry which treats values as literals
        if isinstance(value, Expression):
            rhs_sql, rhs_params = value.as_sql("sqlite")
            sql_op = _EXPR_OP_MAP.get(op)
            if sql_op is not None:
                return f'"{field}" {sql_op} {rhs_sql}', rhs_params
            # For 'in' with a Subquery
            if op == "in" and hasattr(value, "_build_select"):
                sub_sql, sub_params = value._build_select()
                return f'"{field}" IN ({sub_sql})', sub_params

        # Lookup registry covers: exact, iexact, contains, icontains,
        # startswith, istartswith, endswith, iendswith, in, gt, gte,
        # lt, lte, isnull, range, regex, iregex, date, year, month, day
        if op in _cached_lookup_registry:
            lookup_inst = resolve_lookup(field, op, value)
            return lookup_inst.as_sql()

        # Legacy / extra lookups not in the registry
        if op == "ne":
            rhs, params = _render_value(value)
            return f'"{field}" != {rhs}', params
        elif op == "ilike":
            # Escape LIKE meta-characters, matching the registry lookups
            # (models/fields/lookups.py) -- without this, a value of '%'
            # or '_' acted as a wildcard instead of a literal character.
            escaped = _escape_like(value)
            return f"LOWER(\"{field}\") LIKE LOWER(?) ESCAPE '\\'", [escaped]
        elif op == "like":
            escaped = _escape_like(value)
            return f"\"{field}\" LIKE ? ESCAPE '\\'", [escaped]
        else:
            rhs, params = _render_value(value)
            return f'"{field}" = {rhs}', params
    else:
        _validate_field_name(key, context="filter")
        rhs, params = _render_value(value)
        return f'"{key}" = {rhs}', params


# ── Q (QuerySet) -- Immutable, Chainable, Async-Terminal ─────────────────────


class QuerySetDatabaseWrapper:
    """Thin proxy around an ``AquiliaDatabase`` that tags each call with the owning model's name.

    Wraps ``execute``/``fetch_all``/``fetch_one``/``fetch_val`` so the model
    name is available via ``current_model_var`` (a ``contextvars.ContextVar``)
    for the duration of each call -- used by lower layers (e.g. error
    reporting, per-model instrumentation) that need to know which model a raw
    SQL statement was issued on. All other attributes/methods pass through
    to the wrapped database unchanged.
    """

    def __init__(self, db: Any, model_name: str):
        """Wrap *db* so all query calls are tagged with *model_name*."""
        self._wrapped_db = db
        self._model_name = model_name

    def __getattr__(self, name: str) -> Any:
        """Proxy attribute access to the wrapped database.

        For the four query-execution methods, returns an async wrapper that
        sets ``current_model_var`` to this wrapper's model name for the
        duration of the call (resetting it afterward) and passes
        ``model=<model_name>`` through as a keyword argument. Any other
        attribute is returned as-is from the wrapped database.
        """
        attr = getattr(self._wrapped_db, name)
        if callable(attr) and name in ("execute", "fetch_all", "fetch_one", "fetch_val"):

            async def wrapped(*args, **kwargs):

                token = current_model_var.set(self._model_name)
                try:
                    kwargs["model"] = self._model_name
                    return await attr(*args, **kwargs)
                finally:
                    current_model_var.reset(token)

            return wrapped
        return attr


class Q(Generic[TModel]):
    """
    Aquilia QuerySet -- chainable, immutable, async-terminal query builder.

    Every chain method returns a NEW Q instance (immutable cloning).
    Terminal methods (all, first, count, etc.) are async and execute SQL.

    ```
    Chain methods (return new Q):
        filter(**kwargs)          -- Field lookup filter
        exclude(**kwargs)         -- Negated filter
        where(clause, *args)     -- Raw parameterized WHERE (Aquilia-only)
        order(*fields)           -- ORDER BY ("-field" for DESC, "?" for RANDOM)
        limit(n)                 -- LIMIT
        offset(n)                -- OFFSET
        distinct()               -- SELECT DISTINCT
        only(*fields)            -- Load only specified fields
        defer(*fields)           -- Defer loading of fields
        annotate(**exprs)        -- Add computed annotations
        group_by(*fields)        -- GROUP BY
        having(clause, *args)    -- HAVING
        select_related(*fields)  -- JOIN-based eager loading
        prefetch_related(*fields)-- Separate-query prefetching
        apply_q(QNode)           -- Apply composable QNode filter
        using(db_alias)          -- Target specific database
        select_for_update()      -- SELECT ... FOR UPDATE (locking)
        none()                   -- Return empty queryset

    Terminal methods (async, execute query):
        all()                    -- List[Model]
        first()                  -- Optional[Model]
        last()                   -- Optional[Model]
        one()                    -- Model (raises if != 1)
        count()                  -- int
        exists()                 -- bool
        update(**kwargs)         -- int (rows affected)
        delete()                 -- int (rows deleted)
        values(*fields)          -- List[Dict]
        values_list(*fields)     -- List[Tuple] or flat list
        in_bulk(id_list)         -- Dict[pk, Model]
        aggregate(**exprs)       -- Dict[str, Any]
        explain()                -- str (query plan)
        latest(field)            -- Model
        earliest(field)          -- Model
    ```
    """

    __slots__ = (
        "_table",
        "_model_cls",
        "_wheres",
        "_params",
        "_order_clauses",
        "_limit_val",
        "_offset_val",
        "_db",
        "_db_alias",
        "_annotations",
        "_group_by",
        "_having",
        "_having_params",
        "_distinct",
        "_select_related",
        "_prefetch_related",
        "_only_fields",
        "_defer_fields",
        "_select_for_update",
        "_sfu_nowait",
        "_sfu_skip_locked",
        "_is_none",
        "_set_operations",
        "_result_cache",
        "_iterator_chunk_size",
        "_ctes",
        "_has_recursive_cte",
    )

    def __init__(self, table: str, model_cls: type[TModel], db: AquiliaDatabase):
        """Construct a fresh, empty queryset bound to a model/table/database.

        Args:
            table: Physical table name to query against.
            model_cls: The model class rows are hydrated into (via ``from_row()``).
            db: The database connection this queryset executes against by default
                (can be overridden per-chain with ``.using(db_alias)``).

        End users should not call this directly -- querysets are obtained via
        ``Model.query()`` / ``Model.objects`` and then built up by chaining
        (each chain method returns a new ``Q`` via ``_clone()``, never mutating
        this one in place).
        """
        self._table = table
        self._model_cls: type[TModel] = model_cls
        self._wheres: list[str] = []
        self._params: list[Any] = []
        self._order_clauses: list[str] = []
        self._limit_val: int | None = None
        self._offset_val: int | None = None
        model_name = getattr(model_cls, "__name__", None) or str(model_cls)
        self._db = QuerySetDatabaseWrapper(db, model_name)
        self._db_alias: str | None = None
        self._annotations: dict[str, Any] = {}
        self._group_by: list[str] = []
        self._having: list[str] = []
        self._having_params: list[Any] = []
        self._distinct: bool = False
        self._select_related: list[str] = []
        self._prefetch_related: list[Any] = []  # str or Prefetch
        self._only_fields: list[str] = []
        self._defer_fields: list[str] = []
        self._select_for_update: bool = False
        self._sfu_nowait: bool = False
        self._sfu_skip_locked: bool = False
        self._is_none: bool = False
        self._ctes: list[Any] = []
        self._has_recursive_cte: bool = False
        self._set_operations: list[tuple[str, Q[TModel]]] = []
        self._result_cache: list | None = None
        self._iterator_chunk_size: int | None = None

    # ── Dialect helper ───────────────────────────────────────────────

    def _get_dialect(self) -> str:
        """Resolve the SQL dialect from the database driver."""
        if hasattr(self._db, "dialect"):
            return self._db.dialect
        if hasattr(self._db, "driver"):
            drv = self._db.driver
            if drv in ("postgresql", "postgres", "asyncpg"):
                return "postgresql"
            if drv in ("mysql", "mariadb", "aiomysql"):
                return "mysql"
        return "sqlite"

    def _resolve_field_spec(
        self,
        name: str,
        *,
        context: str,
        allow_annotation: bool = False,
    ) -> tuple[str, Any]:
        """Resolve a user-supplied field name against the bound model.

        Returns an ``(attr_name, field)`` pair, accepting both the relation
        spelling (``author``) and the raw column spelling (``author_id``)
        via the metaclass ``_col_to_attr`` index. Annotation aliases (when
        *allow_annotation* is set) and cross-relation ``__`` paths return
        ``(name, None)`` so callers render them as-is.

        Raises:
            QueryFault: If *name* is neither a model field, a known
                annotation alias, nor a ``__`` path. Unknown names used to
                pass the charset-only check and build silently-broken SQL
                (``ORDER BY "nonexistent"``, or ``values('no_such_col')``
                selecting the name as a bare string literal).
        """
        _validate_field_name(name, context=context)
        model_cls = self._model_cls
        fields = getattr(model_cls, "_fields", None)
        # An empty ``_fields`` dict means the queryset is bound to a fake or
        # raw-table model (a real model always has at least its PK), so
        # there is nothing to validate against -- pass the name through.
        if not isinstance(fields, dict) or not fields:
            return name, None
        if allow_annotation and name in self._annotations:
            return name, None
        field = fields.get(name)
        if field is not None:
            return name, field
        col_map = getattr(model_cls, "_col_to_attr", None)
        if isinstance(col_map, dict):
            mapped = col_map.get(name)
            if mapped is not None:
                return mapped[0], mapped[1]
        if "__" in name:
            # Cross-relation path (``author__name``) -- rendered as-is,
            # preserving the pre-existing pass-through for these.
            return name, None
        if name == "pk" and getattr(model_cls, "_pk_composite", None) is None:
            pk_attr = getattr(model_cls, "_pk_attr", "id")
            pk_field = fields.get(pk_attr)
            if pk_field is not None:
                return pk_attr, pk_field
        raise QueryFault(
            model=getattr(model_cls, "__name__", "<query>"),
            operation=context,
            reason=f"Unknown field: {name!r}. Valid fields: {list(fields.keys())}",
        )

    # ── Chain methods (return new Q) ─────────────────────────────────

    def where(self, clause: str, *args: Any, **kwargs: Any) -> Q[TModel]:
        """
        Add raw WHERE clause (Aquilia-only syntax).

        Supports positional (?) and named (:name) parameters.

        .. warning::
            This is a low-level method intended for advanced use cases.
            Always use parameterized values (``?`` placeholders) for any
            user-supplied data. Never interpolate user input directly
            into the clause string.

        Usage:
            .where("age > ?", 18)
            .where("status = :status AND role = :role", status="active", role="admin")
        """
        _reject_unsafe_clause(clause, code="UNSAFE_WHERE_CLAUSE", context="WHERE")

        new = self._clone()
        if kwargs:
            processed = clause
            param_values: list[Any] = []
            for key, val in kwargs.items():
                processed = processed.replace(f":{key}", "?")
                param_values.append(val)
            new._wheres.append(processed)
            new._params.extend(param_values)
        else:
            new._wheres.append(clause)
            new._params.extend(args)
        return new

    def _expand_filter_item(self, key: str, value: Any) -> list[tuple[str, Any]]:
        """Resolve ``pk`` / ``pk__<op>`` aliases to the model's primary key column(s)
        and coerce comparison values through ``field.to_db()``."""
        model_fields = getattr(self._model_cls, "_fields", None)
        has_literal_pk = isinstance(model_fields, dict) and "pk" in model_fields

        if not has_literal_pk and key == "pk":
            pk_composite = getattr(self._model_cls, "_pk_composite", None)
            if pk_composite is not None:
                if not isinstance(value, (tuple, list)) or len(value) != len(pk_composite):
                    raise QueryFault(
                        model=getattr(self._model_cls, "__name__", "<query>"),
                        operation="filter",
                        reason=(
                            f"Composite primary key expects a sequence of {len(pk_composite)} values, got {value!r}"
                        ),
                    )
                expanded: list[tuple[str, Any]] = []
                for attr, part in zip(pk_composite, value, strict=True):
                    field = model_fields.get(attr) if isinstance(model_fields, dict) else None
                    col = field.column_name if field is not None else attr
                    expanded.append((col, self._coerce_filter_value(col, part)))
                return expanded
            pk_name = getattr(self._model_cls, "_pk_name", "id")
            return [(pk_name, self._coerce_filter_value(pk_name, value))]

        if not has_literal_pk and key.startswith("pk__"):
            pk_composite = getattr(self._model_cls, "_pk_composite", None)
            if pk_composite is not None:
                raise QueryFault(
                    model=getattr(self._model_cls, "__name__", "<query>"),
                    operation="filter",
                    reason=(
                        f"Lookup {key!r} is not supported on composite primary keys; "
                        "filter individual key fields instead."
                    ),
                )
            pk_name = getattr(self._model_cls, "_pk_name", "id")
            resolved_key = f"{pk_name}__{key[4:]}"
            return [(resolved_key, self._coerce_filter_value(resolved_key, value))]

        return [(key, self._coerce_filter_value(key, value))]

    def filter(self, *q_nodes: Any, **kwargs: Any) -> Q[TModel]:
        """
        Field lookup filter.

        Supports all lookups: exact, gt, gte, lt, lte, ne, contains,
        icontains, startswith, endswith, in, isnull, range, regex, etc.

        Also supports QNode objects for complex AND/OR/NOT composition:
            .filter(QNode(name="Alice") | QNode(name="Bob"))
            .filter(QNode(active=True) & QNode(role="admin"), age__gt=18)

        ```
        Usage:
            .filter(name="John")                    # exact match
            .filter(age__gt=18, active=True)         # AND conditions
            .filter(name__icontains="john")          # case-insensitive contains
            .filter(id__in=[1, 2, 3])                # IN clause
            .filter(created_at__range=(start, end))  # BETWEEN
        ```
        """
        new = self._clone()

        # Handle QNode objects (positional args)
        for qn in q_nodes:
            if isinstance(qn, QNode):
                sql, params = qn._build_sql(resolve_item=new._expand_filter_item)
                if sql:
                    new._wheres.append(f"({sql})")
                    new._params.extend(params)

        # Handle keyword filters
        for key, value in kwargs.items():
            for eff_key, eff_value in new._expand_filter_item(key, value):
                clause, params = _build_filter_clause(eff_key, eff_value)
                new._wheres.append(clause)
                new._params.extend(params)

        return new

    # Lookup suffixes whose value is a direct field-value comparison (so it's
    # safe to run through field.to_db()) rather than a string pattern, a
    # boolean flag, or an extracted date component.
    _TO_DB_SAFE_LOOKUPS = {"exact", "ne", "in", "range", "gt", "gte", "lt", "lte"}

    def _coerce_filter_value(self, key: str, value: Any) -> Any:
        """Convert a filter value through its field's to_db(), when safe.

        Mirrors the conversion update() already applies to SET values --
        without it, filtering/excluding on non-primitively-bindable field
        values (e.g. a UUID primary key/FK) fails at the driver with
        "type '...' is not supported" instead of resolving correctly.
        """
        from aquilia.models.expression import Expression

        if isinstance(value, Expression) or hasattr(value, "_build_select"):
            return value

        if "__" in key:
            base_key, op = key.rsplit("__", 1)
            if op not in self._TO_DB_SAFE_LOOKUPS:
                return value
        else:
            base_key = key

        field = self._model_cls._fields.get(base_key) if hasattr(self._model_cls, "_fields") else None
        if field is None:
            # A foreign key is filtered by its column name (``user_id=``)
            # while ``_fields`` is keyed by the relation attribute
            # (``user``); resolve through the column map.
            mapped = getattr(self._model_cls, "_col_to_attr", {}).get(base_key)
            if mapped is not None:
                field = mapped[1]
        if field is None:
            return value

        dialect = self._get_dialect()
        if isinstance(value, (list, tuple)):
            converted = [field.to_db(v, dialect=dialect) if v is not None else None for v in value]
            return type(value)(converted)
        if value is None:
            return None
        return field.to_db(value, dialect=dialect)

    def exclude(self, *q_nodes: Any, **kwargs: Any) -> Q[TModel]:
        """
        Negated filter -- exclude matching records.

        Supports QNode objects for complex exclusions:
            .exclude(QNode(role="banned") | QNode(role="suspended"))

        Usage:

            .exclude(active=False)             # WHERE NOT (active = 0)
            .exclude(email__contains="spam")   # WHERE NOT (email LIKE '%spam%')
        """
        new = self._clone()
        # Handle QNode objects (positional args)
        for qn in q_nodes:
            if isinstance(qn, QNode):
                sql, params = qn._build_sql(resolve_item=new._expand_filter_item)
                if sql:
                    new._wheres.append(f"NOT ({sql})")
                    new._params.extend(params)
        # Handle keyword filters
        for key, value in kwargs.items():
            items = new._expand_filter_item(key, value)
            if len(items) == 1:
                eff_key, eff_value = items[0]
                clause, params = _build_filter_clause(eff_key, eff_value)
                new._wheres.append(f"NOT ({clause})")
                new._params.extend(params)
            else:
                sub_clauses: list[str] = []
                sub_params: list[Any] = []
                for eff_key, eff_value in items:
                    clause, params = _build_filter_clause(eff_key, eff_value)
                    sub_clauses.append(f"({clause})")
                    sub_params.extend(params)
                new._wheres.append(f"NOT ({' AND '.join(sub_clauses)})")
                new._params.extend(sub_params)
        return new

    def order(self, *fields: Any) -> Q[TModel]:
        """
        ORDER BY -- Aquilia's primary ordering method.

        Prefix with '-' for DESC. Use '?' for RANDOM.
        Also accepts F().desc() / F().asc() OrderBy objects.

        Usage:

            .order("-created_at", "name")         # string-based
            .order("?")                           # RANDOM()
            .order(F("name").asc())                # expression-based
            .order(F("score").desc(nulls_last=True))  # NULLS LAST
        """
        from aquilia.models.expression import F as FExpr
        from aquilia.models.expression import OrderBy

        new = self._clone()
        dialect = new._get_dialect()
        for f in fields:
            if isinstance(f, OrderBy):
                sql, _ = f.as_sql(dialect)
                new._order_clauses.append(sql)
            elif isinstance(f, FExpr):
                # Bare F() object -- treat as ASC
                sql, _ = f.as_sql(dialect)
                new._order_clauses.append(f"{sql} ASC")
            elif isinstance(f, str):
                if f == "?":
                    new._order_clauses.append("RANDOM()")
                else:
                    name = f.lstrip("-")
                    if not _SAFE_FIELD_RE.match(name):
                        raise QueryFault(
                            message=f"Invalid field name in order(): {name!r}. "
                            f"Field names must contain only alphanumeric characters and underscores.",
                        )
                    attr, field = new._resolve_field_spec(name, context="order", allow_annotation=True)
                    column = field.column_name if field is not None else attr
                    if f.startswith("-"):
                        new._order_clauses.append(f'"{column}" DESC')
                    else:
                        new._order_clauses.append(f'"{column}" ASC')
            else:
                # Other expression types
                if hasattr(f, "as_sql"):
                    sql, _ = f.as_sql(dialect)
                    new._order_clauses.append(sql)
        return new

    # Alias
    order_by = order

    # ── Set Operations ────────────────────────────────────────────────

    def union(self, *querysets: Q[TModel], all: bool = False) -> Q[TModel]:
        """
        Combine this queryset with others using UNION.

        By default removes duplicates. Pass all=True for UNION ALL.

        Usage:

            qs1 = User.objects.filter(role="admin")
            qs2 = User.objects.filter(role="staff")
            combined = qs1.union(qs2)
            results = await combined.all()
        """
        new = self._clone()
        for qs in querysets:
            op = "UNION ALL" if all else "UNION"
            new._set_operations.append((op, qs))
        return new

    def intersection(self, *querysets: Q[TModel]) -> Q[TModel]:
        """
        Combine with INTERSECT -- only rows in ALL querysets.

        Usage:

            admins = User.objects.filter(role="admin")
            active = User.objects.filter(active=True)
            active_admins = admins.intersection(active)
        """
        new = self._clone()
        for qs in querysets:
            new._set_operations.append(("INTERSECT", qs))
        return new

    def difference(self, *querysets: Q[TModel]) -> Q[TModel]:
        """
        Combine with EXCEPT -- rows in this set but not in others.

        Usage:

            all_users = User.objects.filter(active=True)
            admins = User.objects.filter(role="admin")
            non_admins = all_users.difference(admins)
        """
        new = self._clone()
        for qs in querysets:
            new._set_operations.append(("EXCEPT", qs))
        return new

    def limit(self, n: int) -> Q[TModel]:
        """Set LIMIT on query results."""
        new = self._clone()
        new._limit_val = n
        return new

    def offset(self, n: int) -> Q[TModel]:
        """Set OFFSET for pagination."""
        new = self._clone()
        new._offset_val = n
        return new

    def distinct(self) -> Q[TModel]:
        """Apply SELECT DISTINCT."""
        new = self._clone()
        new._distinct = True
        return new

    def only(self, *fields: str) -> Q[TModel]:
        """
        Load only specified fields (deferred loading for others).

        Accessing deferred fields will NOT trigger lazy load in Aquilia.

        Usage:
            users = await User.objects.only("id", "name").all()
        """
        new = self._clone()
        model_cls = self._model_cls
        fields_dict = getattr(model_cls, "_fields", None)
        field_list: list[str] = []
        for f in fields:
            if isinstance(fields_dict, dict):
                attr, field = new._resolve_field_spec(f, context="only")
                # Render column names -- the FK relation attribute
                # (``author``) must select its ``author_id`` column.
                field_list.append(field.column_name if field is not None else attr)
            else:
                _validate_field_name(f, context="only")
                field_list.append(f)
        # Always include PK
        pk = getattr(model_cls, "_pk_attr", "id")
        if isinstance(fields_dict, dict):
            pk_field = fields_dict.get(pk)
            if pk_field is not None:
                pk = pk_field.column_name
        if pk not in field_list:
            field_list.insert(0, pk)
        new._only_fields = field_list
        return new

    def defer(self, *fields: str) -> Q[TModel]:
        """
        Defer loading of specified fields.

        Usage:

            users = await User.objects.defer("bio", "avatar").all()
        """
        new = self._clone()
        model_cls = self._model_cls
        fields_dict = getattr(model_cls, "_fields", None)
        field_list: list[str] = []
        for f in fields:
            if isinstance(fields_dict, dict):
                # Normalize to attribute names -- ``_build_select`` compares
                # the defer list against the model's attribute names.
                attr, _field = new._resolve_field_spec(f, context="defer")
                field_list.append(attr)
            else:
                _validate_field_name(f, context="defer")
                field_list.append(f)
        new._defer_fields = field_list
        return new

    def annotate(self, **expressions: Any) -> Q[TModel]:
        """
        Add aggregate/expression annotations to each row.

        Usage:

            from aquilia.models import Avg, Count, F

            qs = User.objects.annotate(
                order_count=Count("orders"),
                avg_spent=Avg("orders__total"),
            )
        """
        new = self._clone()
        new._annotations.update(expressions)
        return new

    def group_by(self, *fields: str) -> Q[TModel]:
        """GROUP BY clause."""
        new = self._clone()
        model_cls = self._model_cls
        fields_dict = getattr(model_cls, "_fields", None)
        group_cols: list[str] = []
        for f in fields:
            if isinstance(fields_dict, dict):
                attr, field = new._resolve_field_spec(f, context="group_by", allow_annotation=True)
                group_cols.append(field.column_name if field is not None else attr)
            else:
                _validate_field_name(f, context="group_by")
                group_cols.append(f)
        new._group_by.extend(group_cols)
        return new

    def having(self, clause: str, *args: Any) -> Q[TModel]:
        """HAVING clause (use after group_by).

        The clause must use ``?`` placeholders for all user-supplied values.
        Clauses containing dangerous SQL keywords without bind parameters
        are rejected to prevent injection.
        """
        # Guard: reject clauses with dangerous keywords when no params provided
        if not args:
            _reject_unsafe_clause(clause, code="UNSAFE_HAVING_CLAUSE", context="HAVING")
        new = self._clone()
        new._having.append(clause)
        new._having_params.extend(args)
        return new

    def select_related(self, *fields: str) -> Q[TModel]:
        """
        Eager-load FK/OneToOne relations via JOINs.

        Reduces N+1 queries for FK relationships.

        Usage:

            orders = await Order.objects.select_related("user").all()
            orders[0].user.name  # no extra query
        """
        new = self._clone()
        new._select_related.extend(fields)
        return new

    def prefetch_related(self, *lookups: Any) -> Q[TModel]:
        """
        Prefetch related objects via separate queries.

        Accepts field names or Prefetch objects for custom querysets.

        Usage:

            users = await User.objects.prefetch_related("posts").all()
            users = await User.objects.prefetch_related(
                Prefetch("posts", queryset=Post.objects.filter(published=True))
            ).all()
        """
        new = self._clone()
        new._prefetch_related.extend(lookups)
        return new

    def select_for_update(self, *, nowait: bool = False, skip_locked: bool = False) -> Q[TModel]:
        """
        Lock selected rows (SELECT ... FOR UPDATE).

        Use inside atomic() for safe concurrent updates.

        Args:
            nowait: If True, raise error immediately if rows are locked (PostgreSQL/MySQL).
            skip_locked: If True, skip rows that are currently locked (PostgreSQL/MySQL).

        Usage:

            async with atomic():
                product = await Product.objects.select_for_update().filter(id=1).one()
                product.stock -= 1
                await product.save()

            # Non-blocking:
            async with atomic():
                product = await Product.objects.select_for_update(nowait=True).filter(id=1).one()
        """
        new = self._clone()
        new._select_for_update = True
        new._sfu_nowait = nowait
        new._sfu_skip_locked = skip_locked
        return new

    def using(self, db_alias: str) -> Q[TModel]:
        """
        Target a specific database for this query.

        Resolves *db_alias* to its registered ``AquiliaDatabase`` instance
        immediately (via ``configure_database(alias=...)``) and rebinds this
        queryset to execute against it. Raises ``DatabaseConnectionFault``
        if no database is registered under that alias -- fails loud instead
        of silently querying the default connection.

        Usage:

            users = await User.objects.using("replica").filter(active=True).all()
        """

        new = self._clone()
        new._db_alias = db_alias
        model_name = getattr(new._model_cls, "__name__", None) or str(new._model_cls)
        new._db = QuerySetDatabaseWrapper(get_database(db_alias), model_name)
        return new

    def apply_q(self, q_node: QNode) -> Q[TModel]:
        """
        Apply a QNode filter to this queryset (Aquilia-only).

        Usage:

            q = QNode(active=True) | QNode(is_staff=True)
            users = await User.objects.apply_q(q).all()
        """
        return self.filter(q_node)

    def iterator(self, chunk_size: int = 2000) -> Q[TModel]:
        """
        Return a queryset that uses chunked iteration for memory efficiency.

        Instead of loading all results into memory at once, fetches rows
        in batches of ``chunk_size`` during async iteration.

        Usage:

            async for user in User.objects.filter(active=True).iterator(chunk_size=500):
                process(user)
        """
        new = self._clone()
        new._iterator_chunk_size = chunk_size
        return new

    def none(self) -> Q[TModel]:
        """
        Return an empty queryset that evaluates to [].

        Useful for conditional query building.

        Usage:

            qs = User.objects.none()
            await qs.all()  # → []
            await qs.count()  # → 0
        """
        new = self._clone()
        new._is_none = True
        return new

    # ── Guard methods ────────────────────────────────────────────────

    def __bool__(self) -> bool:
        """Always raises -- a lazy ``Q`` has no truthiness until executed.

        Guards against the common mistake of writing ``if qs:`` (which would
        silently evaluate the *object identity*, not "are there matching
        rows") instead of ``if await qs.exists():``.
        """

        raise QueryFault(
            message="Q objects cannot be used in boolean context. Use 'await qs.exists()' instead.",
        )

    def __len__(self) -> int:
        """Always raises -- ``len()`` would require executing the query synchronously.

        Use ``await qs.count()`` (a SQL ``COUNT(*)``) instead.
        """

        raise QueryFault(
            message="Q objects don't support len(). Use 'await qs.count()' instead.",
        )

    # ── Slicing support ──────────────────────────────────────────────

    def __getitem__(self, key: Any) -> Q[TModel]:
        """
        Support Python slicing on querysets.

        Usage:

            top_5 = User.objects.order("-score")[:5]
            page  = User.objects.order("id")[10:20]
        """
        if isinstance(key, slice):
            new = self._clone()
            if key.start is not None:
                new._offset_val = int(key.start)
            if key.stop is not None:
                start = key.start or 0
                new._limit_val = int(key.stop) - start
            return new
        elif isinstance(key, int):
            new = self._clone()
            new._offset_val = key
            new._limit_val = 1
            return new

        raise QueryFault(
            message=f"Q indices must be integers or slices, not {type(key).__name__}",
        )

    # ── Internal ─────────────────────────────────────────────────────

    def _clone(self) -> Q[TModel]:
        """Create an immutable copy of this queryset.

        Optimized: only copies non-empty collections to reduce allocation
        pressure on chained queries where most fields are default/empty.
        """
        c = Q.__new__(Q)
        c._table = self._table
        c._model_cls = self._model_cls
        c._db = self._db
        # Copy-on-write: only copy non-empty lists
        c._wheres = self._wheres.copy() if self._wheres else []
        c._params = self._params.copy() if self._params else []
        c._order_clauses = self._order_clauses.copy() if self._order_clauses else []
        c._limit_val = self._limit_val
        c._offset_val = self._offset_val
        c._db_alias = self._db_alias
        c._annotations = self._annotations.copy() if self._annotations else {}
        c._group_by = self._group_by.copy() if self._group_by else []
        c._having = self._having.copy() if self._having else []
        c._having_params = self._having_params.copy() if self._having_params else []
        c._distinct = self._distinct
        c._select_related = self._select_related.copy() if self._select_related else []
        c._prefetch_related = self._prefetch_related.copy() if self._prefetch_related else []
        c._only_fields = self._only_fields.copy() if self._only_fields else []
        c._defer_fields = self._defer_fields.copy() if self._defer_fields else []
        c._select_for_update = self._select_for_update
        c._sfu_nowait = self._sfu_nowait
        c._sfu_skip_locked = self._sfu_skip_locked
        c._is_none = self._is_none
        c._ctes = self._ctes.copy() if self._ctes else []
        c._has_recursive_cte = self._has_recursive_cte
        c._set_operations = self._set_operations[:] if self._set_operations else []
        c._result_cache = None  # Fresh clone always has empty cache
        c._iterator_chunk_size = self._iterator_chunk_size
        return c

    def cte(self, name: str) -> CTE:
        """Create a named CTE from this queryset.

        The returned ``CTE`` object can be passed to ``.with_cte()`` on any
        queryset to include it in the query's WITH clause. Does not execute
        the query.

        Usage::

            active = User.objects.filter(is_active=True).cte('active_users')
            result = await User.objects.with_cte(active).all()
        """
        from aquilia.models.cte import CTE as _CTE

        return _CTE(name=name, queryset=self)

    def with_cte(self, *ctes: Any) -> Q[TModel]:
        """Register one or more CTEs to be prepended as WITH clauses.

        Multiple calls chain additively. CTEs are rendered in the order
        registered. Any ``RecursiveCTE`` automatically promotes the preamble
        to ``WITH RECURSIVE``.

        Usage::

            active = User.objects.filter(is_active=True).cte('active_users')
            result = await User.objects.with_cte(active).all()

            # Multiple CTEs in one call
            result = await User.objects.with_cte(cte_a, cte_b).all()
        """
        from aquilia.models.cte import RecursiveCTE as _RecursiveCTE

        new = self._clone()
        for cte in ctes:
            new._ctes.append(cte)
            if isinstance(cte, _RecursiveCTE):
                new._has_recursive_cte = True
        return new

    def recursive_cte(
        self,
        name: str,
        anchor: Callable,
        recursive: Callable,
        *,
        union_all: bool = True,
    ) -> Q[TModel]:
        """Build and register a recursive CTE, returning a queryset that
        selects from the named CTE table.

        Args:
            name: CTE name — a valid SQL identifier (validated against
                ``_SAFE_FIELD_RE``).
            anchor: Callable ``(Q) -> Q`` returning the base / non-recursive
                term of the CTE.
            recursive: Callable ``(CTEReference) -> Q`` returning the
                recursive term. Use ``cte_ref.col('field')`` to reference
                columns from the CTE itself.
            union_all: ``True`` (default) emits ``UNION ALL`` — no
                deduplication, faster for tree traversal. ``False`` emits
                ``UNION`` — deduplicates rows, safe for directed graphs with
                cycles.

        Returns:
            A new ``Q`` that selects ``FROM <name>`` and carries the
            ``RecursiveCTE`` in its WITH RECURSIVE clause.

        Usage::

            tree = await Folder.objects.recursive_cte(
                name='folder_tree',
                anchor=lambda q: q.filter(parent_id__isnull=True),
                recursive=lambda cte: Folder.objects.filter(
                    parent_id=cte.col('id')
                ),
            ).all()
        """
        from aquilia.models.cte import CTEReference
        from aquilia.models.cte import RecursiveCTE as _RecursiveCTE

        _validate_field_name(name, context="recursive_cte")
        base_qs = self._clone()
        anchor_qs = anchor(base_qs)
        cte_ref = CTEReference(name=name)
        recursive_qs = recursive(cte_ref)
        rcte = _RecursiveCTE(
            name=name,
            anchor_qs=anchor_qs,
            recursive_qs=recursive_qs,
            union_all=union_all,
        )
        result = self._clone()
        result._table = name
        result._ctes = [rcte]
        result._has_recursive_cte = True
        return result

    def _build_select(self, count: bool = False, columns: list[str] | None = None) -> tuple[str, list[Any]]:
        """Build the SELECT SQL and parameter list from all accumulated query state.

        Assembles, in order: the column list (``COUNT(*)`` if *count*, an
        explicit *columns* list for ``values()``, annotation expressions
        merged with base/only/defer columns, or ``*``/``"table".*``),
        ``select_related`` LEFT JOINs and their aliased ``rel__attr`` columns,
        ``WHERE`` (from ``_wheres``/``_params``), ``GROUP BY``, ``HAVING``,
        ``ORDER BY`` (explicit ``_order_clauses`` or falling back to
        ``Meta.ordering``), ``LIMIT``/``OFFSET``, and ``SELECT ... FOR UPDATE``
        locking clauses.

        Args:
            count: If True, build a ``COUNT(*)`` query instead of selecting
                columns -- skips select_related joins/columns, ordering,
                limit/offset, and locking clauses since they're irrelevant to
                a row count.
            columns: Optional explicit column list (used by ``values()``) --
                each entry is rendered as an aliased annotation expression if
                it names one, otherwise as a plain quoted column.

        Returns:
            A ``(sql, params)`` tuple. Params are ordered annotation params
            first (since annotation SQL appears in the SELECT clause, before
            WHERE), then WHERE params, then HAVING params -- callers combining
            this with other query fragments (e.g. set operations) must
            preserve that order.

        Caveats:
            - ``SELECT FOR UPDATE`` raises ``QueryFault`` on SQLite (not
              supported by the dialect); use ``atomic()`` transactions there
              instead.
            - Field names throughout are assumed pre-validated by the chain
              methods that populated this state (``_SAFE_FIELD_RE``), so this
              method does not re-validate them.
        """
        from aquilia.models.aggregate import Aggregate
        from aquilia.models.expression import Expression

        dialect = self._get_dialect()
        # Annotation params must come BEFORE where params in the final list
        # because annotation SQL appears in SELECT (before WHERE).
        annotation_params: list[Any] = []

        if count:
            col = "COUNT(*)"
        elif columns is not None:
            # Explicit column list (from values())
            col_parts = []
            for f in columns:
                if f in self._annotations:
                    expr = self._annotations[f]
                    if isinstance(expr, (Aggregate, Expression)):
                        sql_frag, expr_params = expr.as_sql(dialect)
                        col_parts.append(f'{sql_frag} AS "{f}"')
                        annotation_params.extend(expr_params)
                    else:
                        col_parts.append(f'{expr} AS "{f}"')
                else:
                    col_parts.append(f'"{f}"')
            col = ", ".join(col_parts)
        elif self._annotations:
            parts: list[str] = []
            # Determine base columns
            if self._only_fields:
                parts.extend(f'"{f}"' for f in self._only_fields)
            elif self._defer_fields and hasattr(self._model_cls, "_column_names"):
                for cn in self._model_cls._attr_names:
                    if cn not in self._defer_fields:
                        field = self._model_cls._fields.get(cn)
                        if field:
                            parts.append(f'"{field.column_name}"')
            else:
                parts.append(f'"{self._table}".*')
            for alias, expr in self._annotations.items():
                if isinstance(expr, (Aggregate, Expression)):
                    sql_frag, expr_params = expr.as_sql(dialect)
                    parts.append(f'{sql_frag} AS "{alias}"')
                    annotation_params.extend(expr_params)
                else:
                    parts.append(f'{expr} AS "{alias}"')
            col = ", ".join(parts)
        elif self._only_fields:
            col = ", ".join(f'"{f}"' for f in self._only_fields)
        elif self._defer_fields and hasattr(self._model_cls, "_attr_names"):
            selected = []
            for cn in self._model_cls._attr_names:
                if cn not in self._defer_fields:
                    field = self._model_cls._fields.get(cn)
                    if field:
                        selected.append(f'"{field.column_name}"')
            col = ", ".join(selected) if selected else "*"
        else:
            col = "*" if not self._select_related else f'"{self._table}".*'

        # ── select_related: add aliased columns for joined tables ─────
        if self._select_related and not count and columns is None:
            from aquilia.models.fields_module import ForeignKey, OneToOneField

            extra_cols = []
            for rel_name in self._select_related:
                field = self._model_cls._fields.get(rel_name)
                if isinstance(field, (ForeignKey, OneToOneField)):
                    related_model = field.related_model
                    if related_model is None:
                        from aquilia.models.registry import ModelRegistry as _Reg

                        target_name = field.to if isinstance(field.to, str) else field.to.__name__
                        related_model = _Reg.get(target_name)
                    if related_model is not None:
                        rtable = related_model._table_name
                        for rattr, rfield in related_model._fields.items():
                            alias = f"{rel_name}__{rattr}"
                            extra_cols.append(f'"{rtable}"."{rfield.column_name}" AS "{alias}"')
            if extra_cols:
                col = col + ", " + ", ".join(extra_cols)

        distinct = "DISTINCT " if self._distinct and not count else ""
        sql = f'SELECT {distinct}{col} FROM "{self._table}"'

        # ── select_related: generate LEFT JOINs for FK fields ────────
        if self._select_related and not count:
            from aquilia.models.fields_module import ForeignKey, OneToOneField

            for rel_name in self._select_related:
                field = self._model_cls._fields.get(rel_name)
                if isinstance(field, (ForeignKey, OneToOneField)):
                    related_model = field.related_model
                    if related_model is None:
                        from aquilia.models.registry import ModelRegistry as _Reg

                        target_name = field.to if isinstance(field.to, str) else field.to.__name__
                        related_model = _Reg.get(target_name)
                    if related_model is not None:
                        rtable = related_model._table_name
                        rpk = related_model._pk_name
                        fk_col = field.column_name
                        sql += f' LEFT JOIN "{rtable}" ON "{self._table}"."{fk_col}" = "{rtable}"."{rpk}"'

        # Combine params: annotation params first, then WHERE params
        params = annotation_params + self._params.copy()

        if self._wheres:
            sql += " WHERE " + " AND ".join(f"({w})" for w in self._wheres)

        if self._group_by:
            sql += " GROUP BY " + ", ".join(f'"{g}"' for g in self._group_by)

        if self._having:
            sql += " HAVING " + " AND ".join(f"({h})" for h in self._having)
            params.extend(self._having_params)

        if not count and self._order_clauses:
            sql += " ORDER BY " + ", ".join(self._order_clauses)
        elif not count and not self._order_clauses and hasattr(self._model_cls, "_meta"):
            meta_ordering = getattr(self._model_cls._meta, "ordering", [])
            if meta_ordering:
                default_order = []
                for f in meta_ordering:
                    raw = f.lstrip("-")
                    if not _SAFE_FIELD_RE.match(raw):
                        logger.warning("Meta.ordering field %r rejected by _SAFE_FIELD_RE — skipped", f)
                        continue
                    if f.startswith("-"):
                        default_order.append(f'"{raw}" DESC')
                    else:
                        default_order.append(f'"{raw}" ASC')
                if default_order:
                    sql += " ORDER BY " + ", ".join(default_order)

        if not count and self._limit_val is not None:
            sql += f" LIMIT {self._limit_val}"
        if not count and self._offset_val is not None:
            sql += f" OFFSET {self._offset_val}"

        # SELECT FOR UPDATE (PostgreSQL/MySQL only)
        if self._select_for_update and not count:
            if dialect == "sqlite":
                raise QueryFault(
                    model=getattr(self._model_cls, "__name__", self._table),
                    operation="select_for_update",
                    reason="SELECT FOR UPDATE is not supported on SQLite. "
                    "Use transactions (atomic()) for concurrency control.",
                )
            else:
                sql += " FOR UPDATE"
                if self._sfu_nowait:
                    sql += " NOWAIT"
                elif self._sfu_skip_locked:
                    sql += " SKIP LOCKED"

        # Prepend CTEs if present
        if getattr(self, "_ctes", None):
            dialect = self._get_dialect()
            cte_parts = []
            cte_params_list = []
            for cte in self._ctes:
                cte_sql, cte_params = cte.as_sql(dialect)
                cte_parts.append(cte_sql)
                cte_params_list.extend(cte_params)
            keyword = "WITH RECURSIVE" if getattr(self, "_has_recursive_cte", False) else "WITH"
            cte_preamble = f"{keyword} {', '.join(cte_parts)}"
            sql = f"{cte_preamble} {sql}"
            params = cte_params_list + params

        return sql, params

    # ── Terminal methods (async, execute query) ──────────────────────

    async def all(self) -> list[TModel]:
        """Execute and return all matching rows as model instances."""
        if self._is_none:
            return []

        # Return cached results if available
        if self._result_cache is not None:
            return self._result_cache

        sql, params = self._build_select()

        # Apply set operations (UNION, INTERSECT, EXCEPT)
        if self._set_operations:
            for op, other_qs in self._set_operations:
                other_sql, other_params = other_qs._build_select()
                sql = f"({sql}) {op} ({other_sql})"
                params.extend(other_params)

        rows = await self._db.fetch_all(sql, params)

        instances = self._hydrate_rows(rows)

        # ── prefetch_related: execute separate queries for related objects ──
        if self._prefetch_related and instances:
            await self._execute_prefetch(instances)

        # Cache results
        self._result_cache = instances
        return instances

    def _hydrate_rows(self, rows: list[Any]) -> list[TModel]:
        """
        Convert raw DB rows into model instances, splitting select_related's
        joined ``rel_name__attr`` aliased columns into nested related-model
        instances along the way.

        Shared by every terminal method that materializes rows (``all()``,
        ``first()``, ``one()``) so select_related hydration -- and any future
        row-processing step -- can't silently drift out of sync between them.
        """
        # ── select_related: split joined columns into nested objects ──
        if self._select_related:
            from aquilia.models.fields_module import ForeignKey, OneToOneField
            from aquilia.models.registry import ModelRegistry as _Reg

            # Build metadata for splitting
            sr_meta = []  # (rel_name, related_model)
            for rel_name in self._select_related:
                field = self._model_cls._fields.get(rel_name)
                if isinstance(field, (ForeignKey, OneToOneField)):
                    related_model = field.related_model
                    if related_model is None:
                        target_name = field.to if isinstance(field.to, str) else field.to.__name__
                        related_model = _Reg.get(target_name)
                    if related_model is not None:
                        sr_meta.append((rel_name, related_model))

            instances = []
            for row in rows:
                row_dict = dict(row)
                # Extract related model data from aliased columns
                for rel_name, related_model in sr_meta:
                    related_data = {}
                    prefix = f"{rel_name}__"
                    has_data = False
                    for key in list(row_dict.keys()):
                        if key.startswith(prefix):
                            attr_name = key[len(prefix) :]
                            val = row_dict.pop(key)
                            related_data[attr_name] = val
                            if val is not None:
                                has_data = True
                    # Build related instance (or None for LEFT JOIN miss)
                    related_instance = related_model.from_row(related_data) if has_data else None
                    # We'll attach it after creating the parent instance
                    row_dict[f"_sr_{rel_name}"] = related_instance

                instance = self._model_cls.from_row(row_dict)
                # Attach select_related instances to parent
                for rel_name, _ in sr_meta:
                    sr_key = f"_sr_{rel_name}"
                    related_obj = getattr(instance, sr_key, row_dict.get(sr_key))
                    setattr(instance, rel_name, related_obj)
                    # Clean up the temp attribute
                    with contextlib.suppress(AttributeError):
                        delattr(instance, sr_key)
                instances.append(instance)
            return instances

        # Native batch hydration. One boundary crossing for the whole page
        # instead of a Python frame per row: at 100 rows the crossing is ~0.07 ns
        # per value, so the interpretation loop is what actually moves.
        #
        # The plan is keyed on (model, row shape) because row shape varies with
        # only()/defer()/values(). It returns None -- and the batch runs in
        # Python -- for any shape or value it cannot handle with certainty, and
        # a batch either completes fully or produces nothing, never a partial
        # result (04 §7).
        if rows:
            first = rows[0]
            if type(rows) is list and isinstance(first, dict):
                plan = row_plan_for(self._model_cls, tuple(first.keys()))
                if plan is not None:
                    hydrated = plan.execute(rows)
                    if hydrated is not None:
                        return hydrated

        return [self._model_cls.from_row(row) for row in rows]

    async def _execute_prefetch(self, instances: list[TModel]) -> None:
        """
        Execute prefetch_related queries and attach results to instances.

        For each prefetch lookup:
        - If it's a ForeignKey: fetch related objects by collected FK IDs
        - If it's a M2M: fetch via junction table
        - If it's a Prefetch object: use its custom queryset
        """
        from aquilia.models.fields_module import ForeignKey, OneToOneField
        from aquilia.models.registry import ModelRegistry as _Reg

        for lookup in self._prefetch_related:
            if isinstance(lookup, Prefetch):
                attr_name = lookup.lookup
                to_attr = lookup.to_attr
                custom_qs = lookup.queryset
            else:
                attr_name = lookup
                to_attr = lookup
                custom_qs = None

            field = self._model_cls._fields.get(attr_name)

            if isinstance(field, (ForeignKey, OneToOneField)):
                # Forward FK prefetch
                related_model = field.related_model
                if related_model is None:
                    target_name = field.to if isinstance(field.to, str) else field.to.__name__
                    related_model = _Reg.get(target_name)
                if related_model is None:
                    continue

                # Collect FK values from instances
                fk_values = set()
                for inst in instances:
                    fk_val = getattr(inst, attr_name, None)
                    if fk_val is not None:
                        fk_values.add(fk_val)

                if not fk_values:
                    for inst in instances:
                        setattr(inst, to_attr, None)
                    continue

                # Fetch related objects
                if custom_qs is not None:
                    related_objects = await custom_qs.filter(**{f"{related_model._pk_attr}__in": list(fk_values)}).all()
                else:
                    related_objects = (
                        await related_model.query().filter(**{f"{related_model._pk_attr}__in": list(fk_values)}).all()
                    )

                # Index by PK
                related_map = {getattr(obj, related_model._pk_attr): obj for obj in related_objects}

                # Attach to instances
                for inst in instances:
                    fk_val = getattr(inst, attr_name, None)
                    setattr(inst, to_attr, related_map.get(fk_val))

            elif attr_name in self._model_cls._m2m_fields:
                # M2M prefetch
                m2m = self._model_cls._m2m_fields[attr_name]
                related_model = m2m.related_model
                if related_model is None:
                    target_name = m2m.to if isinstance(m2m.to, str) else m2m.to.__name__
                    related_model = _Reg.get(target_name)
                if related_model is None:
                    continue

                jt = m2m.junction_table_name(self._model_cls)
                src_col, tgt_col = m2m.junction_columns(self._model_cls)
                pk_attr = self._model_cls._pk_attr

                # Collect PKs
                pk_values = [getattr(inst, pk_attr) for inst in instances]
                if not pk_values:
                    continue

                placeholders = ", ".join("?" for _ in pk_values)
                junction_sql = f'SELECT "{src_col}", "{tgt_col}" FROM "{jt}" WHERE "{src_col}" IN ({placeholders})'
                junction_rows = await self._db.fetch_all(junction_sql, pk_values)

                # Collect target IDs
                target_ids = set()
                src_to_targets: dict[Any, list[Any]] = {}  # source_pk -> [target_pk, ...]
                for row in junction_rows:
                    src_pk = row[src_col]
                    tgt_pk = row[tgt_col]
                    target_ids.add(tgt_pk)
                    src_to_targets.setdefault(src_pk, []).append(tgt_pk)

                # Fetch target objects
                if target_ids:
                    target_pk_name = related_model._pk_attr
                    if custom_qs is not None:
                        related_objects = await custom_qs.filter(**{f"{target_pk_name}__in": list(target_ids)}).all()
                    else:
                        related_objects = (
                            await related_model.query().filter(**{f"{target_pk_name}__in": list(target_ids)}).all()
                        )
                    target_map = {getattr(obj, target_pk_name): obj for obj in related_objects}
                else:
                    target_map = {}

                # Attach to instances
                for inst in instances:
                    inst_pk = getattr(inst, pk_attr)
                    tgt_pks = src_to_targets.get(inst_pk, [])
                    setattr(
                        inst,
                        to_attr,
                        [target_map[pk] for pk in tgt_pks if pk in target_map],
                    )

    async def one(self) -> TModel:
        """
        Return exactly one row. Raises if 0 or >1 (Aquilia-only).

        Use this when you expect exactly one result and want strict validation.
        """
        if self._is_none:
            raise ModelNotFoundFault(model_name=self._model_cls.__name__)

        sql, params = self._build_select()
        sql += " LIMIT 2"
        rows = await self._db.fetch_all(sql, params)
        if len(rows) == 0:
            raise ModelNotFoundFault(model_name=self._model_cls.__name__)
        if len(rows) > 1:
            raise QueryFault(
                model=self._model_cls.__name__,
                operation="one",
                reason="Multiple rows found, expected one",
            )
        instances = self._hydrate_rows(rows)
        if self._prefetch_related:
            await self._execute_prefetch(instances)
        return instances[0]

    async def first(self) -> TModel | None:
        """Return first matching row or None."""
        if self._is_none:
            return None
        sql, params = self._build_select()
        sql += " LIMIT 1"
        rows = await self._db.fetch_all(sql, params)
        if not rows:
            return None
        instances = self._hydrate_rows(rows)
        if self._prefetch_related:
            await self._execute_prefetch(instances)
        return instances[0]

    async def last(self) -> TModel | None:
        """Return last matching row or None (reverses ordering)."""
        if self._is_none:
            return None
        new = self._clone()
        if new._order_clauses:
            reversed_order = []
            for clause in new._order_clauses:
                if clause.endswith(" ASC"):
                    reversed_order.append(clause.replace(" ASC", " DESC"))
                elif clause.endswith(" DESC"):
                    reversed_order.append(clause.replace(" DESC", " ASC"))
                else:
                    reversed_order.append(clause)
            new._order_clauses = reversed_order
        else:
            pk = self._model_cls._pk_name
            new._order_clauses = [f'"{pk}" DESC']
        return await new.first()

    async def latest(self, field_name: str | None = None) -> TModel:
        """
        Return the latest record by date field.

        Uses Meta.get_latest_by if field_name is not provided.
        """
        field = field_name or getattr(self._model_cls._meta, "get_latest_by", None)
        if not field:
            raise QueryFault(
                message="latest() requires 'field_name' or Meta.get_latest_by",
            )
        result = await self.order(f"-{field}").first()
        if result is None:
            raise ModelNotFoundFault(model_name=self._model_cls.__name__)
        return result

    async def earliest(self, field_name: str | None = None) -> TModel:
        """
        Return the earliest record by date field.

        Uses Meta.get_latest_by if field_name is not provided.
        """
        field = field_name or getattr(self._model_cls._meta, "get_latest_by", None)
        if not field:
            raise QueryFault(
                message="earliest() requires 'field_name' or Meta.get_latest_by",
            )
        result = await self.order(field).first()
        if result is None:
            raise ModelNotFoundFault(model_name=self._model_cls.__name__)
        return result

    async def count(self) -> int:
        """Return count of matching rows."""
        if self._is_none:
            return 0
        sql, params = self._build_select(count=True)
        val = await self._db.fetch_val(sql, params)
        return int(val) if val else 0

    async def exists(self) -> bool:
        """
        Check if any matching rows exist.

        Uses SELECT EXISTS(...LIMIT 1) for efficient short-circuit evaluation
        instead of COUNT(*) which must scan all matching rows.

        Usage:
            if await User.objects.filter(email="a@b.com").exists():
                print("Found!")
        """
        if self._is_none:
            return False
        # Build a lightweight SELECT 1 query with LIMIT 1
        inner_sql, params = self._build_select()
        # Replace SELECT ... FROM with SELECT 1 FROM for efficiency
        from_idx = inner_sql.upper().find(" FROM ")
        if from_idx != -1:
            inner_sql = "SELECT 1" + inner_sql[from_idx:]
        # Add LIMIT 1 if not already present
        if "LIMIT" not in inner_sql.upper():
            inner_sql += " LIMIT 1"
        exists_sql = f"SELECT EXISTS ({inner_sql})"
        val = await self._db.fetch_val(exists_sql, params)
        return bool(val)

    async def update(self, values: dict[str, Any] | None = None, **kwargs: Any) -> int:
        """
        Update matching rows. Returns number of affected rows.

        Supports F() expressions for race-safe updates:
            await Product.objects.filter(id=1).update(stock=F("stock") - 1)

        .. note::
            **Signals are NOT fired** for bulk ``update()``.  ``pre_save``
            and ``post_save`` signals are only sent when using instance-level
            ``save()``.  If you need signals for each row, iterate with
            ``async for obj in qs`` and call ``await obj.save()``.
        """
        if self._is_none:
            return 0
        from aquilia.models.expression import Expression

        dialect = self._get_dialect()
        data = {**(values or {}), **kwargs}
        set_parts = []
        set_params = []

        for k, v in data.items():
            _validate_field_name(k, context="update")
            if isinstance(v, Expression):
                expr_sql, expr_params = v.as_sql(dialect)
                set_parts.append(f'"{k}" = {expr_sql}')
                set_params.extend(expr_params)
            else:
                # Apply field.to_db() conversion if the field exists
                field = self._model_cls._fields.get(k) if hasattr(self._model_cls, "_fields") else None
                if field is None:
                    # A foreign key is updated by its column name (``user_id=``)
                    # while ``_fields`` is keyed by the relation attribute
                    # (``user``); resolve through the column map -- the same
                    # fallback _coerce_filter_value applies to filters.
                    mapped = getattr(self._model_cls, "_col_to_attr", {}).get(k)
                    if mapped is not None:
                        field = mapped[1]
                if field is not None:
                    v = field.to_db(v, dialect=dialect)
                set_parts.append(f'"{k}" = ?')
                set_params.append(v)

        sql = f'UPDATE "{self._table}" SET {", ".join(set_parts)}'
        params = set_params.copy()

        if self._wheres:
            sql += " WHERE " + " AND ".join(f"({w})" for w in self._wheres)
            params.extend(self._params)

        cursor = await self._db.execute(sql, params)
        return int(cursor.rowcount or 0)

    async def delete(self) -> int:
        """Delete matching rows. Returns number of deleted rows.

        .. note::
            **Signals are NOT fired** for bulk ``delete()``.  ``pre_delete``
            and ``post_delete`` signals are only sent when using instance-level
            ``delete_instance()``.  On-delete cascade handlers are also
            bypassed.  If you need per-instance behaviour, iterate and call
            ``await obj.delete_instance()`` on each object.
        """
        if self._is_none:
            return 0
        sql = f'DELETE FROM "{self._table}"'
        params = self._params.copy()

        if self._wheres:
            sql += " WHERE " + " AND ".join(f"({w})" for w in self._wheres)

        cursor = await self._db.execute(sql, params)
        return int(cursor.rowcount or 0)

    async def values(self, *fields: str) -> list[dict[str, Any]]:
        """
        Return rows as dicts with only specified field values.

        Respects all query state: filters, ordering, group_by, having,
        annotations, set operations, limit/offset.

        Usage:
            data = await User.objects.values("id", "name")
            # [{"id": 1, "name": "Alice"}, ...]

            # With annotations:
            data = await User.objects.annotate(num=Count("id")).values("role", "num")
        """
        if self._is_none:
            return []

        # Validate field names to prevent identifier injection, resolve
        # them against the model (``values('no_such_col')`` used to render
        # the bare string as a SQL literal -- one per row -- silently), and
        # normalize to column names.
        col_list: list[str] | None
        if fields:
            resolved: list[str] = []
            for f in fields:
                attr, field = self._resolve_field_spec(f, context="values", allow_annotation=True)
                # Annotation aliases keep their alias name (the SELECT
                # renders them as ``expr AS "alias"``); real fields use
                # their column name.
                resolved.append(field.column_name if field is not None else attr)
            col_list = resolved
        else:
            col_list = None

        # Delegate to _build_select with explicit column list
        sql, params = self._build_select(columns=col_list)

        # Set operations
        if self._set_operations:
            for op, other_qs in self._set_operations:
                other_sql, other_params = other_qs._build_select()
                sql = f"({sql}) {op} ({other_sql})"
                params.extend(other_params)

        rows = await self._db.fetch_all(sql, params)
        return rows

    async def values_list(self, *fields: str, flat: bool = False) -> list[Any]:
        """
        Return field values as tuples, or flat list if single field + flat=True.

        Usage:
            names = await User.objects.values_list("name", flat=True)
            # ["Alice", "Bob", ...]
        """
        # values() normalizes names to column names; re-resolve here so the
        # flat list keeps indexing the dict keys values() actually produced
        # (e.g. the FK spelling ``author_id`` -- same column, same name).
        resolved_names: list[str] | None = None
        if fields:
            resolved_names = []
            for f in fields:
                attr, field = self._resolve_field_spec(f, context="values_list", allow_annotation=True)
                resolved_names.append(field.column_name if field is not None else attr)
        rows = await self.values(*fields)
        if flat and len(fields) == 1:
            key = resolved_names[0] if resolved_names else fields[0]
            return [row[key] for row in rows]
        return [tuple(row.values()) for row in rows]

    async def in_bulk(self, id_list: list[Any], *, batch_size: int = 999) -> dict[Any, TModel]:
        """
        Return a dict mapping PKs to instances for the given ID list.

        To prevent extremely large IN clauses the list is automatically
        chunked into batches of ``batch_size`` (default 999, SQLite max).

        Usage:
            users = await User.objects.in_bulk([1, 2, 3])
            # {1: <User pk=1>, 2: <User pk=2>, 3: <User pk=3>}
        """
        if not id_list or self._is_none:
            return {}
        pk_name = self._model_cls._pk_name
        pk_attr = self._model_cls._pk_attr
        result: dict[Any, TModel] = {}

        # Process in batches to avoid overly large IN clauses
        for i in range(0, len(id_list), batch_size):
            chunk = id_list[i : i + batch_size]
            placeholders = ", ".join("?" for _ in chunk)
            sql = f'SELECT * FROM "{self._table}" WHERE "{pk_name}" IN ({placeholders})'
            rows = await self._db.fetch_all(sql, list(chunk))
            for row in rows:
                instance = self._model_cls.from_row(row)
                result[getattr(instance, pk_attr)] = instance
        return result

    async def aggregate(self, **expressions: Any) -> dict[str, Any]:
        """
        Compute aggregates and return a dict.

        Usage:
            result = await Product.objects.aggregate(
                avg_price=Avg("price"),
                total=Count("id"),
                max_price=Max("price"),
            )
            # {"avg_price": 25.5, "total": 100, "max_price": 99.99}
        """
        if self._is_none:
            return {alias: None for alias in expressions}
        from aquilia.models.aggregate import Aggregate
        from aquilia.models.expression import Expression

        dialect = self._get_dialect()
        select_parts = []
        params: list[Any] = []
        for alias, expr in expressions.items():
            if isinstance(expr, (Aggregate, Expression)):
                sql_fragment, expr_params = expr.as_sql(dialect)
                select_parts.append(f'{sql_fragment} AS "{alias}"')
                params.extend(expr_params)
            else:
                raise QueryFault(
                    model=self._model_cls.__name__,
                    operation="aggregate",
                    reason=f"aggregate() expects Aggregate/Expression objects, got {type(expr).__name__}. "
                    "Raw strings are not allowed — use Count(), Sum(), Avg(), etc.",
                )

        sql = f'SELECT {", ".join(select_parts)} FROM "{self._table}"'
        if self._wheres:
            sql += " WHERE " + " AND ".join(f"({w})" for w in self._wheres)
            params.extend(self._params)

        row = await self._db.fetch_one(sql, params)
        return dict(row) if row else {alias: None for alias in expressions}

    async def create(self, **data: Any) -> TModel:
        """
        Create a new record (shortcut on queryset).

        Usage:
            user = await User.objects.filter(role="admin").create(
                name="Admin", email="admin@test.com"
            )
        """
        return await self._model_cls.create(**data)

    async def get_or_create(self, defaults: dict[str, Any] | None = None, **lookup: Any) -> tuple[TModel, bool]:
        """
        Get existing or create new.

        Returns (instance, created) tuple.
        """
        return await self._model_cls.get_or_create(defaults=defaults, **lookup)

    async def update_or_create(self, defaults: dict[str, Any] | None = None, **lookup: Any) -> tuple[TModel, bool]:
        """
        Update existing or create new.

        Returns (instance, created) tuple.
        """
        return await self._model_cls.update_or_create(defaults=defaults, **lookup)

    async def find_or_create(
        self,
        defaults: dict[str, Any] | None = None,
        create_defaults: dict[str, Any] | None = None,
        **lookup: Any,
    ) -> tuple[TModel, bool]:
        """
        Atomically find an existing record or create a new one.

        Unlike ``get_or_create()``, this method is truly atomic at the database
        level using ``INSERT ... ON CONFLICT DO NOTHING``, avoiding TOCTOU race
        conditions under concurrent access.

        Parameters
        ----------
        defaults : dict[str, Any] | None
            Extra fields to set only when creating a new record.
        create_defaults : dict[str, Any] | None
            Override values for creation that take precedence over both
            ``lookup`` and ``defaults``.
        **lookup : Any
            Field=value pairs to match. Must have a unique constraint.

        Returns
        -------
        tuple[Model, bool]
            (instance, was_created) - True if new record was created.
        """
        return await self._model_cls.find_or_create(defaults=defaults, create_defaults=create_defaults, **lookup)

    async def explain(self, *, format: str | None = None) -> str:
        """
        Return the query execution plan (EXPLAIN).

        Dialect-aware: uses EXPLAIN QUERY PLAN for SQLite,
        EXPLAIN (FORMAT ...) for PostgreSQL, EXPLAIN for MySQL.

        Usage:
            plan = await User.objects.filter(active=True).explain()
            print(plan)
        """
        # Whitelist allowed format values to prevent injection
        _ALLOWED_FORMATS = {"TEXT", "JSON", "YAML", "XML", "TRADITIONAL", "TREE"}
        if format is not None and format.upper() not in _ALLOWED_FORMATS:
            raise QueryFault(
                message=f"Invalid EXPLAIN format: {format!r}. Allowed: {', '.join(sorted(_ALLOWED_FORMATS))}",
            )

        sql, params = self._build_select()
        dialect = self._get_dialect()
        if dialect == "postgresql":
            fmt = format or "TEXT"
            explain_sql = f"EXPLAIN (FORMAT {fmt.upper()}) {sql}"
        elif dialect == "mysql":
            explain_sql = f"EXPLAIN FORMAT=JSON {sql}" if format and format.upper() == "JSON" else f"EXPLAIN {sql}"
        else:
            explain_sql = f"EXPLAIN QUERY PLAN {sql}"
        rows = await self._db.fetch_all(explain_sql, params)
        return "\n".join(str(row) for row in rows)

    # ── Iteration support ────────────────────────────────────────────

    def __aiter__(self):
        """
        Async iteration over queryset results.

        Uses chunked fetching when iterator() was called, otherwise loads
        all results into memory on first iteration.

        Usage:
            async for user in User.objects.filter(active=True):
                print(user.name)

            # Memory-efficient for large tables:
            async for user in User.objects.filter(active=True).iterator(chunk_size=500):
                print(user.name)
        """
        chunk = self._iterator_chunk_size
        if chunk is not None:
            return _ChunkedQueryIterator(self, chunk_size=chunk)
        return _QueryIterator(self)

    def __repr__(self) -> str:
        """Debug string showing the rendered SQL and params (or ``.none()`` for an empty queryset).

        Building the SQL here mirrors what ``all()``/``first()``/etc. would
        actually run, so ``repr(qs)`` is safe to use for debugging without
        triggering a query -- ``_build_select()`` only inspects accumulated
        chain state, it never executes.
        """
        if self._is_none:
            return f"<Q: {self._model_cls.__name__}.none()>"
        sql, params = self._build_select()
        return f"<Q: {sql} {params}>"

    @property
    def query(self) -> str:
        """
        Return the raw SQL that would be executed.

        Usage:
            print(User.objects.filter(active=True).query)
        """
        sql, params = self._build_select()
        return sql


class _QueryIterator:
    """Async iterator for Q querysets -- loads all results on first iteration."""

    def __init__(self, query: Q):
        """Wrap *query* -- results aren't fetched until the first ``__anext__`` call."""
        self._query = query
        self._results: list | None = None
        self._index = 0

    async def __anext__(self):
        """Return the next row, executing and caching ``query.all()`` lazily on first call.

        Raises ``StopAsyncIteration`` once every row has been yielded.
        """
        if self._results is None:
            self._results = await self._query.all()
        if self._index >= len(self._results):
            raise StopAsyncIteration
        item = self._results[self._index]
        self._index += 1
        return item


class _ChunkedQueryIterator:
    """Memory-efficient async iterator that fetches results in chunks.

    Instead of loading all rows at once, fetches ``chunk_size`` rows per
    batch using LIMIT/OFFSET, yielding one row at a time.
    """

    def __init__(self, query: Q, chunk_size: int = 2000):
        """Wrap *query* to fetch results in batches of *chunk_size* rows via LIMIT/OFFSET."""
        self._query = query
        self._chunk_size = chunk_size
        self._offset = 0
        self._remaining = getattr(query, "_limit_val", None)
        self._buffer: list = []
        self._index = 0
        self._exhausted = False

    async def __anext__(self):
        """Return the next row, fetching a new chunk from the database once the current buffer is exhausted.

        Applies ``limit(chunk_size).offset(offset)`` on top of the wrapped
        query for each batch (bypassing its result cache so every batch hits
        the database), and marks itself exhausted -- raising
        ``StopAsyncIteration`` on this and all subsequent calls -- once a
        batch comes back shorter than ``chunk_size`` or empty.

        A user-set ``limit()`` on the wrapped query is respected rather
        than clobbered: the per-batch LIMIT is capped at the number of
        rows still below the user limit (so ``limit(1).iterator(2)``
        yields at most one row instead of every row), and the iterator
        stops as soon as that budget is exhausted.
        """
        if self._index >= len(self._buffer):
            if self._exhausted:
                raise StopAsyncIteration
            if self._remaining is not None and self._remaining <= 0:
                raise StopAsyncIteration
            # Fetch next chunk, never asking for more rows than the
            # user-set limit still allows.
            fetch_size = self._chunk_size
            if self._remaining is not None:
                fetch_size = min(fetch_size, self._remaining)
                if fetch_size <= 0:
                    raise StopAsyncIteration
            chunk_qs = self._query.limit(fetch_size).offset(self._offset)
            # Bypass cache for chunk fetching
            chunk_qs._result_cache = None
            self._buffer = await chunk_qs.all()
            self._index = 0
            self._offset += len(self._buffer)
            if self._remaining is not None:
                self._remaining -= len(self._buffer)
                if self._remaining <= 0:
                    self._exhausted = True
            if len(self._buffer) < fetch_size:
                self._exhausted = True
            if not self._buffer:
                raise StopAsyncIteration
        item = self._buffer[self._index]
        self._index += 1
        return item
