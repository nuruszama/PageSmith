import os
from PySide6.QtCore import Qt
from PySide6.QtGui import QPixmap
from PySide6.QtWidgets import (
    QVBoxLayout, QHBoxLayout, QGridLayout, QFrame, QLabel, QPushButton
)


class WelcomePlugin:
    def __init__(self, ctx):
        self.ctx = ctx
        self._screen = ctx.welcome_slot
        self._secondary_buttons: list[QPushButton] = []
        self._apply_welcome_theme(getattr(ctx.window, "theme", "dark"))

        outer = QVBoxLayout(self._screen)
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

        sub_lbl = QLabel(f"64-Bit PDF Studio for Heavy Drawings  •  {ctx.app_version}")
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
        credit = QLabel("by Abdul Samad")
        credit.setObjectName("mutedLabel")
        credit.setStyleSheet("font-size: 11px;")
        self.footer_row.addWidget(credit)
        sep = QLabel("•")
        sep.setObjectName("mutedLabel")
        sep.setStyleSheet("font-size: 11px;")
        self.footer_row.addWidget(sep)
        outer.addLayout(self.footer_row)

        ctx.window._welcome_button_handler = self.add_button
        ctx.window._welcome_footer_handler = self.add_footer_button
        ctx.window.recent_changed.connect(self._refresh_recent)
        ctx.window.theme_changed.connect(self._apply_welcome_theme)

        self.add_button("Open PDF…", ctx.window.open_pdf_dialog, primary=True)
        self._refresh_recent()

    def _apply_welcome_theme(self, theme: str):
        is_light = (theme == "light")
        bg = "#f3f5f8" if is_light else "#20242b"
        text = "#1f2328" if is_light else "#e6edf3"
        title = "#1f2328" if is_light else "#ffffff"
        sub = "#57606a" if is_light else "#9da7b3"
        card = "#ffffff" if is_light else "#181c22"
        border = "#d0d7de" if is_light else "#2d333b"
        border_hi = "#afb8c1" if is_light else "#3d444d"
        badge_bg = "#eaeef2" if is_light else "#282e37"
        accent = "#d97316" if is_light else "#e67e22"
        accent_hi = "#b85500" if is_light else "#ffb36b"
        action_txt = "#24292f" if is_light else "#c9d1d9"
        self._screen.setStyleSheet(f"""
            QWidget {{ background-color: {bg}; color: {text}; }}
            QLabel#titleLabel {{ font-size: 28px; font-weight: bold; color: {title}; background: transparent; }}
            QLabel#subtitleLabel {{ font-size: 13px; color: {sub}; background: transparent; }}
            QFrame#card {{ background-color: {card}; border: 1px solid {border}; border-radius: 8px; }}
            QLabel#cardHeader {{ font-size: 12px; font-weight: bold; color: {accent}; background: transparent; }}
            QLabel#actionText {{ font-size: 12px; color: {action_txt}; background: transparent; }}
            QLabel#keyBadge {{
                font-size: 11px; font-weight: 600; color: {text};
                background-color: {badge_bg}; border: 1px solid {border_hi};
                border-radius: 4px; padding: 2px 7px;
            }}
            QPushButton#recentItem {{
                background: transparent; color: {text}; border: none;
                border-radius: 5px; padding: 6px 8px; text-align: left; font-size: 12px;
            }}
            QPushButton#recentItem:hover {{ background-color: {badge_bg}; color: {accent_hi}; }}
            QPushButton#linkButton {{
                background: transparent; color: {sub}; border: none; padding: 2px 6px; font-size: 11px;
            }}
            QPushButton#linkButton:hover {{ color: {accent_hi}; text-decoration: underline; }}
        """)
        for b in self._secondary_buttons:
            b.setStyleSheet(f"""
                QPushButton {{
                    background-color: {badge_bg}; color: {text}; font-size: 13px; font-weight: 600;
                    padding: 10px 22px; border-radius: 6px; border: 1px solid {border_hi};
                }}
                QPushButton:hover {{ background-color: {border}; }}
            """)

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
            self._secondary_buttons.append(btn)
            self._apply_welcome_theme(getattr(self.ctx.window, "theme", "dark"))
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
