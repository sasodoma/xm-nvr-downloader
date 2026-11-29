"""Per-channel timeline of NVR recordings with rubber-band selection (PySide6)."""
from __future__ import annotations

import datetime as dt

from PySide6.QtCore import QPointF, QRectF, Qt, Signal
from PySide6.QtGui import QColor, QFont, QPainter, QPen
from PySide6.QtWidgets import QSizePolicy, QToolTip, QWidget

EVENT_COLORS = {
    "regular": QColor(76, 120, 168),
    "motion": QColor(245, 133, 24),
    "alarm": QColor(228, 87, 86),
    "manual": QColor(84, 162, 75),
}
OTHER_COLOR = QColor(140, 140, 140)

# Tick steps in seconds, and how to label them.
STEPS = [60, 120, 300, 600, 900, 1800, 3600, 7200, 3 * 3600, 6 * 3600, 12 * 3600, 86400, 2 * 86400, 7 * 86400]


class Timeline(QWidget):
    """Rows = channels, x = time. Files are bars coloured by event type; checked files
    are drawn solid, unchecked ones faded.

    Mouse: left-drag selects a time range over the rows it spans (drag in the time axis
    to select all channels); click a bar to toggle it; wheel zooms; right/middle-drag
    pans; double-click resets the zoom.
    """
    selectionChanged = Signal(object)    # (start dt, end dt, [channel0, ...]) or None
    fileToggled = Signal(str)            # FileName

    LABEL_W = 96
    AXIS_H = 24
    ROW_H = 26

    def __init__(self, parent=None):
        super().__init__(parent)
        self.setMouseTracking(True)
        self.setSizePolicy(QSizePolicy.Expanding, QSizePolicy.Fixed)
        self.channels: list[int] = []
        self.names: dict[int, str] = {}
        self.files: list[dict] = []          # each: name, ch, b, e (datetime), event
        self.checked: set[str] = set()
        self.r0 = self.v0 = dt.datetime.now().replace(hour=0, minute=0, second=0, microsecond=0)
        self.r1 = self.v1 = self.r0 + dt.timedelta(days=1)
        self.sel: tuple[dt.datetime, dt.datetime, list[int]] | None = None
        self._drag = None                    # ("select", x0, row0) | ("pan", x0, v0, v1)
        self._update_height()

    # -- data --------------------------------------------------------------
    def set_data(self, start: dt.datetime, end: dt.datetime, channels, names, files):
        self.r0, self.r1 = start, max(end, start + dt.timedelta(minutes=1))
        self.v0, self.v1 = self.r0, self.r1
        self.channels = list(channels)
        self.names = dict(names)
        self.files = files
        self.sel = None
        self._update_height()
        self.update()

    def set_checked(self, names):
        self.checked = set(names)
        self.update()

    def clear_selection(self):
        if self.sel:
            self.sel = None
            self.update()
            self.selectionChanged.emit(None)

    def _update_height(self):
        self.setFixedHeight(self.AXIS_H + max(1, len(self.channels)) * self.ROW_H + 6)

    # -- geometry ----------------------------------------------------------
    def _track(self) -> QRectF:
        return QRectF(self.LABEL_W, self.AXIS_H, max(10, self.width() - self.LABEL_W - 8),
                      len(self.channels) * self.ROW_H)

    def _x(self, t: dt.datetime) -> float:
        tr = self._track()
        span = (self.v1 - self.v0).total_seconds() or 1
        return tr.left() + (t - self.v0).total_seconds() / span * tr.width()

    def _t(self, x: float) -> dt.datetime:
        tr = self._track()
        span = (self.v1 - self.v0).total_seconds()
        frac = min(max((x - tr.left()) / tr.width(), 0.0), 1.0)
        t = self.v0 + dt.timedelta(seconds=round(frac * span))
        return t

    def _snap(self, t: dt.datetime) -> dt.datetime:
        """Round to whole minutes unless zoomed in far enough to place seconds."""
        per_px = (self.v1 - self.v0).total_seconds() / max(self._track().width(), 1)
        unit = 1 if per_px < 2 else 60
        s = (t - t.replace(minute=0, second=0, microsecond=0)).total_seconds()
        return t.replace(minute=0, second=0, microsecond=0) + dt.timedelta(seconds=round(s / unit) * unit)

    def _row(self, y: float) -> int:
        """-1 = axis band, else row index clamped to the channel rows."""
        if y < self.AXIS_H:
            return -1
        return min(max(int((y - self.AXIS_H) // self.ROW_H), 0), max(len(self.channels) - 1, 0))

    def _file_at(self, pos: QPointF):
        if pos.y() < self.AXIS_H or pos.x() < self.LABEL_W or not self.channels:
            return None
        row = int((pos.y() - self.AXIS_H) // self.ROW_H)
        if row >= len(self.channels):
            return None
        ch = self.channels[row]
        t = self._t(pos.x())
        for f in self.files:
            if f["ch"] == ch and f["b"] <= t < f["e"]:
                return f
        return None

    # -- painting ----------------------------------------------------------
    def paintEvent(self, _ev):
        p = QPainter(self)
        p.setRenderHint(QPainter.Antialiasing, False)
        pal = self.palette()
        base, text = pal.base().color(), pal.text().color()
        alt = pal.alternateBase().color()
        mid = pal.mid().color()
        p.fillRect(self.rect(), pal.window())
        tr = self._track()

        # rows
        for i, ch in enumerate(self.channels):
            y = tr.top() + i * self.ROW_H
            p.fillRect(QRectF(tr.left(), y, tr.width(), self.ROW_H), alt if i % 2 else base)
            p.setPen(text)
            p.drawText(QRectF(4, y, self.LABEL_W - 8, self.ROW_H), Qt.AlignVCenter | Qt.AlignLeft,
                       self.names.get(ch, f"Camera {ch + 1}"))

        # time axis + grid
        span = max((self.v1 - self.v0).total_seconds(), 1)
        step = next((s for s in STEPS if tr.width() * s / span >= 70), STEPS[-1])
        midnight = self.v0.replace(hour=0, minute=0, second=0, microsecond=0)
        secs = (self.v0 - midnight).total_seconds()
        unit = min(step, 86400)
        t = midnight + dt.timedelta(seconds=-(-secs // unit) * unit)    # first tick >= v0
        f = QFont(self.font())
        f.setPointSizeF(max(7.0, f.pointSizeF() - 1))
        p.setFont(f)
        while t <= self.v1:
            x = self._x(t)
            p.setPen(QPen(mid, 1, Qt.DotLine))
            p.drawLine(QPointF(x, tr.top()), QPointF(x, tr.bottom()))
            p.setPen(text)
            if step >= 86400:
                label = f"{t:%a %d.%m.}"
            elif (t.hour, t.minute) == (0, 0):
                label = f"{t:%d.%m.}"
            else:
                label = f"{t:%H:%M}"
            p.drawText(QRectF(x - 50, 2, 100, self.AXIS_H - 4), Qt.AlignCenter, label)
            t += dt.timedelta(seconds=step)

        # file bars
        p.setClipRect(tr)
        for fl in self.files:
            if fl["ch"] not in self.channels or fl["e"] < self.v0 or fl["b"] > self.v1:
                continue
            row = self.channels.index(fl["ch"])
            x0, x1 = self._x(fl["b"]), self._x(fl["e"])
            y = tr.top() + row * self.ROW_H + 4
            rect = QRectF(x0, y, max(x1 - x0, 1.5), self.ROW_H - 8)
            col = QColor(EVENT_COLORS.get(fl["event"], OTHER_COLOR))
            on = fl["name"] in self.checked
            if not on:
                col.setAlpha(80)
            p.fillRect(rect, col)
            if on and x1 - x0 > 3:
                p.setPen(QPen(col.darker(150), 1))
                p.drawRect(rect.adjusted(0, 0, -1, -1))
            if x1 - x0 > 4:     # gap marker between consecutive files
                p.setPen(QPen(base, 1))
                p.drawLine(QPointF(x0, y), QPointF(x0, y + self.ROW_H - 8))

        # selection
        if self.sel and self.channels:
            s0, s1, chs = self.sel
            rows = [self.channels.index(c) for c in chs if c in self.channels]
            if rows:
                x0, x1 = self._x(s0), self._x(s1)
                y0 = tr.top() + min(rows) * self.ROW_H
                y1 = tr.top() + (max(rows) + 1) * self.ROW_H
                r = QRectF(x0, y0, max(x1 - x0, 1), y1 - y0)
                hl = QColor(pal.highlight().color())
                hl.setAlpha(60)
                p.fillRect(r, hl)
                hl.setAlpha(220)
                p.setPen(QPen(hl, 2))
                p.drawRect(r)
        p.setClipping(False)
        p.setPen(mid)
        p.drawRect(tr.adjusted(0, 0, -1, -1))
        if not self.files and self.channels:
            p.setPen(text)
            p.drawText(tr, Qt.AlignCenter, "No recordings in this range")
        p.end()

    # -- mouse -------------------------------------------------------------
    def mousePressEvent(self, ev):
        pos = ev.position()
        if ev.button() == Qt.LeftButton and pos.x() >= self.LABEL_W and self.channels:
            self._drag = ("select", pos.x(), self._row(pos.y()), False)
        elif ev.button() in (Qt.RightButton, Qt.MiddleButton):
            self._drag = ("pan", pos.x(), self.v0, self.v1)
            self.setCursor(Qt.ClosedHandCursor)

    def mouseMoveEvent(self, ev):
        pos = ev.position()
        if self._drag and self._drag[0] == "select":
            _, x0, row0, moved = self._drag
            if not moved and abs(pos.x() - x0) < 4:
                return
            self._drag = ("select", x0, row0, True)
            a, b = sorted((self._snap(self._t(x0)), self._snap(self._t(pos.x()))))
            row1 = self._row(pos.y())
            if row0 == -1 or row1 == -1:
                chs = list(self.channels)
            else:
                lo, hi = sorted((row0, row1))
                chs = self.channels[lo:hi + 1]
            self.sel = (a, b, chs)
            self.update()
        elif self._drag and self._drag[0] == "pan":
            _, x0, v0, v1 = self._drag
            span = (v1 - v0).total_seconds()
            d = dt.timedelta(seconds=-(pos.x() - x0) / self._track().width() * span)
            self.v0, self.v1 = v0 + d, v1 + d
            self.update()
        else:
            f = self._file_at(pos)
            if f:
                QToolTip.showText(ev.globalPosition().toPoint(),
                                  f"{self.names.get(f['ch'], 'Camera %d' % (f['ch'] + 1))}\n"
                                  f"{f['b']:%Y-%m-%d %H:%M:%S} – {f['e']:%H:%M:%S}\n"
                                  f"{f['event']}, {f.get('size', '')}\n"
                                  + ("checked (click to uncheck)" if f["name"] in self.checked
                                     else "click to check"), self)
            else:
                QToolTip.hideText()

    def mouseReleaseEvent(self, ev):
        drag, self._drag = self._drag, None
        self.unsetCursor()
        if not drag or drag[0] != "select":
            return
        if drag[3]:            # was a drag
            if self.sel and (self.sel[1] - self.sel[0]).total_seconds() >= 1:
                self.selectionChanged.emit(self.sel)
            else:
                self.clear_selection()
            return
        f = self._file_at(ev.position())
        if f:
            self.fileToggled.emit(f["name"])

    def mouseDoubleClickEvent(self, ev):
        if ev.button() == Qt.LeftButton:
            self.v0, self.v1 = self.r0, self.r1
            self.update()

    def wheelEvent(self, ev):
        if not self.channels:
            return
        steps = ev.angleDelta().y() / 120
        if not steps:
            return
        factor = 0.8 ** steps
        anchor = self._t(ev.position().x())
        span = (self.v1 - self.v0).total_seconds()
        new = min(max(span * factor, 120), 40 * 86400)
        frac = (anchor - self.v0).total_seconds() / span if span else 0.5
        self.v0 = anchor - dt.timedelta(seconds=new * frac)
        self.v1 = self.v0 + dt.timedelta(seconds=new)
        self.update()
        ev.accept()
