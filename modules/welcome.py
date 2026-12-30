import os
from PySide6.QtCore import Qt
from PySide6.QtGui import QPixmap
from PySide6.QtWidgets import (
    QVBoxLayout, QHBoxLayout, QGridLayout, QFrame, QLabel, QPushButton
)


class WelcomePlugin:
    def __init__(self, ctx):
        self.ctx = ctx
        screen = ctx.welcome_slot
        screen.setStyleSheet("""
            QWidget {
                background-color: #20242b;
                color: #e6edf3;
            }
            QLabel#titleLabel {
                font-size: 28px;
                font-weight: bold;
                color: #ffffff;
            }
            QLabel#subtitleLabel {
                font-size: 13px;
                color: #9da7b3;
            }
            QFrame#card {
                background-color: #181c22;
                border: 1px solid #2d333b;
                border-radius: 8px;
            }
            QLabel#cardHeader {
                font-size: 12px;
                font-weight: bold;
                color: #e67e22;
                background: transparent;
            }
            QLabel#actionText {
                font-size: 12px;
                color: #c9d1d9;
                background: transparent;
            }
            QLabel#keyBadge {
                font-size: 11px;
                font-weight: 600;
                color: #f0f6fc;
                background-color: #282e37;
                border: 1px solid #3d444d;
                border-radius: 4px;
                padding: 2px 7px;
            }
            QPushButton#recentItem {
                background: transparent;
                color: #e6edf3;
                border: none;
                border-radius: 5px;
                padding: 6px 8px;
                text-align: left;
                font-size: 12px;
            }
            QPushButton#recentItem:hover {
                background-color: #282e37;
                color: #ffb36b;
            }
            QPushButton#linkButton {
                background: transparent;
                color: #9da7b3;
                border: none;
                padding: 2px 6px;
                font-size: 11px;
            }
            QPushButton#linkButton:hover {
                color: #ffb36b;
                text-decoration: underline;
            }
        """)

        outer = QVBoxLayout(screen)
        outer.setAlignment(Qt.AlignCenter)
        outer.setSpacing(10)

        icon_file = ctx.resource_path("assets/icon.png")
        if os.path.exists(icon_file):
            logo_lbl = QLabel()
            pix = QPixmap(icon_file).scaled(88, 88, Qt.KeepAspectRatio, Qt.SmoothTransformation)
            logo_lbl.setPixmap(pix)
            logo_lbl.setAlignment(Qt.AlignCenter)
            outer.addWidget(logo_lbl)

        title_lbl = QLabel("PageSmith")
        title_lbl.setObjectName("titleLabel")
        title_lbl.setAlignment(Qt.AlignCenter)
        outer.addWidget(title_lbl)

        sub_lbl = QLabel(f"64-Bit PDF Studio for Heavy Drawings by Abdul Samad  •  {ctx.app_version}")
        sub_lbl.setObjectName("subtitleLabel")
        sub_lbl.setAlignment(Qt.AlignCenter)
        outer.addWidget(sub_lbl)

        outer.addSpacing(10)

        self.btn_row = QHBoxLayout()
        self.btn_row.setAlignment(Qt.AlignCenter)
        self.btn_row.setSpacing(12)
        outer.addLayout(self.btn_row)

        outer.addSpacing(14)

        # Two-column clean cards: Recent Files (left, auto-hides if empty) + Shortcuts (right)
        self.cards_row = QHBoxLayout()
        self.cards_row.setAlignment(Qt.AlignCenter)
        self.cards_row.setSpacing(16)

        self.recent_card = self._build_recent_card()
        self.cards_row.addWidget(self.recent_card, alignment=Qt.AlignTop)
        self.cards_row.addWidget(self._build_shortcuts_card(), alignment=Qt.AlignTop)
        outer.addLayout(self.cards_row)

        outer.addSpacing(10)

        self.footer_row = QHBoxLayout()
        self.footer_row.setAlignment(Qt.AlignCenter)
        self.footer_row.setSpacing(8)
        credit = QLabel("Created by Abdul Samad")
        credit.setStyleSheet("color: #6e7681; font-size: 11px;")
        self.footer_row.addWidget(credit)
        sep = QLabel("•")
        sep.setStyleSheet("color: #484f58; font-size: 11px;")
        self.footer_row.addWidget(sep)
        outer.addLayout(self.footer_row)

        ctx.window._welcome_button_handler = self.add_button
        ctx.window._welcome_footer_handler = self.add_footer_button
        ctx.window.recent_changed.connect(self._refresh_recent)

        self.add_button("Open PDF…", ctx.window.open_pdf_dialog, primary=True)
        self._refresh_recent()

    def _build_recent_card(self) -> QFrame:
        card = QFrame()
        card.setObjectName("card")
        card.setFixedWidth(360)

        layout = QVBoxLayout(card)
        layout.setContentsMargins(18, 14, 18, 14)
        layout.setSpacing(6)

        top = QHBoxLayout()
        header = QLabel("Recent Files")
        header.setObjectName("cardHeader")
        top.addWidget(header)
        top.addStretch(1)
        btn_clear = QPushButton("Clear")
        btn_clear.setObjectName("linkButton")
        btn_clear.setCursor(Qt.PointingHandCursor)
        btn_clear.clicked.connect(self.ctx.clear_recent_files)
        top.addWidget(btn_clear)
        layout.addLayout(top)

        self.recent_list_layout = QVBoxLayout()
        self.recent_list_layout.setSpacing(2)
        layout.addLayout(self.recent_list_layout)
        return card

    def _refresh_recent(self):
        while self.recent_list_layout.count():
            item = self.recent_list_layout.takeAt(0)
            w = item.widget()
            if w is not None:
                w.deleteLater()

        files = self.ctx.recent_files()
        self.recent_card.setVisible(bool(files))
        for path in files:
            name = os.path.basename(path)
            parent = os.path.basename(os.path.dirname(path))
            label = f"{name}    —  {parent}" if parent else name
            btn = QPushButton(label)
            btn.setObjectName("recentItem")
            btn.setCursor(Qt.PointingHandCursor)
            btn.setToolTip(path)
            btn.clicked.connect(lambda _=False, p=path: self.ctx.open_file(p))
            self.recent_list_layout.addWidget(btn)

    def _build_shortcuts_card(self) -> QFrame:
        card = QFrame()
        card.setObjectName("card")
        card.setFixedWidth(390)

        layout = QVBoxLayout(card)
        layout.setContentsMargins(18, 14, 18, 14)
        layout.setSpacing(8)

        header = QLabel("Shortcuts")
        header.setObjectName("cardHeader")
        layout.addWidget(header)

        grid = QGridLayout()
        grid.setHorizontalSpacing(18)
        grid.setVerticalSpacing(6)

        shortcuts = [
            ("Open / Drop PDF", "Ctrl + O"),
            ("Zoom smoothly", "Ctrl + Wheel"),
            ("Pan canvas", "Drag / Middle-drag"),
            ("Find text", "Ctrl + F"),
            ("Toggle sidebar", "Ctrl + B"),
            ("Save / Print", "Ctrl + S  /  Ctrl + P"),
            ("Undo markup", "Ctrl + Z"),
            ("Organize pages", "Ctrl + Shift + O"),
            ("Back to Hand tool", "Esc"),
        ]

        for row, (action, keys) in enumerate(shortcuts):
            lbl_act = QLabel(action)
            lbl_act.setObjectName("actionText")
            lbl_key = QLabel(keys)
            lbl_key.setObjectName("keyBadge")
            lbl_key.setAlignment(Qt.AlignRight | Qt.AlignVCenter)
            grid.addWidget(lbl_act, row, 0, Qt.AlignLeft)
            grid.addWidget(lbl_key, row, 1, Qt.AlignRight)

        layout.addLayout(grid)
        return card

    def add_button(self, label: str, callback, primary: bool = False) -> QPushButton:
        btn = QPushButton(f"  {label}  ")
        btn.setCursor(Qt.PointingHandCursor)
        if primary:
            btn.setStyleSheet("""
                QPushButton {
                    background-color: #e67e22;
                    color: #ffffff;
                    font-size: 13px;
                    font-weight: bold;
                    padding: 10px 24px;
                    border-radius: 6px;
                    border: none;
                }
                QPushButton:hover { background-color: #f39c12; }
                QPushButton:pressed { background-color: #d35400; }
            """)
        else:
            btn.setStyleSheet("""
                QPushButton {
                    background-color: #282e37;
                    color: #e6edf3;
                    font-size: 13px;
                    font-weight: 600;
                    padding: 10px 22px;
                    border-radius: 6px;
                    border: 1px solid #3d444d;
                }
                QPushButton:hover { background-color: #343b46; border-color: #8b949e; }
                QPushButton:pressed { background-color: #1f242b; }
            """)
        btn.clicked.connect(callback)
        self.btn_row.addWidget(btn)
        return btn

    def add_footer_button(self, label: str, callback) -> QPushButton:
        btn = QPushButton(label)
        btn.setObjectName("linkButton")
        btn.setCursor(Qt.PointingHandCursor)
        btn.clicked.connect(callback)
        self.footer_row.addWidget(btn)
        return btn


def register(ctx):
    return WelcomePlugin(ctx)
