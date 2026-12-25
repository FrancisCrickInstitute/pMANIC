from __future__ import annotations

import logging
import re
from typing import Dict, FrozenSet, List, Optional, Tuple

from PySide6.QtCore import QEvent, QPoint, QSize, Qt, Signal
from PySide6.QtGui import QKeySequence, QShortcut, QValidator
from PySide6.QtWidgets import (
    QFrame,
    QGridLayout,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QMessageBox,
    QPushButton,
    QVBoxLayout,
    QWidget,
)

from manic.constants import (
    DEFAULT_RT_WINDOW,
    DEFAULT_RT_WINDOW_BUFFER,
    minimum_display_rt_window,
    minimum_extract_rt_window,
)
from manic.io.compound_reader import (
    compound_reads_cached,
    read_compound,
    read_compound_with_session,
)
from manic.io.eic_importer import samples_needing_reextraction
from manic.models.analysis import AnalysisMode
from manic.models.session_activity import PendingRegeneration, SessionActivityService
from manic.ui.sidebar_widgets import CollapsibleSection
from manic.ui.theme import set_style_property

logger = logging.getLogger(__name__)

_TOOLBAR_DECIMAL_RE = re.compile(
    r"^\s*[+-]?\d*\.?\d{0,3}(?:\s*-\s*[+-]?\d*\.?\d{0,3})?\s*$"
)


def toolbar_decimal_text_is_allowed(text: str) -> bool:
    return _TOOLBAR_DECIMAL_RE.fullmatch(text or "") is not None


PEAK_FIELDS = ("lo_input", "tr_input", "ro_input")
# Non-breaking, so a wrapped caption never strands "·" or "not" at a line end.
NOT_APPLIED = "\u00a0·\u00a0not\u00a0applied"


def _field_value(text: str) -> str:
    """A field's text as a value, so "0.10" and "0.1" are the same edit."""
    text = " ".join(text.split())
    try:
        return repr(float(text))
    except ValueError:
        return text


def _differs(texts: Dict[str, str], other: Dict[str, str]) -> bool:
    return any(
        _field_value(texts.get(name, "")) != _field_value(other.get(name, ""))
        for name in PEAK_FIELDS
    )


class ToolbarDecimalValidator(QValidator):
    def validate(self, text, pos):
        if toolbar_decimal_text_is_allowed(text):
            return QValidator.State.Acceptable, text, pos
        return QValidator.State.Invalid, text, pos


def _parse_rt_text(rt_text: str) -> tuple[str, float, Optional[tuple[float, float]]]:
    """Parse an RT input field value.

    Returns:
        (mode, rt_value, rt_range)

    Where:
        - mode is "single" or "range"
        - rt_value is the representative RT (single value, or min_rt for a range)
        - rt_range is (min_rt, max_rt) when mode == "range", else None

    Raises:
        ValueError if the format is invalid.
    """
    text = (rt_text or "").strip()
    if not text:
        raise ValueError("Retention time cannot be empty")

    m = re.match(r"^\s*([0-9]*\.?[0-9]+)\s*-\s*([0-9]*\.?[0-9]+)\s*$", text)
    if m:
        min_rt = float(m.group(1))
        max_rt = float(m.group(2))
        if min_rt <= 0 or max_rt <= 0 or min_rt > max_rt:
            raise ValueError("Invalid retention time range")
        return "range", min_rt, (min_rt, max_rt)

    rt = float(text)
    if rt <= 0:
        raise ValueError("Retention time must be positive")
    return "single", rt, None


def calculate_minimum_rt_window(
    loffset: float, roffset: float, buffer: float = DEFAULT_RT_WINDOW_BUFFER
) -> float:
    """
    Calculate minimum RT window size required to cover integration boundaries.

    The RT window must be large enough to contain both left and right integration
    boundaries. A safety buffer is added to prevent boundary conditions.

    Args:
        loffset: Left offset from retention time (minutes)
        roffset: Right offset from retention time (minutes)
        buffer: Safety buffer to add beyond max offset (minutes, default: 0.1)

    Returns:
        Minimum RT window size (minutes)

    Example:
        >>> calculate_minimum_rt_window(0.3, 0.5, buffer=0.1)
        0.6  # max(0.3, 0.5) + 0.1
    """
    return minimum_extract_rt_window(loffset, roffset, buffer)


def _parse_offset_text(text: str) -> float | None:
    """Parse an offset field; a "min - max" range parses to None (keep each sample's)."""
    values = [float(part) for part in (text or "").strip().split(" - ")]
    if len(values) > 2:
        raise ValueError("Offset must be a single number or a range")
    return values[0] if len(values) == 1 else None


def _widest_offset(text: str) -> float | None:
    parts = [part.strip() for part in (text or "").split(" - ") if part.strip()]
    if not parts:
        return None
    try:
        return max(float(part) for part in parts)
    except ValueError:
        return None


def _stored_tr_windows(compound_name: str, sample_names: List[str]) -> Dict[str, float]:
    """The stored extract window of each of the compound's EICs for these samples, or all when none."""
    from manic.models.database import get_connection

    with get_connection() as conn:
        rows = conn.execute(
            """
            SELECT sample_name, rt_window FROM eic
            WHERE compound_name = ? AND deleted = 0 AND rt_window IS NOT NULL
            """,
            (compound_name,),
        ).fetchall()
    return {
        row["sample_name"]: row["rt_window"]
        for row in rows
        if not sample_names or row["sample_name"] in sample_names
    }


class IntegrationWindow(QWidget):
    """
    Integration window widget for modifying compound parameters.

    Provides input fields for left offset, retention time, right offset, and tR window,
    along with an apply button that updates session activity data for selected plots.
    The apply button is only enabled when plots are selected.
    """

    session_data_applied = Signal(str, list)  # compound_name, sample_names

    session_data_restored = Signal(str, list)  # compound_name, sample_names

    # The fields, the selection or an unapplied edit changed.
    state_changed = Signal()

    data_regeneration_requested = Signal(
        str, object, list, object
    )  # compound_name, tr_window (one or per sample), sample_names, retention_time

    display_window_changed = Signal(str, float)  # compound_name, display_tr_window



    def __init__(
        self,
        analysis_mode: AnalysisMode | str = AnalysisMode.LABELLED,
        parent=None,
    ):
        super().__init__(parent)
        self.setObjectName("integrationWindow")
        self.analysis_mode = AnalysisMode.coerce(analysis_mode)

        self._current_compound: str = ""
        self._selected_samples: List[str] = []
        self._all_samples: List[str] = []

        self._pending_session_update: PendingRegeneration | None = None
        # What the peak fields last loaded, and each target's unapplied edit until Apply or Reset.
        self._loaded: Dict[str, str] = {}
        self._drafts: Dict[Tuple[str, FrozenSet[str]], Dict[str, str]] = {}
        # The tR window is per compound, whatever the selection, so its draft is too.
        self._window_compound = ""
        self._loaded_window = ""
        self._window_drafts: Dict[str, str] = {}
        self._display_windows: Dict[str, float] = {}
        self._pending_display_window: Tuple[str, float] | None = None
        # With both drafts open, only the one typed in last gets the primary button.
        self._last_draft = "peak"

        self._build_ui()
        self._update_apply_button_state()

    def _get_main_window(self):
        """Get the main window instance to use its message box helper."""
        widget = self
        while widget.parent():
            widget = widget.parent()
            if hasattr(widget, "_create_message_box"):
                return widget
        return None

    def _show_message(
        self, msg_type: str, title: str, text: str, informative_text: str = ""
    ):
        """Show a message using the main window's styled message box helper."""
        main_window = self._get_main_window()
        if main_window:
            main_window._create_message_box(msg_type, title, text, informative_text, self).exec()
        else:
            getattr(QMessageBox, msg_type)(self, title, text)

    def _build_ui(self):
        layout = QVBoxLayout(self)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(8)

        # The offsets and the Reset/Apply that acts on them stay whole together;
        # on a short sidebar the rows below fold instead.
        self.editor = QWidget()
        editor_layout = QVBoxLayout(self.editor)
        editor_layout.setContentsMargins(0, 0, 0, 0)
        editor_layout.setSpacing(8)

        self.scope_label = QLabel()
        self.scope_label.setObjectName("peakScope")
        self.scope_label.setProperty("role", "secondary")
        self.scope_label.setWordWrap(True)
        editor_layout.addWidget(self.scope_label)

        fields = QGridLayout()
        fields.setContentsMargins(0, 0, 0, 0)
        fields.setHorizontalSpacing(12)
        fields.setVerticalSpacing(4)
        fields.setColumnStretch(1, 1)
        for row, (label_text, obj_name, tip) in enumerate(
            [
                ("Left offset", "lo_input", "Minutes before tR where integration starts"),
                ("tR", "tr_input", "Retention time in minutes"),
                ("Right offset", "ro_input", "Minutes after tR where integration ends"),
            ]
        ):
            lbl = QLabel(label_text)
            lbl.setToolTip(tip)
            edt = QLineEdit()
            edt.setObjectName(obj_name)
            edt.setToolTip(tip)
            edt.setValidator(ToolbarDecimalValidator(edt))
            edt.returnPressed.connect(self._on_apply_clicked)
            edt.textEdited.connect(lambda: self._draft_edited("peak"))
            lbl.setBuddy(edt)  # names the field for a screen reader
            fields.addWidget(lbl, row, 0)
            fields.addWidget(edt, row, 1)
        editor_layout.addLayout(fields)

        action_row = QHBoxLayout()
        action_row.setContentsMargins(0, 0, 0, 0)
        action_row.setSpacing(8)
        self.restore_button = QPushButton("Reset")
        self.restore_button.setObjectName("RestoreButton")
        self.restore_button.clicked.connect(self._on_restore_clicked)
        action_row.addWidget(self.restore_button, 1)

        self.apply_button = QPushButton("Apply")
        self.apply_button.setObjectName("ApplyButton")
        self.apply_button.clicked.connect(self._on_apply_clicked)
        apply_key = QKeySequence("Ctrl+Return")
        self._apply_key_text = apply_key.toString(QKeySequence.SequenceFormat.NativeText)
        for key in (apply_key, QKeySequence("Ctrl+Enter")):
            QShortcut(
                key, self, self.apply_button.click, Qt.ShortcutContext.WidgetWithChildrenShortcut
            )
        action_row.addWidget(self.apply_button, 2)
        editor_layout.addLayout(action_row)
        layout.addWidget(self.editor)

        tr_window_row = QHBoxLayout()
        tr_window_row.setSpacing(8)
        tr_window_lbl = QLabel("tR window")
        tr_window_lbl.setToolTip(
            "Width of the extracted chromatogram around tR, in minutes"
        )
        self.tr_window_edit = QLineEdit()
        self.tr_window_edit.setObjectName("tr_window_input")
        self.tr_window_edit.setToolTip(tr_window_lbl.toolTip())
        # Room for a window such as 0.125 whole (with the style's 8 px padding a side):
        # a cut-off number reads as another value.
        self.tr_window_edit.setMinimumWidth(
            self.tr_window_edit.fontMetrics().horizontalAdvance("0.125") + 2 * 8 + 8
        )
        tr_window_lbl.setBuddy(self.tr_window_edit)
        self.tr_window_edit.setValidator(ToolbarDecimalValidator(self.tr_window_edit))
        self.tr_window_edit.returnPressed.connect(self._on_regenerate_clicked)
        self.tr_window_edit.textEdited.connect(lambda: self._draft_edited("window"))
        self.regenerate_button = QPushButton("Apply window")
        self.regenerate_button.setObjectName("RegenerateButton")
        self.regenerate_button.setToolTip("Ignores the plot selection")
        self.regenerate_button.clicked.connect(self._on_regenerate_clicked)
        tr_window_row.addWidget(tr_window_lbl)
        tr_window_row.addWidget(self.tr_window_edit, 1)
        tr_window_row.addWidget(self.regenerate_button)
        window_group = QWidget()
        window_layout = QVBoxLayout(window_group)
        window_layout.setContentsMargins(0, 0, 0, 0)
        window_layout.setSpacing(4)
        window_layout.addLayout(tr_window_row)
        # Apply window ignores the selection, so it states its own scope.
        self.window_scope_label = QLabel()
        self.window_scope_label.setObjectName("windowScope")
        self.window_scope_label.setProperty("role", "hint")
        self.window_scope_label.setWordWrap(True)
        window_layout.addWidget(self.window_scope_label)
        rows = QWidget()
        rows_layout = QVBoxLayout(rows)
        rows_layout.setContentsMargins(0, 0, 0, 0)
        rows_layout.setSpacing(4)
        rows_layout.addWidget(window_group)
        # Plain rows when they fit; on a short sidebar the toolbar folds them behind a
        # heading that names them, so the editor above stays whole.
        self.more = CollapsibleSection("Baseline, tR window", rows, sub=True)
        self.more.set_headless(True)
        layout.addWidget(self.more)
        layout.addStretch(1)
        # Folded, the rows open beside the sidebar, so the lists keep their rows.
        self._popover = QFrame(self, Qt.WindowType.Popup)
        self._popover.setObjectName("lowerPopover")
        self._popover.setAttribute(Qt.WidgetAttribute.WA_NoMouseReplay)
        QVBoxLayout(self._popover).setContentsMargins(12, 10, 12, 10)
        QShortcut(QKeySequence(Qt.Key.Key_Escape), self._popover, self._popover.close)
        self._popover.installEventFilter(self)
        self.more.toggled.connect(self._open_popover)

    def set_folded(self, folded: bool) -> None:
        """Fold the rows below the editor behind their heading, where they open in the
        popover, or show them as plain rows."""
        rows = self.more.body
        home = self._popover if folded else self.more
        if rows.parentWidget() is not home:
            self._popover.close()
            rows.setMinimumWidth(0)
            rows.setMaximumWidth(16777215)
            home.layout().addWidget(rows)
        self.more.set_headless(not folded)

    def _open_popover(self, expanded: bool) -> None:
        if not expanded or self.more.header.isHidden():
            return
        rows = self.more.body
        rows.setFixedWidth(self.width())  # wraps as it does in the sidebar
        # Settle the wrapped hint at that width before measuring.
        self._popover.layout().activate()
        self._popover.resize(self._popover.sizeHint())
        heading = self.more.header
        # Past the sidebar's edge, its bottom level with the heading's.
        corner = heading.mapToGlobal(QPoint(heading.width() + 24, heading.height()))
        screen = heading.screen().availableGeometry()
        top = max(corner.y() - self._popover.height(), screen.top())
        self._popover.move(min(corner.x(), screen.right() - self._popover.width()), top)
        self._popover.show()
        rows.focusNextChild()

    def eventFilter(self, watched, event):
        if watched is self._popover and event.type() == QEvent.Type.Hide:
            self.more.set_expanded(False)
        return super().eventFilter(watched, event)

    def _editor_height(self, width: int) -> int:
        height = self.editor.heightForWidth(width)
        return height if height >= 0 else self.editor.sizeHint().height()

    def editor_height(self) -> int:
        """The editor's height counting the scope line whether or not it shows,
        so a selection never moves what sits around the Peak window."""
        height = self._editor_height(self.width())
        if self.scope_label.isHidden():
            height += self.scope_label.fontMetrics().height() + self.editor.layout().spacing()
        return height

    def hasHeightForWidth(self) -> bool:
        # A parent asks a layout for height-for-width, which would count the rows below
        # at their last fitted height; the size hint counts every one.
        return False

    def lower_height(self, whole: bool) -> int:
        """Height of the rows below the editor: all of them as plain rows, or their heading
        once folded (they open in a popover)."""
        if whole or self.more.header.isHidden():
            return self.more.body.sizeHint().height()
        return self.more.header.minimumHeight()

    def sizeHint(self) -> QSize:
        hint = super().sizeHint()
        height = (
            self._editor_height(self.width()) + self.layout().spacing() + self.lower_height(True)
        )
        return QSize(hint.width(), height)

    def _format_number(self, value: float) -> str:
        if value == 0:
            return "0"
        return f"{float(value):.3f}".rstrip("0").rstrip(".") or "0"

    def display_window_for(self, compound_name: str) -> float | None:
        return self._display_windows.get(compound_name)

    def clear_display_windows(self) -> None:
        self._display_windows.clear()
        self._pending_display_window = None

    def take_pending_display_window(self) -> Tuple[str, float] | None:
        pending = self._pending_display_window
        self._pending_display_window = None
        return pending

    def apply_display_window(self, compound_name: str, tr_window: float) -> None:
        self._display_windows[compound_name] = float(tr_window)

    def discard_pending_display_window(self) -> None:
        self._pending_display_window = None

    def _clamp_display_window(
        self, compound_name: str, loffset: float, roffset: float
    ) -> float | None:
        current = self._display_windows.get(compound_name)
        if current is None:
            return None
        floor = minimum_display_rt_window(loffset, roffset)
        if current < floor:
            self._display_windows[compound_name] = floor
            return floor
        return current

    def populate_tr_window_field(self, compound_name: str):
        """Show the compound's display tR window, or the stored extract range when none is set.

        Falls back to the compound default when no EIC data exists yet.
        """
        try:
            display_window = self._display_windows.get(compound_name)
            if display_window is not None:
                tr_windows = [display_window]
            else:
                tr_windows = list(
                    _stored_tr_windows(compound_name, self._all_samples).values()
                )
                if not tr_windows:
                    compound_data = read_compound(compound_name)
                    tr_windows = [getattr(compound_data, "tr_window", DEFAULT_RT_WINDOW)]

            field = self.tr_window_edit
            if self.has_window_draft():
                self._window_drafts[self._window_compound] = field.text()
            else:
                self._window_drafts.pop(self._window_compound, None)
            field.setText(self._format_range(tr_windows))
            self._window_compound = compound_name
            self._loaded_window = field.text()
            draft = self._window_drafts.pop(compound_name, None)
            if draft is not None and _field_value(draft) != _field_value(self._loaded_window):
                field.setText(draft)
            self._update_apply_button_state()
        except Exception as e:
            logger.exception("Error populating tR window field: %s", e)

    def populate_fields(self, compound_dict):
        """Populate the line edit fields with compound data"""
        if compound_dict is None:
            # A cleared session leaves no edit to come back to.
            self._clear_fields()
            self.tr_window_edit.clear()
            self._drafts.clear()
            self._window_drafts.clear()
            self._display_windows.clear()
            self._pending_display_window = None
            self._loaded = self._field_texts()
            self._loaded_window = ""
            self._update_apply_button_state()
            return

        # The tR window is left out: it changes only with the compound.
        field_mappings = {
            "lo_input": compound_dict.get("loffset", ""),
            "tr_input": compound_dict.get("retention_time", ""),
            "ro_input": compound_dict.get("roffset", ""),
        }

        for obj_name, value in field_mappings.items():
            line_edit = self.findChild(QLineEdit, obj_name)
            if line_edit:
                if value is not None and value != "":
                    line_edit.setText(self._format_number(value))
                else:
                    line_edit.setText("")

    def _clear_fields(self):
        """Clear the peak fields; the tR window has its own loader and draft."""
        for obj_name in PEAK_FIELDS:
            self.findChild(QLineEdit, obj_name).clear()

    def _field_texts(self) -> Dict[str, str]:
        return {name: self.findChild(QLineEdit, name).text() for name in PEAK_FIELDS}

    def _draft_key(self) -> Tuple[str, FrozenSet[str]]:
        # The same samples picked in another order are the same target.
        return self._current_compound, frozenset(self._selected_samples or self._all_samples)

    def _has_draft(self) -> bool:
        return bool(self._current_compound) and _differs(self._field_texts(), self._loaded)

    def has_window_draft(self) -> bool:
        return bool(self._window_compound) and _field_value(
            self.tr_window_edit.text()
        ) != _field_value(self._loaded_window)

    def populate_fields_from_plots(
        self, compound_name: str, selected_samples: list, all_samples: Optional[list] = None
    ):
        """Show the stored peak window for the selection, or the shown samples without one.

        An unapplied edit is kept for its compound and target, and comes back with them."""
        if self._has_draft():
            self._drafts[self._draft_key()] = self._field_texts()
        else:
            self._drafts.pop(self._draft_key(), None)
        self._load_fields(compound_name, selected_samples, all_samples)
        self._loaded = self._field_texts()
        draft = self._drafts.get(self._draft_key())
        if draft is not None and _differs(draft, self._loaded):
            for name, text in draft.items():
                self.findChild(QLineEdit, name).setText(text)
        else:
            # Applied (the store now holds it) or never made.
            self._drafts.pop(self._draft_key(), None)
        self._update_apply_button_state()

    def _load_fields(
        self, compound_name: str, selected_samples: list, all_samples: Optional[list]
    ) -> None:
        if not compound_name:
            self._clear_fields()
            return

        self._current_compound = compound_name
        self._selected_samples = selected_samples.copy() if selected_samples else []
        self._all_samples = all_samples.copy() if all_samples else []

        try:
            if not selected_samples and all_samples:
                self._populate_range_fields(compound_name, all_samples)
                return

            if not selected_samples:
                compound_data = read_compound(compound_name)
                compound_dict = {
                    "loffset": compound_data.loffset,
                    "retention_time": compound_data.retention_time,
                    "roffset": compound_data.roffset,
                    "tr_window": getattr(compound_data, "tr_window", 0.2),
                }
                self.populate_fields(compound_dict)
                return

            if len(selected_samples) == 1:
                sample_name = selected_samples[0]

                compound_data = read_compound_with_session(compound_name, sample_name)
                compound_dict = {
                    "loffset": compound_data.loffset,
                    "retention_time": compound_data.retention_time,
                    "roffset": compound_data.roffset,
                    "tr_window": getattr(compound_data, "tr_window", 0.2),
                }
                self.populate_fields(compound_dict)
                return

            self._populate_range_fields(compound_name, selected_samples)

        except Exception as e:
            logger.error(f"Error populating integration window fields: {e}")
            self._clear_fields()

    def _populate_range_fields(self, compound_name: str, sample_names: list):
        """Populate fields with ranges for multiple samples"""
        
        try:
            if not sample_names:
                self._clear_fields()
                return

            from manic.models.database import get_connection

            placeholders = ",".join("?" for _ in sample_names)
            with get_connection() as conn:
                has_eic = (
                    conn.execute(
                        f"SELECT 1 FROM eic WHERE compound_name = ? "
                        f"AND sample_name IN ({placeholders}) AND deleted = 0 LIMIT 1",
                        [compound_name, *sample_names],
                    ).fetchone()
                    is not None
                )
            if not has_eic:
                logger.warning(f"No EIC data found for compound {compound_name}")
                self._clear_fields()
                return

            rt_times = []
            loffsets = []
            roffsets = []

            with compound_reads_cached(compound_name, sample_names):
                for sample_name in sample_names:
                    compound_data = read_compound_with_session(compound_name, sample_name)
                    rt_times.append(compound_data.retention_time)
                    loffsets.append(compound_data.loffset)
                    roffsets.append(compound_data.roffset)

            # The tR window is left out: it changes only with the compound.
            field_values = {
                "lo_input": self._format_range(loffsets),
                "tr_input": self._format_range(rt_times),
                "ro_input": self._format_range(roffsets),
            }

            for obj_name, value in field_values.items():
                line_edit = self.findChild(QLineEdit, obj_name)
                if line_edit:
                    line_edit.setText(str(value))

        except Exception as e:
            logger.exception("Error calculating ranges: %s", e)
            self._clear_fields()

    def _format_range(self, values: list) -> str:
        """Format a list of values as a range string or single value"""
        if not values:
            return ""

        clean_values = []
        for v in values:
            if v is not None:
                try:
                    clean_values.append(float(v))
                except (ValueError, TypeError):
                    continue

        if not clean_values:
            return ""

        min_val = min(clean_values)
        max_val = max(clean_values)

        if abs(max_val - min_val) < 1e-6:
            return self._format_number(min_val)
        else:
            min_str = self._format_number(min_val)
            max_str = self._format_number(max_val)
            return f"{min_str} - {max_str}"

    def _get_current_retention_time(self) -> float:
        """
        Get current retention time for the compound.
        
        Checks for session override first, then falls back to compound default.
        Uses the first selected sample if available, otherwise uses compound default.
        
        Returns:
            Retention time in minutes
        """
        from manic.models.database import get_connection
        
        with get_connection() as conn:
            if self._selected_samples:
                row = conn.execute(
                    """
                    SELECT retention_time FROM session_activity
                    WHERE compound_name = ? AND sample_name = ? AND sample_deleted = 0
                    LIMIT 1
                    """,
                    (self._current_compound, self._selected_samples[0]),
                ).fetchone()
                if row and row["retention_time"] is not None:
                    return row["retention_time"]
            
            row = conn.execute(
                """
                SELECT retention_time FROM compounds
                WHERE compound_name = ? AND deleted = 0
                """,
                (self._current_compound,),
            ).fetchone()
            
            return row["retention_time"] if row and row["retention_time"] else 0.0

    def _draft_edited(self, draft: str) -> None:
        self._last_draft = draft
        self._update_apply_button_state()

    def _update_apply_button_state(self, *_args):
        """Name whom Apply and Reset change: a selection in the caption, all shown samples
        (the default) on hover. An unapplied edit says so. Apply window states its own."""
        selected = self._selected_samples
        targets = selected or self._all_samples
        for button in (self.apply_button, self.restore_button, self.regenerate_button):
            button.setEnabled(bool(targets))
        count = len(targets)
        edited = self._has_draft()
        if not self._current_compound:
            scope = "Select a compound to edit its peak window."
        elif edited:
            # The tR window's draft caption, "All 30 shown · not applied", in the same words.
            who = (
                f"All {count} shown"
                if not selected
                else selected[0]
                if count == 1
                else f"{count} selected"
            )
            scope = who + NOT_APPLIED
        elif selected:
            scope = (
                f"Applies to {selected[0]}"
                if count == 1
                else f"Applies to {count} selected samples"
            )
        else:
            scope = ""  # all shown samples, the default; the canvas explains an empty grid
        self.scope_label.setText(scope)
        window_edited = self.has_window_draft()
        lead = self._last_draft if edited and window_edited else "peak" if edited else "window"
        # Primary only while there is an edit to apply; still enabled to re-apply a mixed selection.
        set_style_property(
            self.apply_button, "variant", "primary" if edited and lead == "peak" else None
        )
        self.scope_label.setVisible(bool(scope))
        set_style_property(
            self.scope_label,
            "state",
            "edited" if edited else "selected" if selected else None,
        )
        if selected:
            self.apply_button.setToolTip(self._apply_key_text)
            self.restore_button.setToolTip("Restore the compound's default peak window")
        else:
            self.apply_button.setToolTip(f"Apply to all shown samples ({self._apply_key_text})")
            self.restore_button.setToolTip(
                "Restore all shown samples to the compound's default peak window"
            )
        shown = len(self._all_samples)
        # One line in the sidebar: an unapplied window drops the verb for its note.
        self.window_scope_label.setText(
            f"All {shown} shown{NOT_APPLIED}"
            if window_edited
            else f"Applies to all {shown} shown {'sample' if shown == 1 else 'samples'}"
        )
        self.window_scope_label.setVisible(bool(self._current_compound and shown))
        set_style_property(self.window_scope_label, "state", "edited" if window_edited else None)
        set_style_property(
            self.regenerate_button,
            "variant",
            "primary" if window_edited and lead == "window" else None,
        )
        self.state_changed.emit()

    def _on_apply_clicked(self):
        """Handle apply button click - validate inputs and update session data"""
        if not self._current_compound:
            self._show_message("warning", "No Compound", "No compound selected.")
            return

        samples_to_apply = (
            self._selected_samples if self._selected_samples else self._all_samples
        )

        if not samples_to_apply:
            self._show_message(
                "warning", "No Samples", "No samples available to apply changes to."
            )
            return

        try:
            input_values = self._get_validated_inputs()
            if input_values is None:
                return  # Validation failed, error already shown

            retention_time, loffset, roffset = input_values

            # A field left showing a range is None: each sample keeps its own value,
            # so check each sample's EIC against the values it will actually have.
            if None in input_values:
                current = {
                    sample_name: read_compound_with_session(
                        self._current_compound, sample_name
                    )
                    for sample_name in samples_to_apply
                }
                sample_values = {
                    sample_name: (
                        current[sample_name].retention_time
                        if retention_time is None
                        else retention_time,
                        current[sample_name].loffset if loffset is None else loffset,
                        current[sample_name].roffset if roffset is None else roffset,
                    )
                    for sample_name in samples_to_apply
                }
            else:
                sample_values = {
                    sample_name: input_values for sample_name in samples_to_apply
                }

            samples_needing_reload = samples_needing_reextraction(
                self._current_compound, sample_values
            )

            if samples_needing_reload:
                logger.info(
                    f"Checking {len(samples_to_apply)} samples: "
                    f"{len(samples_needing_reload)} need reload"
                )
                
                tr_window_field = self.findChild(QLineEdit, "tr_window_input")
                tr_window_text = tr_window_field.text() if tr_window_field else ""
                current_tr_window = (
                    _parse_offset_text(tr_window_text)
                    if tr_window_text.strip()
                    else DEFAULT_RT_WINDOW
                )
                stored = _stored_tr_windows(
                    self._current_compound, samples_needing_reload
                )
                has_display_window = self._current_compound in self._display_windows
                if current_tr_window is None or has_display_window:
                    # A range or narrowed display window keeps each reloaded sample's own extract.
                    per_sample = {
                        sample_name: max(
                            stored.get(sample_name, DEFAULT_RT_WINDOW),
                            calculate_minimum_rt_window(
                                *sample_values[sample_name][1:],
                                buffer=DEFAULT_RT_WINDOW_BUFFER,
                            ),
                        )
                        for sample_name in samples_needing_reload
                    }
                    if current_tr_window is None or len(set(per_sample.values())) > 1:
                        actual_window = per_sample
                    else:
                        actual_window = next(iter(per_sample.values()))
                else:
                    min_required_window = calculate_minimum_rt_window(
                        max(values[1] for values in sample_values.values()),
                        max(values[2] for values in sample_values.values()),
                        buffer=DEFAULT_RT_WINDOW_BUFFER,
                    )
                    stored_floor = max(stored.values(), default=DEFAULT_RT_WINDOW)
                    actual_window = max(
                        current_tr_window, stored_floor, min_required_window
                    )

                if has_display_window:
                    min_display = minimum_display_rt_window(
                        max(values[1] for values in sample_values.values()),
                        max(values[2] for values in sample_values.values()),
                    )
                    if self._display_windows[self._current_compound] < min_display:
                        self._pending_display_window = (
                            self._current_compound,
                            min_display,
                        )

                logger.info(
                    f"Regenerating {len(samples_needing_reload)} samples with RT window {actual_window} min"
                )

                self._pending_session_update = PendingRegeneration(
                    compound_name=self._current_compound,
                    retention_time=retention_time,
                    loffset=loffset,
                    roffset=roffset,
                    sample_names=tuple(samples_to_apply),
                    regenerated_sample_names=tuple(samples_needing_reload),
                )

                regeneration_rts = (
                    {
                        sample_name: values[0]
                        for sample_name, values in sample_values.items()
                    }
                    if retention_time is None
                    else retention_time
                )
                self.data_regeneration_requested.emit(
                    self._current_compound,
                    actual_window,
                    samples_needing_reload,
                    regeneration_rts,
                )
                return

            SessionActivityService.update_session_data(
                compound_name=self._current_compound,
                sample_names=samples_to_apply,
                retention_time=retention_time,
                loffset=loffset,
                roffset=roffset,
            )

            if self._current_compound in self._display_windows:
                before = self._display_windows[self._current_compound]
                after = self._clamp_display_window(
                    self._current_compound,
                    max(values[1] for values in sample_values.values()),
                    max(values[2] for values in sample_values.values()),
                )
                if after is not None and after != before:
                    self.populate_tr_window_field(self._current_compound)

            self.session_data_applied.emit(self._current_compound, samples_to_apply)

        except Exception as e:
            self._show_message(
                "critical", "Apply Failed", f"Failed to apply changes: {str(e)}"
            )

    def _on_restore_clicked(self):
        """Handle restore button click - clear session data and restore to defaults"""
        if not self._current_compound:
            self._show_message("warning", "No Compound", "No compound selected.")
            return

        samples_to_restore = (
            self._selected_samples if self._selected_samples else self._all_samples
        )

        if not samples_to_restore:
            self._show_message(
                "warning", "No Samples", "No samples available to restore."
            )
            return

        sample_count = len(samples_to_restore)
        if not self._selected_samples:
            target = f"all {sample_count} shown samples"
        elif sample_count == 1:
            target = samples_to_restore[0]
        else:
            target = f"{sample_count} selected samples"
        main_window = self._get_main_window()
        if main_window is not None and main_window._confirm(
            "Reset Peak Window",
            f"Reset {target} to the compound's default peak window?",
            "",
            "Reset Peak Window",
            self,
        ):
            # Reset discards the unapplied edit along with the stored one.
            self._drafts.pop(self._draft_key(), None)
            self._loaded = self._field_texts()
            try:
                SessionActivityService.restore_samples_to_defaults(
                    compound_name=self._current_compound,
                    sample_names=samples_to_restore,
                )

                if self._current_compound in self._display_windows:
                    restored = [
                        read_compound_with_session(self._current_compound, name)
                        for name in (self._all_samples or samples_to_restore)
                    ]
                    if restored:
                        before = self._display_windows[self._current_compound]
                        after = self._clamp_display_window(
                            self._current_compound,
                            max(c.loffset for c in restored),
                            max(c.roffset for c in restored),
                        )
                        if after is not None and after != before:
                            self.populate_tr_window_field(self._current_compound)

                self.session_data_restored.emit(
                    self._current_compound, samples_to_restore
                )

            except Exception as e:
                self._show_message(
                    "critical",
                    "Restore Failed",
                    f"Failed to restore to defaults: {str(e)}",
                )

    def _get_validated_inputs(
        self,
    ) -> Optional[tuple[float | None, float | None, float | None]]:
        """
        Get and validate input field values.

        Returns:
            Tuple of (retention_time, loffset, roffset) if validation passes, None otherwise.
            A field left showing a range is None: each sample keeps its own value.
        """
        try:
            lo_field = self.findChild(QLineEdit, "lo_input")
            ro_field = self.findChild(QLineEdit, "ro_input")
            tr_field = self.findChild(QLineEdit, "tr_input")

            if lo_field is None or ro_field is None or tr_field is None:
                raise ValueError("Could not find required input fields")

            try:
                rt_mode, retention_time, _rt_range = _parse_rt_text(tr_field.text())
            except ValueError:
                self._show_message(
                    "warning",
                    "Invalid Input",
                    "Retention time must be a single number or a range (e.g., '7.4 - 7.5')",
                )
                tr_field.setFocus()
                return None
            if rt_mode == "range":
                retention_time = None

            try:
                loffset = _parse_offset_text(lo_field.text())
            except ValueError:
                self._show_message(
                    "warning", "Invalid Input", "Left offset must be a valid number"
                )
                lo_field.setFocus()
                return None

            try:
                roffset = _parse_offset_text(ro_field.text())
            except ValueError:
                self._show_message(
                    "warning", "Invalid Input", "Right offset must be a valid number"
                )
                ro_field.setFocus()
                return None

            if retention_time is not None and retention_time <= 0:
                self._show_message(
                    "warning", "Invalid Input", "Retention time must be positive"
                )
                tr_field.setFocus()
                return None

            if loffset is not None and loffset < 0:
                self._show_message(
                    "warning", "Invalid Input", "Left offset cannot be negative"
                )
                lo_field.setFocus()
                return None

            if roffset is not None and roffset < 0:
                self._show_message(
                    "warning", "Invalid Input", "Right offset cannot be negative"
                )
                ro_field.setFocus()
                return None

            return retention_time, loffset, roffset

        except Exception as e:
            self._show_message(
                "critical", "Validation Error", f"Error validating inputs: {str(e)}"
            )
            return None

    def _on_regenerate_clicked(self):
        """Handle regenerate button click - validate tR window and trigger data regeneration"""
        if not self._current_compound:
            self._show_message("warning", "No Compound", "No compound selected.")
            return

        tr_window_field = self.findChild(QLineEdit, "tr_window_input")
        if not tr_window_field:
            self._show_message(
                "critical", "UI Error", "Could not find tR Window input field"
            )
            return

        try:
            tr_window_text = tr_window_field.text().strip()
            if not tr_window_text:
                self._show_message(
                    "warning", "Invalid Input", "tR Window cannot be empty"
                )
                tr_window_field.setFocus()
                return

            tr_window = _parse_offset_text(tr_window_text)
            if tr_window is None:
                self._show_message(
                    "warning",
                    "Different tR Windows",
                    "The shown samples hold different tR windows. "
                    "Type one window to re-extract them all.",
                )
                tr_window_field.setFocus()
                return

            if tr_window <= 0:
                self._show_message(
                    "warning", "Invalid Input", "tR Window must be positive"
                )
                tr_window_field.setFocus()
                return

            shown_compounds = []
            for sample_name in self._all_samples:
                try:
                    shown_compounds.append(
                        read_compound_with_session(self._current_compound, sample_name)
                    )
                except Exception:
                    pass
            if shown_compounds:
                loffset = max(float(c.loffset or 0.0) for c in shown_compounds)
                roffset = max(float(c.roffset or 0.0) for c in shown_compounds)
                has_offsets = True
            else:
                lo_field = self.findChild(QLineEdit, "lo_input")
                ro_field = self.findChild(QLineEdit, "ro_input")
                loffset = _widest_offset(lo_field.text()) if lo_field else None
                roffset = _widest_offset(ro_field.text()) if ro_field else None
                has_offsets = (
                    loffset is not None
                    and roffset is not None
                    and loffset >= 0
                    and roffset >= 0
                )
            if has_offsets:
                min_display = minimum_display_rt_window(loffset, roffset)
                if tr_window < min_display:
                    tr_window = min_display
                    tr_window_field.setText(self._format_number(tr_window))
                min_extract = calculate_minimum_rt_window(
                    loffset, roffset, buffer=DEFAULT_RT_WINDOW_BUFFER
                )
            else:
                min_extract = DEFAULT_RT_WINDOW
            needed_extract = max(tr_window, min_extract)

        except ValueError:
            self._show_message(
                "warning", "Invalid Input", "tR Window must be a valid number"
            )
            tr_window_field.setFocus()
            return

        rt_field = self.findChild(QLineEdit, "tr_input")
        retention_time = None
        rt_mode = "single"
        if rt_field:
            try:
                rt_mode, retention_time, _rt_range = _parse_rt_text(rt_field.text())
            except ValueError:
                retention_time = None
        if retention_time is None:
            retention_time = self._get_current_retention_time()

        samples_to_affect = self._all_samples if self._all_samples else []
        if not samples_to_affect:
            self._show_message(
                "warning", "No Samples", "No samples available for data regeneration."
            )
            return

        stored = _stored_tr_windows(self._current_compound, samples_to_affect)
        if stored:
            samples_to_reload = [
                sample_name
                for sample_name in samples_to_affect
                if sample_name in stored
                and stored[sample_name] < needed_extract - 1e-9
            ]
        else:
            samples_to_reload = list(samples_to_affect)

        if not samples_to_reload:
            self._display_windows[self._current_compound] = tr_window
            self._pending_display_window = None
            formatted = self._format_number(tr_window)
            tr_window_field.setText(formatted)
            self._window_compound = self._current_compound
            self._loaded_window = formatted
            self._window_drafts.pop(self._current_compound, None)
            self._update_apply_button_state()
            self.display_window_changed.emit(self._current_compound, tr_window)
            return

        self._pending_display_window = (self._current_compound, tr_window)

        if rt_mode == "range" and len(samples_to_affect) > 1:
            retention_time = {
                sample_name: read_compound_with_session(
                    self._current_compound, sample_name
                ).retention_time
                for sample_name in samples_to_reload
            }

        try:
            self.data_regeneration_requested.emit(
                self._current_compound,
                needed_extract,
                samples_to_reload,
                retention_time,
            )
        except Exception as e:
            self._pending_display_window = None
            self._show_message(
                "critical",
                "Regeneration Failed",
                f"Failed to queue regeneration: {str(e)}",
            )
