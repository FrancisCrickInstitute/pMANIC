"""
Session Activity Service

Manages session-specific compound data that overrides default compound parameters.
This allows users to temporarily modify integration parameters (loffset, roffset, mass0)
for specific compound-sample combinations without permanently altering the base compound data.

The session_activity table acts as an overlay on top of the compounds table,
providing sample-specific parameter overrides that persist during the current session.
"""

import logging
import sqlite3
import statistics
from contextlib import nullcontext
from dataclasses import dataclass
from typing import Iterable, List, Optional

from manic.models.database import get_connection

logger = logging.getLogger(__name__)


@dataclass(frozen=True, slots=True)
class FieldSummary:
    """Median, minimum and maximum effective value across active samples."""

    median: float
    minimum: float
    maximum: float

    @property
    def differs(self) -> bool:
        return self.minimum != self.maximum


@dataclass(frozen=True, slots=True)
class CompoundWindowSummary:
    """Effective window parameters for one compound across active samples."""

    retention_time: FieldSummary
    loffset: FieldSummary
    roffset: FieldSummary

    @property
    def has_differences(self) -> bool:
        return (
            self.retention_time.differs
            or self.loffset.differs
            or self.roffset.differs
        )


def format_window_value(value: float) -> str:
    """Format a retention time or offset to up to 4 decimals with trailing zeros trimmed."""
    text = f"{float(value):.4f}".rstrip("0").rstrip(".")
    return "0" if text in ("", "-0") else text


def format_tr_range_cell(summary: FieldSummary) -> float | str:
    """Return a single numeric value when min equals max, else '<min> to <max>'."""
    if summary.minimum == summary.maximum:
        return summary.minimum
    return (
        f"{format_window_value(summary.minimum)} to "
        f"{format_window_value(summary.maximum)}"
    )


def _row_value(row: object, key: str, default: float = 0.0) -> float:
    if isinstance(row, dict):
        value = row.get(key, default)
    else:
        try:
            value = row[key]
        except (KeyError, IndexError, TypeError):
            value = getattr(row, key, default)
    return float(default if value is None else value)


def _row_name(row: object) -> str:
    if isinstance(row, dict):
        return str(row["compound_name"])
    try:
        return str(row["compound_name"])
    except (KeyError, IndexError, TypeError):
        return str(getattr(row, "compound_name"))


def compound_window_summaries_from_rows(
    compounds: Iterable[object],
) -> dict[str, CompoundWindowSummary]:
    """Build summaries from compound-list values alone (no per-sample overrides)."""
    summaries: dict[str, CompoundWindowSummary] = {}
    for row in compounds:
        rt = _row_value(row, "retention_time", 0.0)
        lo = _row_value(row, "loffset", 0.0)
        ro = _row_value(row, "roffset", 0.0)
        summaries[_row_name(row)] = CompoundWindowSummary(
            retention_time=FieldSummary(rt, rt, rt),
            loffset=FieldSummary(lo, lo, lo),
            roffset=FieldSummary(ro, ro, ro),
        )
    return summaries


def _summarise_field(
    override_values: list[float], base_value: float, active_sample_count: int
) -> FieldSummary:
    if active_sample_count <= 0 or not override_values:
        return FieldSummary(base_value, base_value, base_value)
    missing = max(0, active_sample_count - len(override_values))
    values = override_values + [base_value] * missing
    return FieldSummary(
        median=float(statistics.median(values)),
        minimum=min(values),
        maximum=max(values),
    )


def get_effective_compound_window_summaries(
    connection: sqlite3.Connection | None = None,
) -> dict[str, CompoundWindowSummary]:
    """Summarise effective tR, loffset and roffset per active compound across active samples.

    Active samples with no session_activity row inherit the compound's stored value.
    With zero active samples, median, min and max all equal the compound's own value.
    """
    conn_ctx = nullcontext(connection) if connection is not None else get_connection()
    with conn_ctx as conn:
        compounds = conn.execute(
            """
            SELECT compound_name, retention_time, loffset, roffset
            FROM compounds
            WHERE deleted = 0
            ORDER BY id
            """
        ).fetchall()
        active_sample_count = int(
            conn.execute(
                "SELECT COUNT(*) FROM samples WHERE deleted = 0"
            ).fetchone()[0]
        )
        # Join samples because deleting a sample sets samples.deleted = 1, not sa.sample_deleted.
        override_rows = (
            conn.execute(
                """
                SELECT sa.compound_name, sa.retention_time, sa.loffset, sa.roffset
                FROM session_activity sa
                JOIN compounds c
                    ON c.compound_name = sa.compound_name AND c.deleted = 0
                JOIN samples s
                    ON s.sample_name = sa.sample_name AND s.deleted = 0
                WHERE sa.sample_deleted = 0
                """
            ).fetchall()
            if active_sample_count > 0
            else []
        )

    overrides_by_compound: dict[str, list[sqlite3.Row]] = {}
    for row in override_rows:
        overrides_by_compound.setdefault(row["compound_name"], []).append(row)

    summaries: dict[str, CompoundWindowSummary] = {}
    for comp in compounds:
        name = comp["compound_name"]
        base_rt = float(comp["retention_time"] or 0.0)
        base_lo = float(comp["loffset"] or 0.0)
        base_ro = float(comp["roffset"] or 0.0)
        rows = overrides_by_compound.get(name, [])

        rt_overrides = [
            float(r["retention_time"]) if r["retention_time"] is not None else base_rt
            for r in rows
        ]
        lo_overrides = [
            float(r["loffset"]) if r["loffset"] is not None else base_lo
            for r in rows
        ]
        ro_overrides = [
            float(r["roffset"]) if r["roffset"] is not None else base_ro
            for r in rows
        ]

        summaries[name] = CompoundWindowSummary(
            retention_time=_summarise_field(rt_overrides, base_rt, active_sample_count),
            loffset=_summarise_field(lo_overrides, base_lo, active_sample_count),
            roffset=_summarise_field(ro_overrides, base_ro, active_sample_count),
        )
    return summaries


@dataclass(frozen=True, slots=True)
class SessionData:
    """Session-specific compound parameters for a sample"""
    compound_name: str
    sample_name: str
    retention_time: float
    loffset: float
    roffset: float
    sample_deleted: bool = False


@dataclass(frozen=True, slots=True)
class PendingRegeneration:
    compound_name: str
    retention_time: float | None
    loffset: float | None
    roffset: float | None
    sample_names: tuple[str, ...]
    regenerated_sample_names: tuple[str, ...]


class SessionActivityService:
    """
    Service for managing session activity data that overrides default compound parameters.

    This service provides CRUD operations for the session_activity table, allowing
    users to apply temporary modifications to compound parameters on a per-sample basis.
    Session data takes precedence over default compound data when present.
    """

    @staticmethod
    def update_session_data(
        compound_name: str,
        sample_names: List[str],
        retention_time: float | None,
        loffset: float | None,
        roffset: float | None,
        connection: sqlite3.Connection | None = None,
    ) -> None:
        """
        Update session activity data for multiple samples in one transaction.

        A field passed as None keeps each sample's current value: its session
        override, else the compound default. The UI passes None for a field that
        still shows a range across several samples.

        Args:
            compound_name: Name of the compound
            sample_names: List of sample names to update
            retention_time: Retention time value, or None to keep each sample's
            loffset: Left offset value, or None to keep each sample's
            roffset: Right offset value, or None to keep each sample's

        Raises:
            sqlite3.Error: If database operation fails
            ValueError: If invalid parameters provided
        """
        if not compound_name or not isinstance(compound_name, str):
            raise ValueError("Compound name must be a non-empty string")

        if not sample_names or not isinstance(sample_names, list):
            raise ValueError("Sample names must be a non-empty list")

        if not all(isinstance(name, str) and name.strip() for name in sample_names):
            raise ValueError("All sample names must be non-empty strings")

        try:
            new_values = {
                field: None if value is None else float(value)
                for field, value in (
                    ("retention_time", retention_time),
                    ("loffset", loffset),
                    ("roffset", roffset),
                )
            }
        except (ValueError, TypeError) as e:
            raise ValueError(f"Retention time and offset values must be numeric: {e}")

        if new_values["retention_time"] is not None and new_values["retention_time"] <= 0:
            raise ValueError("Retention time must be positive")
        if new_values["loffset"] is not None and new_values["loffset"] < 0:
            raise ValueError("Left offset cannot be negative")
        if new_values["roffset"] is not None and new_values["roffset"] < 0:
            raise ValueError("Right offset cannot be negative")

        logger.info(
            f"Updating session data for compound '{compound_name}' "
            f"across {len(sample_names)} samples"
        )

        try:
            connection_context = (
                nullcontext(connection)
                if connection is not None
                else get_connection()
            )
            with connection_context as conn:
                base_row = conn.execute(
                    """
                    SELECT retention_time, loffset, roffset
                    FROM compounds
                    WHERE compound_name = ? AND deleted = 0
                    LIMIT 1
                    """,
                    (compound_name,),
                ).fetchone()

                placeholders = ",".join(["?"] * len(sample_names))
                current_by_sample = {
                    row["sample_name"]: row
                    for row in conn.execute(
                        f"""
                        SELECT sample_name, retention_time, loffset, roffset
                        FROM session_activity
                        WHERE compound_name = ?
                          AND sample_deleted = 0
                          AND sample_name IN ({placeholders})
                        """,
                        (compound_name, *sample_names),
                    ).fetchall()
                }

                insert_params = []
                for sample_name in sample_names:
                    current = current_by_sample.get(sample_name, base_row)
                    values = [
                        value if value is not None
                        else current[field] if current is not None
                        else None
                        for field, value in new_values.items()
                    ]
                    if None in values:
                        raise ValueError(
                            f"No current value to keep for {sample_name}"
                        )
                    insert_params.append(
                        (compound_name, sample_name, *map(float, values))
                    )

                conn.executemany(
                    """
                    DELETE FROM session_activity
                    WHERE compound_name = ? AND sample_name = ?
                    """,
                    [(compound_name, s) for s in sample_names],
                )
                conn.executemany(
                    """
                    INSERT INTO session_activity
                        (compound_name, sample_name, retention_time, loffset, roffset, sample_deleted)
                    VALUES (?, ?, ?, ?, ?, 0)
                    """,
                    insert_params,
                )

                logger.info(
                    f"Successfully updated session data for {len(sample_names)} samples "
                    f"of compound '{compound_name}'"
                )

        except Exception as e:
            logger.error(
                f"Failed to update session data for compound '{compound_name}': {e}"
            )
            raise

    @staticmethod
    def get_session_data(compound_name: str, sample_name: str) -> Optional[SessionData]:
        """
        Retrieve session activity data for a specific compound-sample combination.
        
        Args:
            compound_name: Name of the compound
            sample_name: Name of the sample
            
        Returns:
            SessionData object if found, None otherwise
            
        Raises:
            sqlite3.Error: If database query fails
        """
        if not compound_name or not sample_name:
            return None
        
        query_sql = """
            SELECT compound_name, sample_name, retention_time, loffset, roffset, sample_deleted
            FROM session_activity 
            WHERE compound_name = ? AND sample_name = ? AND sample_deleted = 0
            LIMIT 1
        """
        
        try:
            with get_connection() as conn:
                row = conn.execute(query_sql, (compound_name, sample_name)).fetchone()
                
                if row is None:
                    return None
                
                return SessionData(
                    compound_name=row["compound_name"],
                    sample_name=row["sample_name"],
                    retention_time=row["retention_time"],
                    loffset=row["loffset"],
                    roffset=row["roffset"],
                    sample_deleted=bool(row["sample_deleted"])
                )
                
        except Exception as e:
            logger.error(
                f"Failed to retrieve session data for '{compound_name}' "
                f"in sample '{sample_name}': {e}"
            )
            return None

    @staticmethod
    def has_session_data(compound_name: str, sample_name: str) -> bool:
        """
        Check if session activity data exists for a compound-sample combination.
        
        Args:
            compound_name: Name of the compound
            sample_name: Name of the sample
            
        Returns:
            True if session data exists, False otherwise
        """
        return SessionActivityService.get_session_data(compound_name, sample_name) is not None

    @staticmethod
    def get_samples_with_session_data(compound_name: str) -> List[str]:
        """
        Get list of sample names that have session data for a specific compound.
        
        Args:
            compound_name: Name of the compound
            
        Returns:
            List of sample names with session data
        """
        if not compound_name:
            return []
        
        query_sql = """
            SELECT DISTINCT sample_name
            FROM session_activity 
            WHERE compound_name = ? AND sample_deleted = 0
            ORDER BY sample_name
        """
        
        try:
            with get_connection() as conn:
                rows = conn.execute(query_sql, (compound_name,)).fetchall()
                return [row["sample_name"] for row in rows]
                
        except Exception as e:
            logger.error(
                f"Failed to retrieve samples with session data for '{compound_name}': {e}"
            )
            return []

    @staticmethod
    def clear_session_data(compound_name: Optional[str] = None) -> None:
        """
        Clear session activity data.
        
        Args:
            compound_name: If provided, clear data only for this compound.
                          If None, clear all session data.
        """
        if compound_name:
            delete_sql = "DELETE FROM session_activity WHERE compound_name = ?"
            params = (compound_name,)
            logger.info(f"Clearing session data for compound '{compound_name}'")
        else:
            delete_sql = "DELETE FROM session_activity"
            params = ()
            logger.info("Clearing all session data")
        
        try:
            with get_connection() as conn:
                result = conn.execute(delete_sql, params)
                deleted_count = result.rowcount
                
                logger.info(f"Cleared {deleted_count} session activity records")
                
        except Exception as e:
            logger.error(f"Failed to clear session data: {e}")
            raise

    @staticmethod
    def restore_samples_to_defaults(compound_name: str, sample_names: List[str]) -> None:
        """
        Restore specific samples back to their default compound values by removing session data.
        
        Args:
            compound_name: Name of the compound
            sample_names: List of sample names to restore to defaults
            
        Raises:
            sqlite3.Error: If database operation fails
            ValueError: If invalid parameters provided
        """
        # Input validation
        if not compound_name or not isinstance(compound_name, str):
            raise ValueError("Compound name must be a non-empty string")
        
        if not sample_names or not isinstance(sample_names, list):
            raise ValueError("Sample names must be a non-empty list")
        
        if not all(isinstance(name, str) and name.strip() for name in sample_names):
            raise ValueError("All sample names must be non-empty strings")
        
        logger.info(
            f"Restoring {len(sample_names)} samples to defaults for compound '{compound_name}'"
        )
        
        try:
            with get_connection() as conn:
                # Delete session data for specified samples
                delete_sql = """
                    DELETE FROM session_activity 
                    WHERE compound_name = ? AND sample_name = ?
                """
                
                deleted_count = 0
                for sample_name in sample_names:
                    result = conn.execute(delete_sql, (compound_name, sample_name))
                    deleted_count += result.rowcount
                
                logger.info(
                    f"Successfully restored {deleted_count} samples to defaults "
                    f"for compound '{compound_name}'"
                )
                
        except Exception as e:
            logger.error(
                f"Failed to restore samples to defaults for compound '{compound_name}': {e}"
            )
            raise

    @staticmethod
    def get_session_data_for_samples(
        compound_name: str, 
        sample_names: List[str]
    ) -> List[SessionData]:
        """
        Retrieve session data for multiple samples efficiently.
        
        Args:
            compound_name: Name of the compound
            sample_names: List of sample names to query
            
        Returns:
            List of SessionData objects (may be fewer than input if some don't exist)
        """
        if not compound_name or not sample_names:
            return []
        
        placeholders = ",".join("?" for _ in sample_names)
        query_sql = f"""
            SELECT compound_name, sample_name, retention_time, loffset, roffset, sample_deleted
            FROM session_activity 
            WHERE compound_name = ? AND sample_name IN ({placeholders}) AND sample_deleted = 0
        """
        with get_connection() as conn:
            params = [compound_name] + sample_names
            rows = conn.execute(query_sql, params).fetchall()

        return [
            SessionData(
                compound_name=row["compound_name"],
                sample_name=row["sample_name"],
                retention_time=row["retention_time"],
                loffset=row["loffset"],
                roffset=row["roffset"],
                sample_deleted=bool(row["sample_deleted"]),
            )
            for row in rows
        ]