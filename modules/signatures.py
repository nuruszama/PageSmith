"""
Cryptographic Digital Signatures & Revision History for PageSmith.

Features (Adobe Acrobat-compatible):
  * Create password-protected RSA-2048 Digital IDs (.p12 / .pfx)
  * Sign PDFs with real PKCS#7 / CMS incremental signatures (preserves prior signatures!)
  * Optional visible signature stamp on any page (signer, date, reason, location)
  * Verify embedded signatures with cryptographic integrity / tamper checks
  * Full PDF Revision History (parses %%EOF incremental saves, lets you open an earlier
    signed revision read-only — just like Acrobat's "View Signed Version")
"""
from __future__ import annotations

import datetime
import io
import os
import re
import tempfile
import time

from PySide6.QtCore import Qt
from PySide6.QtGui import QAction
from PySide6.QtWidgets import (
    QCheckBox, QComboBox, QDialog, QDialogButtonBox, QDoubleSpinBox,
    QFileDialog, QFormLayout, QGroupBox, QHBoxLayout, QHeaderView, QLabel,
    QLineEdit, QMenu, QMessageBox, QPushButton, QSpinBox, QTabWidget,
    QToolButton, QTreeWidget, QTreeWidgetItem, QVBoxLayout, QWidget,
)

# ---------------------------------------------------------------------------
# Pure-Python PDF revision scanner (no external deps required)
# ---------------------------------------------------------------------------
_EOF_RE = re.compile(rb"%%EOF(?:\r\n|\r|\n)?")
_DATE_RE = re.compile(rb"/M\s*\(D:(\d{4})(\d{2})(\d{2})(\d{2})(\d{2})(\d{2})")
_REASON_RE = re.compile(rb"/Reason\s*\(([^)]{0,120})\)")
_NAME_RE = re.compile(rb"/Name\s*\(([^)]{0,120})\)")


def _decode_pdf_str(raw: bytes) -> str:
    try:
        return raw.decode("utf-8")
    except UnicodeDecodeError:
        return raw.decode("latin-1", errors="replace")


def scan_pdf_revisions(data: bytes) -> list[dict]:
    """Scan raw PDF bytes for incremental save revisions (%%EOF boundaries).

    Returns list of dicts:
      revision, start, end, delta_bytes, has_signature, sig_name, reason, timestamp
    """
    if not data:
        return []
    revs: list[dict] = []
    prev_end = 0
    for idx, m in enumerate(_EOF_RE.finditer(data), start=1):
        end = m.end()
        if end - prev_end < 16:
            continue
        chunk = data[prev_end:end]
        has_sig = (b"/ByteRange" in chunk) and (b"/Sig" in chunk or b"/adbe.pkcs7" in chunk or b"/ETSI.CAdES" in chunk)
        sig_name = ""
        reason = ""
        ts = ""
        if has_sig:
            nm = _NAME_RE.search(chunk)
            if nm:
                sig_name = _decode_pdf_str(nm.group(1))
            rm = _REASON_RE.search(chunk)
            if rm:
                reason = _decode_pdf_str(rm.group(1))
            dm = _DATE_RE.search(chunk)
            if dm:
                y, mo, d, hh, mm, ss = (g.decode("ascii") for g in dm.groups())
                ts = f"{y}-{mo}-{d} {hh}:{mm}:{ss}"
        revs.append({
            "revision": idx,
            "start": prev_end,
            "end": end,
            "delta_bytes": end - prev_end,
            "has_signature": has_sig,
            "sig_name": sig_name,
            "reason": reason,
            "timestamp": ts,
        })
        prev_end = end
    return revs


def extract_revision_to_temp(pdf_path: str, end_offset: int, revision_num: int) -> str:
    """Write bytes [0:end_offset] of a PDF to a temp file so earlier revisions can be viewed."""
    base = os.path.splitext(os.path.basename(pdf_path))[0]
    fd, out = tempfile.mkstemp(prefix=f"{base}_rev{revision_num}_", suffix=".pdf")
    try:
        with open(pdf_path, "rb") as src, os.fdopen(fd, "wb") as dst:
            remaining = end_offset
            while remaining > 0:
                buf = src.read(min(65536, remaining))
                if not buf:
                    break
                dst.write(buf)
                remaining -= len(buf)
    except Exception:
        try:
            os.remove(out)
        except OSError:
            pass
        raise
    return out


def _fmt_size(n: int) -> str:
    if n < 1024:
        return f"{n} B"
    if n < 1024 * 1024:
        return f"{n / 1024:.1f} KB"
    return f"{n / (1024 * 1024):.2f} MB"


# ---------------------------------------------------------------------------
# Cryptographic helpers (cryptography + pyHanko, loaded lazily)
# ---------------------------------------------------------------------------
def _require_crypto():
    try:
        from cryptography import x509  # noqa: F401
        from pyhanko.sign import signers  # noqa: F401
        return True, ""
    except ImportError as exc:
        return False, (
            "Digital signatures require 'cryptography' and 'pyhanko'.\n"
            "Install them with:\n\n    pip install cryptography pyhanko\n\n"
            f"({exc})"
        )


def create_self_signed_p12(out_path: str, common_name: str, org: str = "",
                           email: str = "", password: str = "", years: int = 3):
    """Create a password-protected RSA-2048 X.509 certificate packaged as .p12/.pfx."""
    from cryptography import x509
    from cryptography.hazmat.primitives import hashes, serialization
    from cryptography.hazmat.primitives.asymmetric import rsa
    from cryptography.hazmat.primitives.serialization import pkcs12
    from cryptography.x509.oid import NameOID

    key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    attrs = [x509.NameAttribute(NameOID.COMMON_NAME, common_name.strip() or "PageSmith Signer")]
    if org.strip():
        attrs.append(x509.NameAttribute(NameOID.ORGANIZATION_NAME, org.strip()))
    if email.strip():
        attrs.append(x509.NameAttribute(NameOID.EMAIL_ADDRESS, email.strip()))
    subject = issuer = x509.Name(attrs)

    now = datetime.datetime.now(datetime.timezone.utc)
    cert = (
        x509.CertificateBuilder()
        .subject_name(subject)
        .issuer_name(issuer)
        .public_key(key.public_key())
        .serial_number(x509.random_serial_number())
        .not_valid_before(now - datetime.timedelta(minutes=5))
        .not_valid_after(now + datetime.timedelta(days=365 * max(1, years)))
        .add_extension(x509.BasicConstraints(ca=False, path_length=None), critical=True)
        .add_extension(
            x509.KeyUsage(
                digital_signature=True, content_commitment=True,
                key_encipherment=False, data_encipherment=False,
                key_agreement=False, key_cert_sign=False, crl_sign=False,
                encipher_only=False, decipher_only=False,
            ),
            critical=True,
        )
        .sign(key, hashes.SHA256())
    )

    pw_bytes = password.encode("utf-8") if password else None
    encryption = (
        serialization.BestAvailableEncryption(pw_bytes)
        if pw_bytes else serialization.NoEncryption()
    )
    p12_bytes = pkcs12.serialize_key_and_certificates(
        name=(common_name.strip() or "PageSmith").encode("utf-8"),
        key=key,
        cert=cert,
        cas=None,
        encryption_algorithm=encryption,
    )
    with open(out_path, "wb") as f:
        f.write(p12_bytes)


def sign_pdf_cryptographically(pdf_path: str, out_path: str, p12_path: str, password: str,
                               field_name: str, reason: str = "", location: str = "",
                               contact: str = "", visible_box: tuple[int, float, float, float, float] | None = None):
    """Apply an incremental Adobe-compatible PKCS#7 / CMS digital signature.

    visible_box: optional (page_index, x0, y0, x1, y1) in PDF points (top-down display coords converted).
    """
    from pyhanko.pdf_utils.incremental_writer import IncrementalPdfFileWriter
    from pyhanko.sign import fields, signers
    from pyhanko.stamp import TextStampStyle

    pw_bytes = password.encode("utf-8") if password else None
    cms_signer = signers.SimpleSigner.load_pkcs12(pfx_file=p12_path, passphrase=pw_bytes)
    if cms_signer is None:
        raise ValueError("Could not load certificate from the .p12/.pfx file (check password).")

    with open(pdf_path, "rb") as f:
        raw = f.read()

    buf = io.BytesIO(raw)
    writer = IncrementalPdfFileWriter(buf)

    meta = signers.PdfSignatureMetadata(
        field_name=field_name.strip() or f"PageSmith_Sig_{int(time.time())}",
        reason=reason.strip() or None,
        location=location.strip() or None,
        contact_info=contact.strip() or None,
        md_algorithm="sha256",
    )

    stamp_style = None
    existing_fields = {name for name, _, _ in fields.enumerate_sig_fields(writer)}
    if meta.field_name not in existing_fields:
        if visible_box is not None:
            pno, x0, y0, x1, y1 = visible_box
            # Convert top-down page rect to PDF bottom-up coordinates
            page_ref = writer.root["/Pages"]["/Kids"][pno].get_object()
            mbox = page_ref.get("/MediaBox")
            page_h = float(mbox[3]) - float(mbox[1]) if mbox else 792.0
            pdf_box = (x0, max(0.0, page_h - y1), x1, max(0.0, page_h - y0))
            fields.append_signature_field(
                writer, fields.SigFieldSpec(sig_field_name=meta.field_name, on_page=pno, box=pdf_box)
            )
            stamp_style = TextStampStyle(
                stamp_text=(
                    "Digitally signed by %(signer)s\n"
                    "Date: %(ts)s"
                    + (f"\nReason: {reason.strip()}" if reason.strip() else "")
                    + (f"\nLocation: {location.strip()}" if location.strip() else "")
                )
            )
        else:
            fields.append_signature_field(writer, fields.SigFieldSpec(sig_field_name=meta.field_name))

    pdf_signer = signers.PdfSigner(meta, signer=cms_signer, stamp_style=stamp_style)
    out_buf = pdf_signer.sign_pdf(writer)

    tmp = out_path + ".signing.pdf"
    try:
        with open(tmp, "wb") as out_f:
            out_f.write(out_buf.getvalue())
        os.replace(tmp, out_path)
    except Exception:
        try:
            os.remove(tmp)
        except OSError:
            pass
        raise


def verify_pdf_signatures(pdf_path: str) -> list[dict]:
    """Inspect and cryptographically verify every signature embedded in `pdf_path`."""
    from pyhanko.pdf_utils.reader import PdfFileReader
    from pyhanko.sign.validation import validate_pdf_signature

    results: list[dict] = []
    with open(pdf_path, "rb") as f:
        reader = PdfFileReader(f)
        for sig in reader.embedded_signatures:
            field_name = sig.field_name
            sig_obj = sig.sig_object
            reason = str(sig_obj.get("/Reason", "") or "")
            location = str(sig_obj.get("/Location", "") or "")
            signer_name = ""
            issuer = ""
            timestamp = ""
            status_text = "Unknown"
            intact = False
            covers_whole = False
            try:
                status = validate_pdf_signature(sig)
                intact = bool(status.intact)
                covers_whole = bool(status.coverage.value >= 2) if hasattr(status, "coverage") else False
                if status.signing_cert is not None:
                    signer_name = status.signing_cert.subject.human_friendly
                    issuer = status.signing_cert.issuer.human_friendly
                if getattr(status, "signer_reported_dt", None):
                    timestamp = status.signer_reported_dt.strftime("%Y-%m-%d %H:%M:%S %Z").strip()
                if status.intact and status.valid:
                    if getattr(status, "modification_level", None) and str(status.modification_level) == "ModificationLevel.NONE":
                        status_text = "VALID (Unmodified)"
                    else:
                        status_text = "VALID (Incremental edits after signing)"
                elif not status.intact:
                    status_text = "INVALID — File tampered after signing!"
                else:
                    status_text = "WARNING — Integrity issue detected"
            except Exception as exc:
                status_text = f"Could not verify ({exc})"
            results.append({
                "field_name": field_name,
                "signer": signer_name or str(sig_obj.get("/Name", "") or "—"),
                "issuer": issuer or "—",
                "timestamp": timestamp or str(sig_obj.get("/M", "") or "—"),
                "reason": reason or "—",
                "location": location or "—",
                "status": status_text,
                "intact": intact,
                "covers_whole": covers_whole,
            })
    return results


# ---------------------------------------------------------------------------
# Dialogs
# ---------------------------------------------------------------------------
class CreateDigitalIdDialog(QDialog):
    def __init__(self, parent=None):
        super().__init__(parent)
        self.setWindowTitle("Create Digital ID (.p12)")
        self.resize(420, 290)
        self.created_path = ""
        self.created_password = ""

        lay = QVBoxLayout(self)
        note = QLabel(
            "Creates an RSA-2048 self-signed X.509 certificate (.p12) protected by a password. "
            "Use it to cryptographically sign and tamper-seal your PDFs."
        )
        note.setWordWrap(True)
        note.setStyleSheet("color: #9da7b3;")
        lay.addWidget(note)

        form = QFormLayout()
        self.edt_name = QLineEdit()
        self.edt_name.setPlaceholderText("e.g. Abdul Samad")
        self.edt_org = QLineEdit()
        self.edt_org.setPlaceholderText("Company / Department (optional)")
        self.edt_email = QLineEdit()
        self.edt_email.setPlaceholderText("name@company.com (optional)")
        self.spn_years = QSpinBox()
        self.spn_years.setRange(1, 15)
        self.spn_years.setValue(3)
        self.spn_years.setSuffix(" years")
        self.edt_pw = QLineEdit()
        self.edt_pw.setEchoMode(QLineEdit.Password)
        self.edt_pw.setPlaceholderText("Password to protect this ID")
        self.edt_pw2 = QLineEdit()
        self.edt_pw2.setEchoMode(QLineEdit.Password)
        self.edt_pw2.setPlaceholderText("Confirm password")

        form.addRow("Full Name *", self.edt_name)
        form.addRow("Organization", self.edt_org)
        form.addRow("Email", self.edt_email)
        form.addRow("Validity", self.spn_years)
        form.addRow("Password *", self.edt_pw)
        form.addRow("Confirm *", self.edt_pw2)
        lay.addLayout(form)

        bb = QDialogButtonBox(QDialogButtonBox.Ok | QDialogButtonBox.Cancel)
        bb.button(QDialogButtonBox.Ok).setText("Create Digital ID…")
        bb.accepted.connect(self._create)
        bb.rejected.connect(self.reject)
        lay.addWidget(bb)

    def _create(self):
        name = self.edt_name.text().strip()
        pw = self.edt_pw.text()
        if not name:
            QMessageBox.warning(self, "Missing Name", "Enter your full name.")
            return
        if not pw or pw != self.edt_pw2.text():
            QMessageBox.warning(self, "Password", "Enter matching passwords.")
            return
        default = f"{name.replace(' ', '_')}.p12"
        path, _ = QFileDialog.getSaveFileName(self, "Save Digital ID", default, "PKCS#12 Certificate (*.p12 *.pfx)")
        if not path:
            return
        if not path.lower().endswith((".p12", ".pfx")):
            path += ".p12"
        try:
            create_self_signed_p12(
                path, name, self.edt_org.text(), self.edt_email.text(), pw, self.spn_years.value()
            )
            self.created_path = path
            self.created_password = pw
            QMessageBox.information(self, "Digital ID Created", f"Saved encrypted Digital ID to:\n{path}")
            self.accept()
        except Exception as exc:
            QMessageBox.critical(self, "Failed", str(exc))


class SignPdfDialog(QDialog):
    def __init__(self, tab, parent=None):
        super().__init__(parent)
        self.tab = tab
        self.setWindowTitle(f"Digitally Sign — {os.path.basename(tab.file_path)}")
        self.resize(480, 420)

        lay = QVBoxLayout(self)
        form = QFormLayout()

        # Certificate picker + Create button
        cert_row = QHBoxLayout()
        self.edt_cert = QLineEdit()
        self.edt_cert.setPlaceholderText("Select .p12 / .pfx certificate…")
        btn_browse = QPushButton("Browse…")
        btn_browse.clicked.connect(self._browse_cert)
        btn_new = QPushButton("New ID…")
        btn_new.clicked.connect(self._new_id)
        cert_row.addWidget(self.edt_cert, 1)
        cert_row.addWidget(btn_browse)
        cert_row.addWidget(btn_new)
        form.addRow("Digital ID", cert_row)

        self.edt_pw = QLineEdit()
        self.edt_pw.setEchoMode(QLineEdit.Password)
        form.addRow("Password", self.edt_pw)

        self.edt_field = QLineEdit(f"Signature_{int(time.time()) % 100000}")
        form.addRow("Field name", self.edt_field)

        self.cmb_reason = QComboBox()
        self.cmb_reason.setEditable(True)
        self.cmb_reason.addItems([
            "I am approving this document",
            "Issued for Construction (IFC)",
            "Reviewed and Checked",
            "Issued for Tender",
            "I am the author of this document",
        ])
        form.addRow("Reason", self.cmb_reason)

        self.edt_location = QLineEdit()
        self.edt_location.setPlaceholderText("City / Site (optional)")
        form.addRow("Location", self.edt_location)

        self.edt_contact = QLineEdit()
        self.edt_contact.setPlaceholderText("Email or phone (optional)")
        form.addRow("Contact", self.edt_contact)
        lay.addLayout(form)

        # Visible signature appearance box
        gb = QGroupBox("Appearance")
        gl = QVBoxLayout(gb)
        self.chk_visible = QCheckBox("Place visible signature stamp on page")
        self.chk_visible.setChecked(True)
        gl.addWidget(self.chk_visible)

        pos = QHBoxLayout()
        pos.addWidget(QLabel("Page"))
        self.spn_page = QSpinBox()
        self.spn_page.setRange(1, max(1, len(tab.canvas._page_rects)))
        self.spn_page.setValue(tab.canvas.page_index + 1)
        pos.addWidget(self.spn_page)
        pos.addWidget(QLabel("Position"))
        self.cmb_pos = QComboBox()
        self.cmb_pos.addItems(["Bottom Right", "Bottom Left", "Top Right", "Top Left"])
        pos.addWidget(self.cmb_pos, 1)
        gl.addLayout(pos)

        sz = QHBoxLayout()
        sz.addWidget(QLabel("Width (pt)"))
        self.spn_w = QDoubleSpinBox()
        self.spn_w.setRange(80, 400)
        self.spn_w.setValue(200)
        sz.addWidget(self.spn_w)
        sz.addWidget(QLabel("Height (pt)"))
        self.spn_h = QDoubleSpinBox()
        self.spn_h.setRange(35, 160)
        self.spn_h.setValue(68)
        sz.addWidget(self.spn_h)
        sz.addStretch(1)
        gl.addLayout(sz)
        lay.addWidget(gb)

        note = QLabel(
            "Signing saves incrementally so all previous signatures stay intact and cryptographically valid."
        )
        note.setWordWrap(True)
        note.setStyleSheet("color: #9da7b3; font-size: 11px;")
        lay.addWidget(note)

        bb = QDialogButtonBox(QDialogButtonBox.Ok | QDialogButtonBox.Cancel)
        ok_btn = bb.button(QDialogButtonBox.Ok)
        ok_btn.setText("Sign & Save…")
        ok_btn.setStyleSheet("background: #e67e22; color: white; font-weight: bold; padding: 5px 16px;")
        bb.accepted.connect(self._validate_accept)
        bb.rejected.connect(self.reject)
        lay.addWidget(bb)

    def _browse_cert(self):
        p, _ = QFileDialog.getOpenFileName(self, "Select Digital ID", "", "PKCS#12 (*.p12 *.pfx)")
        if p:
            self.edt_cert.setText(p)

    def _new_id(self):
        dlg = CreateDigitalIdDialog(self)
        if dlg.exec() == QDialog.Accepted and dlg.created_path:
            self.edt_cert.setText(dlg.created_path)
            self.edt_pw.setText(dlg.created_password)

    def _validate_accept(self):
        if not os.path.isfile(self.edt_cert.text().strip()):
            QMessageBox.warning(self, "Missing Digital ID", "Select or create a .p12 / .pfx certificate first.")
            return
        self.accept()

    def visible_box(self) -> tuple[int, float, float, float, float] | None:
        if not self.chk_visible.isChecked():
            return None
        pno = self.spn_page.value() - 1
        r = self.tab.canvas.page_rect(pno)
        w, h = self.spn_w.value(), self.spn_h.value()
        margin = 24.0
        pos = self.cmb_pos.currentText()
        if pos == "Bottom Right":
            x0, y0 = r.width - w - margin, r.height - h - margin
        elif pos == "Bottom Left":
            x0, y0 = margin, r.height - h - margin
        elif pos == "Top Right":
            x0, y0 = r.width - w - margin, margin
        else:
            x0, y0 = margin, margin
        return (pno, max(0.0, x0), max(0.0, y0), max(10.0, x0 + w), max(10.0, y0 + h))


class HistoryAndSignaturesDialog(QDialog):
    def __init__(self, ctx, tab, session_log: list[str], parent=None):
        super().__init__(parent)
        self.ctx = ctx
        self.tab = tab
        self.setWindowTitle(f"Signatures & Edit History — {os.path.basename(tab.file_path)}")
        self.resize(740, 500)

        lay = QVBoxLayout(self)
        tabs = QTabWidget()

        # Tab 1: Cryptographic Signatures
        sig_tab = QWidget()
        sl = QVBoxLayout(sig_tab)
        self.sig_tree = QTreeWidget()
        self.sig_tree.setHeaderLabels(["Field", "Signer", "Status", "Date", "Reason", "Location"])
        self.sig_tree.header().setSectionResizeMode(QHeaderView.ResizeToContents)
        self.sig_tree.header().setStretchLastSection(True)
        sl.addWidget(self.sig_tree, 1)
        tabs.addTab(sig_tab, "Digital Signatures")

        # Tab 2: Revision History (%%EOF incremental saves)
        rev_tab = QWidget()
        rl = QVBoxLayout(rev_tab)
        self.rev_tree = QTreeWidget()
        self.rev_tree.setHeaderLabels(["Revision", "Type", "Delta Size", "Total Size", "Date / Info"])
        self.rev_tree.header().setSectionResizeMode(QHeaderView.ResizeToContents)
        self.rev_tree.header().setStretchLastSection(True)
        rl.addWidget(self.rev_tree, 1)
        btn_row = QHBoxLayout()
        btn_open_rev = QPushButton("Open Selected Revision (Read-Only Copy)")
        btn_open_rev.clicked.connect(self._open_selected_revision)
        btn_row.addWidget(btn_open_rev)
        btn_row.addStretch(1)
        rl.addLayout(btn_row)
        tabs.addTab(rev_tab, "Revision History")

        # Tab 3: Session Edit Log & PDF Metadata
        meta_tab = QWidget()
        ml = QVBoxLayout(meta_tab)
        self.meta_tree = QTreeWidget()
        self.meta_tree.setHeaderLabels(["Property / Event", "Value"])
        self.meta_tree.header().setSectionResizeMode(QHeaderView.ResizeToContents)
        self.meta_tree.header().setStretchLastSection(True)
        ml.addWidget(self.meta_tree, 1)
        tabs.addTab(meta_tab, "Metadata & Session Log")

        lay.addWidget(tabs, 1)

        bb = QDialogButtonBox(QDialogButtonBox.Close)
        bb.rejected.connect(self.reject)
        lay.addWidget(bb)

        self._populate(session_log)

    def _populate(self, session_log: list[str]):
        # Signatures
        ok_crypto, msg = _require_crypto()
        if not ok_crypto:
            it = QTreeWidgetItem(["Unavailable", "", msg.splitlines()[0], "", "", ""])
            self.sig_tree.addTopLevelItem(it)
        else:
            try:
                sigs = verify_pdf_signatures(self.tab.file_path)
                if not sigs:
                    self.sig_tree.addTopLevelItem(QTreeWidgetItem(["(No digital signatures found)", "", "", "", "", ""]))
                for s in sigs:
                    node = QTreeWidgetItem([
                        s["field_name"], s["signer"], s["status"],
                        s["timestamp"], s["reason"], s["location"],
                    ])
                    node.setToolTip(1, f"Issuer: {s['issuer']}")
                    self.sig_tree.addTopLevelItem(node)
            except Exception as exc:
                self.sig_tree.addTopLevelItem(QTreeWidgetItem(["Error", "", str(exc), "", "", ""]))

        # Revisions
        try:
            with open(self.tab.file_path, "rb") as f:
                data = f.read()
            self._revs = scan_pdf_revisions(data)
            for rev in self._revs:
                kind = "Signed Revision" if rev["has_signature"] else ("Initial Save" if rev["revision"] == 1 else "Incremental Edit")
                info = "  •  ".join(x for x in (rev["timestamp"], rev["sig_name"], rev["reason"]) if x)
                node = QTreeWidgetItem([
                    f"Rev {rev['revision']}", kind, _fmt_size(rev["delta_bytes"]),
                    _fmt_size(rev["end"]), info or "—",
                ])
                node.setData(0, Qt.UserRole, rev)
                self.rev_tree.addTopLevelItem(node)
        except Exception as exc:
            self._revs = []
            self.rev_tree.addTopLevelItem(QTreeWidgetItem(["Error", str(exc), "", "", ""]))

        # Metadata & session log
        with self.tab.doc_lock:
            md = dict(self.tab.doc.metadata or {})
        for k in ("title", "author", "subject", "creator", "producer", "creationDate", "modDate"):
            if md.get(k):
                self.meta_tree.addTopLevelItem(QTreeWidgetItem([k, str(md[k])]))
        if session_log:
            sep = QTreeWidgetItem(["— Session Edits —", f"{len(session_log)} event(s)"])
            self.meta_tree.addTopLevelItem(sep)
            for entry in session_log:
                self.meta_tree.addTopLevelItem(QTreeWidgetItem(["Edit", entry]))

    def _open_selected_revision(self):
        item = self.rev_tree.currentItem()
        if item is None:
            return
        rev = item.data(0, Qt.UserRole)
        if not rev:
            return
        try:
            tmp_path = extract_revision_to_temp(self.tab.file_path, rev["end"], rev["revision"])
            self.ctx.open_file(tmp_path)
            self.ctx.status_bar.showMessage(f"Opened read-only snapshot of Revision {rev['revision']}.")
        except Exception as exc:
            QMessageBox.critical(self, "Extract Revision Failed", str(exc))


# ---------------------------------------------------------------------------
# Plugin entry point
# ---------------------------------------------------------------------------
class SignaturesPlugin:
    def __init__(self, ctx):
        self.ctx = ctx
        self._session_logs: dict[str, list[str]] = {}
        win = ctx.window

        btn = QToolButton(win)
        btn.setText("Sign ▾")
        btn.setToolTip("Digital signatures (encrypted PKCS#7) & revision history")
        btn.setPopupMode(QToolButton.InstantPopup)
        menu = QMenu(btn)

        a_sign = QAction("Digitally Sign PDF…", win)
        a_sign.triggered.connect(self.sign_current)
        menu.addAction(a_sign)

        a_verify = QAction("Verify Signatures & Edit History…", win)
        a_verify.triggered.connect(self.show_history)
        menu.addAction(a_verify)

        menu.addSeparator()
        a_create_id = QAction("Create Digital ID (.p12)…", win)
        a_create_id.triggered.connect(self.create_digital_id)
        menu.addAction(a_create_id)

        btn.setMenu(menu)
        ctx.toolbar.addWidget(btn)

        win.tab_changed.connect(self._attach_logger)

    def _log(self, tab, message: str):
        key = os.path.abspath(tab.file_path)
        ts = datetime.datetime.now().strftime("%H:%M:%S")
        self._session_logs.setdefault(key, []).append(f"[{ts}] {message}")

    def _attach_logger(self, tab):
        if tab is None or getattr(tab, "_sig_logged", False):
            return
        tab._sig_logged = True
        tab.canvas.pending_changed.connect(lambda t=tab: self._log(t, "Markup / annotation changed"))
        tab.canvas.doc_changed.connect(lambda t=tab: self._log(t, "Document annotation modified/erased"))

    def _tab(self):
        tab = self.ctx.current_tab()
        if not tab:
            QMessageBox.information(self.ctx.window, "No PDF Open", "Open a PDF document first.")
        return tab

    def create_digital_id(self):
        ok, msg = _require_crypto()
        if not ok:
            QMessageBox.warning(self.ctx.window, "Missing Dependency", msg)
            return
        CreateDigitalIdDialog(self.ctx.window).exec()

    def sign_current(self):
        tab = self._tab()
        if not tab:
            return
        ok, msg = _require_crypto()
        if not ok:
            QMessageBox.warning(self.ctx.window, "Missing Dependency", msg)
            return
        if tab.has_unsaved:
            reply = QMessageBox.question(
                self.ctx.window, "Save Before Signing",
                "Unsaved changes must be saved before applying a cryptographic signature.\nSave now?",
                QMessageBox.Yes | QMessageBox.No, QMessageBox.Yes,
            )
            if reply != QMessageBox.Yes:
                return
            try:
                tab.save()
            except Exception as exc:
                QMessageBox.critical(self.ctx.window, "Save Failed", str(exc))
                return

        dlg = SignPdfDialog(tab, self.ctx.window)
        if dlg.exec() != QDialog.Accepted:
            return

        out_path, _ = QFileDialog.getSaveFileName(
            self.ctx.window, "Save Signed PDF As",
            os.path.splitext(tab.file_path)[0] + "_signed.pdf",
            "PDF Files (*.pdf)",
        )
        if not out_path:
            return
        if not out_path.lower().endswith(".pdf"):
            out_path += ".pdf"

        try:
            sign_pdf_cryptographically(
                pdf_path=tab.file_path,
                out_path=out_path,
                p12_path=dlg.edt_cert.text().strip(),
                password=dlg.edt_pw.text(),
                field_name=dlg.edt_field.text().strip(),
                reason=dlg.cmb_reason.currentText(),
                location=dlg.edt_location.text(),
                contact=dlg.edt_contact.text(),
                visible_box=dlg.visible_box(),
            )
            self._log(tab, f"Digitally signed as '{dlg.edt_field.text().strip()}'")
            if os.path.abspath(out_path) == os.path.abspath(tab.file_path):
                tab._reopen(out_path)
            else:
                self.ctx.open_file(out_path)
            self.ctx.status_bar.showMessage(f"Digitally signed and saved to {os.path.basename(out_path)}")
        except Exception as exc:
            QMessageBox.critical(self.ctx.window, "Signing Failed", str(exc))

    def show_history(self):
        tab = self._tab()
        if not tab:
            return
        key = os.path.abspath(tab.file_path)
        HistoryAndSignaturesDialog(
            self.ctx, tab, self._session_logs.get(key, []), self.ctx.window
        ).exec()


def register(ctx):
    return SignaturesPlugin(ctx)
