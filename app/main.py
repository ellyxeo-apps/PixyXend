"""PixyXend: two-way file transfer with Pixybay (Drawer > Envío) over the phone's hotspot.

Lives in the notification area (tray) and starts with Windows. Files from the phone go to the
Downloads folder; files sent from here land in the phone's Download folder.
Usage: main.py [--tray] [--send FILE...]   (--send is used by Explorer's "Enviar a" menu)
"""
import ctypes
import json
import os
import subprocess
import sys
import traceback
import uuid

from PySide6.QtCore import QFileInfo, QLockFile, QRectF, QSettings, QSize, Qt, QTimer, QUrl
from PySide6.QtGui import QAction, QColor, QDesktopServices, QFont, QIcon, QPainter, QPalette, QPen
from PySide6.QtNetwork import QLocalServer, QLocalSocket
from PySide6.QtWidgets import (QApplication, QFileDialog, QFileIconProvider, QFrame, QHBoxLayout, QLabel,
                               QListWidget, QListWidgetItem, QMainWindow, QMenu, QMessageBox, QProgressBar,
                               QPushButton, QSizePolicy, QSplitter, QSystemTrayIcon, QToolButton, QVBoxLayout, QWidget)

from receiver import Link

APP_NAME = "PixyXend"
APP_DIR = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(APP_DIR)
LOG_DIR = os.path.join(ROOT, "logs")
os.makedirs(LOG_DIR, exist_ok=True)
SERVER_NAME = "PixyXend-" + (os.environ.get("USERNAME") or "user")
SENDTO_NAME = "Teléfono (PixyXend).lnk"


def human(n):
    n = float(n)
    for unit in ("B", "KB", "MB", "GB"):
        if n < 1024 or unit == "GB":
            return f"{n:.0f} {unit}" if unit == "B" else f"{n:.1f} {unit}"
        n /= 1024


def known_folder(guid):
    """Windows known folder path (e.g. Downloads, also when redirected), or None."""
    class GUID(ctypes.Structure):
        _fields_ = [("d1", ctypes.c_ulong), ("d2", ctypes.c_ushort), ("d3", ctypes.c_ushort), ("d4", ctypes.c_ubyte * 8)]
    try:
        u = uuid.UUID(guid)
        g = GUID(u.fields[0], u.fields[1], u.fields[2], (ctypes.c_ubyte * 8)(*u.bytes[8:]))
        p = ctypes.c_wchar_p()
        if ctypes.windll.shell32.SHGetKnownFolderPath(ctypes.byref(g), 0, None, ctypes.byref(p)) != 0:
            return None
        path = p.value
        ctypes.windll.ole32.CoTaskMemFree(p)
        return path
    except Exception:
        return None


def downloads_dir():
    return os.path.normpath(known_folder("374DE290-123F-4565-9164-39C4925E467B")
                            or os.path.join(os.path.expanduser("~"), "Downloads"))


def shell_folder(csidl):
    buf = ctypes.create_unicode_buffer(260)
    ctypes.windll.shell32.SHGetFolderPathW(None, csidl, None, 0, buf)
    return buf.value


def startup_lnk():
    return os.path.join(shell_folder(0x07), "PixyXend.lnk")  # CSIDL_STARTUP


def sendto_lnk():
    return os.path.join(shell_folder(0x09), SENDTO_NAME)  # CSIDL_SENDTO


def reveal(path):
    if os.path.isfile(path):
        subprocess.Popen(["explorer", "/select,", os.path.normpath(path)])
    else:
        os.makedirs(path, exist_ok=True)
        os.startfile(path)


class ElideLabel(QLabel):
    """Single line that shortens a long path in the middle instead of widening the window."""

    def __init__(self, **kw):
        super().__init__(**kw)
        self._full = ""
        self.setSizePolicy(QSizePolicy.Ignored, QSizePolicy.Preferred)

    def setText(self, text):
        self._full = text
        self.setToolTip(text)
        self._elide()

    def resizeEvent(self, e):
        super().resizeEvent(e)
        self._elide()

    def _elide(self):
        super().setText(self.fontMetrics().elidedText(self._full, Qt.ElideMiddle, max(40, self.width())))


class TransferBox(QFrame):
    def __init__(self, title_fmt):
        super().__init__(objectName="card")
        self.title_fmt = title_fmt
        lay = QVBoxLayout(self)
        lay.setContentsMargins(16, 10, 16, 10)
        lay.setSpacing(4)
        top = QHBoxLayout()
        self.title = QLabel(objectName="status")
        top.addWidget(self.title, 1)
        self.cancel = QToolButton(text="Cancelar")
        self.cancel.hide()
        top.addWidget(self.cancel)
        lay.addLayout(top)
        self.name = ElideLabel(objectName="hint")
        self.bar = QProgressBar()
        self.bar.setRange(0, 1000)
        self.bar.setTextVisible(False)
        self.bar.setFixedHeight(8)
        self.info = QLabel(objectName="hint")
        for w in (self.name, self.bar, self.info):
            lay.addWidget(w)
        self.hide()

    def show_state(self, cur, extra=""):
        if not cur:
            self.hide()
            return
        self.show()
        self.title.setText(self.title_fmt.format(i=cur["i"], n=cur["n"]))
        self.name.setText(cur["name"])
        size = cur["size"]
        self.bar.setValue(int(1000 * cur["got"] / size) if size and size > 0 else 0)
        speed = f" · {human(cur['speed'])}/s" if cur["speed"] else ""
        total = human(size) if size is not None and size >= 0 else "?"
        self.info.setText(f"{human(cur['got'])} de {total}{speed}{extra}")


class DropZone(QWidget):
    """Big dashed box: drop files or folders to send them to the phone; click to pick files."""

    def __init__(self, icon, on_drop, on_click):
        super().__init__()
        self.icon = icon
        self.on_drop = on_drop
        self.on_click = on_click
        self.hover = False
        self.connected = False
        self.setAcceptDrops(True)
        self.setCursor(Qt.PointingHandCursor)
        self.setMinimumHeight(220)
        self.setToolTip("Arrastra archivos o carpetas aquí, o haz clic para elegirlos")

    def set_hover(self, on):
        if on != self.hover:
            self.hover = on
            self.update()

    def set_connected(self, on):
        if on != self.connected:
            self.connected = on
            self.update()

    def dragEnterEvent(self, e):
        if e.mimeData().hasUrls():
            e.acceptProposedAction()
            self.set_hover(True)

    def dragLeaveEvent(self, e):
        self.set_hover(False)

    def dropEvent(self, e):
        self.set_hover(False)
        e.acceptProposedAction()
        self.on_drop([u.toLocalFile() for u in e.mimeData().urls() if u.isLocalFile()])

    def mouseReleaseEvent(self, e):
        if e.button() == Qt.LeftButton and self.rect().contains(e.position().toPoint()):
            self.on_click()

    def paintEvent(self, e):
        p = QPainter(self)
        p.setRenderHint(QPainter.Antialiasing)
        r = QRectF(self.rect()).adjusted(2, 2, -2, -2)
        accent = QColor("#3daefc")
        p.setBrush(QColor(61, 174, 252, 30) if self.hover else QColor("#0f2033"))
        pen = QPen(accent if self.hover else QColor("#2f5a80"), 2, Qt.CustomDashLine)
        pen.setDashPattern([5, 4])
        pen.setCapStyle(Qt.RoundCap)
        p.setPen(pen)
        p.drawRoundedRect(r, 18, 18)

        size = 76 if self.hover else 68
        cx, cy = r.center().x(), r.center().y()
        top = cy - size / 2 - 34
        self.icon.paint(p, int(cx - size / 2), int(top), size, size)

        title = QFont(self.font())
        title.setPointSizeF(self.font().pointSizeF() * 1.55)
        title.setBold(True)
        p.setFont(title)
        p.setPen(QColor("#e3effa"))
        line = top + size + 14
        fm = p.fontMetrics()
        p.drawText(QRectF(r.left() + 16, line, r.width() - 32, fm.height() + 4), Qt.AlignHCenter | Qt.AlignTop,
                   "Suelta para enviar" if self.hover else "Arrastra archivos aquí")
        line += fm.height() + 6

        p.setFont(self.font())
        p.setPen(QColor("#a9c9e4"))
        sub = ("Llegan a la carpeta Descargas del teléfono" if self.connected
               else "Se enviarán cuando el teléfono se conecte")
        p.drawText(QRectF(r.left() + 16, line, r.width() - 32, 40), Qt.AlignHCenter | Qt.AlignTop | Qt.TextWordWrap,
                   sub + "\no haz clic para elegirlos")
        p.end()


class Main(QMainWindow):
    def __init__(self, icon):
        super().__init__()
        self.setWindowTitle(APP_NAME)
        self.setWindowIcon(icon)
        self.setAcceptDrops(True)
        self.settings = QSettings(os.path.join(ROOT, "settings.ini"), QSettings.IniFormat)
        self.quitting = False
        self.icons = QFileIconProvider()

        dest = self.settings.value("dest", "") or ""
        old_default = os.path.join(downloads_dir(), "Pixybay")
        if not dest or os.path.normcase(os.path.normpath(dest)) == os.path.normcase(old_default):
            dest = downloads_dir()  # files from the phone go straight to Downloads
        self.link = Link(os.path.normpath(dest), self.settings.value("clipboard", True, type=bool))
        # Clipboard sync: the text last received from the phone is never sent back (no echo loop).
        self._clip_from_phone = None
        self._clip_sent = None
        self.clip = QApplication.clipboard()
        self.clip.dataChanged.connect(self._on_clipboard)
        self.link.start()

        # ── left: status, drop zone (the star), buttons, transfers, destination
        left = QWidget()
        lay = QVBoxLayout(left)
        lay.setContentsMargins(20, 16, 18, 14)
        lay.setSpacing(12)

        head = QHBoxLayout()
        head.setSpacing(10)
        self.dot = QLabel(objectName="dot")
        self.dot.setFixedSize(10, 10)
        head.addWidget(self.dot, 0, Qt.AlignVCenter)
        texts = QVBoxLayout()
        texts.setSpacing(0)
        self.status = QLabel(objectName="status")
        self.hint = ElideLabel(objectName="hint")
        texts.addWidget(self.status)
        texts.addWidget(self.hint)
        head.addLayout(texts, 1)
        menu_btn = QToolButton(text="⋯", objectName="more")
        menu_btn.setPopupMode(QToolButton.InstantPopup)
        menu = QMenu(menu_btn)
        self.autostart_act = QAction("Iniciar con Windows", self, checkable=True)
        self.autostart_act.setChecked(self.settings.value("autostart", True, type=bool))
        self.autostart_act.toggled.connect(self.set_autostart)
        menu.addAction(self.autostart_act)
        self.clip_act = QAction("Sincronizar portapapeles con el teléfono", self, checkable=True)
        self.clip_act.setChecked(self.link.clipboard)
        self.clip_act.toggled.connect(self.set_clipboard)
        menu.addAction(self.clip_act)
        menu.addAction("Crear acceso directo en el escritorio", self.desktop_shortcut)
        menu.addAction("Ayuda", self.show_help)
        menu.addSeparator()
        menu.addAction("Salir de PixyXend", self.quit_app)
        menu_btn.setMenu(menu)
        head.addWidget(menu_btn, 0, Qt.AlignVCenter)
        lay.addLayout(head)

        self.zone = DropZone(icon, self.send_paths, self.pick_files)
        lay.addWidget(self.zone, 1)

        buttons = QHBoxLayout()
        buttons.setSpacing(10)
        buttons.addStretch(1)
        files_btn = QPushButton("Archivos…", objectName="run")
        files_btn.setMinimumWidth(130)
        files_btn.clicked.connect(self.pick_files)
        folder_btn = QPushButton("Carpeta…")
        folder_btn.setMinimumWidth(130)
        folder_btn.clicked.connect(self.pick_folder)
        buttons.addWidget(files_btn)
        buttons.addWidget(folder_btn)
        buttons.addStretch(1)
        lay.addLayout(buttons)

        self.in_box = TransferBox("Recibiendo {i} de {n}")
        self.out_box = TransferBox("Enviando {i} de {n}")
        self.out_box.cancel.show()
        self.out_box.cancel.clicked.connect(self.link.cancel_sending)
        self.waiting = QLabel(objectName="hint")
        self.waiting.setAlignment(Qt.AlignCenter)
        lay.addWidget(self.in_box)
        lay.addWidget(self.out_box)
        lay.addWidget(self.waiting)

        dest_row = QHBoxLayout()
        dest_row.setSpacing(6)
        dest_row.addWidget(QLabel("Lo recibido se guarda en", objectName="caption"))
        self.dest_lbl = ElideLabel(objectName="dest")
        dest_row.addWidget(self.dest_lbl, 1)
        change = QToolButton(text="Cambiar…")
        change.clicked.connect(self.change_dest)
        open_btn = QToolButton(text="Abrir")
        open_btn.clicked.connect(lambda: reveal(self.link.dest_dir))
        dest_row.addWidget(change)
        dest_row.addWidget(open_btn)
        lay.addLayout(dest_row)

        # ── right: history side panel
        side = QFrame(objectName="side")
        sl = QVBoxLayout(side)
        sl.setContentsMargins(14, 16, 14, 14)
        sl.setSpacing(8)
        shead = QHBoxLayout()
        shead.addWidget(QLabel("Historial", objectName="sidetitle"), 1)
        clear = QToolButton(text="Limpiar")
        clear.clicked.connect(lambda: self.list.clear())
        shead.addWidget(clear)
        sl.addLayout(shead)
        self.count_lbl = QLabel(objectName="caption")
        sl.addWidget(self.count_lbl)
        self.list = QListWidget()
        self.list.setIconSize(QSize(26, 26))
        self.list.setWordWrap(True)
        self.list.setTextElideMode(Qt.ElideMiddle)
        self.list.setContextMenuPolicy(Qt.CustomContextMenu)
        self.list.customContextMenuRequested.connect(self._list_menu)
        self.list.itemDoubleClicked.connect(lambda it: self._open(it.data(Qt.UserRole)))
        self.empty = QLabel("↓ lo que llega del teléfono\n↑ lo que envías\n\naparecerán aquí.\n\n"
                            "Doble clic para abrir · clic derecho para verlo en su carpeta.", objectName="empty")
        self.empty.setAlignment(Qt.AlignCenter)
        self.empty.setWordWrap(True)
        sl.addWidget(self.list, 1)
        sl.addWidget(self.empty, 1)

        self.split = QSplitter(Qt.Horizontal)
        self.split.setChildrenCollapsible(False)
        self.split.setHandleWidth(1)
        self.split.addWidget(left)
        self.split.addWidget(side)
        self.split.setStretchFactor(0, 1)
        self.split.setStretchFactor(1, 0)
        left.setMinimumWidth(380)
        side.setMinimumWidth(240)
        self.setCentralWidget(self.split)

        # tray
        self._last_message_path = None
        self.tray = QSystemTrayIcon(icon, self)
        self.tray.setToolTip(APP_NAME)
        tmenu = QMenu()
        tmenu.addAction("Abrir PixyXend", self.bring_up)
        tmenu.addAction("Enviar archivos al teléfono…", self.pick_files)
        tmenu.addAction("Abrir carpeta de recibidos", lambda: reveal(self.link.dest_dir))
        tmenu.addSeparator()
        tmenu.addAction(self.autostart_act)
        tmenu.addAction(self.clip_act)
        tmenu.addAction("Salir", self.quit_app)
        self.tray.setContextMenu(tmenu)
        self._tray_menu = tmenu
        self.tray.activated.connect(
            lambda r: self.bring_up() if r in (QSystemTrayIcon.Trigger, QSystemTrayIcon.DoubleClick) else None)
        self.tray.messageClicked.connect(lambda: reveal(self._last_message_path or self.link.dest_dir))
        self.tray.show()

        self._show_dest()
        geo = self.settings.value("geometry2")
        if geo is not None:
            self.restoreGeometry(geo)
        else:
            self.resize(940, 620)
        split = self.settings.value("split2")
        if split is not None:
            self.split.restoreState(split)
        else:
            self.split.setSizes([620, 320])
        self.timer = QTimer(self, interval=200, timeout=self._poll)
        self.timer.start()
        self._poll()

    # ---- UI updates
    def _show_dest(self):
        self.dest_lbl.setText(self.link.dest_dir)

    def _poll(self):
        host = self.link.connected_to
        if host:
            self.dot.setStyleSheet("background:#34c759;border-radius:5px;")
            self.status.setText(f"Teléfono conectado ({host})")
            self.hint.setText("Listo para enviar y recibir" + (" · portapapeles sincronizado" if self.link.clipboard else ""))
            self.tray.setToolTip(f"{APP_NAME} · teléfono conectado")
        else:
            self.dot.setStyleSheet("background:#5f7a93;border-radius:5px;")
            self.status.setText("Buscando el teléfono…")
            self.hint.setText("Conecta esta PC al hotspot del teléfono (Pixybay con Envío activo)")
            self.tray.setToolTip(f"{APP_NAME} · buscando el teléfono")
        self.in_box.show_state(self.link.current_in)
        pending = self.link.pending()
        extra = f" · {pending} más en cola" if pending else ""
        self.out_box.show_state(self.link.current_out, extra)
        if pending and not self.link.current_out:
            self.waiting.setText(f"{pending} archivos en cola · se enviarán cuando el teléfono se conecte.")
            self.waiting.show()
        else:
            self.waiting.hide()
        for ev in self.link.pop_events():
            kind = ev[0]
            if kind in ("saved", "sent"):
                _, path, size = ev
                arrow = "↓ recibido" if kind == "saved" else "↑ enviado"
                it = QListWidgetItem(self.icons.icon(QFileInfo(path)),
                                     f"{os.path.basename(path)}\n{arrow} · {human(size)}")
                it.setData(Qt.UserRole, path)
                it.setToolTip(path)
                self.list.insertItem(0, it)
                if kind == "saved":
                    self._last_message_path = path
            elif kind in ("error", "send_error"):
                _, name, msg = ev
                what = "No se pudo guardar" if kind == "error" else "No se pudo enviar"
                it = QListWidgetItem(f"✕ {name}\n{what}: {msg}")
                it.setForeground(QColor("#ff8a80"))
                self.list.insertItem(0, it)
            elif kind == "clip":
                text = ev[1]
                self._clip_from_phone = text
                if self.clip.text() != text:
                    self.clip.setText(text)
            elif kind == "received_batch":
                n = ev[1]
                text = (os.path.basename(self._last_message_path) if n == 1 and self._last_message_path
                        else f"{n} archivos")
                self.tray.showMessage("Recibido del teléfono", f"{text} · en {os.path.basename(self.link.dest_dir)}",
                                      QSystemTrayIcon.Information, 4000)
            elif kind == "sent_batch" and not self.isVisible():
                self.tray.showMessage("Enviado al teléfono", f"{ev[1]} archivos · en Descargas del teléfono",
                                      QSystemTrayIcon.Information, 4000)
        self.zone.set_connected(bool(host))
        has = self.list.count() > 0
        self.list.setVisible(has)
        self.empty.setVisible(not has)
        parts = []
        if self.link.files:
            parts.append(f"↓ {self.link.files} · {human(self.link.bytes)}")
        if self.link.sent_files:
            parts.append(f"↑ {self.link.sent_files} · {human(self.link.sent_bytes)}")
        self.count_lbl.setText("   ".join(parts))

    def _open(self, path):
        if path and os.path.exists(path):
            QDesktopServices.openUrl(QUrl.fromLocalFile(path))

    def _list_menu(self, pos):
        it = self.list.itemAt(pos)
        path = it.data(Qt.UserRole) if it else None
        if not path:
            return
        m = QMenu(self)
        m.addAction("Abrir", lambda: self._open(path))
        m.addAction("Mostrar en la carpeta", lambda: reveal(path))
        m.exec(self.list.mapToGlobal(pos))

    # ---- clipboard
    def _on_clipboard(self):
        if not self.link.clipboard:
            return
        text = self.clip.text()
        if not text or text == self._clip_from_phone or text == self._clip_sent:
            return
        if self.link.send_clip(text):
            self._clip_sent = text
            self._clip_from_phone = None

    def set_clipboard(self, on):
        self.settings.setValue("clipboard", bool(on))
        self.link.set_clipboard(on)

    # ---- sending
    def send_paths(self, paths):
        paths = [p for p in paths if p and os.path.exists(p)]
        if not paths:
            return
        n = self.link.enqueue(paths)
        if n and not self.link.connected_to:
            self.tray.showMessage(APP_NAME, f"{n} archivos en cola: se enviarán cuando el teléfono se conecte.",
                                  QSystemTrayIcon.Information, 4000)

    def pick_files(self):
        start = self.settings.value("send_dir", "") or os.path.expanduser("~")
        files, _ = QFileDialog.getOpenFileNames(self, "Enviar al teléfono", start)
        if files:
            self.settings.setValue("send_dir", os.path.dirname(files[0]))
            self.send_paths(files)

    def pick_folder(self):
        start = self.settings.value("send_dir", "") or os.path.expanduser("~")
        d = QFileDialog.getExistingDirectory(self, "Carpeta para enviar al teléfono", start)
        if d:
            self.settings.setValue("send_dir", os.path.dirname(d))
            self.send_paths([d])

    def dragEnterEvent(self, e):
        if e.mimeData().hasUrls():
            e.acceptProposedAction()
            self.zone.set_hover(True)

    def dragLeaveEvent(self, e):
        self.zone.set_hover(False)

    def dropEvent(self, e):
        self.zone.set_hover(False)
        self.send_paths([u.toLocalFile() for u in e.mimeData().urls() if u.isLocalFile()])

    # ---- actions
    def change_dest(self):
        d = QFileDialog.getExistingDirectory(self, "Carpeta donde guardar lo recibido", self.link.dest_dir)
        if d:
            d = os.path.normpath(d)
            self.link.set_dest(d)
            self.settings.setValue("dest", d)
            self._show_dest()

    def set_autostart(self, on):
        self.settings.setValue("autostart", bool(on))
        try:
            if on:
                make_shortcut(startup_lnk(), "--tray")
            elif os.path.exists(startup_lnk()):
                os.remove(startup_lnk())
        except Exception as ex:
            QMessageBox.warning(self, APP_NAME, f"No se pudo cambiar el inicio con Windows:\n{ex}")

    def desktop_shortcut(self):
        try:
            make_shortcut(os.path.join(shell_folder(0x10), "PixyXend.lnk"))  # CSIDL_DESKTOPDIRECTORY
            QMessageBox.information(self, APP_NAME, "Acceso directo creado en el escritorio.")
        except Exception as ex:
            QMessageBox.warning(self, APP_NAME, f"No se pudo crear el acceso directo:\n{ex}")

    def show_help(self):
        QMessageBox.information(self, APP_NAME,
            "PixyXend pasa archivos entre esta PC y el teléfono por el hotspot.\n\n"
            "1. En el teléfono, activa el hotspot (zona Wi-Fi).\n"
            "2. Conecta esta PC a ese Wi-Fi. PixyXend se conecta solo.\n\n"
            f"Del teléfono a la PC: Pixybay › menú › Herramientas › Envío. Llega a {self.link.dest_dir}.\n"
            "De la PC al teléfono: botones Archivos…/Carpeta…, arrastrar a esta ventana, o clic derecho › "
            "Enviar a › Teléfono (PixyXend). Llega a Descargas del teléfono.\n\n"
            "PixyXend arranca con Windows y queda en la bandeja (junto al reloj). Cerrar la ventana no lo "
            "detiene; para salir usa ⋯ › Salir.\n"
            "Si un archivo ya existe se guarda como \"nombre (1)\".")

    def _save_layout(self):
        self.settings.setValue("geometry2", self.saveGeometry())
        self.settings.setValue("split2", self.split.saveState())

    def bring_up(self):
        self.showNormal()
        self.raise_()
        self.activateWindow()

    def quit_app(self):
        if self.link.current_in or self.link.current_out or self.link.pending():
            r = QMessageBox.question(self, APP_NAME, "Hay una transferencia en curso. ¿Salir de todos modos?")
            if r != QMessageBox.Yes:
                return
        self.quitting = True
        self._save_layout()
        self.link.stop()
        self.tray.hide()
        QApplication.quit()

    def closeEvent(self, e):
        if self.quitting:
            super().closeEvent(e)
            return
        # closing the window keeps PixyXend running in the tray
        self._save_layout()
        e.ignore()
        self.hide()
        if not self.settings.value("tray_tip_shown", False, type=bool):
            self.settings.setValue("tray_tip_shown", True)
            self.tray.showMessage(APP_NAME, "PixyXend sigue activo aquí. Para salir: clic derecho › Salir.",
                                  QSystemTrayIcon.Information, 5000)


def make_shortcut(lnk_path, args="", desc="PixyXend - archivos entre la PC y Pixybay"):
    """Shortcut (with icon) to the portable runtime; .lnk instead of .exe because Smart App Control
    blocks unsigned executables."""
    py = os.path.join(ROOT, "runtime", "pythonw.exe")
    ps = (
        "$s=(New-Object -ComObject WScript.Shell).CreateShortcut($env:PX_LNK);"
        "$s.TargetPath=$env:PX_PY;"
        "$s.Arguments='-E -s \"' + $env:PX_MAIN + '\" ' + $env:PX_ARGS;"
        "$s.WorkingDirectory=$env:PX_ROOT;"
        "$s.IconLocation=$env:PX_ICON + ',0';"
        "$s.Description=$env:PX_DESC;"
        "$s.Save()"
    )
    env = dict(os.environ, PX_LNK=lnk_path, PX_PY=py, PX_MAIN=os.path.join(APP_DIR, "main.py"), PX_ARGS=args,
               PX_ROOT=ROOT, PX_ICON=os.path.join(APP_DIR, "icon.ico"), PX_DESC=desc)
    subprocess.run(["powershell", "-NoProfile", "-NonInteractive", "-Command", ps], env=env,
                   creationflags=0x08000000, timeout=30, check=True)


def ensure_shortcuts(settings):
    """Keep the app's own .lnk, the Startup entry and Explorer's "Enviar a" entry pointing at this
    folder (also after moving/copying it). Start with Windows is on unless the user turned it off."""
    stamp = os.path.join(LOG_DIR, ".shortcut_root")
    try:
        fresh = os.path.exists(stamp) and open(stamp, encoding="utf-8").read() == ROOT + "|2"
        lnk = os.path.join(ROOT, "PixyXend.lnk")
        if not fresh or not os.path.exists(lnk):
            make_shortcut(lnk)
        if not fresh or not os.path.exists(sendto_lnk()):
            make_shortcut(sendto_lnk(), "--send", "Enviar al teléfono con PixyXend")
        if settings.value("autostart", True, type=bool) and (not fresh or not os.path.exists(startup_lnk())):
            make_shortcut(startup_lnk(), "--tray")
        with open(stamp, "w", encoding="utf-8") as f:
            f.write(ROOT + "|2")
    except Exception:
        traceback.print_exc()


def dark_palette(app):
    app.setStyle("Fusion")
    p = QPalette()
    base, alt, text = QColor(13, 27, 42), QColor(19, 38, 58), QColor(227, 239, 250)
    p.setColor(QPalette.Window, base)
    p.setColor(QPalette.WindowText, text)
    p.setColor(QPalette.Base, base)
    p.setColor(QPalette.AlternateBase, alt)
    p.setColor(QPalette.ToolTipBase, alt)
    p.setColor(QPalette.ToolTipText, text)
    p.setColor(QPalette.Text, text)
    p.setColor(QPalette.Button, alt)
    p.setColor(QPalette.ButtonText, text)
    p.setColor(QPalette.Highlight, QColor(61, 174, 252))
    p.setColor(QPalette.HighlightedText, QColor(255, 255, 255))
    app.setPalette(p)
    app.setStyleSheet("""
        QMainWindow { background: #0d1b2a; }
        QFrame#card { background: #13263a; border: 1px solid #1f3a57; border-radius: 14px; }
        QLabel#status { font-size: 15px; font-weight: bold; color: #e3effa; }
        QLabel#hint { color: #a9c9e4; }
        QLabel#caption { color: #7fa6c8; font-size: 12px; }
        QLabel#dest { color: #e3effa; font-size: 13px; }
        QLabel#empty { color: #6f8fab; padding: 24px 12px; }
        QFrame#side { background: #0f2033; border-left: 1px solid #1f3a57; }
        QLabel#sidetitle { font-size: 15px; font-weight: bold; color: #e3effa; }
        QSplitter::handle { background: #1f3a57; }
        QToolButton { padding: 4px 8px; border-radius: 6px; color: #a9c9e4; }
        QToolButton:hover { background: #1c3550; }
        QToolButton#more { font-size: 22px; padding: 0 10px; }
        QToolButton::menu-indicator { image: none; }
        QMenu { background: #13263a; border: 1px solid #1f3a57; }
        QMenu::item:selected { background: #0f83d2; color: white; }
        QPushButton { padding: 9px 18px; border-radius: 10px; background: #1c3550; border: 1px solid #25476b; }
        QPushButton:hover { background: #23446a; }
        QPushButton#run { background: #0f83d2; color: white; font-weight: bold; border: 0; }
        QPushButton#run:hover { background: #3daefc; }
        QProgressBar { background: #0d1b2a; border: 0; border-radius: 4px; }
        QProgressBar::chunk { background: #3daefc; border-radius: 4px; }
        QListWidget { background: transparent; border: 0; padding: 0; }
        QListWidget::item { padding: 6px; border-radius: 8px; }
        QListWidget::item:selected { background: #1c3550; color: #e3effa; }
    """)


def parse_args(argv):
    tray = "--tray" in argv
    files = []
    if "--send" in argv:
        files = [os.path.abspath(a) for a in argv[argv.index("--send") + 1:] if not a.startswith("--")]
    return tray, files


def hand_over(message):
    """Gives a request to the PixyXend already running. True when it took it."""
    sock = QLocalSocket()
    sock.connectToServer(SERVER_NAME)
    if not sock.waitForConnected(1500):
        return False
    sock.write(json.dumps(message).encode("utf-8"))
    sock.flush()
    sock.waitForBytesWritten(1500)
    sock.disconnectFromServer()
    return True


def main():
    if sys.stdout is None:  # pythonw: keep a log next to the app
        sys.stdout = sys.stderr = open(os.path.join(LOG_DIR, "pixyxend.log"), "a", encoding="utf-8", buffering=1)

    def excepthook(t, v, tb):
        traceback.print_exception(t, v, tb)
        try:
            QMessageBox.critical(None, APP_NAME, "".join(traceback.format_exception_only(t, v)))
        except Exception:
            pass
    sys.excepthook = excepthook

    if sys.platform == "win32":
        ctypes.windll.shell32.SetCurrentProcessExplicitAppUserModelID("PixyXend.App")
    tray, files = parse_args(sys.argv[1:])
    app = QApplication(sys.argv)
    app.setApplicationName(APP_NAME)
    app.setQuitOnLastWindowClosed(False)

    # One instance only (two copies would both connect to the phone): later launches hand over
    # their files (Explorer › Enviar a) or just bring the running window up.
    lock = QLockFile(os.path.join(LOG_DIR, "pixyxend.lock"))
    lock.setStaleLockTime(0)
    if not lock.tryLock(100):
        msg = {"send": files} if files else ({} if tray else {"show": True})
        if msg:
            for _ in range(10):  # the running copy may still be starting
                if hand_over(msg):
                    break
                QTimer.singleShot(300, app.quit)
                app.exec()
        sys.exit(0)
    app._lock = lock

    dark_palette(app)
    icon = QIcon(os.path.join(APP_DIR, "icon.ico"))
    app.setWindowIcon(icon)
    w = Main(icon)

    server = QLocalServer()
    QLocalServer.removeServer(SERVER_NAME)
    server.listen(SERVER_NAME)

    def on_client():
        conn = server.nextPendingConnection()
        buf = bytearray()

        def read():
            buf.extend(bytes(conn.readAll()))

        def done():
            try:
                msg = json.loads(bytes(buf).decode("utf-8"))
            except Exception:
                return
            if msg.get("send"):
                w.send_paths(msg["send"])
            elif msg.get("show"):
                w.bring_up()
        conn.readyRead.connect(read)
        conn.disconnected.connect(done)
    server.newConnection.connect(on_client)
    app._server = server

    if not tray:
        w.show()
    if files:
        w.send_paths(files)
    QTimer.singleShot(1500, lambda: ensure_shortcuts(w.settings))
    sys.exit(app.exec())


if __name__ == "__main__":
    main()
