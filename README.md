# Direct Memory Access (DMA) Controller System Simulator

An interactive, animation-first **DMA Controller System Simulator** built with **Python** and **PySide6**.  
Designed for Computer Architecture education and classroom presentations, it visually demonstrates how **Direct Memory Access (DMA)** transfers data between an I/O Device and RAM—and contrasts it directly against **Programmed I/O (PIO)**.

![DMA Simulator Interface](assets/gui_burst.png)

> **Demo Video:** [Watch Simulation Demo (`assets/demo.mp4`)](https://github.com/Shaon-64/Direct-Memory-Access-Simulator-/blob/main/assets/demo.mp4)

---

## Features

- **Animated Hardware Block Diagram (`QGraphicsView`)**:
  - **CPU (Blue)**, **DMA Controller (Orange)**, **RAM (Green)**, and **I/O Device (Green)** boxes that glow only when active.
  - **Moving Data Packets**: Watch each 16-bit word travel along the System Bus (`I/O → Bus → RAM` for `WRITE`, `RAM → Bus → I/O` for `READ`, and `Source → CPU → Destination` for `PIO`).
  - **Directional Control Signal Wires**: `DREQ`, `DACK`, `BR (HOLD)`, `BG (HLDA)`, and `INT` illuminate with animated pulse dots whenever asserted.
  - **Live Hardware State**: Real-time `ADDR` and `COUNT` countdown registers in DMA, an **8-word rolling RAM window** with a moving `▲` pointer and target cell flash, and an I/O buffer progress bar.
- **3 Transfer Modes × 2 Operations**:
  - **Burst Transfer (DMA)** — Continuous block transfer (fastest, highest throughput, longest CPU stall).
  - **Cycle Stealing (DMA)** — 1 word per bus grant with interleaved CPU free cycles (responsive CPU, minimal stall).
  - **Programmed I/O (CPU)** — Baseline software loop where the CPU polls, transfers, and updates every word (0% CPU free).
  - Supports both **WRITE (`I/O → RAM`)** and **READ (`RAM → I/O`)**.
- **6-Step Progress Bar & Clock-Cycle Bus Timeline**:
  - Tracks `01 Init → 02 Req → 03 Grant → 04 Transfer → 05 Update → 06 Finish` with live `Cycle` and `BUS` owner badges.
  - Single-row **Bus Ownership Timeline** makes the difference between Burst, Cycle Stealing, and PIO immediately clear.
- **Presentation-Ready Day Mode UI**:
  - High-contrast light theme, fixed **1.1 s presentation animation speed**, synchronized non-overlapping playback, optional **Pause on step**, and a collapsible simplified **Execution Log**.

![Clock-Cycle Bus Ownership Timeline](assets/bus_timing.png)

---

## Performance Comparison (8-Word Block Transfer)

| Transfer Mode | Total Cycles | CPU Free (cycles / %) | Max Stall (cycles) | Throughput (words/cycle) |
| :--- | :---: | :---: | :---: | :---: |
| **Programmed I/O (CPU)** | 26 | 0 (0.0%) | 26 | 0.31 |
| **Burst Transfer (DMA)** | 11 | 1 (9.1%) | 9 | 0.73 |
| **Cycle Stealing (DMA)** | 18 | 8 (44.4%) | 2 | 0.44 |

---

## Getting Started

### Prerequisites
- Python 3.10+
- PySide6

### Installation & Run
```bash
git clone https://github.com/Shaon-64/Direct-Memory-Access-Simulator-.git
cd Direct-Memory-Access-Simulator-
pip install -r requirements.txt
python dma_simulator.py
```

---

## Controls

| Control | Description |
| :--- | :--- |
| **Mode** | Switch between Burst DMA, Cycle Stealing DMA, and Programmed I/O |
| **Op** | Choose `WRITE (I/O → RAM)` or `READ (RAM → I/O)` |
| **Addr / Count** | Configure starting RAM address (`0x00`–`0xFF`) and word count (`1`–`64`) |
| **▶ Run / ⏸ Pause / ⏭ Step / ⏹ Reset** | Control simulation playback (fixed 1.1 s presentation speed) |
| **Pause on step** | Automatically pause whenever the transfer transitions to a new step |
| **📜 Hide Log** | Toggle the right-side Execution Log panel |

---

## Project Report

The full LaTeX report is in [report/](report/) (compiled PDF: [DMA_Project_Report.pdf](report/DMA_Project_Report.pdf)).

---

## Tech Stack
- **Language**: Python 3
- **GUI & Animation**: PySide6 (`QGraphicsView`, `QGraphicsObject`, `QParallelAnimationGroup`, `QVariantAnimation`)
