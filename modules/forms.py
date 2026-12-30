"""
Interactive PDF Forms, Form Builder & Safe Acrobat Formula/JS Engine for PageSmith.

Features:
  * Click directly on form fields on the PDF page (checkboxes toggle in 1 click, text /
    dropdown / radio open a fast inline editor!)
  * Fill existing AcroForm PDFs via Forms Studio (text, multiline, checkboxes, dropdowns,
    list boxes, radio groups, signature status)
  * Proper PDF appearance updates (/NeedAppearances + on_state() for checkboxes/radios)
  * Create new fillable AcroForm fields (Text, Checkbox, Dropdown, Signature, Calculated)
  * Safe sandboxed Acrobat calculation script evaluator (no eval/exec!):
      - AFSimple_Calculate("SUM"|"AVG"|"PRD"|"MIN"|"MAX", ["Field1", "Field2"])
      - event.value = getField("Qty").value * getField("Rate").value
  * Resolves indirect /AA /C /JS references and writes Acrobat-compatible /JS actions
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
    QFileDialog, QFormLayout, QGroupBox, QHBoxLayout, QHeaderView, QInputDialog,
    QLabel, QLineEdit, QMessageBox, QPlainTextEdit, QPushButton, QScrollArea,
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
_PDF_TX_MULTILINE = 1 << 12   # PDF spec bit 13 (1-based) = multiline text field
_PDF_READ_ONLY = 1            # PDF spec bit 1 (1-based) = read-only field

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
    """Safely evaluate standard Acrobat calculation JS without executing arbitrary code."""
    if not script or not script.strip():
        return None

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

    em = _EVENT_VAL_RE.search(script)
    if not em:
        return None
    expr = em.group(1).strip()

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
    for _ in range(3):
        expr = _NUMBER_WRAP_RE.sub(r"(\1)", expr)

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


def normalize_choices(raw_choices) -> list[str]:
    """Normalize PyMuPDF choice_values (may contain strings or (export, display) tuples)."""
    out: list[str] = []
    for item in raw_choices or []:
        if isinstance(item, (tuple, list)) and item:
            out.append(str(item[0]))
        elif item is not None:
            out.append(str(item))
    return out


def is_checked_value(val) -> bool:
    if isinstance(val, bool):
        return val
    return str(val or "").strip().lower() not in ("", "off", "false", "0", "none", "no")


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


def _widget_on_state(w: pymupdf.Widget) -> str:
    """Return the PDF 'on' state name for a checkbox/radio widget (e.g. 'Yes', 'On', '1')."""
    try:
        st = w.on_state()
        if st and str(st) != "Off":
            return str(st)
    except Exception:
        pass
    return "Yes"


def _ensure_need_appearances(doc: pymupdf.Document):
    """Ensure /AcroForm /NeedAppearances true so updated values render in every PDF viewer."""
    try:
        if hasattr(doc, "need_appearances"):
            doc.need_appearances(True)
    except Exception:
        pass
    try:
        cat = doc.pdf_catalog()
        af = doc.xref_get_key(cat, "AcroForm")
        if af[0] == "xref":
            af_xref = int(af[1].split()[0])
            doc.xref_set_key(af_xref, "NeedAppearances", "true")
    except Exception:
        pass


def _extract_js_from_obj_text(obj_txt: str) -> str:
    m = re.search(r"/JS\s*\(((?:\\.|[^\\)])*)\)", obj_txt, re.DOTALL)
    if m:
        return m.group(1).replace(r"\(", "(").replace(r"\)", ")").replace(r"\\", "\\")
    return ""


def _read_widget_calc_js(doc: pymupdf.Document, xref: int) -> str:
    """Read /AA /C /JS calculation script, resolving indirect xref references."""
    try:
        aa_info = doc.xref_get_key(xref, "AA")
        if aa_info[0] == "null":
            return ""
        if aa_info[0] == "xref":
            aa_xref = int(aa_info[1].split()[0])
            aa_txt = doc.xref_object(aa_xref)
            c_info = doc.xref_get_key(aa_xref, "C")
        else:
            aa_txt = aa_info[1]
            c_info = ("null", "")

        if c_info[0] == "xref":
            c_xref = int(c_info[1].split()[0])
            return _extract_js_from_obj_text(doc.xref_object(c_xref))
        if c_info[0] == "dict":
            return _extract_js_from_obj_text(c_info[1])
        # Fallback: direct inline /C << /JS (...) >> inside /AA
        return _extract_js_from_obj_text(aa_txt)
    except Exception:
        return ""


def _attach_calc_js(doc: pymupdf.Document, widget_xref: int, js_code: str):
    """Attach an Adobe Acrobat-compatible /AA << /C << /S /JavaScript /JS (...) >> >> action."""
    escaped = js_code.replace("\\", "\\\\").replace("(", "\\(").replace(")", "\\)")
    action_xref = doc.get_new_xref()
    doc.update_object(action_xref, f"<< /S /JavaScript /JS ({escaped}) >>")
    aa_xref = doc.get_new_xref()
    doc.update_object(aa_xref, f"<< /C {action_xref} 0 R >>")
    doc.xref_set_key(widget_xref, "AA", f"{aa_xref} 0 R")


def _apply_value_to_widget(w: pymupdf.Widget, kind: str, val):
    """Write `val` to a PyMuPDF widget properly for text, checkbox, radio, and combo types."""
    if kind == "signature":
        return False
    if kind == "checkbox":
        on = _widget_on_state(w)
        w.field_value = on if is_checked_value(val) else "Off"
        w.update()
        return True
    if kind == "radio":
        on = _widget_on_state(w)
        target = str(val or "").strip()
        w.field_value = on if (target and target == on) else "Off"
        w.update()
        return True
    if kind == "combo":
        w.field_value = "" if val is None else str(val)
        w.update()
        return True
    # Text or other
    w.field_value = "" if val is None else str(val)
    w.update()
    return True


def apply_form_values_to_doc(doc: pymupdf.Document, vals: dict[str, object]) -> tuple[int, list[str]]:
    """Apply `vals` across all matching AcroForm widgets and ensure appearances update."""
    updated = 0
    errors: list[str] = []
    for pno in range(len(doc)):
        page = doc[pno]
        for w in page.widgets() or []:
            name = w.field_name or f"Field_{w.xref}"
            if name not in vals:
                continue
            kind = _widget_kind(w)
            if kind == "signature":
                continue
            try:
                if _apply_value_to_widget(w, kind, vals[name]):
                    updated += 1
            except Exception as exc:
                errors.append(f"{name} (p.{pno + 1}): {exc}")
    if updated:
        _ensure_need_appearances(doc)
    return updated, errors


def collect_form_fields(doc: pymupdf.Document) -> list[dict]:
    """Return metadata for every AcroForm widget across all pages."""
    items: list[dict] = []
    radio_choices: dict[str, list[str]] = {}
    for pno in range(len(doc)):
        page = doc[pno]
        for w in page.widgets() or []:
            kind = _widget_kind(w)
            name = w.field_name or f"Field_{w.xref}"
            if kind == "combo":
                choices = normalize_choices(w.choice_values)
            elif kind == "radio":
                on = _widget_on_state(w)
                radio_choices.setdefault(name, [])
                if on not in radio_choices[name]:
                    radio_choices[name].append(on)
                choices = radio_choices[name]
            else:
                choices = []
            js_script = getattr(w, "script_calc", None) or _read_widget_calc_js(doc, w.xref)
            flags = int(getattr(w, "field_flags", 0) or 0)
            items.append({
                "page": pno,
                "xref": w.xref,
                "name": name,
                "kind": kind,
                "value": w.field_value,
                "choices": choices,
                "on_state": _widget_on_state(w) if kind in ("checkbox", "radio") else "",
                "multiline": bool(flags & _PDF_TX_MULTILINE) if kind == "text" else False,
                "rect": tuple(w.rect),
                "script_calc": js_script or "",
                "read_only": bool(flags & _PDF_READ_ONLY),
            })
    # Backfill complete radio choice lists on every radio entry of the same group
    for it in items:
        if it["kind"] == "radio":
            it["choices"] = list(radio_choices.get(it["name"], []))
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
        info = QLabel(
            "Fill fields below (or click directly on any field on the PDF page with the Hand tool). "
            "Calculated Acrobat fields update automatically in a safe sandbox."
        )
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
        self.edt_calc_expr.setPlaceholderText('Field1, Field2  OR  event.value = getField("Qty").value * getField("Rate").value')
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

            it = QTreeWidgetItem([
                name, kind, str(f["page"] + 1), str(val or ""), f["script_calc"] or "—",
            ])
            it.setData(0, Qt.UserRole, f)
            self.field_tree.addTopLevelItem(it)

            if name in self._editors:
                continue

            label = f"{name} (p.{f['page'] + 1})"
            if kind == "checkbox":
                cb = QCheckBox()
                cb.setChecked(is_checked_value(val))
                cb.toggled.connect(self._recalculate)
                self._editors[name] = (kind, cb)
                self.fill_form.addRow(label, cb)
            elif kind == "radio":
                cmb = QComboBox()
                cmb.addItem("")
                cmb.addItems(f["choices"])
                cur = str(val or "")
                # Find active radio value in group
                for rf in self._fields:
                    if rf["name"] == name and is_checked_value(rf["value"]) and rf["on_state"]:
                        cur = rf["on_state"]
                        break
                cmb.setCurrentText(cur if cur != "Off" else "")
                cmb.currentTextChanged.connect(self._recalculate)
                self._editors[name] = (kind, cmb)
                self.fill_form.addRow(label, cmb)
            elif kind == "combo":
                cmb = QComboBox()
                cmb.setEditable(True)
                cmb.addItems(f["choices"])
                if val is not None:
                    cmb.setCurrentText(str(val))
                cmb.currentTextChanged.connect(self._recalculate)
                self._editors[name] = (kind, cmb)
                self.fill_form.addRow(label, cmb)
            elif kind == "signature":
                lbl = QLabel("Signature field — use Sign ▾ menu to digitally sign")
                lbl.setStyleSheet("color: #ffb36b; font-size: 11px;")
                self.fill_form.addRow(label, lbl)
            elif f.get("multiline"):
                edt = QPlainTextEdit(str(val or ""))
                edt.setFixedHeight(70)
                if f["read_only"]:
                    edt.setReadOnly(True)
                else:
                    edt.textChanged.connect(self._recalculate)
                self._editors[name] = ("multiline", edt)
                self.fill_form.addRow(label, edt)
            else:
                edt = QLineEdit(str(val or ""))
                if f["script_calc"] or f["read_only"]:
                    edt.setReadOnly(True)
                    edt.setToolTip(f"Calculated field:\n{f['script_calc']}" if f["script_calc"] else "Read-only field")
                    edt.setStyleSheet("background: #1c222b; color: #ffb36b;")
                else:
                    edt.textChanged.connect(self._recalculate)
                self._editors[name] = (kind, edt)
                self.fill_form.addRow(label, edt)

        self._recalculate()

    def _current_values(self) -> dict[str, object]:
        out: dict[str, object] = {}
        for name, (kind, w) in self._editors.items():
            if kind == "checkbox":
                out[name] = bool(w.isChecked())
            elif kind in ("combo", "radio"):
                out[name] = w.currentText()
            elif kind == "multiline":
                out[name] = w.toPlainText()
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
            if ed and ed[0] not in ("checkbox", "radio"):
                w = ed[1]
                w.blockSignals(True)
                if isinstance(w, QLineEdit):
                    w.setText(format_calc_result(res))
                w.blockSignals(False)

    # ------------------------------------------------------------------ actions
    def _refresh_canvas(self):
        self.tab.mark_modified(invalidate_render=True, structural=False)
        self.tab.canvas.render_page_sync(keep_view=True)

    def _apply_values(self):
        self._recalculate()
        vals = self._current_values()
        if not vals:
            return
        with self.tab.doc_lock:
            updated, errors = apply_form_values_to_doc(self.tab.doc, vals)
        if updated:
            self._refresh_canvas()
            extra = ("\n\nWarnings:\n" + "\n".join(errors[:5])) if errors else ""
            QMessageBox.information(self, "Form Updated", f"Updated {updated} field(s). Press Ctrl+S to save.{extra}")
            self._reload_fields()
        elif errors:
            QMessageBox.warning(self, "Form Update Failed", "\n".join(errors[:8]))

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
                    w.field_value = "Off"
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
                _ensure_need_appearances(self.tab.doc)
            self._refresh_canvas()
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
        self._refresh_canvas()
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
                    w.setChecked(is_checked_value(val))
                elif kind in ("combo", "radio"):
                    w.setCurrentText(str(val))
                elif kind == "multiline":
                    w.setPlainText(str(val))
                elif isinstance(w, QLineEdit):
                    w.setText(str(val))
            self._recalculate()
        except Exception as exc:
            QMessageBox.critical(self, "Import Failed", str(exc))


# ---------------------------------------------------------------------------
# Plugin entry point (with direct click-to-fill on PDF pages!)
# ---------------------------------------------------------------------------
class FormsPlugin:
    def __init__(self, ctx):
        self.ctx = ctx
        ctx.add_more_separator()
        ctx.add_more_action("Fill / Create PDF Forms…", self.open_studio)
        ctx.add_more_action("Flatten Form Fields…", self.flatten_form)
        ctx.window.tab_changed.connect(self._attach_tab)

    def _attach_tab(self, tab):
        if tab is None or getattr(tab, "_forms_hooked", False):
            return
        tab._forms_hooked = True
        tab.canvas.page_clicked.connect(lambda pno, x, y, t=tab: self._on_page_click(t, pno, x, y))

    def _on_page_click(self, tab, page_idx: int, x: float, y: float):
        """Allow direct Acrobat-style click-to-fill right on the PDF page."""
        hit = None
        with tab.doc_lock:
            if not (0 <= page_idx < len(tab.doc)):
                return
            page = tab.doc[page_idx]
            pt = pymupdf.Point(x, y) * page.derotation_matrix
            for w in page.widgets() or []:
                if w.rect.contains(pt):
                    kind = _widget_kind(w)
                    hit = {
                        "name": w.field_name or f"Field_{w.xref}",
                        "kind": kind,
                        "value": w.field_value,
                        "on_state": _widget_on_state(w) if kind in ("checkbox", "radio") else "",
                        "choices": normalize_choices(w.choice_values) if kind == "combo" else [],
                        "multiline": bool(int(getattr(w, "field_flags", 0) or 0) & _PDF_TX_MULTILINE),
                        "read_only": bool(int(getattr(w, "field_flags", 0) or 0) & _PDF_READ_ONLY),
                    }
                    break
        if hit is None:
            return

        name, kind = hit["name"], hit["kind"]
        if kind == "signature":
            self.ctx.status_bar.showMessage("Signature field clicked — use Sign ▾ ▸ Digitally Sign PDF…")
            return
        if hit["read_only"]:
            self.ctx.status_bar.showMessage(f"Field '{name}' is read-only / calculated.")
            return

        new_val = None
        if kind == "checkbox":
            new_val = not is_checked_value(hit["value"])
        elif kind == "radio":
            new_val = hit["on_state"]
        elif kind == "combo":
            choices = hit["choices"] or [str(hit["value"] or "")]
            cur_idx = choices.index(str(hit["value"])) if str(hit["value"]) in choices else 0
            val, ok = QInputDialog.getItem(self.ctx.window, name, f"Select value for {name}:", choices, cur_idx, True)
            if not ok:
                return
            new_val = val
        elif hit["multiline"]:
            val, ok = QInputDialog.getMultiLineText(self.ctx.window, name, f"Edit {name}:", str(hit["value"] or ""))
            if not ok:
                return
            new_val = val
        else:
            val, ok = QInputDialog.getText(self.ctx.window, name, f"Edit {name}:", QLineEdit.Normal, str(hit["value"] or ""))
            if not ok:
                return
            new_val = val

        # Apply the change + recalculate any dependent Acrobat formulas
        with tab.doc_lock:
            fields = collect_form_fields(tab.doc)
            vals: dict[str, object] = {}
            for f in fields:
                if f["kind"] == "signature":
                    continue
                if f["kind"] == "radio":
                    # Preserve whichever radio button in the group is currently checked
                    if f["name"] not in vals:
                        vals[f["name"]] = ""
                    if is_checked_value(f["value"]) and f["on_state"]:
                        vals[f["name"]] = f["on_state"]
                elif f["name"] not in vals:
                    vals[f["name"]] = f["value"]
            vals[name] = new_val
            for f in fields:
                if f["script_calc"]:
                    try:
                        res = eval_form_js(f["script_calc"], vals)
                        if res is not None:
                            vals[f["name"]] = format_calc_result(res)
                    except Exception:
                        pass
            apply_form_values_to_doc(tab.doc, vals)
        tab.mark_modified(invalidate_render=True, structural=False)
        tab.canvas.render_page_sync(keep_view=True)
        self.ctx.status_bar.showMessage(f"Updated field '{name}' — press Ctrl+S to save.")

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
