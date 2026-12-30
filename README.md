<div align="center">
  <img src="assets/icon.png" alt="PageSmith Logo" width="110" />
  <h1>PageSmith</h1>
  <p><strong>A fast 64-bit PDF reader and document studio by Abdul Samad — built for heavy engineering drawings and everyday workflows.</strong></p>

  <p>
    <a href="https://github.com/nuruszama/PageSmith/releases/latest">
      <img src="https://img.shields.io/github/v/release/nuruszama/PageSmith?style=for-the-badge&color=e67e22" alt="Latest Release" />
    </a>
    <a href="https://github.com/nuruszama/PageSmith/actions">
      <img src="https://img.shields.io/github/actions/workflow/status/nuruszama/PageSmith/release.yml?style=for-the-badge" alt="Build Status" />
    </a>
    <img src="https://img.shields.io/badge/Architecture-64--Bit%20(Windows%20%26%20Linux)-2c3e50?style=for-the-badge" alt="64-Bit" />
  </p>
</div>

---

## Why PageSmith?

Traditional 32-bit PDF viewers and takeoff tools hit memory ceilings and stutter on large multi-page AutoCAD/Revit vector sheets. **PageSmith** is built on a native 64-bit **PyMuPDF + Qt 6 (PySide6)** engine with a hybrid rendering pipeline:

* **Instant 60+ FPS GPU Zoom & Pan:** Smooth `Ctrl + Scroll` zooming with zero UI blocking while dragging across dense A0/A1 drawings.
* **Viewport-Clipped 12x Ultra-HD Rendering:** Automatically rasterizes only the visible viewport region off the main thread at up to **1200% zoom**, keeping small equipment tags and diffuser labels razor-sharp without bloating RAM.
* **Zero Installation (100% Portable):** Single-file executables for **Windows 11 (64-bit)** and **Linux (`x86_64`)** compiled automatically via GitHub Actions—runs directly without admin rights or Python dependencies.
* **Multi-Tab Workspace:** Open multiple drawing sets, schedules, and specifications side-by-side with drag-and-drop and Windows *"Open with"* support.
* **Navigation & Search:** Page thumbnail strip, nested Bookmark / Table of Contents tree, instant view rotation, and full-document text search (`Ctrl + F`).

* **Acrobat-style annotation tools:** text comments, text highlight, box, line, arrow, freehand draw, signature/image stamp and eraser. Edits are previewed instantly and written as real, editable PDF annotations on **Save (Ctrl+S)**; **Ctrl+Z** undoes unsaved edits.
* **Print (Ctrl+P):** fit-to-paper or actual size with automatic tiling of large pages; page ranges, copies and Print-to-PDF via the system print dialog. Big drawings print in bands, so memory stays low.
* **Select & copy:** drag over text to select it, Ctrl+C to copy (double-click selects a word, Ctrl+A selects the page). The Select tool copies text boxes and images; Snapshot copies any area, including vector drawings, as an image.
* **Safe saving:** writes to a temp file then swaps it in; unsaved-changes prompt on close and before updating.

---

## Download Portable Releases

Grab the latest compiled binaries directly from the **[Releases](https://github.com/nuruszama/PageSmith/releases/latest)** page:

| Platform | Binary | Notes |
| :--- | :--- | :--- |
| **Windows 11 / 10 (64-bit Installer)** | `PageSmith-Setup.exe` | Standard Windows installer (per-user or all-users, `.pdf` association, clean uninstall) |
| **Windows 11 / 10 (64-bit Portable)** | `PageSmith.exe` | Standalone portable `.exe` — double-click or set as default `.pdf` handler |
| **Linux (`x86_64`)** | `PageSmith` | Run `chmod +x PageSmith && ./PageSmith` |

---

## Keyboard Shortcuts

| Action | Shortcut |
| :--- | :--- |
| **Open PDF(s)** | `Ctrl + O` (or drag & drop onto window) |
| **Smooth Zoom In / Out** | `Ctrl + Mouse Wheel` or `Ctrl + +` / `Ctrl + -` |
| **Pan Canvas** | Click & Drag |
| **Next / Previous Page** | `Page Down` / `Page Up` |
| **Find Text** | `Ctrl + F` |
| **Save / Save As** | `Ctrl + S` / `Ctrl + Shift + S` |
| **Undo last edit** | `Ctrl + Z` |
| **Back to Select tool** | `Esc` |

---

## Run from Source (Optional)

If you want to run or modify PageSmith locally:

```bash
git clone [https://github.com/nuruszama/PageSmith.git](https://github.com/nuruszama/PageSmith.git)
cd PageSmith
python -m venv venv

# Windows (PowerShell):
.\venv\Scripts\Activate.ps1
# Linux:
source venv/bin/activate

pip install -r requirements.txt
python main.py
