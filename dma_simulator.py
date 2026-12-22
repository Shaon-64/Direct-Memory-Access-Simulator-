import math
import sys
from PySide6.QtCore import (
    QEasingCurve,
    QParallelAnimationGroup,
    QPointF,
    QRectF,
    Qt,
    QTimer,
    QVariantAnimation,
    Signal,
)
from PySide6.QtGui import (
    QBrush,
    QColor,
    QFont,
    QPainter,
    QPainterPath,
    QPen,
    QPolygonF,
    QTextBlockFormat,
    QTextCursor,
)
from PySide6.QtWidgets import (
    QApplication,
    QCheckBox,
    QComboBox,
    QFrame,
    QGraphicsObject,
    QGraphicsScene,
    QGraphicsView,
    QGroupBox,
    QHBoxLayout,
    QLabel,
    QMainWindow,
    QPushButton,
    QScrollArea,
    QSizePolicy,
    QSpinBox,
    QSplitter,
    QTextEdit,
    QVBoxLayout,
    QWidget,
)

MEM_SIZE = 512  # Addresses 0x0000 - 0x01FF (safe headroom for 0xFF + 64 words)
PRESENTATION_SPEED_MS = 1100  # Fixed 1.1s presentation animation speed

MODE_LABELS = {
    "BURST": "Burst Transfer (DMA)",
    "CYCLE_STEALING": "Cycle Stealing (DMA)",
    "PIO": "Programmed I/O (CPU)",
}

OP_LABELS = {
    "WRITE": "WRITE (I/O → RAM)",
    "READ": "READ (RAM → I/O)",
}

STEP_NAMES = {
    1: "01 Init",
    2: "02 Req",
    3: "03 Grant",
    4: "04 Transfer",
    5: "05 Update",
    6: "06 Finish",
}


class DMASimulator:
    """Pure Python DMA Controller & I/O Transfer Mode simulation engine."""

    def __init__(self, start_addr=0x10, word_count=8, operation="WRITE", mode="BURST"):
        self.start_addr = start_addr
        self.word_count = word_count
        self.operation = operation  # "WRITE" (I/O -> RAM) or "READ" (RAM -> I/O)
        self.mode = mode            # "BURST", "CYCLE_STEALING", or "PIO"
        self.reset()

    def reset(self):
        self.cycle = 0
        self.finished = False
        self.phase = "INIT" if self.mode != "PIO" else "PIO_INIT"

        # DMA registers (Slide 8)
        self.addr_reg = self.start_addr
        self.count_reg = self.word_count
        self.control_reg = {"op": self.operation, "mode": self.mode, "enable": 0}

        # Bus & handshake signals (Slides 7-9)
        self.signals = {
            "DMA_REQ": 0,
            "DMA_ACK": 0,
            "BR": 0,
            "BG": 0,
            "CPU_BUS": "ACTIVE",
            "INT": 0,
            "DS": 0,
            "RS": "-",
            "RD": 0,
            "WR": 0,
        }

        # Tracking state for UI highlighting
        self.bus_owner = "IDLE"
        self.active_steps = set()
        self.last_action = "Ready — press Step or Run to begin."
        self.changed_regs = set()
        self.last_mem_addr = None

        # Memory & I/O sample data
        self.memory = {i: 0x0000 for i in range(MEM_SIZE)}
        self.mem_status = {}
        self.io_buffer = []
        if self.operation == "WRITE":
            self.source_words = [0x00A0 + i for i in range(self.word_count)]
        else:
            self.source_words = []
            for i in range(self.word_count):
                addr = self.start_addr + i
                self.memory[addr] = 0x00A0 + i
                self.mem_status[addr] = "Loaded"

        # Performance metrics (CO2 & CO3)
        self.words_transferred = 0
        self.cpu_free_cycles = 0
        self.current_stall = 0
        self.max_stall = 0
        self.timeline = []  # List of (category, label, cycle)

    def _clear_pin_pulses(self):
        self.signals["DS"] = 0
        self.signals["RS"] = "-"
        self.signals["RD"] = 0
        self.signals["WR"] = 0
        self.changed_regs.clear()
        self.last_mem_addr = None

    def _record_cpu(self, is_free, category, tag):
        if is_free:
            self.cpu_free_cycles += 1
            self.current_stall = 0
        else:
            self.current_stall += 1
            if self.current_stall > self.max_stall:
                self.max_stall = self.current_stall
        self.timeline.append((category, tag, self.cycle))

    def _do_word_transfer(self):
        addr = self.addr_reg
        idx = self.words_transferred
        if self.operation == "WRITE":
            val = self.source_words[idx]
            self.memory[addr] = val
            self.mem_status[addr] = "Written"
            self.signals["RD"] = 0
            self.signals["WR"] = 1
            detail = f"WRITE 0x{val:04X} → RAM[0x{addr:04X}]"
        else:
            val = self.memory[addr]
            self.io_buffer.append(val)
            self.mem_status[addr] = "Read"
            self.signals["RD"] = 1
            self.signals["WR"] = 0
            detail = f"READ RAM[0x{addr:04X}] (0x{val:04X}) → I/O"

        self.last_mem_addr = addr
        self.addr_reg += 1
        self.count_reg -= 1
        self.words_transferred += 1
        self.changed_regs.update({"Address Register", "Word Count Register"})
        return detail

    def step(self):
        """Advance simulation by one clock cycle. Returns a log string."""
        if self.finished:
            return f"[C{self.cycle:02d}] Transfer already finished."

        self.cycle += 1
        self._clear_pin_pulses()

        # ---------------- DMA Modes (Burst & Cycle Stealing) ----------------
        if self.phase == "INIT":
            self.bus_owner = "CPU"
            self.active_steps = {1}
            self.control_reg["enable"] = 1
            self.signals.update(
                {
                    "DMA_REQ": 0, "DMA_ACK": 0, "BR": 0, "BG": 0,
                    "CPU_BUS": "ACTIVE", "INT": 0,
                    "DS": 1, "RS": "ADDR/CNT/CTRL", "WR": 1,
                }
            )
            self.changed_regs = {
                "Address Register", "Word Count Register", "Control Register"
            }
            self._record_cpu(False, "CPU_SYS", "Init")
            self.last_action = (
                f"01 Initialize: CPU writes Start=0x{self.start_addr:04X}, "
                f"Count={self.word_count}, Mode={self.mode} (DS=1)."
            )
            self.phase = "REQ"

        elif self.phase == "REQ":
            self.bus_owner = "CPU"
            self.active_steps = {2}
            self.signals.update(
                {
                    "DMA_REQ": 1, "DMA_ACK": 0, "BR": 1, "BG": 0,
                    "CPU_BUS": "ACTIVE", "INT": 0,
                }
            )
            self._record_cpu(True, "CPU_FREE", "Req")
            self.last_action = (
                "02 Request: Device raises DMA Req; controller raises BR=1. "
                "CPU executes 1 free cycle before releasing bus."
            )
            self.phase = "TRANSFER"

        elif self.phase == "TRANSFER":
            first_word_or_steal = (
                self.mode == "CYCLE_STEALING" or self.words_transferred == 0
            )
            self.bus_owner = "DMA"
            self.active_steps = {3, 4, 5} if first_word_or_steal else {4, 5}
            self.signals.update(
                {
                    "DMA_REQ": 1, "DMA_ACK": 1, "BR": 1, "BG": 1,
                    "CPU_BUS": "HIGH-Z", "INT": 0,
                }
            )
            detail = self._do_word_transfer()
            w_num = self.words_transferred
            self._record_cpu(False, "DMA", f"W{w_num}")

            if first_word_or_steal:
                prefix = "03 Grant (BG=1, High-Z) + 04 Transfer + 05 Update"
            else:
                prefix = "04 Transfer + 05 Update"

            suffix = ""
            if self.count_reg == 0:
                self.phase = "FINISH"
                suffix = " | Count=0 → finish next."
            elif self.mode == "CYCLE_STEALING":
                self.phase = "REQ"
                suffix = " | Bus released to CPU after cycle."
            else:
                self.phase = "TRANSFER"

            self.last_action = (
                f"{prefix}: {detail} | Next Addr=0x{self.addr_reg:04X}, "
                f"Count={self.count_reg}{suffix}"
            )

        elif self.phase == "FINISH":
            self.bus_owner = "CPU"
            self.active_steps = {6}
            self.control_reg["enable"] = 0
            self.signals.update(
                {
                    "DMA_REQ": 0, "DMA_ACK": 0, "BR": 0, "BG": 0,
                    "CPU_BUS": "ACTIVE", "INT": 1,
                }
            )
            self.changed_regs.add("Control Register")
            self._record_cpu(False, "CPU_INT", "INT")
            self.last_action = (
                "06 Finish: Count=0 → controller drops BR, CPU drops BG "
                "(bus ACTIVE), Interrupt=1 raised."
            )
            self.phase = "DONE"
            self.finished = True

        # ---------------- Programmed I/O Mode (Baseline) ----------------
        elif self.phase == "PIO_INIT":
            self.bus_owner = "CPU"
            self.active_steps = {1}
            self.control_reg["enable"] = 1
            self.signals.update(
                {
                    "DMA_REQ": 0, "DMA_ACK": 0, "BR": 0, "BG": 0,
                    "CPU_BUS": "ACTIVE", "INT": 0,
                }
            )
            self.changed_regs = {
                "Address Register", "Word Count Register", "Control Register"
            }
            self._record_cpu(False, "CPU_SYS", "Init")
            self.last_action = (
                f"PIO Init: CPU loads pointer=0x{self.start_addr:04X}, "
                f"count={self.word_count} into software loop (no DMA)."
            )
            self.phase = "PIO_POLL"

        elif self.phase == "PIO_POLL":
            self.bus_owner = "CPU"
            self.active_steps = {2}
            self.signals["RD"] = 1
            self._record_cpu(False, "CPU_PIO", "Poll")
            self.last_action = (
                f"PIO Poll: CPU busy-waits checking I/O ready status "
                f"(word {self.words_transferred + 1}/{self.word_count})."
            )
            self.phase = "PIO_XFER"

        elif self.phase == "PIO_XFER":
            self.bus_owner = "CPU"
            self.active_steps = {4}
            addr = self.addr_reg
            idx = self.words_transferred
            if self.operation == "WRITE":
                val = self.source_words[idx]
                self.memory[addr] = val
                self.mem_status[addr] = "Written"
                self.signals["WR"] = 1
                detail = f"CPU writes 0x{val:04X} → RAM[0x{addr:04X}]"
            else:
                val = self.memory[addr]
                self.io_buffer.append(val)
                self.mem_status[addr] = "Read"
                self.signals["RD"] = 1
                detail = f"CPU reads RAM[0x{addr:04X}] (0x{val:04X}) → I/O"
            self.last_mem_addr = addr
            self._record_cpu(False, "CPU_PIO", f"W{idx + 1}")
            self.last_action = f"PIO Transfer: {detail}."
            self.phase = "PIO_UPD"

        elif self.phase == "PIO_UPD":
            self.bus_owner = "CPU"
            self.active_steps = {5}
            self.addr_reg += 1
            self.count_reg -= 1
            self.words_transferred += 1
            self.changed_regs.update({"Address Register", "Word Count Register"})
            self._record_cpu(False, "CPU_PIO", "Upd")
            self.last_action = (
                f"PIO Update: CPU increments pointer→0x{self.addr_reg:04X}, "
                f"decrements count→{self.count_reg}."
            )
            self.phase = "PIO_FINISH" if self.count_reg == 0 else "PIO_POLL"

        elif self.phase == "PIO_FINISH":
            self.bus_owner = "CPU"
            self.active_steps = {6}
            self.control_reg["enable"] = 0
            self.changed_regs.add("Control Register")
            self._record_cpu(False, "CPU_INT", "Done")
            self.last_action = "PIO Finish: Software transfer loop complete."
            self.phase = "DONE"
            self.finished = True

        return (
            f"[C{self.cycle:02d}] {self.bus_owner:<4} | "
            f"BR={self.signals['BR']} BG={self.signals['BG']} "
            f"INT={self.signals['INT']} | {self.last_action}"
        )

    def get_control_register_text(self):
        op_short = "WR" if self.operation == "WRITE" else "RD"
        mode_short = {"BURST": "BURST", "CYCLE_STEALING": "CS", "PIO": "PIO"}[self.mode]
        return f"OP={op_short} | MODE={mode_short} | EN={self.control_reg['enable']}"

    def get_metrics(self):
        total = self.cycle
        pct = (self.cpu_free_cycles / total * 100.0) if total else 0.0
        tput = (self.words_transferred / total) if total else 0.0
        return {
            "mode": self.mode,
            "total_cycles": total,
            "cpu_free": self.cpu_free_cycles,
            "cpu_free_pct": pct,
            "max_stall": self.max_stall,
            "throughput": tput,
        }

    @classmethod
    def compute_metrics(cls, start_addr, word_count, operation, mode):
        sim = cls(start_addr, word_count, operation, mode)
        while not sim.finished:
            sim.step()
        return sim.get_metrics()


# ==============================================================================
#  Animated Visualization Components
# ==============================================================================

COLOR_BG = QColor("#F4F6F9")
COLOR_CARD = QColor("#FFFFFF")
COLOR_IDLE_BORDER = QColor("#CBD5E1")
COLOR_DIM_TEXT = QColor("#475569")
COLOR_TEXT = QColor("#0F172A")

COLOR_CPU = QColor("#2563EB")          # Blue
COLOR_DMA = QColor("#EA580C")          # Orange
COLOR_PACKET = QColor("#16A34A")       # Green
COLOR_WIRE_IDLE = QColor("#94A3B8")    # Slate
COLOR_WIRE_ACTIVE = QColor("#D97706")  # Amber (high contrast on light bg)
COLOR_INT_ACTIVE = QColor("#DC2626")   # Red


def _interpolate_polyline(points, t):
    """Return a QPointF along a polyline at normalized progress t in [0, 1]."""
    if not points:
        return QPointF(0, 0)
    if len(points) == 1 or t <= 0.0:
        return QPointF(points[0])
    if t >= 1.0:
        return QPointF(points[-1])

    seg_lens = []
    total_len = 0.0
    for i in range(len(points) - 1):
        dx = points[i + 1].x() - points[i].x()
        dy = points[i + 1].y() - points[i].y()
        d = math.hypot(dx, dy)
        seg_lens.append(d)
        total_len += d

    if total_len <= 1e-6:
        return QPointF(points[0])

    target = t * total_len
    acc = 0.0
    for i, d in enumerate(seg_lens):
        if acc + d >= target or i == len(seg_lens) - 1:
            local_t = (target - acc) / d if d > 1e-6 else 0.0
            p0, p1 = points[i], points[i + 1]
            return QPointF(
                p0.x() + (p1.x() - p0.x()) * local_t,
                p0.y() + (p1.y() - p0.y()) * local_t,
            )
        acc += d
    return QPointF(points[-1])


class ComponentItem(QGraphicsObject):
    """Base animated hardware component box with active glow."""

    def __init__(self, title, width, height, accent_color):
        super().__init__()
        self.title = title
        self.w = width
        self.h = height
        self.accent = QColor(accent_color)
        self.active = False
        self.subtitle = ""
        self.badge_text = ""
        self.badge_color = QColor("#334155")
        self.setZValue(2)

    def boundingRect(self):
        return QRectF(-14, -14, self.w + 28, self.h + 28)

    def _draw_box_base(self, painter):
        rect = QRectF(0, 0, self.w, self.h)

        # Soft multi-layer glow when active
        if self.active:
            for expand, alpha in ((10, 26), (6, 52), (3, 95)):
                glow_col = QColor(self.accent)
                glow_col.setAlpha(alpha)
                painter.setPen(QPen(glow_col, 2.5))
                painter.setBrush(Qt.BrushStyle.NoBrush)
                painter.drawRoundedRect(
                    rect.adjusted(-expand, -expand, expand, expand), 14, 14
                )

        # Box background
        if self.active:
            bg = QColor(self.accent)
            bg.setAlpha(20)
            painter.setBrush(COLOR_CARD)
            painter.setPen(QPen(self.accent, 2.4))
            painter.drawRoundedRect(rect, 12, 12)
            painter.setBrush(bg)
            painter.setPen(Qt.PenStyle.NoPen)
            painter.drawRoundedRect(rect, 12, 12)
        else:
            painter.setBrush(COLOR_CARD)
            painter.setPen(QPen(COLOR_IDLE_BORDER, 1.5))
            painter.drawRoundedRect(rect, 12, 12)

        # Header strip (clipped to the rounded box so top corners stay crisp)
        box_clip = QPainterPath()
        box_clip.addRoundedRect(rect, 12, 12)
        header_col = QColor(self.accent) if self.active else QColor("#E2E8F0")
        header_col.setAlpha(240 if self.active else 255)
        painter.save()
        painter.setClipPath(box_clip)
        painter.setBrush(header_col)
        painter.setPen(Qt.PenStyle.NoPen)
        painter.drawRect(QRectF(0, 0, self.w, 34))
        painter.restore()

        # Title text
        title_font = QFont("Segoe UI", 12, QFont.Weight.Bold)
        painter.setFont(title_font)
        painter.setPen(QColor("#FFFFFF") if self.active else QColor("#1E293B"))
        painter.drawText(
            QRectF(12, 0, self.w - 24, 34),
            Qt.AlignmentFlag.AlignVCenter | Qt.AlignmentFlag.AlignLeft,
            self.title,
        )

        # Optional top-right badge
        if self.badge_text:
            badge_font = QFont("Consolas", 9, QFont.Weight.Bold)
            painter.setFont(badge_font)
            fm = painter.fontMetrics()
            bw = fm.horizontalAdvance(self.badge_text) + 14
            brect = QRectF(self.w - bw - 10, 7, bw, 20)
            painter.setBrush(self.badge_color)
            painter.setPen(Qt.PenStyle.NoPen)
            painter.drawRoundedRect(brect, 6, 6)
            painter.setPen(QColor("#FFFFFF"))
            painter.drawText(brect, Qt.AlignmentFlag.AlignCenter, self.badge_text)


class CPUComponentItem(ComponentItem):
    """CPU box displaying execution status and bus state."""

    def __init__(self, width=270, height=136):
        super().__init__("CPU", width, height, COLOR_CPU)
        self.status_line = "Idle — Ready"
        self.detail_line = "Waiting to start"

    def update_state(self, sim):
        cpu_bus = sim.signals["CPU_BUS"]
        self.active = sim.bus_owner == "CPU" or sim.signals["INT"] == 1

        if cpu_bus == "HIGH-Z":
            self.badge_text = "BUS: HIGH-Z"
            self.badge_color = QColor("#475569")
        else:
            self.badge_text = "BUS: ACTIVE"
            self.badge_color = QColor("#1D4ED8") if self.active else QColor("#334155")

        if sim.cycle == 0:
            self.status_line = "Ready"
            self.detail_line = "Press Step or Run"
        elif sim.signals["INT"] == 1:
            self.status_line = "Interrupt Received!"
            self.detail_line = "Transfer complete (INT=1)"
        elif sim.bus_owner == "DMA":
            self.status_line = "Bus Released (Stalled)"
            self.detail_line = "Waiting for DMA to finish"
        elif sim.phase == "TRANSFER" and sim.signals["BR"] == 1:
            self.status_line = "Executing Free Cycle"
            self.detail_line = "Running while DMA requests bus"
        elif sim.mode == "PIO":
            if 2 in sim.active_steps:
                self.status_line = "Polling I/O Status"
                self.detail_line = "Busy-waiting (0% free)"
            elif 4 in sim.active_steps:
                self.status_line = "Transferring Data"
                self.detail_line = "CPU moving word via bus"
            elif 5 in sim.active_steps:
                self.status_line = "Updating Loop Vars"
                self.detail_line = f"Next=0x{sim.addr_reg:04X}, Rem={sim.count_reg}"
            elif sim.finished:
                self.status_line = "PIO Loop Complete"
                self.detail_line = f"{sim.words_transferred} words moved"
            else:
                self.status_line = "Initializing Loop"
                self.detail_line = f"Start=0x{sim.start_addr:04X}, N={sim.word_count}"
        elif 1 in sim.active_steps:
            self.status_line = "Programming DMA"
            self.detail_line = "Writing ADDR, COUNT, CTRL"
        elif sim.finished:
            self.status_line = "Done"
            self.detail_line = f"CPU free: {sim.cpu_free_cycles} cycles"
        else:
            self.status_line = "Active"
            self.detail_line = "Owns system bus"

        self.update()

    def paint(self, painter, option, widget=None):
        self._draw_box_base(painter)
        painter.setFont(QFont("Segoe UI", 11, QFont.Weight.Bold))
        painter.setPen(COLOR_TEXT if self.active else COLOR_DIM_TEXT)
        painter.drawText(
            QRectF(14, 46, self.w - 28, 30),
            Qt.AlignmentFlag.AlignVCenter | Qt.AlignmentFlag.AlignLeft,
            self.status_line,
        )
        painter.setFont(QFont("Segoe UI", 10))
        painter.setPen(QColor("#334155") if self.active else QColor("#64748B"))
        painter.drawText(
            QRectF(14, 78, self.w - 28, 42),
            Qt.AlignmentFlag.AlignTop | Qt.AlignmentFlag.AlignLeft | Qt.TextFlag.TextWordWrap,
            self.detail_line,
        )


class DMAComponentItem(ComponentItem):
    """DMA Controller box with live ADDR and COUNT countdown registers."""

    def __init__(self, width=270, height=136):
        super().__init__("DMA Controller", width, height, COLOR_DMA)
        self.addr_text = "0x0010"
        self.count_text = "8"
        self.ctrl_text = "BURST | WR"
        self.addr_changed = False
        self.count_changed = False
        self.is_pio = False

    def update_state(self, sim):
        self.is_pio = sim.mode == "PIO"
        self.active = (
            not self.is_pio
            and (
                sim.bus_owner == "DMA"
                or sim.signals["BR"] == 1
                or sim.signals["DS"] == 1
                or sim.signals["INT"] == 1
            )
        )
        self.addr_text = f"0x{sim.addr_reg:04X}"
        self.count_text = str(sim.count_reg)
        op_s = "WR" if sim.operation == "WRITE" else "RD"
        mode_s = {"BURST": "BURST", "CYCLE_STEALING": "STEAL", "PIO": "BYPASS"}[sim.mode]
        self.ctrl_text = f"{mode_s} • {op_s}"
        self.addr_changed = "Address Register" in sim.changed_regs and not self.is_pio
        self.count_changed = "Word Count Register" in sim.changed_regs and not self.is_pio

        if self.is_pio:
            self.badge_text = "INACTIVE"
            self.badge_color = QColor("#334155")
        elif sim.bus_owner == "DMA":
            self.badge_text = "BUS MASTER"
            self.badge_color = QColor("#C2410C")
        elif sim.control_reg["enable"]:
            self.badge_text = "ENABLED"
            self.badge_color = QColor("#9A3412")
        else:
            self.badge_text = "IDLE"
            self.badge_color = QColor("#334155")

        self.update()

    def paint(self, painter, option, widget=None):
        self._draw_box_base(painter)

        if self.is_pio:
            painter.setFont(QFont("Segoe UI", 10, QFont.Weight.DemiBold))
            painter.setPen(COLOR_DIM_TEXT)
            painter.drawText(
                QRectF(14, 46, self.w - 28, 70),
                Qt.AlignmentFlag.AlignCenter | Qt.TextFlag.TextWordWrap,
                "Bypassed in Programmed I/O\n(CPU manages transfer directly)",
            )
            return

        # Two register tiles: ADDR and COUNT
        tile_y = 46
        tile_h = 52
        tile_w = (self.w - 36) / 2

        self._draw_reg_tile(
            painter, QRectF(12, tile_y, tile_w, tile_h), "ADDR", self.addr_text, self.addr_changed
        )
        self._draw_reg_tile(
            painter,
            QRectF(24 + tile_w, tile_y, tile_w, tile_h),
            "COUNT",
            self.count_text,
            self.count_changed,
        )

        # Mode / control strip
        painter.setFont(QFont("Consolas", 9.5, QFont.Weight.DemiBold))
        painter.setPen(QColor("#C2410C") if self.active else COLOR_DIM_TEXT)
        painter.drawText(
            QRectF(14, 106, self.w - 28, 22),
            Qt.AlignmentFlag.AlignVCenter | Qt.AlignmentFlag.AlignLeft,
            f"CTRL: {self.ctrl_text}",
        )

    def _draw_reg_tile(self, painter, rect, label, value, highlighted):
        bg = QColor("#FFEDD5") if highlighted else QColor("#F8FAFC")
        border = QColor("#EA580C") if highlighted else QColor("#CBD5E1")
        painter.setBrush(bg)
        painter.setPen(QPen(border, 1.6))
        painter.drawRoundedRect(rect, 7, 7)

        painter.setFont(QFont("Segoe UI", 8.5, QFont.Weight.Bold))
        painter.setPen(QColor("#C2410C") if highlighted else COLOR_DIM_TEXT)
        painter.drawText(
            QRectF(rect.x() + 8, rect.y() + 4, rect.width() - 16, 16),
            Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter,
            label,
        )

        painter.setFont(QFont("Consolas", 13, QFont.Weight.Bold))
        painter.setPen(QColor("#9A3412") if highlighted else COLOR_TEXT)
        painter.drawText(
            QRectF(rect.x() + 8, rect.y() + 20, rect.width() - 16, 26),
            Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter,
            value,
        )


class RAMComponentItem(ComponentItem):
    """RAM box showing a live 8-cell memory strip with pointer arrow & flash."""

    WINDOW_SIZE = 8

    def __init__(self, width=390, height=156):
        super().__init__("RAM (Main Memory)", width, height, COLOR_PACKET)
        self.cells = []  # list of (addr, val, status)
        self.pointer_addr = 0x10
        self.flash_addr = None
        self.flash_alpha = 0.0
        self.operation = "WRITE"

    def set_flash_alpha(self, alpha):
        self.flash_alpha = float(alpha)
        self.update()

    def update_state(self, sim):
        self.operation = sim.operation
        self.flash_addr = sim.last_mem_addr
        self.active = sim.last_mem_addr is not None
        self.accent = COLOR_PACKET if sim.last_mem_addr is not None else COLOR_IDLE_BORDER

        if sim.last_mem_addr is not None:
            self.badge_text = "WRITE" if sim.operation == "WRITE" else "READ"
            self.badge_color = QColor("#15803D")
        else:
            self.badge_text = f"0x{sim.start_addr:02X}..0x{sim.start_addr + sim.word_count - 1:02X}"
            self.badge_color = QColor("#334155")

        # Window of 8 cells around current pointer
        focus_addr = sim.last_mem_addr if sim.last_mem_addr is not None else sim.addr_reg
        self.pointer_addr = sim.addr_reg
        half = self.WINDOW_SIZE // 2
        win_start = max(sim.start_addr, focus_addr - half)
        max_start = max(sim.start_addr, sim.start_addr + sim.word_count - self.WINDOW_SIZE)
        win_start = min(win_start, max_start)
        win_start = max(0, min(win_start, MEM_SIZE - self.WINDOW_SIZE))

        self.cells = []
        for a in range(win_start, win_start + self.WINDOW_SIZE):
            self.cells.append((a, sim.memory[a], sim.mem_status.get(a, "Idle")))
        self.update()

    def paint(self, painter, option, widget=None):
        self._draw_box_base(painter)

        if not self.cells:
            return

        margin_x = 12
        gap = 4
        cell_w = (self.w - 2 * margin_x - gap * (self.WINDOW_SIZE - 1)) / self.WINDOW_SIZE
        cell_y = 56
        cell_h = 68

        for idx, (addr, val, status) in enumerate(self.cells):
            cx = margin_x + idx * (cell_w + gap)
            crect = QRectF(cx, cell_y, cell_w, cell_h)

            is_flashing = addr == self.flash_addr
            is_pointer = addr == self.pointer_addr
            is_done = status in ("Written", "Read")

            if is_done:
                bg = QColor("#DCFCE7")
                border = QColor("#16A34A")
            elif status == "Loaded":
                bg = QColor("#EFF6FF")
                border = QColor("#93C5FD")
            else:
                bg = QColor("#F8FAFC")
                border = QColor("#CBD5E1")

            painter.setBrush(bg)
            painter.setPen(QPen(border, 1.4))
            painter.drawRoundedRect(crect, 5, 5)

            # Animated flash overlay on target cell
            if is_flashing and self.flash_alpha > 0.01:
                flash_col = QColor("#4ADE80")
                flash_col.setAlpha(int(180 * self.flash_alpha))
                painter.setBrush(flash_col)
                painter.setPen(QPen(QColor("#15803D"), 2.0))
                painter.drawRoundedRect(crect, 5, 5)

            # Address label at top of cell
            painter.setFont(QFont("Consolas", 8))
            painter.setPen(QColor("#475569"))
            painter.drawText(
                QRectF(cx, cell_y + 4, cell_w, 16),
                Qt.AlignmentFlag.AlignCenter,
                f"0x{addr:02X}",
            )

            # Value
            painter.setFont(QFont("Consolas", 9.5, QFont.Weight.Bold))
            val_color = QColor("#052E16") if (is_flashing and self.flash_alpha > 0.4) else COLOR_TEXT
            if status == "Idle" and val == 0:
                val_color = QColor("#94A3B8")
            painter.setPen(val_color)
            painter.drawText(
                QRectF(cx, cell_y + 24, cell_w, 22),
                Qt.AlignmentFlag.AlignCenter,
                f"{val:04X}",
            )

            # Status tag
            painter.setFont(QFont("Segoe UI", 7.5, QFont.Weight.DemiBold))
            st_short = {"Written": "WR", "Read": "RD", "Loaded": "SRC", "Idle": "—"}.get(status, "")
            painter.setPen(QColor("#15803D") if is_done else QColor("#64748B"))
            painter.drawText(
                QRectF(cx, cell_y + 48, cell_w, 16),
                Qt.AlignmentFlag.AlignCenter,
                st_short,
            )

            # Address pointer triangle underneath the next target cell
            if is_pointer:
                px = cx + cell_w / 2
                py = cell_y + cell_h + 4
                tri = QPolygonF([
                    QPointF(px, py),
                    QPointF(px - 6, py + 10),
                    QPointF(px + 6, py + 10),
                ])
                painter.setBrush(COLOR_DMA)
                painter.setPen(Qt.PenStyle.NoPen)
                painter.drawPolygon(tri)

        # Caption at top-left inside RAM
        painter.setFont(QFont("Segoe UI", 8.5))
        painter.setPen(COLOR_DIM_TEXT)
        painter.drawText(
            QRectF(12, 37, self.w - 24, 16),
            Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter,
            f"8-word window  •  Next pointer: 0x{self.pointer_addr:04X} (▲)",
        )


class IOComponentItem(ComponentItem):
    """I/O Device box showing data source/sink buffer and progress."""

    def __init__(self, width=270, height=156):
        super().__init__("I/O Device", width, height, COLOR_PACKET)
        self.direction_text = "Source → RAM"
        self.preview_words = []
        self.transferred = 0
        self.total = 8
        self.is_write = True

    def update_state(self, sim):
        self.is_write = sim.operation == "WRITE"
        self.transferred = sim.words_transferred
        self.total = sim.word_count
        self.active = (
            sim.signals["DMA_REQ"] == 1
            or sim.signals["DMA_ACK"] == 1
            or sim.last_mem_addr is not None
            or (sim.mode == "PIO" and 2 in sim.active_steps)
        )

        if self.is_write:
            self.direction_text = "Buffer (Sending → RAM)"
            self.badge_text = "SOURCE"
            self.badge_color = QColor("#15803D") if self.active else QColor("#334155")
            rem = sim.source_words[sim.words_transferred:sim.words_transferred + 4]
            self.preview_words = [f"0x{w:04X}" for w in rem]
        else:
            self.direction_text = "Buffer (Received ← RAM)"
            self.badge_text = "SINK"
            self.badge_color = QColor("#15803D") if self.active else QColor("#334155")
            rec = sim.io_buffer[-4:]
            self.preview_words = [f"0x{w:04X}" for w in rec]

        self.update()

    def paint(self, painter, option, widget=None):
        self._draw_box_base(painter)

        painter.setFont(QFont("Segoe UI", 9.5, QFont.Weight.DemiBold))
        painter.setPen(COLOR_TEXT if self.active else COLOR_DIM_TEXT)
        painter.drawText(
            QRectF(14, 42, self.w - 28, 22),
            Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter,
            self.direction_text,
        )

        # Mini buffer chips
        chip_y = 70
        chip_h = 34
        chip_w = (self.w - 28 - 12) / 4
        for i in range(4):
            cx = 14 + i * (chip_w + 4)
            crect = QRectF(cx, chip_y, chip_w, chip_h)
            has_word = i < len(self.preview_words)
            if has_word:
                is_head = (i == 0 and self.is_write) or (
                    i == len(self.preview_words) - 1 and not self.is_write
                )
                painter.setBrush(QColor("#DCFCE7") if is_head else QColor("#F8FAFC"))
                painter.setPen(QPen(COLOR_PACKET if is_head else QColor("#CBD5E1"), 1.4))
            else:
                painter.setBrush(QColor("#F8FAFC"))
                painter.setPen(QPen(QColor("#E2E8F0"), 1.0))
            painter.drawRoundedRect(crect, 5, 5)

            painter.setFont(QFont("Consolas", 8.5, QFont.Weight.Bold))
            painter.setPen(COLOR_TEXT if has_word else QColor("#94A3B8"))
            painter.drawText(
                crect,
                Qt.AlignmentFlag.AlignCenter,
                self.preview_words[i][2:] if has_word else "—",
            )

        # Progress bar
        bar_rect = QRectF(14, 118, self.w - 28, 12)
        painter.setBrush(QColor("#E2E8F0"))
        painter.setPen(QPen(QColor("#CBD5E1"), 1.0))
        painter.drawRoundedRect(bar_rect, 6, 6)

        ratio = (self.transferred / self.total) if self.total else 0.0
        if ratio > 0:
            fill_rect = QRectF(14, 118, (self.w - 28) * ratio, 12)
            painter.setBrush(COLOR_PACKET)
            painter.setPen(Qt.PenStyle.NoPen)
            painter.drawRoundedRect(fill_rect, 6, 6)

        painter.setFont(QFont("Segoe UI", 8.5))
        painter.setPen(COLOR_DIM_TEXT)
        painter.drawText(
            QRectF(14, 134, self.w - 28, 18),
            Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter,
            f"Transferred: {self.transferred} / {self.total} words",
        )


class SignalWireItem(QGraphicsObject):
    """Control signal wire with directional arrow, label pill, and animated pulse dot."""

    def __init__(self, label, start_pt, end_pt, active_color=COLOR_WIRE_ACTIVE, label_offset=QPointF(0, -13)):
        super().__init__()
        self.label = label
        self.p0 = QPointF(start_pt)
        self.p1 = QPointF(end_pt)
        self.active_color = QColor(active_color)
        self.label_offset = QPointF(label_offset)
        self.active = False
        self.pulse_t = -1.0  # < 0 means hidden
        self.setZValue(3)

    def boundingRect(self):
        min_x = min(self.p0.x(), self.p1.x()) - 55
        max_x = max(self.p0.x(), self.p1.x()) + 55
        min_y = min(self.p0.y(), self.p1.y()) - 35
        max_y = max(self.p0.y(), self.p1.y()) + 35
        return QRectF(min_x, min_y, max_x - min_x, max_y - min_y)

    def set_active(self, active):
        self.active = bool(active)
        if not self.active:
            self.pulse_t = -1.0
        self.update()

    def set_pulse_t(self, t):
        self.pulse_t = float(t)
        self.update()

    def paint(self, painter, option, widget=None):
        color = self.active_color if self.active else COLOR_WIRE_IDLE

        # Glow behind active wire
        if self.active:
            glow = QColor(color)
            glow.setAlpha(75)
            painter.setPen(QPen(glow, 6.0, Qt.PenStyle.SolidLine, Qt.PenCapStyle.RoundCap))
            painter.drawLine(self.p0, self.p1)

        # Wire line
        pen_style = Qt.PenStyle.SolidLine if self.active else Qt.PenStyle.DashLine
        painter.setPen(QPen(color, 2.4 if self.active else 1.4, pen_style))
        painter.drawLine(self.p0, self.p1)

        # Arrowhead at p1
        dx = self.p1.x() - self.p0.x()
        dy = self.p1.y() - self.p0.y()
        angle = math.atan2(dy, dx)
        arrow_len = 9.0
        arrow_ang = math.radians(26)
        a1 = QPointF(
            self.p1.x() - arrow_len * math.cos(angle - arrow_ang),
            self.p1.y() - arrow_len * math.sin(angle - arrow_ang),
        )
        a2 = QPointF(
            self.p1.x() - arrow_len * math.cos(angle + arrow_ang),
            self.p1.y() - arrow_len * math.sin(angle + arrow_ang),
        )
        painter.setBrush(color)
        painter.setPen(Qt.PenStyle.NoPen)
        painter.drawPolygon(QPolygonF([self.p1, a1, a2]))

        # Label pill at midpoint + offset
        mid = QPointF((self.p0.x() + self.p1.x()) / 2, (self.p0.y() + self.p1.y()) / 2)
        lpos = mid + self.label_offset
        font = QFont("Consolas", 8.5, QFont.Weight.Bold if self.active else QFont.Weight.Normal)
        painter.setFont(font)
        fm = painter.fontMetrics()
        tw = fm.horizontalAdvance(self.label) + 10
        th = 17
        lrect = QRectF(lpos.x() - tw / 2, lpos.y() - th / 2, tw, th)

        if self.active:
            painter.setBrush(self.active_color)
            painter.setPen(Qt.PenStyle.NoPen)
            painter.drawRoundedRect(lrect, 4, 4)
            painter.setPen(QColor("#FFFFFF"))
        else:
            painter.setBrush(QColor("#FFFFFF"))
            painter.setPen(QPen(QColor("#CBD5E1"), 1.0))
            painter.drawRoundedRect(lrect, 4, 4)
            painter.setPen(COLOR_DIM_TEXT)
        painter.drawText(lrect, Qt.AlignmentFlag.AlignCenter, self.label)

        # Animated pulse dot
        if self.active and 0.0 <= self.pulse_t <= 1.0:
            px = self.p0.x() + dx * self.pulse_t
            py = self.p0.y() + dy * self.pulse_t
            halo = QColor(self.active_color)
            halo.setAlpha(120)
            painter.setBrush(halo)
            painter.setPen(Qt.PenStyle.NoPen)
            painter.drawEllipse(QPointF(px, py), 8, 8)
            painter.setBrush(self.active_color)
            painter.setPen(QPen(QColor("#FFFFFF"), 1.5))
            painter.drawEllipse(QPointF(px, py), 4.5, 4.5)


class BusItem(QGraphicsObject):
    """System Bus backbone and component drop stubs colored by current owner."""

    def __init__(self):
        super().__init__()
        self.owner = "IDLE"
        self.rw_tag = ""
        self.cpu_high_z = False
        self.setZValue(1)

    def boundingRect(self):
        return QRectF(0, 150, 920, 160)

    def update_state(self, sim):
        self.owner = sim.bus_owner
        self.cpu_high_z = sim.signals["CPU_BUS"] == "HIGH-Z"
        if sim.signals["WR"] == 1:
            self.rw_tag = "WR=1"
        elif sim.signals["RD"] == 1:
            self.rw_tag = "RD=1"
        else:
            self.rw_tag = ""
        self.update()

    def paint(self, painter, option, widget=None):
        if self.owner == "CPU":
            bus_col = COLOR_CPU
        elif self.owner == "DMA":
            bus_col = COLOR_DMA
        else:
            bus_col = QColor("#475569")

        bus_y = 228
        x_left, x_right = 115, 770

        # Vertical stubs connecting components to bus
        stubs = [
            (175, 168, bus_y, self.cpu_high_z),   # CPU
            (745, 168, bus_y, False),             # DMA
            (235, bus_y, 286, False),             # RAM
            (745, bus_y, 286, False),             # I/O
        ]
        for sx, y0, y1, is_high_z in stubs:
            if is_high_z:
                painter.setPen(QPen(QColor("#475569"), 2.5, Qt.PenStyle.DotLine))
            else:
                stub_col = QColor(bus_col)
                stub_col.setAlpha(200 if self.owner != "IDLE" else 130)
                painter.setPen(QPen(stub_col, 4.0))
            painter.drawLine(QPointF(sx, y0), QPointF(sx, y1))

        # Glow behind bus bar when owned
        bar_rect = QRectF(x_left, bus_y - 10, x_right - x_left, 20)
        if self.owner != "IDLE":
            glow = QColor(bus_col)
            glow.setAlpha(55)
            painter.setBrush(glow)
            painter.setPen(Qt.PenStyle.NoPen)
            painter.drawRoundedRect(bar_rect.adjusted(-4, -5, 4, 5), 12, 12)

        # Main System Bus bar
        painter.setBrush(bus_col)
        painter.setPen(QPen(bus_col.lighter(125), 1.5))
        painter.drawRoundedRect(bar_rect, 10, 10)

        # Centered label on bus
        label = f"SYSTEM BUS   •   OWNER: {self.owner}"
        if self.rw_tag:
            label += f"   •   {self.rw_tag}"
        painter.setFont(QFont("Consolas", 9.5, QFont.Weight.Bold))
        painter.setPen(QColor("#FFFFFF"))
        painter.drawText(bar_rect, Qt.AlignmentFlag.AlignCenter, label)


class PacketItem(QGraphicsObject):
    """Animated data/config packet token moving along the system bus."""

    def __init__(self):
        super().__init__()
        self.text_top = ""
        self.text_sub = ""
        self.color = QColor(COLOR_PACKET)
        self.setVisible(False)
        self.setZValue(10)

    def boundingRect(self):
        return QRectF(-48, -24, 96, 48)

    def configure(self, text_top, text_sub="", color=COLOR_PACKET):
        self.text_top = text_top
        self.text_sub = text_sub
        self.color = QColor(color)
        self.update()

    def paint(self, painter, option, widget=None):
        rect = QRectF(-42, -18, 84, 36)
        # Glow
        glow = QColor(self.color)
        glow.setAlpha(95)
        painter.setBrush(glow)
        painter.setPen(Qt.PenStyle.NoPen)
        painter.drawRoundedRect(rect.adjusted(-5, -5, 5, 5), 12, 12)

        # Pill body
        painter.setBrush(self.color)
        painter.setPen(QPen(QColor("#FFFFFF"), 1.6))
        painter.drawRoundedRect(rect, 9, 9)

        if self.text_sub:
            painter.setFont(QFont("Consolas", 9.5, QFont.Weight.Bold))
            painter.setPen(QColor("#FFFFFF"))
            painter.drawText(QRectF(-40, -16, 80, 18), Qt.AlignmentFlag.AlignCenter, self.text_top)
            painter.setFont(QFont("Consolas", 7.8, QFont.Weight.Bold))
            painter.drawText(QRectF(-40, 1, 80, 15), Qt.AlignmentFlag.AlignCenter, self.text_sub)
        else:
            painter.setFont(QFont("Consolas", 10, QFont.Weight.Bold))
            painter.setPen(QColor("#FFFFFF"))
            painter.drawText(rect, Qt.AlignmentFlag.AlignCenter, self.text_top)


class VisualizationScene(QGraphicsScene):
    """Main interactive block diagram scene driven by DMASimulator state."""

    animation_finished = Signal()

    def __init__(self, parent=None):
        super().__init__(0, 0, 920, 470, parent)
        self.setBackgroundBrush(COLOR_BG)
        self._anim_group = None
        self._anim_token = 0

        # Hardware boxes
        self.cpu = CPUComponentItem(270, 136)
        self.cpu.setPos(40, 32)
        self.addItem(self.cpu)

        self.dma = DMAComponentItem(270, 136)
        self.dma.setPos(610, 32)
        self.addItem(self.dma)

        self.ram = RAMComponentItem(390, 156)
        self.ram.setPos(40, 286)
        self.addItem(self.ram)

        self.io = IOComponentItem(270, 156)
        self.io.setPos(610, 286)
        self.addItem(self.io)

        # System bus
        self.bus = BusItem()
        self.addItem(self.bus)

        # Control signal wires (zero crossings with system bus)
        self.wires = {
            "BR": SignalWireItem(
                "BR (HOLD)", QPointF(610, 66), QPointF(310, 66), COLOR_WIRE_ACTIVE, QPointF(0, -14)
            ),
            "BG": SignalWireItem(
                "BG (HLDA)", QPointF(310, 102), QPointF(610, 102), COLOR_WIRE_ACTIVE, QPointF(0, -14)
            ),
            "INT": SignalWireItem(
                "INT", QPointF(610, 138), QPointF(310, 138), COLOR_INT_ACTIVE, QPointF(0, -14)
            ),
            "DMA_REQ": SignalWireItem(
                "DREQ", QPointF(808, 286), QPointF(808, 168), COLOR_WIRE_ACTIVE, QPointF(-24, 0)
            ),
            "DMA_ACK": SignalWireItem(
                "DACK", QPointF(862, 168), QPointF(862, 286), COLOR_WIRE_ACTIVE, QPointF(24, 0)
            ),
        }
        for w in self.wires.values():
            self.addItem(w)

        # Moving data packet
        self.packet = PacketItem()
        self.addItem(self.packet)

    def stop_animations(self):
        self._anim_token += 1
        if self._anim_group is not None:
            self._anim_group.stop()
            self._anim_group.deleteLater()
            self._anim_group = None
        self.packet.setVisible(False)
        for w in self.wires.values():
            w.set_pulse_t(-1.0)
        self.ram.set_flash_alpha(0.0)

    def update_from_state(self, sim, duration_ms=550, animate=True):
        """Sync all graphics items from sim and run step animations."""
        self.stop_animations()

        self.cpu.update_state(sim)
        self.dma.update_state(sim)
        self.ram.update_state(sim)
        self.io.update_state(sim)
        self.bus.update_state(sim)

        active_wire_keys = []
        for key, wire in self.wires.items():
            is_on = sim.signals.get(key, 0) == 1
            wire.set_active(is_on)
            if is_on:
                active_wire_keys.append(key)

        if not animate or sim.cycle == 0:
            return False

        group = QParallelAnimationGroup(self)
        anim_dur = max(140, int(duration_ms * 0.82))

        # 1. Wire pulse dots on active control signals
        for key in active_wire_keys:
            wire = self.wires[key]
            anim = QVariantAnimation(group)
            anim.setDuration(max(120, int(anim_dur * 0.85)))
            anim.setStartValue(0.0)
            anim.setEndValue(1.0)
            anim.setEasingCurve(QEasingCurve.Type.InOutSine)
            anim.valueChanged.connect(wire.set_pulse_t)
            group.addAnimation(anim)

        # 2. Data / control packet movement
        waypoints = None
        if sim.last_mem_addr is not None:
            addr = sim.last_mem_addr
            val = sim.memory[addr]
            self.packet.configure(f"0x{val:04X}", f"@0x{addr:02X}", COLOR_PACKET)
            if sim.mode == "PIO":
                if sim.operation == "WRITE":
                    waypoints = [
                        QPointF(745, 310), QPointF(745, 228),
                        QPointF(175, 228), QPointF(175, 138),
                        QPointF(175, 228), QPointF(235, 228), QPointF(235, 310),
                    ]
                else:
                    waypoints = [
                        QPointF(235, 310), QPointF(235, 228),
                        QPointF(175, 228), QPointF(175, 138),
                        QPointF(175, 228), QPointF(745, 228), QPointF(745, 310),
                    ]
            else:
                if sim.operation == "WRITE":
                    waypoints = [
                        QPointF(745, 310), QPointF(745, 228),
                        QPointF(235, 228), QPointF(235, 310),
                    ]
                else:
                    waypoints = [
                        QPointF(235, 310), QPointF(235, 228),
                        QPointF(745, 228), QPointF(745, 310),
                    ]
        elif sim.signals["DS"] == 1:
            # CPU programming DMA registers during Init
            self.packet.configure("CONFIG", "ADDR/CNT", COLOR_CPU)
            waypoints = [
                QPointF(175, 145), QPointF(175, 228),
                QPointF(745, 228), QPointF(745, 145),
            ]
        elif sim.mode == "PIO" and 2 in sim.active_steps:
            # CPU polling I/O device
            self.packet.configure("POLL", "READY?", COLOR_CPU)
            waypoints = [
                QPointF(175, 145), QPointF(175, 228),
                QPointF(745, 228), QPointF(745, 310),
            ]

        if waypoints:
            self.packet.setPos(waypoints[0])
            self.packet.setVisible(True)
            panim = QVariantAnimation(group)
            panim.setDuration(anim_dur)
            panim.setStartValue(0.0)
            panim.setEndValue(1.0)
            panim.setEasingCurve(QEasingCurve.Type.InOutCubic)
            panim.valueChanged.connect(
                lambda t, pts=waypoints: self.packet.setPos(_interpolate_polyline(pts, t))
            )
            group.addAnimation(panim)

        # 3. RAM target cell flash
        if sim.last_mem_addr is not None:
            fanim = QVariantAnimation(group)
            fanim.setDuration(anim_dur)
            fanim.setStartValue(0.0)
            fanim.setKeyValueAt(0.55, 1.0)
            fanim.setEndValue(0.15)
            fanim.valueChanged.connect(self.ram.set_flash_alpha)
            group.addAnimation(fanim)

        if group.animationCount() == 0:
            group.deleteLater()
            return False

        token = self._anim_token
        self._anim_group = group

        def _on_done():
            if token != self._anim_token:
                return
            self.packet.setVisible(False)
            for w in self.wires.values():
                w.set_pulse_t(-1.0)
            self.animation_finished.emit()

        group.finished.connect(_on_done)
        group.start()
        return True


class VisualizationView(QGraphicsView):
    """Auto-scaling antialiased QGraphicsView for the block diagram."""

    def __init__(self, scene, parent=None):
        super().__init__(scene, parent)
        self.setRenderHint(QPainter.RenderHint.Antialiasing, True)
        self.setRenderHint(QPainter.RenderHint.TextAntialiasing, True)
        self.setViewportUpdateMode(QGraphicsView.ViewportUpdateMode.FullViewportUpdate)
        self.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        self.setVerticalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        self.setFrameShape(QFrame.Shape.NoFrame)
        self.setMinimumHeight(340)
        self.setStyleSheet("background-color: #F4F6F9; border: 1px solid #CBD5E1; border-radius: 8px;")

    def _fit(self):
        if self.scene():
            self.fitInView(self.sceneRect(), Qt.AspectRatioMode.KeepAspectRatio)

    def resizeEvent(self, event):
        super().resizeEvent(event)
        self._fit()

    def showEvent(self, event):
        super().showEvent(event)
        self._fit()


class StepBarWidget(QWidget):
    """Top step-flow strip (Init -> Req -> Grant -> Transfer -> Update -> Finish) + action banner."""

    def __init__(self, parent=None):
        super().__init__(parent)
        layout = QVBoxLayout(self)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(6)

        # Row 1: Step chips connected by arrows + Cycle/Owner pills
        row = QHBoxLayout()
        row.setSpacing(4)
        self.chips = {}
        step_items = list(STEP_NAMES.items())
        for i, (idx, name) in enumerate(step_items):
            lbl = QLabel(name)
            lbl.setAlignment(Qt.AlignmentFlag.AlignCenter)
            lbl.setMinimumHeight(32)
            lbl.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Fixed)
            self.chips[idx] = lbl
            row.addWidget(lbl)
            if i < len(step_items) - 1:
                arr = QLabel("→")
                arr.setAlignment(Qt.AlignmentFlag.AlignCenter)
                arr.setStyleSheet("color: #64748B; font-weight: bold; font-size: 14px;")
                row.addWidget(arr)

        row.addSpacing(10)
        self.cycle_badge = QLabel("Cycle 0")
        self.cycle_badge.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self.cycle_badge.setMinimumWidth(84)
        self.cycle_badge.setStyleSheet(
            "background-color: #EFF6FF; color: #1D4ED8; border: 1px solid #BFDBFE; "
            "border-radius: 6px; padding: 5px 10px; font-weight: bold; font-size: 13px;"
        )
        row.addWidget(self.cycle_badge)

        self.owner_badge = QLabel("IDLE")
        self.owner_badge.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self.owner_badge.setMinimumWidth(88)
        row.addWidget(self.owner_badge)
        layout.addLayout(row)

        # Row 2: Action banner (large readable font for presentations)
        self.action_banner = QLabel("Ready — press Step or Run to begin.")
        self.action_banner.setWordWrap(True)
        self.action_banner.setStyleSheet(
            "background-color: #FFFFFF; color: #0F172A; border: 1px solid #CBD5E1; "
            "border-radius: 6px; padding: 7px 12px; font-size: 13.5px;"
        )
        layout.addWidget(self.action_banner)

    def update_state(self, sim):
        min_active = min(sim.active_steps) if sim.active_steps else 0
        for idx, lbl in self.chips.items():
            base_name = STEP_NAMES[idx]
            if idx in sim.active_steps:
                lbl.setText(base_name)
                lbl.setStyleSheet(
                    "background-color: #16A34A; color: #FFFFFF; border: 1px solid #15803D; "
                    "border-radius: 6px; padding: 4px 8px; font-weight: bold; font-size: 12.5px;"
                )
            elif sim.finished or (min_active > 0 and idx < min_active):
                lbl.setText(f"✓ {base_name}")
                lbl.setStyleSheet(
                    "background-color: #DCFCE7; color: #166534; border: 1px solid #86EFAC; "
                    "border-radius: 6px; padding: 4px 8px; font-weight: 600; font-size: 12px;"
                )
            else:
                lbl.setText(base_name)
                lbl.setStyleSheet(
                    "background-color: #FFFFFF; color: #64748B; border: 1px solid #CBD5E1; "
                    "border-radius: 6px; padding: 4px 8px; font-size: 12px;"
                )

        self.cycle_badge.setText(f"Cycle {sim.cycle}")
        self.owner_badge.setText(f"BUS: {sim.bus_owner}")
        if sim.bus_owner == "CPU":
            self.owner_badge.setStyleSheet(
                "background-color: #2563EB; color: #FFFFFF; border-radius: 6px; "
                "padding: 5px 10px; font-weight: bold; font-size: 13px;"
            )
        elif sim.bus_owner == "DMA":
            self.owner_badge.setStyleSheet(
                "background-color: #EA580C; color: #FFFFFF; border-radius: 6px; "
                "padding: 5px 10px; font-weight: bold; font-size: 13px;"
            )
        else:
            self.owner_badge.setStyleSheet(
                "background-color: #E2E8F0; color: #334155; border: 1px solid #CBD5E1; "
                "border-radius: 6px; padding: 5px 10px; font-weight: bold; font-size: 13px;"
            )

        self.action_banner.setText(sim.last_action)


class BusTimelineWidget(QWidget):
    """Compact single-row bus ownership strip (one colored cell per clock cycle)."""

    def __init__(self, parent=None):
        super().__init__(parent)
        outer = QHBoxLayout(self)
        outer.setContentsMargins(8, 6, 8, 6)
        outer.setSpacing(10)

        title = QLabel("Bus Timeline:")
        title.setStyleSheet("color: #334155; font-weight: bold; font-size: 12.5px;")
        outer.addWidget(title)

        self.scroll = QScrollArea()
        self.scroll.setWidgetResizable(True)
        self.scroll.setFixedHeight(46)
        self.scroll.setVerticalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        self.scroll.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAsNeeded)
        self.scroll.setFrameShape(QFrame.Shape.NoFrame)
        self.scroll.setStyleSheet("background-color: transparent;")

        self.strip_container = QWidget()
        self.strip_container.setStyleSheet("background-color: transparent;")
        self.strip_layout = QHBoxLayout(self.strip_container)
        self.strip_layout.setContentsMargins(0, 2, 0, 2)
        self.strip_layout.setSpacing(4)
        self.strip_layout.addStretch()
        self.scroll.setWidget(self.strip_container)
        outer.addWidget(self.scroll, 1)

        # Compact inline color key
        key_lbl = QLabel(
            '<span style="color:#2563EB; font-weight:bold;">■ CPU</span> &nbsp;'
            '<span style="color:#0284C7; font-weight:bold;">■ CPU Free</span> &nbsp;'
            '<span style="color:#EA580C; font-weight:bold;">■ DMA</span> &nbsp;'
            '<span style="color:#DC2626; font-weight:bold;">■ INT</span>'
        )
        key_lbl.setStyleSheet("font-size: 11.5px; color: #475569;")
        outer.addWidget(key_lbl)

        self.setStyleSheet(
            "BusTimelineWidget { background-color: #FFFFFF; border: 1px solid #CBD5E1; border-radius: 6px; }"
        )
        self._rendered_count = 0

    def reset_strip(self):
        while self.strip_layout.count() > 1:
            item = self.strip_layout.takeAt(0)
            if item.widget():
                item.widget().deleteLater()
        self._rendered_count = 0
        placeholder = QLabel("Cycles will appear here as you step...")
        placeholder.setObjectName("tl_placeholder")
        placeholder.setStyleSheet("color: #64748B; font-style: italic; font-size: 12px;")
        self.strip_layout.insertWidget(0, placeholder)

    def update_state(self, sim):
        if not sim.timeline:
            if self._rendered_count != 0 or self.strip_layout.count() == 1:
                self.reset_strip()
            return

        # Remove placeholder on first cycle
        if self._rendered_count == 0 and self.strip_layout.count() > 1:
            first_w = self.strip_layout.itemAt(0).widget()
            if first_w and first_w.objectName() == "tl_placeholder":
                self.strip_layout.takeAt(0)
                first_w.deleteLater()

        color_map = {
            "CPU_SYS": ("#2563EB", "#FFFFFF"),
            "CPU_FREE": ("#0284C7", "#FFFFFF"),
            "DMA": ("#EA580C", "#FFFFFF"),
            "CPU_PIO": ("#1D4ED8", "#FFFFFF"),
            "CPU_INT": ("#DC2626", "#FFFFFF"),
        }

        while self._rendered_count < len(sim.timeline):
            cat, tag, cyc = sim.timeline[self._rendered_count]
            bg, fg = color_map.get(cat, ("#475569", "#FFFFFF"))
            display_tag = "FREE" if cat == "CPU_FREE" else tag
            cell = QLabel(f"C{cyc}\n{display_tag}")
            cell.setAlignment(Qt.AlignmentFlag.AlignCenter)
            cell.setFixedSize(46, 36)
            cell.setStyleSheet(
                f"background-color: {bg}; color: {fg}; border-radius: 4px; "
                f"font-family: Consolas, monospace; font-size: 10px; font-weight: bold;"
            )
            self.strip_layout.insertWidget(self._rendered_count, cell)
            self._rendered_count += 1

        # Auto-scroll to latest cycle
        QTimer.singleShot(
            0,
            lambda: self.scroll.horizontalScrollBar().setValue(
                self.scroll.horizontalScrollBar().maximum()
            ),
        )


class DMASimulatorGUI(QMainWindow):
    def __init__(self):
        super().__init__()
        self.sim = DMASimulator()
        self.running = False
        self._next_step_timer = QTimer(self)
        self._next_step_timer.setSingleShot(True)
        self._next_step_timer.timeout.connect(self._on_next_step_timer)

        self.init_ui()
        self.apply_stylesheet()
        self.apply_config()

    def init_ui(self):
        self.setWindowTitle("DMA Controller System Simulator")
        self.resize(1340, 820)

        central = QWidget()
        self.setCentralWidget(central)
        main_layout = QVBoxLayout(central)
        main_layout.setContentsMargins(10, 8, 10, 10)
        main_layout.setSpacing(8)

        # ---------------- Main Content: Animation Diagram + Side Log ----------------
        self.anim_splitter = QSplitter(Qt.Orientation.Horizontal)
        main_layout.addWidget(self.anim_splitter, 1)

        # Left side: Step Bar + Diagram + Bus Timeline
        left_panel = QWidget()
        left_layout = QVBoxLayout(left_panel)
        left_layout.setContentsMargins(0, 0, 6, 0)
        left_layout.setSpacing(8)

        self.step_bar = StepBarWidget()
        left_layout.addWidget(self.step_bar)

        self.scene = VisualizationScene(self)
        self.scene.animation_finished.connect(self._on_animation_finished)
        self.view = VisualizationView(self.scene)
        left_layout.addWidget(self.view, 1)

        self.bus_timeline = BusTimelineWidget()
        left_layout.addWidget(self.bus_timeline)

        self.anim_splitter.addWidget(left_panel)

        # Right side: Collapsible Log Panel
        self.log_group = QGroupBox("Execution Log")
        log_layout = QVBoxLayout(self.log_group)
        log_layout.setContentsMargins(6, 12, 6, 6)
        self.log_text = QTextEdit()
        self.log_text.setReadOnly(True)
        self.log_text.setStyleSheet(
            "font-family: Consolas, monospace; font-size: 11.5px; line-height: 1.35;"
        )
        log_layout.addWidget(self.log_text)
        self.log_group.setMinimumWidth(240)
        self.anim_splitter.addWidget(self.log_group)
        self.anim_splitter.setSizes([980, 320])
        self.anim_splitter.setStretchFactor(0, 3)
        self.anim_splitter.setStretchFactor(1, 1)

        # ---------------- Bottom Control Bar ----------------
        ctrl_frame = QFrame()
        ctrl_frame.setObjectName("controlBar")
        ctrl_row = QHBoxLayout(ctrl_frame)
        ctrl_row.setContentsMargins(10, 8, 10, 8)
        ctrl_row.setSpacing(8)

        self.mode_combo = QComboBox()
        for key, label in MODE_LABELS.items():
            self.mode_combo.addItem(label, key)
        self.mode_combo.currentIndexChanged.connect(self.apply_config)

        self.op_combo = QComboBox()
        for key, label in OP_LABELS.items():
            self.op_combo.addItem(label, key)
        self.op_combo.currentIndexChanged.connect(self.apply_config)

        self.addr_spin = QSpinBox()
        self.addr_spin.setRange(0, 0xFF)
        self.addr_spin.setValue(0x10)
        self.addr_spin.setDisplayIntegerBase(16)
        self.addr_spin.setPrefix("0x")
        self.addr_spin.setFixedWidth(74)
        self.addr_spin.valueChanged.connect(self.apply_config)

        self.count_spin = QSpinBox()
        self.count_spin.setRange(1, 64)
        self.count_spin.setValue(8)
        self.count_spin.setFixedWidth(60)
        self.count_spin.valueChanged.connect(self.apply_config)

        ctrl_row.addWidget(QLabel("Mode:"))
        ctrl_row.addWidget(self.mode_combo)
        ctrl_row.addWidget(QLabel("Op:"))
        ctrl_row.addWidget(self.op_combo)
        ctrl_row.addWidget(QLabel("Addr:"))
        ctrl_row.addWidget(self.addr_spin)
        ctrl_row.addWidget(QLabel("Count:"))
        ctrl_row.addWidget(self.count_spin)

        sep = QFrame()
        sep.setFrameShape(QFrame.Shape.VLine)
        sep.setStyleSheet("color: #334155;")
        ctrl_row.addWidget(sep)

        self.run_btn = QPushButton("▶ Run")
        self.run_btn.clicked.connect(self.run)

        self.pause_btn = QPushButton("⏸ Pause")
        self.pause_btn.clicked.connect(self.pause)
        self.pause_btn.setEnabled(False)

        self.step_btn = QPushButton("⏭ Step")
        self.step_btn.clicked.connect(self.step)

        self.reset_btn = QPushButton("⏹ Reset")
        self.reset_btn.clicked.connect(self.apply_config)

        ctrl_row.addWidget(self.run_btn)
        ctrl_row.addWidget(self.pause_btn)
        ctrl_row.addWidget(self.step_btn)
        ctrl_row.addWidget(self.reset_btn)

        ctrl_row.addSpacing(4)
        self.pause_on_step_chk = QCheckBox("Pause on step")
        self.pause_on_step_chk.setToolTip(
            "Automatically pause playback whenever the active step changes"
        )
        ctrl_row.addWidget(self.pause_on_step_chk)

        ctrl_row.addStretch()

        self.log_btn = QPushButton("📜 Hide Log")
        self.log_btn.setCheckable(True)
        self.log_btn.setChecked(True)
        self.log_btn.toggled.connect(self.toggle_log)
        ctrl_row.addWidget(self.log_btn)

        main_layout.addWidget(ctrl_frame)

    def apply_stylesheet(self):
        self.setStyleSheet("""
            QMainWindow, QWidget {
                background-color: #F4F6F9;
                color: #0F172A;
                font-family: "Segoe UI", sans-serif;
                font-size: 13px;
            }
            QFrame#controlBar {
                background-color: #FFFFFF;
                border: 1px solid #CBD5E1;
                border-radius: 8px;
            }
            QGroupBox {
                background-color: #FFFFFF;
                border: 1px solid #CBD5E1;
                border-radius: 6px;
                margin-top: 10px;
                padding: 10px 8px 8px 8px;
                font-weight: bold;
                color: #1D4ED8;
            }
            QGroupBox::title {
                subcontrol-origin: margin;
                subcontrol-position: top left;
                left: 10px;
                padding: 0 4px;
            }
            QLabel {
                background-color: transparent;
                color: #0F172A;
                font-weight: normal;
            }
            QCheckBox {
                color: #1E293B;
                spacing: 5px;
            }
            QPushButton {
                background-color: #2563EB;
                color: #FFFFFF;
                border: none;
                border-radius: 5px;
                padding: 6px 13px;
                font-weight: bold;
            }
            QPushButton:hover {
                background-color: #1D4ED8;
            }
            QPushButton:disabled {
                background-color: #E2E8F0;
                color: #94A3B8;
            }
            QComboBox, QSpinBox, QTextEdit {
                background-color: #FFFFFF;
                color: #0F172A;
                border: 1px solid #CBD5E1;
                border-radius: 4px;
                padding: 3px 6px;
            }
            QComboBox QAbstractItemView {
                background-color: #FFFFFF;
                color: #0F172A;
                selection-background-color: #2563EB;
                selection-color: #FFFFFF;
            }
            QSplitter::handle {
                background-color: #CBD5E1;
                width: 4px;
            }
        """)

    def _format_simple_log(self, sim):
        """Return a short, human-readable single-line log for the current cycle."""
        c = f"[C{sim.cycle:02d}]"

        if sim.mode == "PIO":
            if 1 in sim.active_steps:
                return f"{c} CPU Init: Start=0x{sim.start_addr:04X}, Words={sim.word_count} (no DMA)"
            if 2 in sim.active_steps:
                return f"{c} CPU Poll: Checking I/O ready (word {sim.words_transferred + 1}/{sim.word_count})"
            if 4 in sim.active_steps and sim.last_mem_addr is not None:
                a = sim.last_mem_addr
                v = sim.memory[a]
                if sim.operation == "WRITE":
                    return f"{c} CPU Write: 0x{v:04X} → RAM[0x{a:04X}]"
                return f"{c} CPU Read: RAM[0x{a:04X}] (0x{v:04X}) → I/O"
            if 5 in sim.active_steps:
                return f"{c} CPU Update: Next=0x{sim.addr_reg:04X}, Rem={sim.count_reg}"
            return f"{c} Done: PIO transfer complete."

        # DMA modes (BURST / CYCLE_STEALING)
        if 1 in sim.active_steps:
            return f"{c} CPU → DMA: Set Addr=0x{sim.start_addr:04X}, Count={sim.word_count}"
        if 2 in sim.active_steps:
            return f"{c} DMA Request: Bus requested (CPU runs 1 free cycle)"
        if sim.last_mem_addr is not None:
            a = sim.last_mem_addr
            v = sim.memory[a]
            if sim.operation == "WRITE":
                return f"{c} DMA Write: 0x{v:04X} → RAM[0x{a:04X}] (rem: {sim.count_reg})"
            return f"{c} DMA Read: RAM[0x{a:04X}] (0x{v:04X}) → I/O (rem: {sim.count_reg})"
        if sim.signals["INT"] == 1:
            return f"{c} Finish: Bus returned to CPU, INT=1 raised"
        return f"{c} {sim.last_action}"

    def append_log(self, text, tag_color="#475569"):
        safe = (
            text.replace("&", "&amp;")
            .replace("<", "&lt;")
            .replace(">", "&gt;")
        )
        if safe.startswith("[") and "]" in safe:
            end_idx = safe.index("]") + 1
            tag = safe[:end_idx]
            rest = safe[end_idx:]
            html = (
                f'<span style="color:{tag_color}; font-weight:bold;">{tag}</span>'
                f'<span style="color:#1E293B;">{rest}</span>'
            )
        else:
            html = f'<span style="color:{tag_color};">{safe}</span>'

        cursor = self.log_text.textCursor()
        cursor.movePosition(QTextCursor.MoveOperation.End)
        block_fmt = QTextBlockFormat()
        block_fmt.setBottomMargin(12)
        if not self.log_text.document().isEmpty():
            cursor.insertBlock(block_fmt)
        cursor.insertHtml(html)
        cursor.setBlockFormat(block_fmt)
        self.log_text.setTextCursor(cursor)
        self.log_text.ensureCursorVisible()

    def apply_config(self):
        self.pause()
        self.scene.stop_animations()
        start_addr = self.addr_spin.value()
        word_count = self.count_spin.value()
        operation = self.op_combo.currentData()
        mode = self.mode_combo.currentData()

        self.sim = DMASimulator(start_addr, word_count, operation, mode)
        self.log_text.clear()
        self.bus_timeline.reset_strip()
        self.append_log(
            f"[START] {MODE_LABELS[mode]} • {OP_LABELS[operation]} "
            f"(0x{start_addr:04X}, {word_count} words)",
            tag_color="#1D4ED8",
        )
        self.update_display(animate=False)

    def update_display(self, animate=True):
        s = self.sim

        # Animation view (Step Bar, Diagram Scene, Bus Timeline)
        self.step_bar.update_state(s)
        self.bus_timeline.update_state(s)
        animated = self.scene.update_from_state(
            s, duration_ms=PRESENTATION_SPEED_MS, animate=animate
        )

        # Buttons
        self.step_btn.setEnabled(not self.running and not s.finished)
        self.run_btn.setEnabled(not self.running and not s.finished)
        self.pause_btn.setEnabled(self.running)
        return animated

    def _step_tag_color(self, sim):
        if sim.signals["INT"] == 1:
            return "#DC2626"
        if sim.bus_owner == "DMA":
            return "#C2410C"
        if sim.last_mem_addr is not None:
            return "#15803D"
        return "#1D4ED8"

    def step(self):
        if self.sim.finished:
            self.pause()
            return

        prev_step = min(self.sim.active_steps) if self.sim.active_steps else None
        self.sim.step()
        self.append_log(
            self._format_simple_log(self.sim),
            tag_color=self._step_tag_color(self.sim),
        )
        animated = self.update_display(animate=True)

        if self.sim.finished:
            self.pause()
            stats = self.sim.get_metrics()
            self.append_log(
                f"[DONE] {stats['total_cycles']} cycles • "
                f"CPU Free: {stats['cpu_free']} ({stats['cpu_free_pct']:.1f}%) • "
                f"Max Stall: {stats['max_stall']}",
                tag_color="#15803D",
            )
            return

        if self.running:
            curr_step = min(self.sim.active_steps) if self.sim.active_steps else None
            if (
                self.pause_on_step_chk.isChecked()
                and prev_step is not None
                and curr_step != prev_step
            ):
                self.pause()
                return

            if not animated:
                self._next_step_timer.start(PRESENTATION_SPEED_MS)

    def _on_animation_finished(self):
        if self.running and not self.sim.finished:
            gap_ms = max(120, int(PRESENTATION_SPEED_MS * 0.22))
            self._next_step_timer.start(gap_ms)

    def _on_next_step_timer(self):
        if self.running and not self.sim.finished:
            self.step()

    def run(self):
        if self.sim.finished:
            return
        self.running = True
        self.step_btn.setEnabled(False)
        self.run_btn.setEnabled(False)
        self.pause_btn.setEnabled(True)
        self.step()

    def pause(self):
        self.running = False
        self._next_step_timer.stop()
        self.step_btn.setEnabled(not self.sim.finished)
        self.run_btn.setEnabled(not self.sim.finished)
        self.pause_btn.setEnabled(False)

    def toggle_log(self, visible):
        self.log_group.setVisible(visible)
        self.log_btn.setText("📜 Hide Log" if visible else "📜 Show Log")


def main():
    app = QApplication(sys.argv)
    window = DMASimulatorGUI()
    window.show()
    sys.exit(app.exec())


if __name__ == "__main__":
    main()