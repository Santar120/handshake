"""Main window: sidebar (peers + identity) and chat/identity views."""

from __future__ import annotations

import json
import time
from pathlib import Path

from PySide6.QtCore import QStandardPaths, QSize, Qt, QTimer
from PySide6.QtGui import (
    QBrush,
    QColor,
    QIcon,
    QImage,
    QPainter,
    QPainterPath,
    QPen,
    QPixmap,
)
from PySide6.QtWidgets import (
    QApplication,
    QBoxLayout,
    QDialog,
    QFrame,
    QFileDialog,
    QHBoxLayout,
    QInputDialog,
    QLabel,
    QLineEdit,
    QListWidget,
    QListWidgetItem,
    QMainWindow,
    QMenu,
    QMessageBox,
    QPushButton,
    QScrollArea,
    QStackedWidget,
    QStatusBar,
    QVBoxLayout,
    QWidget,
)

from ..core.appcore import AppCore
from ..core.video import VIDEO_HEIGHT, VIDEO_WIDTH
from ..core.vault import Peer
from ..protocol.messages import TYPE_TEXT, Envelope
from ..protocol.states import ConnState
from .add_peer_dialog import AddPeerDialog
from .chat_settings_dialog import ChatSettingsDialog
from .partition_dialog import PartitionDialog
from .screen_share_config_dialog import ScreenShareConfigDialog
from .transfer_manager_dialog import TransferManagerDialog
from .identity_card_widget import IdentityCardWidget
from .rotate_dialog import RotateKeysDialog, RotateResultDialog
from .screen_lock import ScreenLockWatcher
from .settings_dialog import SettingsDialog
from .theme import DARK_QSS


class _VideoPane(QWidget):
    """One video preview pane: a scaled video frame plus a caption, or a
    placeholder (waiting / paused). The call panel's poll timer feeds it
    frames from the call's VideoSink; seq/frozen tracking skips re-painting
    when nothing new arrived."""

    PLACEHOLDER = "waiting for video…"

    def __init__(self, caption: str, size: QSize, parent=None) -> None:
        super().__init__(parent)
        self._caption = caption
        self._size = size
        self._last_seq = -2  # sentinel: the sink's seq starts at -1
        self._frozen = True
        self._dirty = True
        lay = QVBoxLayout(self)
        lay.setContentsMargins(0, 0, 0, 0)
        lay.setSpacing(2)
        self._frame = QLabel()
        self._frame.setObjectName("video_pane")
        self._frame.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self._frame.setFixedSize(size)
        self._cap = QLabel(caption)
        self._cap.setObjectName("video_caption")
        self._cap.setAlignment(Qt.AlignmentFlag.AlignHCenter)
        lay.addWidget(self._frame)
        lay.addWidget(self._cap)
        self._show_placeholder()

    def refresh(self, sink) -> None:
        """Poll the call's VideoSink (``latest()``/``seq()``/``frozen``) and
        repaint only when the stream or its frozen state changed."""
        if sink is None:
            if self._dirty:
                self._show_placeholder()
            return
        seq, frozen = sink.seq(), sink.frozen
        if seq == self._last_seq and frozen == self._frozen and not self._dirty:
            return
        self._dirty = False
        self._frozen = frozen
        frame = sink.latest()
        if frame is not None and len(frame) == VIDEO_WIDTH * VIDEO_HEIGHT * 3:
            img = QImage(frame, VIDEO_WIDTH, VIDEO_HEIGHT,
                         QImage.Format.Format_RGB888)
            self._frame.setPixmap(QPixmap.fromImage(
                img.scaled(
                    self._size,
                    Qt.AspectRatioMode.KeepAspectRatio,
                    Qt.TransformationMode.SmoothTransformation,
                )
            ))
        else:
            self._show_placeholder()
        self._last_seq = seq
        self._cap.setText(
            f"video paused — {self._caption}" if frozen else self._caption
        )

    def _show_placeholder(self) -> None:
        self._dirty = False
        self._frame.clear()
        self._frame.setText(self.PLACEHOLDER)

    def reset(self) -> None:
        """Blank the pane and forget the stream (call ended / peer changed)."""
        self._last_seq = -2
        self._frozen = True
        self._dirty = True
        self._show_placeholder()
        self._cap.setText(self._caption)


def _navigation_icon(kind: str) -> QIcon:
    pixmap = QPixmap(24, 24)
    pixmap.fill(Qt.GlobalColor.transparent)
    painter = QPainter(pixmap)
    painter.setRenderHint(QPainter.RenderHint.Antialiasing)
    painter.setPen(
        QPen(
            QColor("#e6e6e6"),
            2,
            Qt.PenStyle.SolidLine,
            Qt.PenCapStyle.RoundCap,
        )
    )
    if kind == "menu":
        for y in (6, 12, 18):
            painter.drawLine(4, y, 20, y)
    else:
        painter.drawEllipse(9, 3, 6, 6)
        shoulders = QPainterPath()
        shoulders.moveTo(4, 21)
        shoulders.cubicTo(4, 16, 7, 13, 12, 13)
        shoulders.cubicTo(17, 13, 20, 16, 20, 21)
        painter.drawPath(shoulders)
    painter.end()
    return QIcon(pixmap)


class ChatView(QWidget):
    """Per-peer conversation view."""

    def __init__(self, core: AppCore, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self._core = core
        self._peer_fp: str | None = None
        self._peer_alias = ""
        self._last_day: str | None = None
        # Current call state for this peer (None / calling / offered /
        # in_call), driven by AppCore's call_state_changed signal, plus
        # whether the call carries video (call_video_changed).
        self._call_state: str | None = None
        self._video_on = False

        root = QVBoxLayout(self)
        root.setContentsMargins(0, 0, 0, 0)
        root.setSpacing(0)

        # -- header ---------------------------------------------------------
        header = QFrame()
        header.setObjectName("card")
        hlayout = QHBoxLayout(header)
        hlayout.setContentsMargins(12, 8, 12, 8)
        self._title = QLabel("Chat")
        self._title.setObjectName("h2")
        self._status_pill = QLabel("disconnected")
        self._status_pill.setObjectName("pill")
        self._connect_btn = QPushButton("Connect")
        self._connect_btn.setObjectName("primary")
        self._connect_btn.clicked.connect(self._on_connect)
        self._disconnect_btn = QPushButton("Disconnect")
        self._disconnect_btn.setObjectName("danger")
        self._disconnect_btn.clicked.connect(self._on_disconnect)
        self._voice_call_btn = QPushButton("Voice call")
        self._voice_call_btn.setObjectName("primary")
        self._voice_call_btn.clicked.connect(self._on_voice_call)
        self._voice_call_btn.hide()
        self._video_call_btn = QPushButton("Video call")
        self._video_call_btn.clicked.connect(self._on_video_call)
        self._video_call_btn.hide()
        self._screen_share_btn = QPushButton("Screen share")
        self._screen_share_btn.setEnabled(False)
        self._screen_share_btn.setToolTip(
            "Screen sharing is not available yet."
        )
        self._screen_share_btn.hide()
        self._screen_share_btn.clicked.connect(self._send_screen_share_config)
        hlayout.addWidget(self._title)
        hlayout.addStretch(1)
        hlayout.addWidget(self._status_pill)
        hlayout.addWidget(self._connect_btn)
        hlayout.addWidget(self._disconnect_btn)
        hlayout.addWidget(self._voice_call_btn)
        hlayout.addWidget(self._video_call_btn)
        hlayout.addWidget(self._screen_share_btn)
        root.addWidget(header)

        # -- call panel (voice and/or video; shown while a call is active) --
        self._call_panel = QFrame()
        self._call_panel.setObjectName("card")
        call_layout = QVBoxLayout(self._call_panel)
        call_layout.setContentsMargins(12, 8, 12, 8)
        call_layout.setSpacing(6)

        # Video preview panes (above the controls row). Shown only when the
        # call carries video; the local pane is the caller's self-view.
        pane_size = QSize(160, 90)
        self._remote_video_pane = _VideoPane("peer", pane_size)
        self._local_video_pane = _VideoPane("you", pane_size)
        self._remote_video_pane.hide()
        self._local_video_pane.hide()
        pane_row = QHBoxLayout()
        pane_row.setContentsMargins(0, 0, 0, 0)
        pane_row.addWidget(self._remote_video_pane)
        pane_row.addWidget(self._local_video_pane)
        pane_row.addStretch(1)
        call_layout.addLayout(pane_row)

        # Controls row: status + answer/reject/mute/hang-up.
        controls_row = QHBoxLayout()
        self._call_status = QLabel("Calling…")
        self._call_status.setObjectName("call_status")
        self._call_answer_btn = QPushButton("Answer")
        self._call_answer_btn.setObjectName("primary")
        self._call_answer_btn.clicked.connect(self._on_call_answer)
        self._call_reject_btn = QPushButton("Reject")
        self._call_reject_btn.setObjectName("danger")
        self._call_reject_btn.clicked.connect(self._on_call_reject)
        self._call_mute_btn = QPushButton("Mute")
        self._call_mute_btn.setCheckable(True)
        self._call_mute_btn.toggled.connect(self._on_call_mute)
        self._call_hangup_btn = QPushButton("Hang up")
        self._call_hangup_btn.setObjectName("danger")
        self._call_hangup_btn.clicked.connect(self._on_call_hangup)
        controls_row.addWidget(self._call_status)
        controls_row.addStretch(1)
        controls_row.addWidget(self._call_answer_btn)
        controls_row.addWidget(self._call_reject_btn)
        controls_row.addWidget(self._call_mute_btn)
        controls_row.addWidget(self._call_hangup_btn)
        call_layout.addLayout(controls_row)
        self._call_panel.hide()
        root.addWidget(self._call_panel)

        # Polls the call's video sinks so the panes track new frames (the
        # sink seq skips repaints when nothing new arrived).
        self._video_poll_timer = QTimer(self)
        self._video_poll_timer.setInterval(100)
        self._video_poll_timer.timeout.connect(self._poll_video_panes)

        # -- messages -------------------------------------------------------
        self._scroll = QScrollArea()
        self._scroll.setWidgetResizable(True)
        self._msg_container = QWidget()
        self._msg_layout = QVBoxLayout(self._msg_container)
        self._msg_layout.setContentsMargins(12, 12, 12, 12)
        self._msg_layout.setSpacing(6)
        self._msg_layout.addStretch(1)
        self._scroll.setWidget(self._msg_container)
        root.addWidget(self._scroll, 1)

        # -- input ----------------------------------------------------------
        input_row = QHBoxLayout()
        self._input = QLineEdit()
        self._input.setPlaceholderText("Type a message… (Enter to send)")
        self._input.returnPressed.connect(self._send)
        send_btn = QPushButton("Send")
        send_btn.setObjectName("primary")
        send_btn.clicked.connect(self._send)
        file_btn = QPushButton("Send file…")
        file_btn.clicked.connect(self._select_file)
        input_row.addWidget(self._input, 1)
        input_row.addWidget(file_btn)
        input_row.addWidget(send_btn)
        root.addLayout(input_row)

    # -- API ----------------------------------------------------------------

    def set_peer(self, peer: Peer) -> None:
        self._peer_fp = peer.fingerprint_display
        self._peer_alias = peer.alias
        self._title.setText(peer.alias)
        self._last_day = None
        # Re-sync the call panel with any call already active for this peer
        # (e.g. switching back to the chat while a call is in progress).
        self._call_state = self._core.call_state(peer.fingerprint_display)
        self._video_on = self._core.call_video_on(peer.fingerprint_display)
        self._remote_video_pane.reset()
        self._local_video_pane.reset()
        self._call_mute_btn.blockSignals(True)
        self._call_mute_btn.setChecked(
            self._call_state is not None
            and self._core.call_muted(peer.fingerprint_display)
        )
        self._call_mute_btn.blockSignals(False)
        # clear messages (keep the trailing stretch at index 0)
        while self._msg_layout.count() > 1:
            item = self._msg_layout.takeAt(0)
            w = item.widget()
            if w:
                w.deleteLater()
        self._load_history()
        self._refresh_status()

    def _load_history(self) -> None:
        if self._peer_fp is None:
            return
        for env_dict in self._core.load_history(self._peer_fp):
            try:
                env = Envelope(
                    type=env_dict["type"],
                    sender=env_dict["sender"],
                    group=env_dict.get("group"),
                    seq=int(env_dict["seq"]),
                    ts=float(env_dict["ts"]),
                    payload=env_dict.get("payload", {}),
                )
            except (KeyError, ValueError, TypeError):
                continue
            if env.type == TYPE_TEXT:
                self._add_bubble(env)

    def on_message(self, fp: str, env: Envelope) -> None:
        if fp != self._peer_fp or env.type != TYPE_TEXT:
            return
        self._add_bubble(env)

    def on_state(self, fp: str, state: str) -> None:
        if fp == self._peer_fp:
            self._refresh_status()

    def on_lost(self, fp: str, reason: str) -> None:
        if fp == self._peer_fp:
            self._refresh_status()

    def _refresh_status(self) -> None:
        if self._peer_fp is None:
            self._voice_call_btn.hide()
            self._video_call_btn.hide()
            self._screen_share_btn.hide()
            self._call_panel.hide()
            return
        connected = self._core.is_connected(self._peer_fp)
        self._video_call_btn.setVisible(connected)
        self._screen_share_btn.setVisible(connected)
        if connected:
            self._status_pill.setText("connected")
            self._status_pill.setObjectName("pill_ok")
            self._connect_btn.hide()
            self._disconnect_btn.show()
        else:
            self._status_pill.setText("disconnected")
            self._status_pill.setObjectName("pill_bad")
            self._connect_btn.show()
            self._disconnect_btn.hide()
        # The voice button is hidden while a call is active (the call panel
        # takes over) and only enabled when the audio backend is present.
        self._voice_call_btn.setVisible(connected and self._call_state is None)
        voice_available = self._core.voice_available()
        self._voice_call_btn.setEnabled(voice_available)
        self._voice_call_btn.setToolTip(
            "Start a voice call"
            if voice_available
            else "Voice calls need PyAudio (pip install .[calls])."
        )
        # The video button mirrors the voice one; it offers every media
        # this machine can do (a video call is a voice+video call when the
        # audio backend is also present).
        self._video_call_btn.setVisible(connected and self._call_state is None)
        video_available = self._core.video_available()
        self._video_call_btn.setEnabled(video_available)
        self._video_call_btn.setToolTip(
            "Start a video call"
            if video_available
            else "Video calls need OpenCV (pip install .[video])."
        )
        self._update_call_panel(connected)
        # Force style refresh.
        self._status_pill.style().unpolish(self._status_pill)
        self._status_pill.style().polish(self._status_pill)

    # -- voice call UI ------------------------------------------------------
    def on_call_state(self, fp: str, state: str) -> None:
        if fp != self._peer_fp:
            return
        self._call_state = None if state == "ended" else state
        if state == "ended":
            self._call_mute_btn.blockSignals(True)
            self._call_mute_btn.setChecked(False)
            self._call_mute_btn.blockSignals(False)
        self._refresh_status()

    def on_call_video(self, fp: str, on: bool) -> None:
        """Video leg of the call with ``fp`` turned on/off (started, trimmed
        to voice, or ended) — driven by AppCore's call_video_changed."""
        if fp != self._peer_fp:
            return
        self._video_on = on
        self._refresh_status()

    def _on_video_call(self) -> None:
        if self._peer_fp is None or self._call_state is not None:
            return
        self._core.send_call_offer(self._peer_fp)

    def _poll_video_panes(self) -> None:
        """Timer tick: refresh each visible pane from its call sink."""
        if self._remote_video_pane.isVisible():
            self._remote_video_pane.refresh(
                self._core.call_video_sink(self._peer_fp)
            )
        if self._local_video_pane.isVisible():
            self._local_video_pane.refresh(
                self._core.call_local_video_sink(self._peer_fp)
            )

    def _update_call_panel(self, connected: bool) -> None:
        state = self._call_state
        if not connected or state is None:
            self._call_panel.hide()
            self._remote_video_pane.hide()
            self._local_video_pane.hide()
            self._remote_video_pane.reset()
            self._local_video_pane.reset()
            self._video_poll_timer.stop()
            return
        self._call_panel.show()
        # Panes: our self-view appears as soon as our camera is running
        # (calling, or offered — the callee's camera starts before the user
        # answers); the remote pane only once the call is live. If the call
        # was trimmed to voice, both hide.
        video_panes = bool(
            self._video_on and state in ("calling", "offered", "in_call")
        )
        show_remote = bool(self._video_on and state == "in_call")
        self._remote_video_pane.setVisible(show_remote)
        self._local_video_pane.setVisible(video_panes)
        if video_panes:
            if not self._video_poll_timer.isActive():
                self._video_poll_timer.start()
            self._remote_video_pane.refresh(
                self._core.call_video_sink(self._peer_fp)
            )
            self._local_video_pane.refresh(
                self._core.call_local_video_sink(self._peer_fp)
            )
        else:
            self._video_poll_timer.stop()
            self._remote_video_pane.reset()
            self._local_video_pane.reset()
        if state == "calling":
            self._call_status.setText("Calling…")
            self._call_answer_btn.hide()
            self._call_reject_btn.hide()
            self._call_mute_btn.hide()
            self._call_hangup_btn.setText("Cancel")
            self._call_hangup_btn.show()
        elif state == "offered":
            self._call_status.setText(
                f"Incoming call from {self._peer_alias or 'a peer'}"
            )
            self._call_answer_btn.show()
            self._call_reject_btn.show()
            self._call_mute_btn.hide()
            self._call_hangup_btn.hide()
        else:  # in_call
            self._call_status.setText("In call")
            self._call_answer_btn.hide()
            self._call_reject_btn.hide()
            self._call_mute_btn.show()
            self._call_hangup_btn.setText("Hang up")
            self._call_hangup_btn.show()
            self._call_mute_btn.blockSignals(True)
            self._call_mute_btn.setChecked(self._core.call_muted(self._peer_fp))
            self._call_mute_btn.blockSignals(False)
            self._sync_mute_label()

    def _sync_mute_label(self) -> None:
        self._call_mute_btn.setText(
            "Unmute" if self._call_mute_btn.isChecked() else "Mute"
        )

    def _on_voice_call(self) -> None:
        if self._peer_fp is None or self._call_state is not None:
            return
        self._core.send_call_offer(self._peer_fp)

    def _on_call_answer(self) -> None:
        if self._peer_fp is None:
            return
        self._core.send_call_answer(self._peer_fp)

    def _on_call_reject(self) -> None:
        if self._peer_fp is None:
            return
        self._core.send_call_reject(self._peer_fp)

    def _on_call_hangup(self) -> None:
        if self._peer_fp is None:
            return
        self._core.send_call_hangup(self._peer_fp)

    def _on_call_mute(self, checked: bool) -> None:
        if self._peer_fp is None:
            return
        if self._core.set_call_mute(self._peer_fp, checked):
            self._sync_mute_label()

    def _add_bubble(self, env: Envelope) -> None:
        mine = self._core.identity is not None and env.sender == self._core.identity.fingerprint_display
        # Who sent it: "You" for our own messages, the peer's alias otherwise.
        sender_name = "You" if mine else (self._peer_alias or "Peer")

        # Date divider between messages on different days.
        day = time.strftime("%Y-%m-%d", time.localtime(env.ts))
        if day != self._last_day:
            self._add_date_divider(env.ts)
            self._last_day = day

        bubble = QFrame()
        bubble.setObjectName("bubble_mine" if mine else "bubble_theirs")
        bubble.setMaximumWidth(480)
        bl = QVBoxLayout(bubble)
        bl.setContentsMargins(12, 8, 12, 8)
        bl.setSpacing(0)

        text = QLabel(env.payload.get("text", ""))
        text.setWordWrap(True)
        text.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
        bl.addWidget(text)

        # Right-click menu: copy, copy time, details.
        bubble.setContextMenuPolicy(Qt.ContextMenuPolicy.CustomContextMenu)
        bubble.customContextMenuRequested.connect(
            lambda pos, e=env, m=mine, n=sender_name: self._bubble_menu(pos, e, m, n)
        )

        # Wrap the bubble in a row so it aligns to the right (mine) or left
        # (theirs) like a normal chat. A plain alignment flag on the bubble
        # is ignored because the header's stretch makes the bubble expand to
        # its max width; the row's stretch is what actually pushes it aside.
        row = QWidget()
        rl = QHBoxLayout(row)
        rl.setContentsMargins(0, 0, 0, 0)
        if mine:
            rl.addStretch(1)
            rl.addWidget(bubble)
        else:
            rl.addWidget(bubble)
            rl.addStretch(1)

        # insert before the trailing stretch
        self._msg_layout.insertWidget(self._msg_layout.count() - 1, row)
        self._scroll.verticalScrollBar().setValue(
            self._scroll.verticalScrollBar().maximum()
        )

    def _add_date_divider(self, ts: float) -> None:
        """Insert a centered date line (e.g. 'Today', 'Yesterday', 'Nov 20')."""
        day = time.strftime("%Y-%m-%d", time.localtime(ts))
        today = time.strftime("%Y-%m-%d", time.localtime())
        yesterday = time.strftime("%Y-%m-%d", time.localtime(time.time() - 86400))
        if day == today:
            label = "Today"
        elif day == yesterday:
            label = "Yesterday"
        else:
            label = time.strftime("%b %d, %Y", time.localtime(ts))

        divider = QWidget()
        dl = QHBoxLayout(divider)
        dl.setContentsMargins(0, 4, 0, 4)
        dl.setSpacing(8)
        line_l = QFrame()
        line_l.setObjectName("divider_line")
        line_r = QFrame()
        line_r.setObjectName("divider_line")
        date_label = QLabel(label)
        date_label.setObjectName("date_divider")
        dl.addWidget(line_l, 1)
        dl.addWidget(date_label)
        dl.addWidget(line_r, 1)

        self._msg_layout.insertWidget(self._msg_layout.count() - 1, divider)

    def _bubble_menu(self, pos, env: Envelope, mine: bool, sender_name: str) -> None:
        """Right-click context menu on a message bubble."""
        text = env.payload.get("text", "")
        full_time = time.strftime("%a, %b %d %Y %H:%M:%S", time.localtime(env.ts))

        menu = QMenu(self)
        copy_act = menu.addAction("Copy message")
        copy_act.triggered.connect(
            lambda: QApplication.clipboard().setText(text)
        )
        copy_time_act = menu.addAction("Copy time")
        copy_time_act.triggered.connect(
            lambda: QApplication.clipboard().setText(full_time)
        )
        menu.addSeparator()
        details_act = menu.addAction("Details…")
        details_act.triggered.connect(
            lambda: self._show_details(env, mine, sender_name)
        )
        menu.exec(self.mapToGlobal(pos))

    def _show_details(self, env: Envelope, mine: bool, sender_name: str) -> None:
        """Message properties dialog (sender, time, sequence, type)."""
        full_time = time.strftime("%a, %b %d %Y %H:%M:%S", time.localtime(env.ts))
        lines = [
            f"From: {sender_name}",
            f"Time: {full_time}",
            f"Type: {env.type}",
            f"Sequence: {env.seq}",
            f"Message ID: {env.id}",
            f"Sender fingerprint: {env.sender}",
        ]
        QMessageBox.information(self, "Message details", "\n".join(lines))

    def _send(self) -> None:
        text = self._input.text().strip()
        if not text or self._peer_fp is None:
            return
        env = self._core.send_text(self._peer_fp, text)
        self._input.clear()
        if env is not None:
            # The sender never receives its own message back, so echo it
            # locally (it is styled as "mine" by _add_bubble).
            self._add_bubble(env)

    def _send_screen_share_config(self) -> None:
        """Show screen share configuration dialog."""
        if self._peer_fp is None:
            return
        # Create and show the screen share config dialog
        dialog = ScreenShareConfigDialog(self)
        if dialog.exec() == QDialog.Accepted:
            config = dialog.get_config()
            env = self._core.send_screen_share_config(
                self._peer_fp,
                config["enabled"],
                config["frame_rate"],
                config["bitrate_tier"],
            )
            if env is not None:
                self._add_bubble(env)

    def _select_file(self) -> None:
        if self._peer_fp is None:
            return
        path, _ = QFileDialog.getOpenFileName(self, "Send a file")
        if not path:
            return
        try:
            self._core.send_file(self._peer_fp, path)
        except Exception as exc:
            QMessageBox.warning(self, "Send file", str(exc))

    def _on_connect(self) -> None:
        if self._peer_fp is not None:
            self._core.connect(self._peer_fp)

    def _on_disconnect(self) -> None:
        if self._peer_fp is not None:
            self._core.disconnect(self._peer_fp)


class MainWindow(QMainWindow):
    def __init__(self, core: AppCore) -> None:
        super().__init__()
        self._core = core
        self.setWindowTitle("Handshake")
        self.resize(1000, 680)
        self.setStyleSheet(DARK_QSS)

        central = QWidget()
        self.setCentralWidget(central)
        root = QHBoxLayout(central)
        root.setContentsMargins(8, 8, 8, 8)
        root.setSpacing(8)

        # -- sidebar --------------------------------------------------------
        self._sidebar = QFrame()
        self._sidebar.setObjectName("card")
        self._sidebar.setFixedWidth(280)
        self._sidebar_collapsed = False
        sl = QVBoxLayout(self._sidebar)
        sl.setContentsMargins(10, 10, 10, 10)
        sl.setSpacing(8)

        nav_row = QWidget()
        self._sidebar_nav_layout = QHBoxLayout(nav_row)
        self._sidebar_nav_layout.setContentsMargins(0, 0, 0, 0)
        self._sidebar_nav_layout.setSpacing(6)
        self._sidebar_toggle = QPushButton()
        self._sidebar_toggle.setObjectName("navToggle")
        self._sidebar_toggle.setIcon(_navigation_icon("menu"))
        self._sidebar_toggle.setFixedSize(30, 30)
        self._sidebar_toggle.setIconSize(QSize(18, 18))
        self._sidebar_toggle.setToolTip("Minimize sidebar")
        self._sidebar_toggle.setAccessibleName("Minimize sidebar")
        self._sidebar_toggle.clicked.connect(self._toggle_sidebar)
        self._sidebar_nav_layout.addWidget(self._sidebar_toggle)
        self._identity_button = QPushButton("My Identity")
        self._identity_button.setObjectName("navIdentity")
        self._identity_button.setIcon(_navigation_icon("account"))
        self._identity_button.setIconSize(QSize(18, 18))
        self._identity_button.setFixedHeight(30)
        self._identity_button.setToolTip("Open your Identity Card")
        self._identity_button.setAccessibleName("My Identity")
        self._identity_button.clicked.connect(self._show_identity_page)
        self._sidebar_nav_layout.addWidget(self._identity_button, 1)
        sl.addWidget(nav_row)

        # All sidebar content lives in a container so it can be hidden when
        # the sidebar is minimized to a thin strip.
        self._sidebar_content = QWidget()
        cl = QVBoxLayout(self._sidebar_content)
        cl.setContentsMargins(0, 0, 0, 0)
        cl.setSpacing(8)

        peers_title = QLabel("Peers")
        peers_title.setObjectName("h2")
        cl.addWidget(peers_title)
        self._peer_list = QListWidget()
        self._peer_list.currentItemChanged.connect(self._peer_selected)
        self._peer_list.setContextMenuPolicy(Qt.ContextMenuPolicy.CustomContextMenu)
        self._peer_list.customContextMenuRequested.connect(self._peer_context_menu)
        cl.addWidget(self._peer_list, 1)

        btn_row = QHBoxLayout()
        self._add_peer_btn = QPushButton("Add peer")
        self._add_peer_btn.setObjectName("primary")
        self._add_peer_btn.clicked.connect(self._add_peer)
        self._rotate_btn = QPushButton("Rotate keys")
        self._rotate_btn.setObjectName("danger")
        self._rotate_btn.clicked.connect(self._rotate_keys)
        btn_row.addWidget(self._add_peer_btn)
        btn_row.addWidget(self._rotate_btn)
        cl.addLayout(btn_row)

        self._discover_btn = QPushButton("Find peers on this network")
        self._discover_btn.setCheckable(True)
        self._discover_btn.setToolTip(
            "Temporarily look for other Handshake apps on your local network. "
            "Turns off automatically after a couple of minutes."
        )
        self._discover_btn.clicked.connect(self._toggle_discovery)
        cl.addWidget(self._discover_btn)
        self._update_primary_controls()

        settings_btn = QPushButton("Settings")
        settings_btn.clicked.connect(self._open_settings)
        cl.addWidget(settings_btn)

        lock_btn = QPushButton("Lock")
        lock_btn.setToolTip(
            "Lock the app now. It also locks automatically when your "
            "screen locks."
        )
        lock_btn.clicked.connect(self.lock)
        cl.addWidget(lock_btn)

        sl.addWidget(self._sidebar_content, 1)
        root.addWidget(self._sidebar)

        # -- main area ------------------------------------------------------
        self._stack = QStackedWidget()
        self._identity_page = self._build_identity_page()
        self._chat_view = ChatView(core)
        self._stack.addWidget(self._identity_page)
        self._stack.addWidget(self._chat_view)
        root.addWidget(self._stack, 1)

        # -- status bar -----------------------------------------------------
        self._status = QStatusBar()
        self.setStatusBar(self._status)
        self._update_statusbar()
        self._file_transfer_history: dict[tuple[str, str], str] = {}

        # -- wire core signals ----------------------------------------------
        core.state_changed.connect(self._on_state)
        core.message_received.connect(self._on_message)
        core.connection_lost.connect(self._on_lost)
        core.call_state_changed.connect(self._on_call_state)
        core.call_video_changed.connect(self._on_call_video)
        core.error.connect(self._on_error)
        core.peer_discovered.connect(self._on_peer_discovered)
        core.peers_changed.connect(self.refresh_peers)
        core.presence_changed.connect(self._on_presence_changed)
        core.discovery_stopped.connect(self._on_discovery_stopped)
        core.mirror_received.connect(self._on_mirror_received)
        core.mirror_requested.connect(self._on_mirror_requested)
        core.file_offer_received.connect(self._on_file_offer)
        core.file_transfer_updated.connect(self._on_file_transfer_updated)

        # -- screen lock ------------------------------------------------------
        # Re-lock when the OS screen locks (e.g. laptop lid closed / screen
        # locked), not on a fixed inactivity timer.
        self._screen_lock_watcher = ScreenLockWatcher(self)
        self._screen_lock_watcher.locked.connect(self.lock)
        self._presence_timer = QTimer(self)
        self._presence_timer.setInterval(2000)
        self._presence_timer.timeout.connect(self._refresh_peer_presence)

        self.refresh_identity()
        self.refresh_peers()

    # -- pages --------------------------------------------------------------

    def _build_identity_page(self) -> QWidget:
        page = QWidget()
        layout = QVBoxLayout(page)
        layout.setContentsMargins(16, 16, 16, 16)
        title = QLabel("My Identity Card")
        title.setObjectName("h1")
        layout.addWidget(title)
        desc = QLabel(
            "Share this card with people you want to talk to. They paste "
            "it (or scan the QR) into their Handshake to add you."
        )
        desc.setObjectName("muted")
        desc.setWordWrap(True)
        layout.addWidget(desc)
        self._identity_card_holder = QVBoxLayout()
        layout.addLayout(self._identity_card_holder)
        layout.addStretch(1)
        return page

    # -- refresh ------------------------------------------------------------

    def refresh_identity(self) -> None:
        identity = self._core.identity
        if identity is None:
            return
        while self._identity_card_holder.count():
            item = self._identity_card_holder.takeAt(0)
            w = item.widget()
            if w:
                w.deleteLater()
        port = self._core.settings().listen_port
        address = self._core.advertised_address() or None
        self._identity_card_holder.addWidget(
            IdentityCardWidget(identity, port=port, address=address)
        )

    def refresh_peers(self) -> None:
        self._peer_list.blockSignals(True)
        current = self._current_peer_fp()
        peers = self._core.peers()
        self._peer_list.clear()
        for peer in peers:
            item = QListWidgetItem()
            item.setData(Qt.ItemDataRole.UserRole, peer.fingerprint_display)
            self._update_peer_item(item, peer)
            self._peer_list.addItem(item)
            if peer.fingerprint_display == current:
                self._peer_list.setCurrentItem(item)
        if any(
            self._core.peer_recently_seen(peer.fingerprint_display)
            for peer in peers
        ):
            if not self._presence_timer.isActive():
                self._presence_timer.start()
        else:
            self._presence_timer.stop()
        self._peer_list.blockSignals(False)
        self._update_statusbar()

    def _update_peer_item(self, item: QListWidgetItem, peer: Peer) -> None:
        state = self._core.peer_presence_state(peer.fingerprint_display)
        colors = {
            "connected": ("#35c46a", "Connected"),
            "available": ("#ed5a5a", "Available, not connected"),
            "offline": ("#8b929c", "Offline"),
        }
        color, description = colors[state]
        item.setText(f"● {peer.alias}  ({peer.transport})")
        item.setForeground(QBrush(QColor(color)))
        item.setToolTip(description)

    def _refresh_peer_presence(self) -> None:
        peers = {peer.fingerprint_display: peer for peer in self._core.peers()}
        recently_seen = False
        for index in range(self._peer_list.count()):
            item = self._peer_list.item(index)
            peer = peers.get(item.data(Qt.ItemDataRole.UserRole))
            if peer is not None:
                self._update_peer_item(item, peer)
                recently_seen |= self._core.peer_recently_seen(
                    peer.fingerprint_display
                )
        if not recently_seen:
            self._presence_timer.stop()

    def _on_presence_changed(self, fingerprint_display: str) -> None:
        peers = {peer.fingerprint_display: peer for peer in self._core.peers()}
        peer = peers.get(fingerprint_display)
        if peer is None:
            return
        if not self._presence_timer.isActive():
            self._presence_timer.start()
        for index in range(self._peer_list.count()):
            item = self._peer_list.item(index)
            if item.data(Qt.ItemDataRole.UserRole) == fingerprint_display:
                self._update_peer_item(item, peer)
                return

    def _current_peer_fp(self) -> str | None:
        item = self._peer_list.currentItem()
        return item.data(Qt.ItemDataRole.UserRole) if item else None

    def _update_statusbar(self) -> None:
        identity = self._core.identity
        if identity is None:
            return
        port = self._core.settings().listen_port
        address = self._core.advertised_address()
        addr_text = f"{address}:{port}" if address else f"<your-ip>:{port}"
        self._status.showMessage(
            f"Listening on port {port} · your address: {addr_text} · "
            f"identity: {identity.fingerprint_display[:12]}…"
        )

    # -- slots --------------------------------------------------------------

    def _toggle_sidebar(self) -> None:
        """Minimize the sidebar to a thin strip, or expand it back."""
        self._sidebar_collapsed = not self._sidebar_collapsed
        if self._sidebar_collapsed:
            self._sidebar.setFixedWidth(48)
            self._sidebar.layout().setContentsMargins(6, 10, 6, 10)
            self._sidebar_nav_layout.setDirection(
                QBoxLayout.Direction.TopToBottom
            )
            self._sidebar_nav_layout.setSpacing(10)
            self._sidebar_nav_layout.setStretch(1, 0)
            self._sidebar_nav_layout.setAlignment(Qt.AlignmentFlag.AlignTop)
            self._sidebar_content.hide()
            self._identity_button.setText("")
            self._identity_button.setFixedSize(30, 30)
            self._identity_button.setToolTip("My Identity")
            self._sidebar_toggle.setToolTip("Expand sidebar")
            self._sidebar_toggle.setAccessibleName("Expand sidebar")
        else:
            self._sidebar.setFixedWidth(280)
            self._sidebar.layout().setContentsMargins(10, 10, 10, 10)
            self._sidebar_nav_layout.setDirection(
                QBoxLayout.Direction.LeftToRight
            )
            self._sidebar_nav_layout.setSpacing(6)
            self._sidebar_nav_layout.setStretch(1, 1)
            self._sidebar_nav_layout.setAlignment(Qt.AlignmentFlag.AlignVCenter)
            self._sidebar_content.show()
            self._identity_button.setText("My Identity")
            self._identity_button.setMinimumWidth(0)
            self._identity_button.setMaximumWidth(16777215)
            self._identity_button.setFixedHeight(30)
            self._sidebar_toggle.setToolTip("Minimize sidebar")
            self._sidebar_toggle.setAccessibleName("Minimize sidebar")

    def _show_identity_page(self) -> None:
        """Return to the identity page (e.g. to reshare the card)."""
        # setCurrentItem(None) actually clears the current item, so picking a
        # peer again re-fires currentItemChanged (clearSelection() does not).
        self._peer_list.setCurrentItem(None)
        self._stack.setCurrentWidget(self._identity_page)

    def _peer_selected(self, current: QListWidgetItem | None, _prev) -> None:
        if current is None:
            return
        fp = current.data(Qt.ItemDataRole.UserRole)
        peer = next((p for p in self._core.peers() if p.fingerprint_display == fp), None)
        if peer is None:
            return
        self._chat_view.set_peer(peer)
        self._stack.setCurrentWidget(self._chat_view)

    def _peer_context_menu(self, pos) -> None:
        """Right-click a peer to open conversation settings or properties."""
        item = self._peer_list.itemAt(pos)
        if item is None:
            return
        fp = item.data(Qt.ItemDataRole.UserRole)
        peer = next((p for p in self._core.peers() if p.fingerprint_display == fp), None)
        if peer is None:
            return
        menu = QMenu(self)
        partition_action = menu.addAction("Manage Partition…")
        transfers_action = menu.addAction("Transfers…")
        settings_action = menu.addAction("Chat settings…")
        menu.addSeparator()
        props_action = menu.addAction("Properties…")
        remove_action = None
        if self._is_primary_device():
            menu.addSeparator()
            remove_action = menu.addAction("Remove peer")
        chosen = menu.exec(self._peer_list.mapToGlobal(pos))
        if chosen is partition_action:
            PartitionDialog(self._core, peer, self).exec()
        elif chosen is transfers_action:
            TransferManagerDialog(
                self._core,
                peer.alias,
                peer.fingerprint_display,
                self._file_transfer_history,
                self,
            ).exec()
        elif chosen is settings_action:
            self._open_peer_settings(peer)
        elif chosen is props_action:
            self._show_peer_properties(peer)
        elif remove_action is not None and chosen is remove_action:
            self._remove_peer(peer)

    def _open_peer_settings(self, peer: Peer) -> None:
        """Edit local settings for one conversation."""
        settings = self._core.settings()
        dialog = ChatSettingsDialog(
            peer.alias,
            settings.chat_archive_enabled.get(peer.fingerprint_display, True),
            settings.archive_enabled,
            self,
            partition_settings=self._core.chat_partition_settings(
                peer.fingerprint_display
            ),
        )
        if dialog.exec() == ChatSettingsDialog.DialogCode.Accepted:
            try:
                self._core.set_chat_archive_enabled(
                    peer.fingerprint_display,
                    dialog.archive_check.isChecked(),
                )
                partition = dialog.partition_preferences()
                self._core.set_chat_partition_settings(
                    peer.fingerprint_display,
                    partition["enabled"],
                    partition["quota_bytes"],
                    partition["retention_days"],
                )
            except Exception as exc:
                QMessageBox.critical(self, "Chat settings", str(exc))

    def _is_primary_device(self) -> bool:
        vault = self._core.vault
        return (
            vault is not None
            and vault.settings.device_id == vault.settings.primary_device_id
        )

    def _update_primary_controls(self) -> None:
        is_primary = self._is_primary_device()
        for control in (
            self._add_peer_btn,
            self._rotate_btn,
            self._discover_btn,
        ):
            control.setEnabled(is_primary)
            if not is_primary:
                control.setToolTip(
                    "Only the primary mirror device can change shared peers."
                )

    def _show_peer_properties(self, peer: Peer) -> None:
        """Show a peer's identity details (fingerprint, address, transport)."""
        box = QMessageBox(self)
        box.setWindowTitle(f"{peer.alias} — Properties")
        box.setText(f"<b>{peer.alias}</b>")
        box.setInformativeText(
            f"Fingerprint:\n{peer.fingerprint_display}\n\n"
            f"Address: {peer.host}:{peer.port}\n"
            f"Transport: {peer.transport}\n"
            f"Shared secret: {'yes' if peer.psk else 'no'}"
        )
        box.setStandardButtons(QMessageBox.StandardButton.Close)
        box.exec()

    def _remove_peer(self, peer: Peer) -> None:
        was_current = self._current_peer_fp() == peer.fingerprint_display
        answer = QMessageBox.question(
            self,
            "Remove peer",
            f"Remove \"{peer.alias}\"?\n\n"
            "They will no longer appear in your list. If you're connected, "
            "the connection will be dropped. You can add them again later "
            "with their Identity Card.",
            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
            QMessageBox.StandardButton.No,
        )
        if answer != QMessageBox.StandardButton.Yes:
            return
        try:
            if self._core.is_connected(peer.fingerprint_display):
                self._core.disconnect(peer.fingerprint_display)
            self._core.remove_peer(peer.fingerprint_display)
        except Exception as exc:
            QMessageBox.critical(self, "Remove peer", str(exc))
            return
        if was_current:
            # The open chat was for the removed peer; go back to the identity page.
            self._peer_list.setCurrentItem(None)
            self._stack.setCurrentWidget(self._identity_page)
        self.refresh_peers()

    def _add_peer(self) -> None:
        dlg = AddPeerDialog(self)
        if dlg.exec() != AddPeerDialog.Accepted:
            return
        card_text, host, port, psk = dlg.peer_fields()
        try:
            self._core.add_peer(card_text, host, port, psk)
        except Exception as exc:
            QMessageBox.critical(self, "Add peer", str(exc))
            return
        self.refresh_peers()

    def _toggle_discovery(self) -> None:
        if self._core.discovery_active():
            self._core.stop_discovery()
            return
        if not self._core.start_discovery():
            return  # error already surfaced in the status bar
        self._discover_btn.setChecked(True)
        self._discover_btn.setText("Stop finding peers")
        self._status.showMessage(
            "Looking for other Handshake apps on this network… "
            "(turns off automatically in a couple of minutes)"
        )

    def _on_discovery_stopped(self) -> None:
        self._discover_btn.setChecked(False)
        self._discover_btn.setText("Find peers on this network")
        self._update_statusbar()

    def _on_peer_discovered(self, alias: str, fp: str, host: str, port: int, beacon: str) -> None:
        # Already added? Nothing to do.
        if any(p.fingerprint_display == fp for p in self._core.peers()):
            return
        answer = QMessageBox.question(
            self,
            "Peer found on this network",
            f"Found \"{alias}\" at {host}:{port}.\n\nAdd them to your peer list?",
            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
            QMessageBox.StandardButton.No,
        )
        if answer != QMessageBox.StandardButton.Yes:
            return
        try:
            self._core.add_peer(beacon, host, port, None)
        except Exception as exc:
            QMessageBox.critical(self, "Add peer", str(exc))
            return
        self.refresh_peers()

    def _rotate_keys(self) -> None:
        confirm = RotateKeysDialog(self)
        if confirm.exec() != RotateKeysDialog.Accepted:
            return
        new_identity = self._core.rotate_keys()
        RotateResultDialog(new_identity, self).exec()
        self.refresh_identity()
        self.refresh_peers()
        QMessageBox.information(
            self,
            "Keys rotated",
            "Your identity has changed. Send your new Identity Card to your "
            "peers — they must add it before they can connect again.",
        )

    def _open_settings(self) -> None:
        dlg = SettingsDialog(
            self._core.settings(),
            self,
            core=self._core,
            on_imported=self._after_import,
        )
        if dlg.exec() == SettingsDialog.Accepted:
            # After an import the vault (and its settings) were replaced, so
            # don't write the pre-import settings back over them.
            if not dlg._imported:
                self._core.update_settings(
                    listen_port=dlg._settings.listen_port,
                    archive_enabled=dlg._settings.archive_enabled,
                    presence_enabled=dlg._settings.presence_enabled,
                    auto_connect_enabled=dlg._settings.auto_connect_enabled,
                    public_ip=dlg._settings.public_ip,
                    lan_ip=dlg._settings.lan_ip,
                    custom_url=dlg._settings.custom_url,
                    mirror_pairing_key=dlg._settings.mirror_pairing_key,
                    trusted_mirrors=dlg._settings.trusted_mirrors,
                    shared_settings=dlg._settings.shared_settings,
                )
            self._update_statusbar()

    def _after_import(self) -> None:
        """Refresh the UI after an identity bundle was imported."""
        self.refresh_identity()
        self.refresh_peers()
        self._update_primary_controls()
        self._update_statusbar()
        QMessageBox.information(
            self,
            "Identity imported",
            "Your identity, peers and chat history were restored from the "
            "bundle.",
        )

    def _on_state(self, fp: str, state: str) -> None:
        self.refresh_peers()
        self._chat_view.on_state(fp, state)

    def _on_message(self, fp: str, env: Envelope) -> None:
        self._chat_view.on_message(fp, env)

    def _on_lost(self, fp: str, reason: str) -> None:
        self.refresh_peers()
        self._chat_view.on_lost(fp, reason)

    def _on_call_state(self, fp: str, state: str) -> None:
        self._chat_view.on_call_state(fp, state)

    def _on_call_video(self, fp: str, on: bool) -> None:
        self._chat_view.on_call_video(fp, on)

    def _on_error(self, message: str) -> None:
        self._status.showMessage(message, 8000)

    def _on_file_offer(self, fp: str, offer: dict) -> None:
        peer = next(
            (peer for peer in self._core.peers() if peer.fingerprint_display == fp),
            None,
        )
        if peer is None:
            self._core.reject_file(fp, offer["transfer_id"])
            return
        size = offer["size"]
        size_text = (
            f"{size / (1024 * 1024):.1f} MiB"
            if size >= 1024 * 1024
            else f"{size / 1024:.1f} KiB"
        )
        answer = QMessageBox.question(
            self,
            "Incoming file",
            f"{peer.alias} wants to send {offer['name']} ({size_text}).\n\n"
            "Choose whether to accept this file.",
            QMessageBox.StandardButton.Save | QMessageBox.StandardButton.Cancel,
            QMessageBox.StandardButton.Cancel,
        )
        if answer != QMessageBox.StandardButton.Save:
            self._core.reject_file(fp, offer["transfer_id"])
            return
        downloads = QStandardPaths.writableLocation(
            QStandardPaths.StandardLocation.DownloadLocation
        )
        path, _ = QFileDialog.getSaveFileName(
            self,
            "Save incoming file",
            str(Path(downloads) / offer["name"]),
        )
        if not path:
            self._core.reject_file(fp, offer["transfer_id"])
            return
        try:
            self._core.accept_file(fp, offer["transfer_id"], path)
        except Exception as exc:
            QMessageBox.warning(self, "Receive file", str(exc))
            self._core.reject_file(fp, offer["transfer_id"])

    def _on_file_transfer_updated(
        self, fp: str, transfer_id: str, status: str
    ) -> None:
        self._file_transfer_history[(fp, transfer_id)] = status
        peer = next(
            (peer for peer in self._core.peers() if peer.fingerprint_display == fp),
            None,
        )
        label = peer.alias if peer is not None else "Peer"
        self._status.showMessage(
            f"{label}: {status} ({transfer_id[:8]})", 10000
        )

    def _on_mirror_received(self, source_fp: str) -> None:
        """A connected device sent us its identity bundle (add-device).

        Confirm before replacing this device's identity. If the source
        vault is PIN-protected, ask for that PIN first.
        """
        pending = self._core.pending_mirror()
        if pending is None:
            return
        source_fp, bundle = pending
        source = next(
            (p for p in self._core.peers() if p.fingerprint_display == source_fp),
            None,
        )
        source_name = source.alias if source else "another device"

        try:
            doc = json.loads(bundle)
            if not isinstance(doc, dict):
                raise ValueError("the bundle root is not an object")
        except (json.JSONDecodeError, TypeError, ValueError):
            self._core.reject_mirror()
            QMessageBox.warning(
                self,
                "Mirror failed",
                "The received identity bundle is invalid.",
            )
            return
        answer = QMessageBox.question(
            self,
            "Add this device as a mirror",
            f"{source_name} wants to become a mirror of this device.\n\n"
            "This replaces this device's current identity, peers and chat "
            "history with the received ones. Continue?",
            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
            QMessageBox.StandardButton.No,
        )
        if answer != QMessageBox.StandardButton.Yes:
            self._core.reject_mirror()
            return
        if doc.get("encrypted"):
            while self._core.pending_mirror() is not None:
                pin, ok = QInputDialog.getText(
                    self,
                    "Device PIN",
                    f"{source_name} is PIN-protected. Enter its PIN:",
                    QLineEdit.EchoMode.Password,
                )
                if not ok:
                    self._core.reject_mirror()
                    return
                if self._core.accept_mirror(pin):
                    self._after_import()
                    return
                QMessageBox.warning(
                    self,
                    "Mirror failed",
                    "Could not open the bundle. Check the PIN and try again, "
                    "or cancel to stop mirroring.",
                )
        elif self._core.accept_mirror(None):
            self._after_import()

    def _on_mirror_requested(self, device_fp: str) -> None:
        """A pairing-key-authenticated first-run device asks to mirror us."""
        answer = QMessageBox.question(
            self,
            "Mirror request",
            "A new device has the mirror pairing key and wants to clone this "
            "device's identity, peers, settings and chat history.\n\n"
            "Allow this device to mirror?",
            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
            QMessageBox.StandardButton.No,
        )
        if answer == QMessageBox.StandardButton.Yes:
            self._core.approve_mirror(device_fp)
        else:
            self._core.reject_mirror_request(device_fp)

    # -- lock ----------------------------------------------------------------

    def lock(self) -> None:
        """Re-lock the app (show lock screen)."""
        from .lock_screen import LockDialog

        has_pin = self._core.vault.has_pin if self._core.vault else False
        dlg = LockDialog(has_pin, self)
        if dlg.exec() != LockDialog.Accepted:
            self.close()
            return
        pin = dlg.result_pin()
        if not self._core.verify_pin(pin):
            QMessageBox.critical(self, "Unlock failed", "Wrong PIN.")
            self.close()
            return

    def closeEvent(self, event) -> None:  # noqa: N802
        self._core.stop()
        super().closeEvent(event)
