"""
Interactive PDF Forms, Form Builder & Safe Acrobat Formula/JS Engine for PageSmith.

Features:
  * Fill existing AcroForm PDFs (text, checkboxes, dropdowns, radio buttons, list boxes)
  * Create new fillable AcroForm fields (Text, Checkbox, Dropdown, Signature, Calculated)
  * Safe sandboxed Acrobat calculation script evaluator (no eval/exec!):
      - AFSimple_Calculate("SUM"|"AVG"|"PRD"|"MIN"|"MAX", ["Field1", "Field2"])
      - event.value = getField("Qty").value * getField("Rate").value
  * Writes real Adobe Acrobat-compatible /AA /C << /S /JavaScript /JS (...) >> actions
  * Export / Import form data as JSON, and Flatten Form fields permanently
"""
from __future__ import annotations

import ast
import json
import operator
import os
import re

import pymupdf
from PySide6.QtCore import Qt
from PySide6.QtWidgets import (
    QCheckBox, QComboBox, QDialog, QDialogButtonBox, QDoubleSpinBox,
    QFileDialog, QFormLayout, QGroupBox, QHBoxLayout, QHeaderView, QLabel,
    QLineEdit, QMessageBox, QPlainTextEdit, QPushButton, QScrollArea,
    QSpinBox, QTabWidget, QTreeWidget, QTreeWidgetItem, QVBoxLayout, QWidget,
)

# ---------------------------------------------------------------------------
# Pure-Python safe Acrobat JavaScript calculation engine (zero eval/exec!)
# ---------------------------------------------------------------------------
_AF_SIMPLE_RE = re.compile(
    r'AFSimple_Calculate\s*\(\s*["\'](SUM|AVG|PRD|MIN|MAX)["\']\s*,\s*(?:new\s+Array\s*\(([^)]*)\)|\[([^\]]*)\])\s*\)',
    re.IGNORECASE,
)
_EVENT_VAL_RE = re.compile(r'event\.value\s*=\s*([^;\n]+)', re.IGNORECASE)
_GET_FIELD_RE = re.compile(r'(?:this\.)?getField\s*\(\s*["\']([^"\']+)["\']\s*\)\.value', re.IGNORECASE)
_NUMBER_WRAP_RE = re.compile(r'\b(?:Number|parseFloat|parseInt)\s*\(([^()]*)\)')

_SAFE_OPS = {
    ast.Add: operator.add,
    ast.Sub: operator.sub,
    ast.Mult: operator.mul,
    ast.Div: operator.truediv,
    ast.FloorDiv: operator.floordiv,
    ast.Mod: operator.mod,
    ast.Pow: operator.pow,
}
_SAFE_UNARY = {
    ast.UAdd: operator.pos,
    ast.USub: operator.neg,
}
_SAFE_FUNCS = {
    "min": min,
    "max": max,
    "abs": abs,
    "round": round,
}


def to_number(val) -> float:
    if isinstance(val, (int, float)):
        return float(val)
    if val is None or isinstance(val, bool):
        return 1.0 if val else 0.0
    s = str(val).strip().replace(",", "")
    if not s:
        return 0.0
    try:
        return float(s)
    except ValueError:
        return 0.0


def _eval_ast(node: ast.AST, env: dict[str, float]) -> float:
    if isinstance(node, ast.Expression):
        return _eval_ast(node.body, env)
    if isinstance(node, ast.Constant) and isinstance(node.value, (int, float)) and not isinstance(node.value, bool):
        return float(node.value)
    if isinstance(node, ast.Name):
        if node.id in env:
            return float(env[node.id])
        raise ValueError(f"Unknown field or identifier '{node.id}'")
    if isinstance(node, ast.BinOp) and type(node.op) in _SAFE_OPS:
        left = _eval_ast(node.left, env)
        right = _eval_ast(node.right, env)
        if isinstance(node.op, ast.Pow) and abs(right) > 100:
            raise ValueError("Exponent too large")
        if isinstance(node.op, (ast.Div, ast.FloorDiv, ast.Mod)) and right == 0:
            return 0.0
        return float(_SAFE_OPS[type(node.op)](left, right))
    if isinstance(node, ast.UnaryOp) and type(node.op) in _SAFE_UNARY:
        return float(_SAFE_UNARY[type(node.op)](_eval_ast(node.operand, env)))
    if isinstance(node, ast.Call) and isinstance(node.func, ast.Name) and node.func.id in _SAFE_FUNCS:
        args = [_eval_ast(a, env) for a in node.args]
        return float(_SAFE_FUNCS[node.func.id](*args))
    raise ValueError(f"Unsupported expression construct: {type(node).__name__}")


def eval_form_js(script: str, field_values: dict[str, object]) -> float | None:
    """Safely evaluate standard Acrobat calculation JS without executing arbitrary code.

    Returns computed float result, or None if script is empty or unsupported.
    """
    if not script or not script.strip():
        return None

    # 1. AFSimple_Calculate("SUM"|"AVG"|"PRD"|"MIN"|"MAX", ["A", "B", ...])
    m = _AF_SIMPLE_RE.search(script)
    if m:
        op = m.group(1).upper()
        raw_list = m.group(2) if m.group(2) is not None else (m.group(3) or "")
        names = re.findall(r'["\']([^"\']+)["\']', raw_list)
        if not names:
            return 0.0
        vals = [to_number(field_values.get(n, 0)) for n in names]
        if op == "SUM":
            return sum(vals)
        if op == "AVG":
            return sum(vals) / len(vals)
        if op == "PRD":
            prod = 1.0
            for v in vals:
                prod *= v
            return prod
        if op == "MIN":
            return min(vals)
        if op == "MAX":
            return max(vals)

    # 2. event.value = <arithmetic expression>
    em = _EVENT_VAL_RE.search(script)
    if not em:
        return None
    expr = em.group(1).strip()

    # Replace getField("Name").value with safe temporary variables
    env: dict[str, float] = {}
    counter = 0

    def _repl_field(match: re.Match) -> str:
        nonlocal counter
        fname = match.group(1)
        var = f"__f{counter}"
        counter += 1
        env[var] = to_number(field_values.get(fname, 0))
        return var

    expr = _GET_FIELD_RE.sub(_repl_field, expr)
    # Strip Number(...) / parseFloat(...) / parseInt(...) wrappers
    for _ in range(3):
        expr = _NUMBER_WRAP_RE.sub(r"(\1)", expr)

    # Allow bare field names only when they are valid identifiers
    for k, v in field_values.items():
        if k.isidentifier() and k not in env:
            env[k] = to_number(v)

    tree = ast.parse(expr, mode="eval")
    return _eval_ast(tree, env)


def build_af_simple_calc_js(op: str, field_names: list[str]) -> str:
    """Build standard Adobe Acrobat AFSimple_Calculate JS string."""
    op_clean = op.upper().strip()
    if op_clean not in ("SUM", "AVG", "PRD", "MIN", "MAX"):
        raise ValueError(f"Unsupported operation '{op}'")
    quoted = ", ".join(json.dumps(n.strip()) for n in field_names if n.strip())
    return f'AFSimple_Calculate("{op_clean}", new Array({quoted}));'


def format_calc_result(val: float) -> str:
    if abs(val - round(val)) < 1e-9:
        return str(int(round(val)))
    return f"{val:.2f}"


# ---------------------------------------------------------------------------
# PyMuPDF AcroForm helpers
# ---------------------------------------------------------------------------
def _widget_kind(w: pymupdf.Widget) -> str:
    ft = w.field_type
    if ft == pymupdf.PDF_WIDGET_TYPE_TEXT:
        return "text"
    if ft == pymupdf.PDF_WIDGET_TYPE_CHECKBOX:
        return "checkbox"
    if ft == pymupdf.PDF_WIDGET_TYPE_RADIOBUTTON:
        return "radio"
    if ft in (pymupdf.PDF_WIDGET_TYPE_COMBOBOX, pymupdf.PDF_WIDGET_TYPE_LISTBOX):
        return "combo"
    if ft == pymupdf.PDF_WIDGET_TYPE_SIGNATURE:
        return "signature"
    return "other"


def _read_widget_calc_js(doc: pymupdf.Document, xref: int) -> str:
    """Read /AA /C /JS calculation script from a PDF widget dictionary (if any)."""
    try:
        aa_info = doc.xref_get_key(xref, "AA")
        if aa_info[0] == "null":
            return ""
        # Inspect widget object dictionary safely for /JS payload
        obj_txt = doc.xref_object(xref)
        if "/AA" not in obj_txt or "/JS" not in obj_txt:
            return ""
        m = re.search(r"/JS\s*\(([^)]*)\)", obj_txt)
        if m:
            return m.group(1).replace(r"\(", "(").replace(r"\)", ")").replace(r"\\", "\\")
    except Exception:
        pass
    return ""


def _attach_calc_js(doc: pymupdf.Document, widget_xref: int, js_code: str):
    """Attach an Adobe Acrobat-compatible /AA << /C << /S /JavaScript /JS (...) >> >> action."""
    escaped = js_code.replace("\\", "\\\\").replace("(", "\\(").replace(")", "\\)")
    action_xref = doc.get_new_xref()
    doc.update_object(action_xref, f"<< /S /JavaScript /JS ({escaped}) >>")
    aa_xref = doc.get_new_xref()
    doc.update_object(aa_xref, f"<< /C {action_xref} 0 R >>")
    doc.xref_set_key(widget_xref, "AA", f"{aa_xref} 0 R")


def collect_form_fields(doc: pymupdf.Document) -> list[dict]:
    """Return metadata for every AcroForm widget across all pages."""
    items: list[dict] = []
    for pno in range(len(doc)):
        page = doc[pno]
        for w in page.widgets() or []:
            kind = _widget_kind(w)
            choices = list(w.choice_values or []) if kind == "combo" else []
            js_script = getattr(w, "script_calc", None) or _read_widget_calc_js(doc, w.xref)
            items.append({
                "page": pno,
                "xref": w.xref,
                "name": w.field_name or f"Field_{w.xref}",
                "kind": kind,
                "value": w.field_value,
                "choices": choices,
                "rect": tuple(w.rect),
                "script_calc": js_script or "",
                "read_only": bool(w.field_flags & pymupdf.PDF_BTN_FIELD_IS_READONLY) if hasattr(pymupdf, "PDF_BTN_FIELD_IS_READONLY") else False,
            })
    return items


# ---------------------------------------------------------------------------
# Dialogs
# ---------------------------------------------------------------------------
class FormStudioDialog(QDialog):
    def __init__(self, tab, parent=None):
        super().__init__(parent)
        self.tab = tab
        self.setWindowTitle(f"PDF Forms Studio — {os.path.basename(tab.file_path)}")
        self.resize(740, 560)
        self._fields: list[dict] = []
        self._editors: dict[str, tuple[str, QWidget]] = {}
        self._calc_scripts: dict[str, str] = {}

        lay = QVBoxLayout(self)
        self.tabs = QTabWidget()

        # Tab 1: Fill Existing Form
        fill_tab = QWidget()
        fl = QVBoxLayout(fill_tab)
        info = QLabel("Fill fields below. Calculated Acrobat fields (SUM / AVG / PRD / expressions) update automatically in a safe sandbox.")
        info.setWordWrap(True)
        info.setStyleSheet("color: #9da7b3; font-size: 11px;")
        fl.addWidget(info)

        self.scroll = QScrollArea()
        self.scroll.setWidgetResizable(True)
        self.fill_container = QWidget()
        self.fill_form = QFormLayout(self.fill_container)
        self.fill_form.setSpacing(8)
        self.scroll.setWidget(self.fill_container)
        fl.addWidget(self.scroll, 1)

        f_btns = QHBoxLayout()
        btn_exp = QPushButton("Export JSON…")
        btn_exp.clicked.connect(self._export_json)
        btn_imp = QPushButton("Import JSON…")
        btn_imp.clicked.connect(self._import_json)
        btn_apply = QPushButton("Apply Values to PDF")
        btn_apply.setStyleSheet("background: #e67e22; color: white; font-weight: bold; padding: 5px 14px;")
        btn_apply.clicked.connect(self._apply_values)
        f_btns.addWidget(btn_exp)
        f_btns.addWidget(btn_imp)
        f_btns.addStretch(1)
        f_btns.addWidget(btn_apply)
        fl.addLayout(f_btns)
        self.tabs.addTab(fill_tab, "Fill Form")

        # Tab 2: Build / Add Fillable Fields
        build_tab = QWidget()
        bl = QVBoxLayout(build_tab)

        gb_add = QGroupBox("Add New Fillable Field")
        af = QFormLayout(gb_add)
        self.cmb_kind = QComboBox()
        self.cmb_kind.addItems(["Text Field", "Checkbox", "Dropdown (Combo Box)", "Signature Field", "Calculated Field (Safe JS)"])
        self.cmb_kind.currentIndexChanged.connect(self._on_kind_changed)
        af.addRow("Field type", self.cmb_kind)

        self.edt_new_name = QLineEdit("Field_1")
        af.addRow("Field name", self.edt_new_name)

        self.spn_new_page = QSpinBox()
        self.spn_new_page.setRange(1, max(1, len(tab.canvas._page_rects)))
        self.spn_new_page.setValue(tab.canvas.page_index + 1)
        af.addRow("Page", self.spn_new_page)

        pos_row = QHBoxLayout()
        self.spn_x = QDoubleSpinBox(); self.spn_x.setRange(0, 5000); self.spn_x.setValue(60)
        self.spn_y = QDoubleSpinBox(); self.spn_y.setRange(0, 5000); self.spn_y.setValue(100)
        self.spn_w = QDoubleSpinBox(); self.spn_w.setRange(12, 1000); self.spn_w.setValue(180)
        self.spn_h = QDoubleSpinBox(); self.spn_h.setRange(12, 400); self.spn_h.setValue(24)
        for lbl, sp in (("X", self.spn_x), ("Y", self.spn_y), ("W", self.spn_w), ("H", self.spn_h)):
            pos_row.addWidget(QLabel(lbl)); pos_row.addWidget(sp)
        af.addRow("Position (pt)", pos_row)

        self.edt_choices = QLineEdit()
        self.edt_choices.setPlaceholderText("Option A, Option B, Option C")
        self.lbl_choices = QLabel("Choices")
        af.addRow(self.lbl_choices, self.edt_choices)

        self.calc_box = QWidget()
        cl = QHBoxLayout(self.calc_box)
        cl.setContentsMargins(0, 0, 0, 0)
        self.cmb_calc_op = QComboBox()
        self.cmb_calc_op.addItems(["SUM", "AVG", "PRD", "MIN", "MAX", "Custom"])
        self.edt_calc_expr = QLineEdit()
        self.edt_calc_expr.setPlaceholderText("Field1, Field2  OR  event.value = getField(\"Qty\").value * getField(\"Rate\").value")
        cl.addWidget(self.cmb_calc_op)
        cl.addWidget(self.edt_calc_expr, 1)
        self.lbl_calc = QLabel("Formula")
        af.addRow(self.lbl_calc, self.calc_box)

        btn_add = QPushButton("Add Field to PDF")
        btn_add.setStyleSheet("background: #e67e22; color: white; font-weight: bold; padding: 5px 14px;")
        btn_add.clicked.connect(self._add_field)
        af.addRow("", btn_add)
        bl.addWidget(gb_add)

        self.field_tree = QTreeWidget()
        self.field_tree.setHeaderLabels(["Name", "Type", "Page", "Value", "Calculation JS"])
        self.field_tree.header().setSectionResizeMode(QHeaderView.ResizeToContents)
        self.field_tree.header().setStretchLastSection(True)
        bl.addWidget(self.field_tree, 1)

        b_btns = QHBoxLayout()
        btn_del = QPushButton("Delete Selected Field")
        btn_del.clicked.connect(self._delete_selected_field)
        btn_script = QPushButton("Inspect / Edit JS…")
        btn_script.clicked.connect(self._edit_selected_js)
        b_btns.addWidget(btn_del)
        b_btns.addWidget(btn_script)
        b_btns.addStretch(1)
        bl.addLayout(b_btns)
        self.tabs.addTab(build_tab, "Form Builder & JS")

        lay.addWidget(self.tabs, 1)

        bb = QDialogButtonBox(QDialogButtonBox.Close)
        bb.rejected.connect(self.reject)
        lay.addWidget(bb)

        self._on_kind_changed()
        self._reload_fields()

    # ------------------------------------------------------------------ UI helpers
    def _on_kind_changed(self):
        kind = self.cmb_kind.currentText()
        is_combo = "Dropdown" in kind
        is_calc = "Calculated" in kind
        self.lbl_choices.setVisible(is_combo)
        self.edt_choices.setVisible(is_combo)
        self.lbl_calc.setVisible(is_calc)
        self.calc_box.setVisible(is_calc)
        if "Checkbox" in kind:
            self.spn_w.setValue(18); self.spn_h.setValue(18)
        elif "Signature" in kind:
            self.spn_w.setValue(200); self.spn_h.setValue(60)
        else:
            self.spn_w.setValue(180); self.spn_h.setValue(24)

    def _reload_fields(self):
        with self.tab.doc_lock:
            self._fields = collect_form_fields(self.tab.doc)

        # Clear fill form
        while self.fill_form.rowCount():
            self.fill_form.removeRow(0)
        self._editors.clear()
        self._calc_scripts.clear()
        self.field_tree.clear()

        if not self._fields:
            lbl = QLabel("No fillable form fields found. Switch to 'Form Builder & JS' to add some.")
            lbl.setStyleSheet("color: #9da7b3;")
            self.fill_form.addRow(lbl)

        for f in self._fields:
            name, kind, val = f["name"], f["kind"], f["value"]
            if f["script_calc"]:
                self._calc_scripts[name] = f["script_calc"]

            # Builder tree item
            it = QTreeWidgetItem([
                name, kind, str(f["page"] + 1), str(val or ""), f["script_calc"] or "—",
            ])
            it.setData(0, Qt.UserRole, f)
            self.field_tree.addTopLevelItem(it)

            if name in self._editors:
                continue  # duplicate widget for same field name

            if kind == "checkbox":
                cb = QCheckBox()
                cb.setChecked(str(val).lower() not in ("", "off", "false", "0", "none"))
                cb.toggled.connect(self._recalculate)
                self._editors[name] = (kind, cb)
                self.fill_form.addRow(f"{name} (p.{f['page'] + 1})", cb)
            elif kind == "combo":
                cmb = QComboBox()
                cmb.setEditable(True)
                cmb.addItems(f["choices"])
                if val is not None:
                    cmb.setCurrentText(str(val))
                cmb.currentTextChanged.connect(self._recalculate)
                self._editors[name] = (kind, cmb)
                self.fill_form.addRow(f"{name} (p.{f['page'] + 1})", cmb)
            elif kind == "signature":
                lbl = QLabel("Signature field — use Sign ▾ menu to digitally sign")
                lbl.setStyleSheet("color: #ffb36b; font-size: 11px;")
                self.fill_form.addRow(f"{name} (p.{f['page'] + 1})", lbl)
            else:
                edt = QLineEdit(str(val or ""))
                if f["script_calc"]:
                    edt.setReadOnly(True)
                    edt.setToolTip(f"Calculated field:\n{f['script_calc']}")
                    edt.setStyleSheet("background: #1c222b; color: #ffb36b;")
                else:
                    edt.textChanged.connect(self._recalculate)
                self._editors[name] = (kind, edt)
                self.fill_form.addRow(f"{name} (p.{f['page'] + 1})", edt)

        self._recalculate()

    def _current_values(self) -> dict[str, object]:
        out: dict[str, object] = {}
        for name, (kind, w) in self._editors.items():
            if kind == "checkbox":
                out[name] = bool(w.isChecked())
            elif kind == "combo":
                out[name] = w.currentText()
            else:
                out[name] = w.text()
        return out

    def _recalculate(self):
        if not self._calc_scripts:
            return
        vals = self._current_values()
        for name, script in self._calc_scripts.items():
            try:
                res = eval_form_js(script, vals)
            except Exception:
                continue
            if res is None:
                continue
            vals[name] = res
            ed = self._editors.get(name)
            if ed and ed[0] != "checkbox":
                w = ed[1]
                w.blockSignals(True)
                if isinstance(w, QLineEdit):
                    w.setText(format_calc_result(res))
                w.blockSignals(False)

    # ------------------------------------------------------------------ actions
    def _apply_values(self):
        vals = self._current_values()
        updated = 0
        with self.tab.doc_lock:
            for pno in range(len(self.tab.doc)):
                page = self.tab.doc[pno]
                for w in page.widgets() or []:
                    if w.field_name in vals:
                        kind = _widget_kind(w)
                        if kind == "signature":
                            continue
                        w.field_value = vals[w.field_name]
                        w.update()
                        updated += 1
        if updated:
            self.tab.mark_modified(invalidate_render=True, structural=False)
            self.tab.canvas._sync_visible_bases()
            self.tab.canvas._sharpen_timer.start()
            QMessageBox.information(self, "Form Updated", f"Updated {updated} field(s). Press Ctrl+S to save.")
            self._reload_fields()

    def _add_field(self):
        name = self.edt_new_name.text().strip()
        if not name:
            QMessageBox.warning(self, "Missing Name", "Enter a field name.")
            return
        pno = self.spn_new_page.value() - 1
        rect = pymupdf.Rect(
            self.spn_x.value(), self.spn_y.value(),
            self.spn_x.value() + self.spn_w.value(), self.spn_y.value() + self.spn_h.value(),
        )
        kind_txt = self.cmb_kind.currentText()
        js_to_attach = ""
        try:
            with self.tab.doc_lock:
                page = self.tab.doc[pno]
                w = pymupdf.Widget()
                w.field_name = name
                w.rect = rect
                if "Checkbox" in kind_txt:
                    w.field_type = pymupdf.PDF_WIDGET_TYPE_CHECKBOX
                    w.field_value = False
                elif "Dropdown" in kind_txt:
                    w.field_type = pymupdf.PDF_WIDGET_TYPE_COMBOBOX
                    w.choice_values = [c.strip() for c in self.edt_choices.text().split(",") if c.strip()]
                elif "Signature" in kind_txt:
                    w.field_type = pymupdf.PDF_WIDGET_TYPE_SIGNATURE
                else:
                    w.field_type = pymupdf.PDF_WIDGET_TYPE_TEXT
                    w.text_fontsize = 11
                    if "Calculated" in kind_txt:
                        op = self.cmb_calc_op.currentText()
                        expr = self.edt_calc_expr.text().strip()
                        if op == "Custom":
                            js_to_attach = expr if "event.value" in expr else f"event.value = {expr};"
                        else:
                            names = [n.strip() for n in expr.split(",") if n.strip()]
                            js_to_attach = build_af_simple_calc_js(op, names)
                        w.script_calc = js_to_attach
                annot = page.add_widget(w)
                wxref = getattr(annot, "xref", 0) or getattr(w, "xref", 0)
                if js_to_attach and wxref:
                    _attach_calc_js(self.tab.doc, wxref, js_to_attach)
            self.tab.mark_modified(invalidate_render=True, structural=False)
            self.tab.canvas._sync_visible_bases()
            self.tab.canvas._sharpen_timer.start()
            self._reload_fields()
        except Exception as exc:
            QMessageBox.critical(self, "Add Field Failed", str(exc))

    def _delete_selected_field(self):
        it = self.field_tree.currentItem()
        if it is None:
            return
        f = it.data(0, Qt.UserRole)
        with self.tab.doc_lock:
            page = self.tab.doc[f["page"]]
            for w in page.widgets() or []:
                if w.xref == f["xref"]:
                    page.delete_widget(w)
                    break
        self.tab.mark_modified(invalidate_render=True, structural=False)
        self.tab.canvas._sync_visible_bases()
        self.tab.canvas._sharpen_timer.start()
        self._reload_fields()

    def _edit_selected_js(self):
        it = self.field_tree.currentItem()
        if it is None:
            return
        f = it.data(0, Qt.UserRole)
        dlg = QDialog(self)
        dlg.setWindowTitle(f"Calculation JS — {f['name']}")
        dlg.resize(480, 260)
        vl = QVBoxLayout(dlg)
        hint = QLabel('Example:  AFSimple_Calculate("SUM", new Array("A", "B"));\nOr:  event.value = getField("Qty").value * getField("Rate").value;')
        hint.setStyleSheet("color: #9da7b3; font-size: 11px;")
        vl.addWidget(hint)
        edit = QPlainTextEdit(f["script_calc"])
        vl.addWidget(edit, 1)
        bb = QDialogButtonBox(QDialogButtonBox.Save | QDialogButtonBox.Cancel)
        bb.accepted.connect(dlg.accept)
        bb.rejected.connect(dlg.reject)
        vl.addWidget(bb)
        if dlg.exec() == QDialog.Accepted:
            js = edit.toPlainText().strip()
            with self.tab.doc_lock:
                if js:
                    _attach_calc_js(self.tab.doc, f["xref"], js)
                else:
                    self.tab.doc.xref_set_key(f["xref"], "AA", "null")
            self.tab.mark_modified(invalidate_render=False, structural=False)
            self._reload_fields()

    def _export_json(self):
        out, _ = QFileDialog.getSaveFileName(self, "Export Form Data", "form_data.json", "JSON (*.json)")
        if not out:
            return
        with open(out, "w", encoding="utf-8") as f:
            json.dump(self._current_values(), f, indent=2)
        QMessageBox.information(self, "Exported", f"Saved form data to:\n{out}")

    def _import_json(self):
        path, _ = QFileDialog.getOpenFileName(self, "Import Form Data", "", "JSON (*.json)")
        if not path:
            return
        try:
            with open(path, "r", encoding="utf-8") as f:
                data = json.load(f)
            for name, val in data.items():
                ed = self._editors.get(name)
                if not ed:
                    continue
                kind, w = ed
                if kind == "checkbox":
                    w.setChecked(bool(val))
                elif kind == "combo":
                    w.setCurrentText(str(val))
                elif isinstance(w, QLineEdit):
                    w.setText(str(val))
            self._recalculate()
        except Exception as exc:
            QMessageBox.critical(self, "Import Failed", str(exc))


# ---------------------------------------------------------------------------
# Plugin entry point
# ---------------------------------------------------------------------------
class FormsPlugin:
    def __init__(self, ctx):
        self.ctx = ctx
        ctx.add_more_separator()
        ctx.add_more_action("Fill / Create PDF Forms…", self.open_studio)
        ctx.add_more_action("Flatten Form Fields…", self.flatten_form)

    def _tab(self):
        tab = self.ctx.current_tab()
        if not tab:
            QMessageBox.information(self.ctx.window, "No PDF Open", "Open a PDF document first.")
        return tab

    def open_studio(self):
        tab = self._tab()
        if tab:
            FormStudioDialog(tab, self.ctx.window).exec()

    def flatten_form(self):
        tab = self._tab()
        if not tab:
            return
        reply = QMessageBox.question(
            self.ctx.window, "Flatten Form Fields",
            "Flatten all interactive form fields permanently into the page content?\n"
            "(They will no longer be editable after flattening.)",
            QMessageBox.Yes | QMessageBox.No, QMessageBox.No,
        )
        if reply != QMessageBox.Yes:
            return
        try:
            with tab.doc_lock:
                tab.doc.bake(annots=False, widgets=True)
            tab.structure_changed()
            self.ctx.status_bar.showMessage("Form fields flattened — press Ctrl+S to save.")
        except Exception as exc:
            QMessageBox.critical(self.ctx.window, "Flatten Failed", str(exc))


def register(ctx):
    return FormsPlugin(ctx)
