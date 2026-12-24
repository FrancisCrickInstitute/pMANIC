from __future__ import annotations

from manic.models.database import get_connection
from manic.validation.peak_verdict import PeakReview


def set_peak_review(
    compound: str, samples: str | list[str], review: PeakReview | None
) -> None:
    """Save one review for every sample, or for none of them on an error."""
    keys = [(compound, s) for s in ([samples] if isinstance(samples, str) else samples)]
    with get_connection() as conn:
        if review is None:
            conn.executemany(
                "DELETE FROM peak_review WHERE compound_name = ? AND sample_name = ?",
                keys,
            )
            return
        conn.executemany(
            """
            INSERT OR REPLACE INTO peak_review (compound_name, sample_name, review)
            VALUES (?, ?, ?)
            """,
            [(*key, review.value) for key in keys],
        )


def get_peak_reviews() -> dict[tuple[str, str], PeakReview]:
    with get_connection() as conn:
        rows = conn.execute(
            "SELECT compound_name, sample_name, review FROM peak_review"
        ).fetchall()
    return {
        (row["compound_name"], row["sample_name"]): PeakReview(row["review"])
        for row in rows
    }

