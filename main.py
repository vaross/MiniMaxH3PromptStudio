import base64
import io
import json
import os
import shutil
import sys
import threading
import uuid
from datetime import datetime, timedelta
from functools import lru_cache
from pathlib import Path

import requests
from PIL import Image, ImageOps
from PySide6.QtCore import QObject, QPoint, QSize, Qt, QTimer, Signal
from PySide6.QtGui import QColor, QIcon, QImage, QPainter, QPen, QPixmap, QTextCursor
from PySide6.QtWidgets import (
    QAbstractItemView,
    QApplication,
    QFileDialog,
    QFrame,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QListWidget,
    QListWidgetItem,
    QMainWindow,
    QMessageBox,
    QPlainTextEdit,
    QPushButton,
    QRadioButton,
    QScrollArea,
    QSizePolicy,
    QTabWidget,
    QVBoxLayout,
    QWidget,
    QComboBox,
    QDialog,
    QDialogButtonBox,
    QButtonGroup,
    QSplitter,
)


# 127.0.0.1 evita los ~2 s que Windows pierde probando "localhost" por IPv6
OLLAMA_URL = "http://127.0.0.1:11434"
OLLAMA_URL_CLOUD = os.getenv("MODAL_OLLAMA_URL", "https://vilchesdiaz-alvaro--agente-minimax-h3-fastapi-app.modal.run")
OLLAMA_TIMEOUT_NORMAL = 600  # 10 minutos
OLLAMA_TIMEOUT_HEAVY = 1800  # 30 minutos
HISTORY_MAX_ENTRIES = 200
MAX_CLIPS = 10
CLIP_DURATIONS = range(5, 16)  # segundos

# id: (etiqueta, descripción, temperatura, instrucción). "equilibrada" deja los valores del modelo.
DEFAULT_CREATIVITY = "equilibrada"
CREATIVITY_LEVELS = {
    "fiel": (
        "Fiel al texto",
        "Se ciñe a lo que escribes y no inventa elementos.",
        0.3,
        "Stay strictly faithful to the user's text and images. Do not invent characters, actions, objects, dialogue "
        "or plot events; only add the minimum technical detail the format requires.",
    ),
    "equilibrada": ("Equilibrada", "Completa los detalles que falten sin cambiar tu idea.", None, ""),
    "creativa": (
        "Creativa",
        "Aporta ideas propias de cámara, ambiente y acción.",
        1.0,
        "Be creative: keep the user's core idea, and enrich it with original details, expressive camera work, "
        "atmosphere and secondary actions.",
    ),
    "muy_creativa": (
        "Muy creativa",
        "Usa tu idea como punto de partida y se toma libertades.",
        1.2,
        "Be highly creative: treat the user's text as a starting point and take bold, surprising decisions about "
        "staging, visual style, camera and story beats, while keeping the main subject and intent recognizable.",
    ),
}
# num_predict -1 = sin límite de tokens de salida, evita que Ollama corte respuestas largas
OLLAMA_OPTIONS = {"num_predict": -1, "num_ctx": 32768}
# El tiempo de lectura de una imagen crece con sus píxeles; por encima de esto se reduce antes de enviarla
MODEL_IMAGE_MAX_PIXELS = 1024 * 1024
IMAGE_EXTENSIONS = {".png", ".jpg", ".jpeg", ".bmp", ".webp"}


def get_app_data_dir():
    folder = Path(os.getenv("APPDATA") or Path.home()) / "MiniMaxPromptStudio"
    folder.mkdir(parents=True, exist_ok=True)
    return folder


def load_json_list(path):
    try:
        with open(path, "r", encoding="utf-8") as f:
            data = json.load(f)
        return data if isinstance(data, list) else []
    except (OSError, ValueError):
        return []


def save_json(path, data):
    """Escribe en un temporal y lo renombra, para no corromper el archivo si se corta a medias."""
    temp_path = path.with_name(path.name + ".tmp")
    try:
        with open(temp_path, "w", encoding="utf-8") as f:
            json.dump(data, f, ensure_ascii=False, indent=2)
        os.replace(temp_path, path)
    except OSError:
        pass


def get_cloud_key_path():
    return get_app_data_dir() / "cloud_key.json"


def load_cloud_key():
    """Proxy Token de Modal como (id, secreto); las variables de entorno tienen prioridad."""
    key, secret = os.getenv("MODAL_PROXY_KEY", ""), os.getenv("MODAL_PROXY_SECRET", "")
    if key and secret:
        return key, secret
    try:
        with open(get_cloud_key_path(), "r", encoding="utf-8") as f:
            data = json.load(f)
        return str(data.get("key", "")), str(data.get("secret", ""))
    except (OSError, ValueError, AttributeError):
        return "", ""


def get_minimax_history_path():
    return get_app_data_dir() / "minimax_history.json"


def get_minimax_history_images_dir():
    folder = get_app_data_dir() / "history_images"
    folder.mkdir(exist_ok=True)
    return folder


def load_minimax_history():
    return load_json_list(get_minimax_history_path())


def save_minimax_history(entries):
    save_json(get_minimax_history_path(), entries)


def run_in_background(target):
    """Hilo daemon: no impide cerrar la aplicación aunque haya una petición en curso."""
    threading.Thread(target=target, daemon=True).start()


@lru_cache(maxsize=256)
def _load_thumbnail(path, _mtime_ns, size):
    with Image.open(path) as image:
        # Reducir antes de convertir evita decodificar los JPEG a resolución completa
        if image.mode not in ("RGB", "RGBA", "L"):
            image = image.convert("RGBA")
        image.thumbnail(size)
        image = image.convert("RGBA")
    data = image.tobytes("raw", "RGBA")
    return QImage(data, image.width, image.height, image.width * 4, QImage.Format_RGBA8888).copy()


def encode_image_for_model(path, max_pixels=MODEL_IMAGE_MAX_PIXELS):
    """Imagen en base64, reducida a max_pixels y con la orientación EXIF ya aplicada."""
    with open(path, "rb") as f:
        data = f.read()
    with Image.open(io.BytesIO(data)) as image:
        pixels = image.width * image.height
        rotated = image.getexif().get(0x0112, 1) != 1
        if pixels > max_pixels or rotated:
            image_format = image.format
            image = ImageOps.exif_transpose(image)
            has_alpha = image.mode in ("RGBA", "LA", "PA") or "transparency" in image.info
            image = image.convert("RGBA" if has_alpha else "RGB")
            if pixels > max_pixels:
                scale = (max_pixels / pixels) ** 0.5
                size = (max(1, int(image.width * scale)), max(1, int(image.height * scale)))
                image = image.resize(size, Image.Resampling.LANCZOS)
            buffer = io.BytesIO()
            if has_alpha or image_format == "PNG":
                image.save(buffer, "PNG")
            else:
                image.save(buffer, "JPEG", quality=92)
            data = buffer.getvalue()
    return base64.b64encode(data).decode("ascii")


def local_files_from_event(event):
    paths = (url.toLocalFile() for url in event.mimeData().urls())
    return [path for path in paths if path and os.path.isfile(path)]


def build_minimax_prompt(general_text, clips, duration, creativity=DEFAULT_CREATIVITY):
    """Compone la petición al agente.

    `clips` es una lista de (texto, segundos); vacía = un solo clip descrito en general_text
    con la duración `duration`. Una duración 0 deja que decida el modelo.
    """
    instruction = CREATIVITY_LEVELS[creativity][3]
    if instruction:
        instruction = (
            f"Creative freedom: {instruction} "
            "Always preserve exactly any dialogue or on-screen text the user provides.\n\n"
        )
    if not clips:
        return (
            "Act as an expert prompt engineer for MiniMax H3. "
            "Generate a final prompt in English only, with high quality, clarity, completeness, and production-ready structure. "
            "Combine all information from the provided text and images. "
            "Include context, objective, tone, constraints, output format, and relevant visual details. "
            "Return only the final prompt in English, without explanations, notes, or extra commentary.\n\n"
            + instruction
            + (f"Video duration: {duration} seconds\n\n" if duration else "")
            + f"User text:\n{general_text or 'No text was provided.'}"
        )

    sections = "\n\n".join(
        f"Clip {number}{f' (duration: {seconds} seconds)' if seconds else ''}:\n"
        f"{text or 'No specific text. Develop it as a logical continuation of the overall idea.'}"
        for number, (text, seconds) in enumerate(clips, start=1)
    )
    return (
        "Act as an expert prompt engineer for MiniMax H3. "
        f"Generate exactly {len(clips)} complete, distinct and sequential prompts in English only, one per clip and in order, "
        "with high quality, clarity, completeness, and production-ready structure. "
        "Label them '--- Prompt 1 ---', '--- Prompt 2 ---' and so on. "
        "From the second prompt onwards, write \"Continue seamlessly from the previous clip\" "
        "immediately after [Shot 1]. "
        "Each prompt must follow the text of its own clip; the general context and the images apply to all of them. "
        "Clips may have different durations: fit the shots and timestamps of each prompt to the duration of its own clip. "
        "Keep characters, clothing, environment and lighting consistent across all prompts. "
        "Return only the labelled prompts, without explanations, notes, or extra commentary.\n\n"
        + instruction
        + f"General context:\n{general_text or 'No general context was provided.'}\n\n{sections}"
    )


def format_timestamp_european(ts_iso):
    try:
        dt = datetime.fromisoformat(ts_iso)
        return dt.strftime("%d/%m/%Y %H:%M:%S")
    except Exception:
        return ts_iso


def history_day_label(day):
    today = datetime.now().date()
    if day == today:
        return "Hoy"
    if day == today - timedelta(days=1):
        return "Ayer"
    return day.strftime("%d/%m/%Y")

CSS = """
QMainWindow {
    background: qlineargradient(x1:0, y1:0, x2:1, y2:1, stop:0 #eef7ff, stop:0.4 #fdf2ff, stop:1 #f3f6ff);
    color: #111827;
}

QWidget {
    color: #111827;
    font-family: "Segoe UI";
}

QTabWidget::pane {
    border: 1px solid #E2E8F0;
    background: transparent;
    border-radius: 18px;
}

QTabBar::tab {
    background: #E5ECFF;
    color: #334155;
    border: 1px solid #D7E5FF;
    border-bottom: none;
    border-top-left-radius: 12px;
    border-top-right-radius: 12px;
    padding: 10px 18px;
    margin-right: 6px;
    font-weight: 700;
}

QTabBar::tab:selected {
    background: #FFFFFF;
    color: #0F172A;
}

QFrame#card {
    background: rgba(255,255,255,0.94);
    border: 1px solid #DDEBFF;
    border-radius: 18px;
}

QFrame#panel {
    background: qlineargradient(x1:0, y1:0, x2:1, y2:1, stop:0 #f8fbff, stop:1 #f3f0ff);
    border: 1px dashed #B9CFFF;
    border-radius: 16px;
}

QFrame#drop-zone {
    background: qlineargradient(x1:0, y1:0, x2:1, y2:1, stop:0 #edf7ff, stop:1 #f4f0ff);
    border: 2px dashed #8AB4FF;
    border-radius: 18px;
}

QLabel#section-title {
    color: #0F172A;
    font-size: 14px;
    font-weight: 700;
}

QLabel#field-label {
    color: #475569;
    font-size: 12px;
    font-weight: 600;
}

QLabel#preview-empty {
    color: #64748B;
    font-size: 12px;
    font-weight: 600;
}

QPushButton {
    background: #EEF4FF;
    color: #0F172A;
    border: 1px solid #D9E5FF;
    border-radius: 10px;
    padding: 8px 16px;
    font-weight: 600;
}

QPushButton:hover {
    background: #E1EBFF;
}

QPushButton:pressed {
    background: #D4E2FF;
}

QPushButton:disabled, QPushButton#danger-button:disabled, QPushButton#primary-button:disabled {
    background: #F1F5F9;
    color: #94A3B8;
    border: 1px solid #E2E8F0;
}

QPushButton#primary-button {
    background: qlineargradient(x1:0, y1:0, x2:1, y2:0, stop:0 #ff8a65, stop:0.45 #ff6b6b, stop:1 #7c4dff);
    color: #FFFFFF;
    border: none;
}

QPushButton#primary-button:hover {
    background: qlineargradient(x1:0, y1:0, x2:1, y2:0, stop:0 #ff7c52, stop:0.45 #ff5d5d, stop:1 #6d42f2);
}

QPushButton#danger-button {
    background: #fff1f2;
    color: #be123c;
    border: 1px solid #fecdd3;
}

QPushButton#danger-button:hover {
    background: #ffe4e6;
}

QComboBox, QPlainTextEdit, QTextEdit, QLineEdit {
    background: #FFFFFF;
    border: 1px solid #D9E3FF;
    border-radius: 12px;
    padding: 8px 10px;
    color: #111827;
    selection-background-color: #BFDBFE;
}

QComboBox {
    min-height: 22px;
    padding-right: 30px;
}

QComboBox#compact-combo {
    min-height: 16px;
    padding: 3px 28px 3px 8px;
    border-radius: 8px;
    font-size: 12px;
}

QComboBox:hover, QComboBox:focus, QPlainTextEdit:focus {
    border: 1px solid #8AB4FF;
}

QComboBox:disabled {
    background: #F1F5F9;
    color: #94A3B8;
}

QComboBox::drop-down {
    border: none;
    width: 30px;
}

QComboBox QAbstractItemView {
    background: #FFFFFF;
    border: 1px solid #D9E3FF;
    selection-background-color: #E1EBFF;
    selection-color: #0F172A;
}

QSplitter::handle, QWidget#history-container, QWidget#clips-container {
    background: transparent;
}

QRadioButton {
    spacing: 8px;
    color: #1F2937;
}

QScrollArea {
    border: none;
    background: transparent;
}

QLabel#drop-title {
    color: #4F46E5;
    font-weight: 700;
    font-size: 13px;
}

QPushButton#accordion-header {
    background: #EEF4FF;
    border: 1px solid #D9E5FF;
    border-radius: 10px;
    text-align: left;
    padding: 8px 12px;
    font-weight: 700;
    color: #1E293B;
}

QPushButton#accordion-header:hover {
    background: #E1EBFF;
}

QFrame#history-entry {
    background: #FFFFFF;
    border: 1px solid #E2E8F0;
    border-radius: 12px;
}

QFrame#history-entry:hover {
    background: #F8FAFF;
    border: 1px solid #C7D9FF;
}

QLabel#history-timestamp {
    color: #6366F1;
    font-size: 11px;
    font-weight: 700;
}

QLabel#history-preview {
    color: #1F2937;
    font-size: 12px;
}

QPushButton#favorite-button {
    background: transparent;
    border: none;
    color: #F59E0B;
    font-size: 15px;
    padding: 0px;
}

QPushButton#favorite-button:hover {
    background: #FFF7E6;
    border-radius: 8px;
}
"""


class ArrowComboBox(QComboBox):
    """QComboBox con flecha propia: la hoja de estilos elimina la nativa."""

    def paintEvent(self, event):
        super().paintEvent(event)
        painter = QPainter(self)
        painter.setRenderHint(QPainter.Antialiasing)
        painter.setPen(QPen(QColor("#4F46E5" if self.isEnabled() else "#94A3B8"), 2, Qt.SolidLine, Qt.RoundCap, Qt.RoundJoin))
        x, y = self.width() - 18, self.height() // 2 + 2
        painter.drawPolyline([QPoint(x - 4, y - 4), QPoint(x, y), QPoint(x + 4, y - 4)])


class ClipField(QWidget):
    """Cuadro de texto con su título y su propia duración."""

    def __init__(self, title, parent=None):
        super().__init__(parent)
        layout = QVBoxLayout(self)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(4)

        header = QHBoxLayout()
        self.title = QLabel(title)
        self.title.setObjectName("field-label")
        self.duration = ArrowComboBox()
        self.duration.setObjectName("compact-combo")
        self.duration.setToolTip("Duración del clip")
        self.duration.addItem("Duración auto", 0)
        for seconds in CLIP_DURATIONS:
            self.duration.addItem(f"{seconds} s", seconds)
        header.addWidget(self.title, 1)
        header.addWidget(self.duration)
        layout.addLayout(header)

        self.text = QPlainTextEdit()
        self.text.setTabChangesFocus(True)
        self.text.setMinimumHeight(90)
        layout.addWidget(self.text, 1)

    def value(self):
        return self.text.toPlainText().strip(), self.duration.currentData()

    def set_value(self, text, seconds):
        self.text.setPlainText(text)
        self.duration.setCurrentIndex(max(self.duration.findData(seconds), 0))


class CloudKeyDialog(QDialog):
    """Pide el Proxy Token de Modal que protege el modelo en la nube."""

    def __init__(self, key="", secret="", parent=None):
        super().__init__(parent)
        self.setWindowTitle("Clave de acceso a la nube")
        self.setMinimumWidth(440)
        layout = QVBoxLayout(self)
        layout.setContentsMargins(18, 18, 18, 18)
        layout.setSpacing(8)
        info = QLabel("Introduce el Proxy Token de Modal. Se guarda solo en este equipo.")
        info.setWordWrap(True)
        layout.addWidget(info)
        self.key_input = QLineEdit(key)
        self.key_input.setPlaceholderText("wk-...")
        self.secret_input = QLineEdit(secret)
        self.secret_input.setPlaceholderText("ws-...")
        self.secret_input.setEchoMode(QLineEdit.Password)
        for text, field in (("ID del token (Modal-Key)", self.key_input), ("Secreto (Modal-Secret)", self.secret_input)):
            field_label = QLabel(text)
            field_label.setObjectName("field-label")
            layout.addWidget(field_label)
            layout.addWidget(field)
        buttons = QDialogButtonBox()
        self.save_button = buttons.addButton("Guardar", QDialogButtonBox.AcceptRole)
        self.save_button.setObjectName("primary-button")
        buttons.addButton("Cancelar", QDialogButtonBox.RejectRole)
        buttons.accepted.connect(self.accept)
        buttons.rejected.connect(self.reject)
        layout.addWidget(buttons)
        for field in (self.key_input, self.secret_input):
            field.textChanged.connect(self._update_save_button)
        self._update_save_button()

    def values(self):
        return self.key_input.text().strip(), self.secret_input.text().strip()

    def _update_save_button(self):
        self.save_button.setEnabled(all(self.values()))


class ImagePreviewLabel(QLabel):
    """Muestra una imagen ajustada siempre al espacio disponible."""

    def __init__(self, text="", parent=None):
        super().__init__(text, parent)
        self._source = QPixmap()

    def set_image(self, pixmap):
        self._source = pixmap
        self._update_scaled()

    def _update_scaled(self):
        if not self._source.isNull():
            self.setPixmap(self._source.scaled(self.size(), Qt.KeepAspectRatio, Qt.SmoothTransformation))

    def resizeEvent(self, event):
        super().resizeEvent(event)
        self._update_scaled()


class ImageDropZone(QFrame):
    dropped = Signal(list)

    def __init__(self, parent=None):
        super().__init__(parent)
        self.setObjectName("drop-zone")
        self.setAcceptDrops(True)
        self.setMinimumHeight(120)

    def dragEnterEvent(self, event):
        if event.mimeData().hasUrls():
            event.acceptProposedAction()

    def dragMoveEvent(self, event):
        if event.mimeData().hasUrls():
            event.acceptProposedAction()

    def dropEvent(self, event):
        paths = local_files_from_event(event)
        if paths:
            self.dropped.emit(paths)
            event.acceptProposedAction()


class GalleryImageTile(QWidget):
    """Single thumbnail tile used by the image gallery, with no filename shown."""

    removed = Signal(str)

    TILE_SIZE = (112, 96)

    def __init__(self, path, pixmap, parent=None):
        super().__init__(parent)
        self.path = path
        width, height = self.TILE_SIZE
        self.setFixedSize(width, height)

        self.thumb = QLabel(self)
        self.thumb.setGeometry(0, 0, width, height)
        self.thumb.setAlignment(Qt.AlignCenter)
        self.thumb.setPixmap(pixmap)
        self.thumb.setStyleSheet(
            "border: 1px solid #dfe8ff; border-radius: 10px; background: #f8fbff;"
        )

        self.remove_btn = QPushButton("X", self)
        self.remove_btn.setObjectName("danger-button")
        self.remove_btn.setFixedSize(20, 20)
        self.remove_btn.move(width - 22, 2)
        self.remove_btn.setStyleSheet(
            "QPushButton { padding: 0px; font-size: 10px; font-weight: 700; border-radius: 10px; }"
        )
        self.remove_btn.setCursor(Qt.PointingHandCursor)
        self.remove_btn.clicked.connect(lambda: self.removed.emit(self.path))

    def sizeHint(self):
        return QSize(*self.TILE_SIZE)


class FileDropList(QListWidget):
    """Lista que acepta archivos arrastrados y permite reordenar sus elementos."""

    filesDropped = Signal(list)
    orderChanged = Signal()

    def __init__(self, parent=None):
        super().__init__(parent)
        self.setAcceptDrops(True)
        self.setDragEnabled(True)
        self.setDragDropMode(QAbstractItemView.InternalMove)
        self.setDefaultDropAction(Qt.MoveAction)
        self.setSelectionMode(QAbstractItemView.SingleSelection)
        self.model().rowsMoved.connect(lambda *_: self.orderChanged.emit())

    def dragEnterEvent(self, event):
        if event.mimeData().hasUrls():
            event.acceptProposedAction()
        else:
            super().dragEnterEvent(event)

    def dragMoveEvent(self, event):
        if event.mimeData().hasUrls():
            event.acceptProposedAction()
        else:
            super().dragMoveEvent(event)

    def dropEvent(self, event):
        if event.mimeData().hasUrls():
            paths = local_files_from_event(event)
            if paths:
                self.filesDropped.emit(paths)
            event.acceptProposedAction()
        else:
            super().dropEvent(event)


class ReorderableImageList(FileDropList):
    """Gallery-style image preview grid that accepts dropped files and supports drag-to-reorder."""

    def __init__(self, parent=None):
        super().__init__(parent)
        self.setObjectName("drop-zone")
        self.setViewMode(QListWidget.IconMode)
        self.setMovement(QListWidget.Snap)
        self.setResizeMode(QListWidget.Adjust)
        self.setFlow(QListWidget.LeftToRight)
        self.setWrapping(True)
        self.setUniformItemSizes(True)
        self.setGridSize(QSize(122, 106))
        self.setSpacing(6)
        self.setMinimumHeight(150)
        self.setMaximumHeight(320)
        self.setFrameShape(QFrame.NoFrame)

    def paintEvent(self, event):
        super().paintEvent(event)
        if self.count() == 0:
            painter = QPainter(self.viewport())
            painter.setPen(QColor("#64748B"))
            painter.drawText(
                self.viewport().rect().adjusted(16, 16, -16, -16),
                Qt.AlignCenter | Qt.TextWordWrap,
                "Arrastra imágenes aquí o usa \"Cargar imágenes\"",
            )


class OllamaWorker(QObject):
    finished = Signal(str)
    failed = Signal(str)
    chunk = Signal(str)
    status = Signal(str)

    def __init__(self, model_name, prompt, image_paths, timeout, url, is_cloud, cloud_key=("", ""), temperature=None):
        super().__init__()
        self.stop_requested = False
        self.model_name = model_name
        self.prompt = prompt
        self.image_paths = image_paths
        self.timeout = timeout
        self.url = url
        self.is_cloud = is_cloud
        self.cloud_key = cloud_key
        self.options = dict(OLLAMA_OPTIONS)
        if temperature is not None:
            self.options["temperature"] = temperature

    def request_stop(self):
        # El hilo cierra la conexión al recibir el siguiente dato; cerrarla desde
        # aquí podría bloquear la interfaz mientras el otro hilo está leyendo.
        self.stop_requested = True
        self.blockSignals(True)

    def run(self):
        try:
            images = []
            if self.image_paths:
                self.status.emit(f"Preparando {len(self.image_paths)} imagen(es)...")
            for image_path in self.image_paths:
                images.append(encode_image_for_model(image_path))
            if self.stop_requested:
                return
            text = self._run_cloud(images) if self.is_cloud else self._run_local(images)
            if not self.stop_requested:
                self.finished.emit(text.strip())
        except Exception as exc:
            self.failed.emit(str(exc))

    def _run_local(self, images):
        payload = {
            "model": self.model_name,
            "messages": [{"role": "user", "content": self.prompt, "images": images}],
            "stream": True,
            "options": self.options,
        }
        self.status.emit(f"Conectando con el modelo '{self.model_name}'...")
        parts = []
        with requests.post(f"{self.url}/api/chat", json=payload, timeout=self.timeout, stream=True) as response:
            response.raise_for_status()
            self.status.emit("Generando respuesta...")
            for line in response.iter_lines():
                if self.stop_requested:
                    return ""
                if not line:
                    continue
                try:
                    body = json.loads(line)
                except ValueError:
                    continue
                if body.get("error"):
                    raise ValueError(body["error"])
                delta = body.get("message", {}).get("content", "")
                if delta:
                    parts.append(delta)
                    self.chunk.emit(delta)
                if body.get("done"):
                    break
        if not parts:
            raise ValueError("La respuesta de Ollama no tiene el formato esperado.")
        return "".join(parts)

    @staticmethod
    def _check_cloud_access(response):
        if response.status_code in (401, 403):
            raise ValueError(
                "La nube ha rechazado la clave de acceso. Revísala en \"Clave de acceso a la nube\", debajo del modelo, "
                "y comprueba en Modal que está autorizada para el entorno \"main\"."
            )

    def _run_cloud(self, images):
        payload = {"prompt": self.prompt, "images": images, "options": self.options}
        self.status.emit(f"Conectando con el modelo '{self.model_name}' en la nube...")
        key, secret = self.cloud_key
        headers = {"Modal-Key": key, "Modal-Secret": secret}
        # Con la clave rechazada, Modal corta los envíos grandes y solo se vería un error de conexión.
        # Se comprueba antes con una petición sin imágenes, que no arranca la GPU.
        self._check_cloud_access(requests.get(f"{self.url}/", headers=headers, timeout=120))
        if self.stop_requested:
            return ""
        response = requests.post(f"{self.url}/generar", json=payload, headers=headers, timeout=self.timeout)
        self._check_cloud_access(response)
        response.raise_for_status()
        try:
            result = response.json()
        except ValueError:
            result = response.text

        if isinstance(result, dict):
            if result.get("error"):
                raise ValueError(result["error"])
            text = result.get("response") or result.get("text") or ""
            done_reason = result.get("done_reason")
            eval_count = result.get("eval_count")
            if done_reason:
                self.status.emit(
                    f"La nube finalizó por: {done_reason}"
                    + (f" ({eval_count} tokens generados)." if eval_count is not None else ".")
                )
        else:
            text = str(result)
        if not text:
            raise ValueError("La respuesta de la nube no tiene el formato esperado.")
        return text


class CollapsibleSection(QWidget):
    """Accordion-style section with a toggleable header used to group history by day."""

    def __init__(self, title, populate, expanded=True, parent=None):
        super().__init__(parent)
        self._title = title
        self._populate = populate  # se ejecuta la primera vez que se despliega

        layout = QVBoxLayout(self)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(0)

        self.toggle_btn = QPushButton()
        self.toggle_btn.setObjectName("accordion-header")
        self.toggle_btn.setCheckable(True)
        self.toggle_btn.setChecked(expanded)
        self.toggle_btn.setCursor(Qt.PointingHandCursor)
        self.toggle_btn.clicked.connect(self._on_toggle)
        layout.addWidget(self.toggle_btn)

        self.content = QWidget()
        self.content_layout = QVBoxLayout(self.content)
        self.content_layout.setContentsMargins(6, 6, 6, 10)
        self.content_layout.setSpacing(6)
        self.content.setVisible(expanded)
        layout.addWidget(self.content)

        if expanded:
            self._ensure_populated()
        self._update_header_text()

    def _ensure_populated(self):
        if self._populate:
            populate, self._populate = self._populate, None
            populate(self)

    def _update_header_text(self):
        arrow = "▾" if self.toggle_btn.isChecked() else "▸"
        self.toggle_btn.setText(f"{arrow}  {self._title}")

    def _on_toggle(self):
        expanded = self.toggle_btn.isChecked()
        if expanded:
            self._ensure_populated()
        self.content.setVisible(expanded)
        self._update_header_text()

    def add_widget(self, widget):
        self.content_layout.addWidget(widget)


class HistoryEntryWidget(QFrame):
    """Single row inside the history accordion, with favorite and delete actions."""

    clicked = Signal(str)
    deleteRequested = Signal(str)
    favoriteToggled = Signal(str, bool)

    def __init__(self, entry, parent=None):
        super().__init__(parent)
        self.entry_id = entry.get("id")
        self._favorite = bool(entry.get("favorite", False))
        self.setObjectName("history-entry")
        self.setCursor(Qt.PointingHandCursor)

        layout = QHBoxLayout(self)
        layout.setContentsMargins(10, 8, 8, 8)
        layout.setSpacing(8)

        text_col = QVBoxLayout()
        text_col.setSpacing(2)

        timestamp_label = QLabel(format_timestamp_european(entry.get("timestamp", "")))
        timestamp_label.setObjectName("history-timestamp")
        text_col.addWidget(timestamp_label)

        clips = entry.get("clips") or []
        preview = entry.get("input", "").strip() or next((text for text in clips if text), "")
        preview = preview.replace("\n", " ")
        if len(preview) > 60:
            preview = preview[:60] + "…"
        if not preview:
            preview = "(sin texto de entrada)"
        if clips:
            preview += f"  [{len(clips)} clips]"
        image_count = len(entry.get("images", []))
        if image_count:
            preview += f"  [{image_count} img]"
        preview_label = QLabel(preview)
        preview_label.setWordWrap(True)
        preview_label.setObjectName("history-preview")
        text_col.addWidget(preview_label)

        layout.addLayout(text_col, 1)

        self.fav_btn = QPushButton("★" if self._favorite else "☆")
        self.fav_btn.setObjectName("favorite-button")
        self.fav_btn.setFixedWidth(30)
        self.fav_btn.setCursor(Qt.PointingHandCursor)
        self.fav_btn.clicked.connect(self._on_favorite_clicked)
        layout.addWidget(self.fav_btn)

        del_btn = QPushButton("X")
        del_btn.setObjectName("danger-button")
        del_btn.setFixedSize(30, 30)
        del_btn.setStyleSheet(
            "QPushButton { padding: 0px; font-size: 12px; font-weight: 700; }"
        )
        del_btn.setCursor(Qt.PointingHandCursor)
        del_btn.clicked.connect(lambda: self.deleteRequested.emit(self.entry_id))
        layout.addWidget(del_btn)

    def _on_favorite_clicked(self):
        self._favorite = not self._favorite
        self.fav_btn.setText("★" if self._favorite else "☆")
        self.favoriteToggled.emit(self.entry_id, self._favorite)

    def mousePressEvent(self, event):
        self.clicked.emit(self.entry_id)
        super().mousePressEvent(event)


class ModernApp(QMainWindow):
    connection_checked = Signal(str)

    def __init__(self):
        super().__init__()
        self.selected_minimax_images = []
        self.selected_vision_image = ""
        self.minimax_history = load_minimax_history()
        self.setWindowTitle("MiniMax + Vision Studio")
        self.resize(1400, 900)
        self.setMinimumSize(1024, 768)
        self.setStyleSheet(CSS)
        self._set_window_icon()

        self._active_task = None  # (destino, worker)

        self.tabs = QTabWidget(self)
        self.tabs.setDocumentMode(True)
        self.tabs.addTab(self._build_minimax_tab(), "MiniMax H3")
        self.tabs.addTab(self._build_vision_tab(), "Descripción visual")
        self.setCentralWidget(self.tabs)

        self.current_busy_text = ""
        self.spinner_frames = ["⠋", "⠙", "⠹", "⠸", "⠼", "⠴", "⠦", "⠧", "⠇", "⠏"]
        self.spinner_index = 0
        self.busy_spinner_label = QLabel("")
        self.busy_spinner_label.setVisible(False)
        self.busy_spinner_label.setStyleSheet("QLabel { color: #7c3aed; font-weight: 700; font-size: 12px; }")
        self.statusBar().addPermanentWidget(self.busy_spinner_label)
        self.spinner_timer = QTimer(self)
        self.spinner_timer.timeout.connect(self._animate_spinner)
        self.statusBar().showMessage("Comprobando conexión con Ollama...")
        # Lo que se bloquea durante una generación; "Parar" sigue activo
        self._busy_widgets = [
            self.minimax_clip_count, self.minimax_creativity, self.btn_cloud_key, self.minimax_clips_container, self.minimax_model, self.minimax_preview_list,
            self.btn_minimax_images, self.btn_minimax_clear, self.btn_minimax_generate,
            self.minimax_history_container,
            self.vision_model, self.vision_prompt, self.btn_vision_generate,
        ]
        self.connection_checked.connect(self._handle_connection_checked)
        QTimer.singleShot(250, self.check_connection)

    def _set_window_icon(self):
        icon_path = Path(__file__).with_name("app_icon.ico")
        if icon_path.exists():
            self.setWindowIcon(QIcon(str(icon_path)))

    def _build_minimax_tab(self):
        container = QWidget()
        main_layout = QVBoxLayout(container)
        main_layout.setContentsMargins(12, 12, 12, 12)
        main_layout.setSpacing(12)

        splitter = QSplitter(Qt.Horizontal)
        splitter.setCollapsible(0, False)
        splitter.setCollapsible(1, False)
        splitter.setCollapsible(2, False)

        left_card = QFrame()
        left_card.setObjectName("card")
        left_layout = QVBoxLayout(left_card)
        left_layout.setContentsMargins(18, 18, 18, 18)
        left_layout.setSpacing(12)

        label = QLabel("Texto de entrada")
        label.setObjectName("section-title")
        left_layout.addWidget(label)

        self.minimax_clip_count = ArrowComboBox()
        for number in range(1, MAX_CLIPS + 1):
            self.minimax_clip_count.addItem("1 clip" if number == 1 else f"{number} clips", number)
        self.minimax_creativity = ArrowComboBox()
        for level, (label_text, description, _, _) in CREATIVITY_LEVELS.items():
            self.minimax_creativity.addItem(label_text, level)
            self.minimax_creativity.setItemData(self.minimax_creativity.count() - 1, description, Qt.ToolTipRole)
        self.minimax_creativity.currentIndexChanged.connect(self._update_creativity_tooltip)
        self.minimax_creativity.setCurrentIndex(self.minimax_creativity.findData(DEFAULT_CREATIVITY))

        clip_row = QHBoxLayout()
        clip_row.setSpacing(8)
        for text, combo in (("Número de clips", self.minimax_clip_count), ("Creatividad", self.minimax_creativity)):
            column = QVBoxLayout()
            column.setSpacing(4)
            field_label = QLabel(text)
            field_label.setObjectName("field-label")
            column.addWidget(field_label)
            column.addWidget(combo)
            clip_row.addLayout(column, 1)
        left_layout.addLayout(clip_row)

        self.minimax_clips_container = QWidget()
        self.minimax_clips_container.setObjectName("clips-container")
        clips_layout = QVBoxLayout(self.minimax_clips_container)
        clips_layout.setContentsMargins(0, 0, 0, 0)
        clips_layout.setSpacing(6)

        self.minimax_general_field = ClipField("Descripción")
        self.minimax_input = self.minimax_general_field.text
        clips_layout.addWidget(self.minimax_general_field, 1)

        # Se crean una vez y se muestran u ocultan, para no perder texto al bajar el número
        self.minimax_clip_fields = []
        for number in range(1, MAX_CLIPS + 1):
            field = ClipField(f"Clip {number}")
            field.text.setPlaceholderText(f"Qué ocurre en el clip {number}...")
            clips_layout.addWidget(field, 1)
            self.minimax_clip_fields.append(field)

        self.minimax_clips_scroll = QScrollArea()
        self.minimax_clips_scroll.setWidgetResizable(True)
        self.minimax_clips_scroll.setFrameShape(QFrame.NoFrame)
        self.minimax_clips_scroll.setHorizontalScrollBarPolicy(Qt.ScrollBarAlwaysOff)
        self.minimax_clips_scroll.setWidget(self.minimax_clips_container)
        left_layout.addWidget(self.minimax_clips_scroll, 1)
        self.minimax_clip_count.currentIndexChanged.connect(self._update_clip_fields)
        self._update_clip_fields()

        model_row = QHBoxLayout()
        model_row.setSpacing(12)
        model_label = QLabel("Modelo Ollama")
        model_label.setObjectName("section-title")
        model_row.addWidget(model_label)
        model_row.addStretch()
        left_layout.addLayout(model_row)

        self.minimax_model = ArrowComboBox()
        self.minimax_model.addItems(["agente-minimax", "agente-Minimax-med", "agente-minimax-cloud"])
        left_layout.addWidget(self.minimax_model)

        self.btn_cloud_key = QPushButton("Clave de acceso a la nube")
        self.btn_cloud_key.clicked.connect(self.edit_cloud_key)
        self.btn_cloud_key.setVisible(False)
        self.minimax_model.currentTextChanged.connect(
            lambda name: self.btn_cloud_key.setVisible(self._is_cloud_model(name))
        )
        left_layout.addWidget(self.btn_cloud_key)

        actions = QHBoxLayout()
        actions.setSpacing(8)
        self.btn_minimax_images = QPushButton("Cargar imágenes")
        self.btn_minimax_images.clicked.connect(self.select_minimax_images)
        self.btn_minimax_clear = QPushButton("Eliminar todo")
        self.btn_minimax_clear.setObjectName("danger-button")
        self.btn_minimax_clear.clicked.connect(self.clear_minimax_images)
        self.btn_minimax_generate = QPushButton("Generar prompt")
        self.btn_minimax_generate.setObjectName("primary-button")
        self.btn_minimax_generate.clicked.connect(self.generate_minimax_prompt)
        self.stop_button_minimax = QPushButton("Parar")
        self.stop_button_minimax.setObjectName("danger-button")
        self.stop_button_minimax.setEnabled(False)
        self.stop_button_minimax.clicked.connect(self.stop_execution)

        actions.addWidget(self.btn_minimax_images, 1)
        actions.addWidget(self.btn_minimax_clear, 1)
        left_layout.addLayout(actions)

        generate_row = QHBoxLayout()
        generate_row.setSpacing(8)
        generate_row.addWidget(self.btn_minimax_generate, 1)
        generate_row.addWidget(self.stop_button_minimax)
        left_layout.addLayout(generate_row)

        log_title = QLabel("Registro en tiempo real")
        log_title.setObjectName("section-title")
        left_layout.addWidget(log_title)

        self.minimax_log = QPlainTextEdit()
        self.minimax_log.setReadOnly(True)
        self.minimax_log.setPlaceholderText("Aquí verás el progreso de la generación...")
        self.minimax_log.setMaximumHeight(90)
        self.minimax_log.setStyleSheet("QPlainTextEdit { font-family: Consolas, monospace; font-size: 11px; }")
        left_layout.addWidget(self.minimax_log)

        right_card = QFrame()
        right_card.setObjectName("card")
        right_layout = QVBoxLayout(right_card)
        right_layout.setContentsMargins(18, 18, 18, 18)
        right_layout.setSpacing(12)

        preview_title = QLabel("Vista previa de imágenes")
        preview_title.setObjectName("section-title")
        right_layout.addWidget(preview_title)

        preview_panel = ReorderableImageList(self)
        preview_panel.filesDropped.connect(self.add_minimax_images)
        preview_panel.orderChanged.connect(self._sync_minimax_image_order)
        self.minimax_preview_list = preview_panel
        right_layout.addWidget(preview_panel, 0)

        output_title = QLabel("Prompt generado")
        output_title.setObjectName("section-title")
        right_layout.addWidget(output_title)

        self.minimax_output = QPlainTextEdit()
        self.minimax_output.setPlaceholderText("Tu prompt final aparecerá aquí...")
        self.minimax_output.setMinimumHeight(200)
        right_layout.addWidget(self.minimax_output, 1)

        copy_row = QHBoxLayout()
        copy_row.setContentsMargins(0, 6, 0, 0)
        copy_row.addStretch()
        btn_copy = QPushButton("Copiar todo")
        btn_copy.clicked.connect(self.copy_minimax_output)
        copy_row.addWidget(btn_copy)
        right_layout.addLayout(copy_row, 0)

        history_card = QFrame()
        history_card.setObjectName("card")
        history_layout = QVBoxLayout(history_card)
        history_layout.setContentsMargins(18, 18, 18, 18)
        history_layout.setSpacing(12)

        history_title = QLabel("Historial de prompts")
        history_title.setObjectName("section-title")
        history_layout.addWidget(history_title)

        history_scroll = QScrollArea()
        history_scroll.setWidgetResizable(True)
        history_scroll.setFrameShape(QFrame.NoFrame)
        history_scroll.setHorizontalScrollBarPolicy(Qt.ScrollBarAlwaysOff)
        history_card.setMinimumWidth(290)

        self.minimax_history_container = QWidget()
        self.minimax_history_container.setObjectName("history-container")
        self.minimax_history_container_layout = QVBoxLayout(self.minimax_history_container)
        self.minimax_history_container_layout.setContentsMargins(0, 0, 4, 0)
        self.minimax_history_container_layout.setSpacing(10)
        self.minimax_history_container_layout.addStretch(1)

        history_scroll.setWidget(self.minimax_history_container)
        history_layout.addWidget(history_scroll, 1)
        self._refresh_minimax_history_list()

        splitter.addWidget(left_card)
        splitter.addWidget(right_card)
        splitter.addWidget(history_card)
        splitter.setSizes([380, 560, 300])
        main_layout.addWidget(splitter, 1)

        return container

    def _build_vision_tab(self):
        container = QWidget()
        outer = QHBoxLayout(container)
        outer.setContentsMargins(12, 12, 12, 12)
        outer.setSpacing(12)

        left_card = QFrame()
        left_card.setObjectName("card")
        left_layout = QVBoxLayout(left_card)
        left_layout.setContentsMargins(18, 18, 18, 18)
        left_layout.setSpacing(12)

        model_label = QLabel("Modelo")
        model_label.setObjectName("section-title")
        left_layout.addWidget(model_label)

        self.vision_model = ArrowComboBox()
        self.vision_model.addItems(["Pro", "Lite"])
        left_layout.addWidget(self.vision_model)

        precision_label = QLabel("Precisión")
        precision_label.setObjectName("section-title")
        left_layout.addWidget(precision_label)

        self.precision_group = QButtonGroup(self)
        self.precision_values = {}
        for value, label in [
            ("basica", "Básica"),
            ("equilibrada", "Equilibrada"),
            ("detallada", "Detallada"),
            ("muy_detallada", "Muy detallada"),
        ]:
            radio = QRadioButton(label)
            if value == "equilibrada":
                radio.setChecked(True)
            self.precision_group.addButton(radio)
            self.precision_values[value] = radio
            left_layout.addWidget(radio)

        prompt_label = QLabel("Prompt personalizado")
        prompt_label.setObjectName("section-title")
        left_layout.addWidget(prompt_label)

        self.vision_prompt = QPlainTextEdit()
        self.vision_prompt.setPlaceholderText("Añade instrucciones adicionales para la descripción...")
        self.vision_prompt.setMaximumHeight(140)
        left_layout.addWidget(self.vision_prompt)

        actions = QHBoxLayout()
        actions.setSpacing(8)
        btn_load = QPushButton("Cargar imagen")
        btn_load.clicked.connect(self.select_vision_image)
        self.btn_vision_generate = QPushButton("Generar descripción")
        self.btn_vision_generate.setObjectName("primary-button")
        self.btn_vision_generate.clicked.connect(self.generate_vision_description)
        self.stop_button_vision = QPushButton("Parar")
        self.stop_button_vision.setObjectName("danger-button")
        self.stop_button_vision.setEnabled(False)
        self.stop_button_vision.clicked.connect(self.stop_execution)
        actions.addWidget(btn_load)
        actions.addStretch()
        actions.addWidget(self.btn_vision_generate)
        actions.addWidget(self.stop_button_vision)
        left_layout.addLayout(actions)

        left_layout.addStretch()
        left_card.setMaximumWidth(380)

        right_card = QFrame()
        right_card.setObjectName("card")
        right_layout = QVBoxLayout(right_card)
        right_layout.setContentsMargins(18, 18, 18, 18)
        right_layout.setSpacing(12)

        preview_title = QLabel("Imagen seleccionada")
        preview_title.setObjectName("section-title")
        right_layout.addWidget(preview_title)

        preview_panel = ImageDropZone(self)
        preview_panel.setObjectName("drop-zone")
        preview_layout = QVBoxLayout(preview_panel)
        preview_layout.setContentsMargins(12, 12, 12, 12)
        self.vision_preview_label = ImagePreviewLabel("Arrastra una imagen aquí o cárgala desde el botón")
        self.vision_preview_label.setObjectName("preview-empty")
        self.vision_preview_label.setAlignment(Qt.AlignCenter)
        self.vision_preview_label.setMinimumSize(200, 180)
        self.vision_preview_label.setSizePolicy(QSizePolicy.Expanding, QSizePolicy.Expanding)
        self.vision_preview_label.setWordWrap(True)
        preview_layout.addWidget(self.vision_preview_label)
        preview_panel.dropped.connect(self.handle_vision_drop)
        right_layout.addWidget(preview_panel, 1)

        output_title = QLabel("Descripción generada")
        output_title.setObjectName("section-title")
        right_layout.addWidget(output_title)

        self.vision_output = QPlainTextEdit()
        self.vision_output.setPlaceholderText("La descripción saldrá aquí...")
        self.vision_output.setMinimumHeight(180)
        right_layout.addWidget(self.vision_output, 1)

        copy_row = QHBoxLayout()
        copy_row.addStretch()
        btn_copy = QPushButton("Copiar descripción")
        btn_copy.clicked.connect(self.copy_vision_output)
        copy_row.addWidget(btn_copy)
        right_layout.addLayout(copy_row)

        outer.addWidget(left_card, 0)
        outer.addWidget(right_card, 1)
        return container

    def _render_minimax_preview(self):
        self.minimax_preview_list.clear()

        self._fill_gallery(self.minimax_preview_list, self.selected_minimax_images, self.remove_minimax_image)

    def _fill_gallery(self, gallery, paths, on_removed):
        for path in paths:
            try:
                pixmap = self._pixmap_from_path(path, GalleryImageTile.TILE_SIZE)
            except Exception:
                pixmap = QPixmap()
            tile = GalleryImageTile(path, pixmap)
            tile.removed.connect(on_removed)
            item = QListWidgetItem()
            item.setData(Qt.UserRole, path)
            item.setSizeHint(tile.sizeHint())
            gallery.addItem(item)
            gallery.setItemWidget(item, tile)

    def _sync_minimax_image_order(self):
        order = []
        for i in range(self.minimax_preview_list.count()):
            path = self.minimax_preview_list.item(i).data(Qt.UserRole)
            if path:
                order.append(path)
        if order:
            self.selected_minimax_images = order

    def _pixmap_from_path(self, path, size):
        qimage = _load_thumbnail(path, os.stat(path).st_mtime_ns, size)
        return QPixmap.fromImage(qimage).scaled(size[0], size[1], Qt.KeepAspectRatio, Qt.SmoothTransformation)

    def _normalize_image_paths(self, paths):
        valid = (path for path in paths if os.path.splitext(path)[1].lower() in IMAGE_EXTENSIONS)
        return list(dict.fromkeys(valid))

    def add_minimax_images(self, paths):
        valid = self._normalize_image_paths(paths)
        if not valid:
            QMessageBox.warning(self, "Formato no válido", "Solo se aceptan imágenes con formato PNG, JPG, JPEG, BMP o WEBP.")
            return
        self.selected_minimax_images = list(dict.fromkeys(self.selected_minimax_images + valid))
        self._render_minimax_preview()

    def select_minimax_images(self):
        paths, _ = QFileDialog.getOpenFileNames(
            self,
            "Selecciona imágenes para el prompt",
            "",
            "Imágenes (*.png *.jpg *.jpeg *.bmp *.webp)",
        )
        if not paths:
            return
        self.add_minimax_images(paths)

    def remove_minimax_image(self, path):
        if path in self.selected_minimax_images:
            self.selected_minimax_images.remove(path)
            self._render_minimax_preview()

    def clear_minimax_images(self):
        self.selected_minimax_images = []
        self._render_minimax_preview()

    def handle_vision_drop(self, paths):
        valid = self._normalize_image_paths(paths)
        if not valid:
            QMessageBox.warning(self, "Formato no válido", "Solo se aceptan imágenes PNG, JPG, JPEG, BMP o WEBP.")
            return
        self.set_vision_image(valid[0])

    def set_vision_image(self, path):
        self.selected_vision_image = path
        try:
            pixmap = self._pixmap_from_path(path, (1280, 960))
            self.vision_preview_label.set_image(pixmap)
            self.vision_preview_label.setAlignment(Qt.AlignCenter)
        except Exception as exc:
            QMessageBox.critical(self, "Error", f"No se pudo cargar la imagen: {exc}")

    def select_vision_image(self):
        path, _ = QFileDialog.getOpenFileName(
            self,
            "Selecciona una imagen para describir",
            "",
            "Imágenes (*.png *.jpg *.jpeg *.bmp *.webp)",
        )
        if not path:
            return
        self.set_vision_image(path)

    def check_connection(self):
        run_in_background(self._probe_ollama)

    def _probe_ollama(self):
        try:
            response = requests.get(f"{OLLAMA_URL}/api/tags", timeout=5)
            if response.status_code == 200:
                message = "Conectado con Ollama. Listo para usar."
            else:
                message = "Ollama responde con un error. Comprueba que el servidor esté activo."
        except Exception:
            message = f"No se pudo conectar con Ollama en {OLLAMA_URL}"
        self.connection_checked.emit(message)

    def _handle_connection_checked(self, message):
        if not self._active_task:
            self.statusBar().showMessage(message)

    def _animate_spinner(self):
        if not self.current_busy_text:
            self.busy_spinner_label.setVisible(False)
            return
        self.spinner_index = (self.spinner_index + 1) % len(self.spinner_frames)
        self.busy_spinner_label.setText(f"{self.spinner_frames[self.spinner_index]} {self.current_busy_text}")
        self.busy_spinner_label.setVisible(True)

    def _set_busy(self, message, busy):
        self.current_busy_text = message if busy else ""
        for widget in self._busy_widgets:
            widget.setEnabled(not busy)
        self.minimax_output.setReadOnly(busy)
        self.vision_output.setReadOnly(busy)
        self.stop_button_minimax.setEnabled(busy)
        self.stop_button_vision.setEnabled(busy)
        if busy:
            self.spinner_timer.start(100)
            self._animate_spinner()
            self.statusBar().showMessage(f"Procesando: {message}")
        else:
            self.spinner_timer.stop()
            self.busy_spinner_label.setVisible(False)
            self.busy_spinner_label.setText("")
            self.statusBar().showMessage("Conectado con Ollama. Listo para usar.")

    def stop_execution(self):
        if not self._active_task:
            return
        target_key, worker = self._active_task
        worker.request_stop()
        self._active_task = None
        self._set_busy("", False)
        if target_key == "minimax":
            self._append_minimax_log("Ejecución detenida por el usuario.")
        self.statusBar().showMessage("Ejecución detenida.")

    def _get_timeout_for_model(self, model_name):
        heavy_models = ["agente-minimax", "agente-Minimax-med", "agente-minimax-cloud", "Pro", "orcarouter/Qwen3.8-27B-Uncensored:latest"]
        return OLLAMA_TIMEOUT_HEAVY if model_name in heavy_models else OLLAMA_TIMEOUT_NORMAL

    def _get_url_for_model(self, model_name):
        return OLLAMA_URL_CLOUD if model_name == "agente-minimax-cloud" else OLLAMA_URL

    def _is_cloud_model(self, model_name):
        return model_name == "agente-minimax-cloud"

    def _start_background_task(self, model_name, prompt, image_paths, target_key, temperature=None):
        if self._active_task:
            return
        worker = OllamaWorker(
            model_name,
            prompt,
            list(image_paths),
            timeout=self._get_timeout_for_model(model_name),
            url=self._get_url_for_model(model_name),
            is_cloud=self._is_cloud_model(model_name),
            cloud_key=load_cloud_key(),
            temperature=temperature,
        )
        worker.finished.connect(self._handle_background_result)
        worker.failed.connect(self._handle_background_error)
        worker.chunk.connect(self._handle_background_chunk)
        worker.status.connect(self._handle_background_status)
        self._active_task = (target_key, worker)
        if target_key == "minimax":
            self.minimax_output.setPlainText("")
            self._append_minimax_log(f"Solicitud iniciada con el modelo '{model_name}'.")
        elif target_key == "vision":
            self.vision_output.setPlainText("")
        self._set_busy("Procesando solicitud...", True)
        run_in_background(worker.run)

    def _append_minimax_log(self, message):
        timestamp = datetime.now().strftime("%H:%M:%S")
        self.minimax_log.appendPlainText(f"[{timestamp}] {message}")

    def _handle_background_chunk(self, delta):
        if not self._active_task or not delta:
            return
        output_box = self.minimax_output if self._active_task[0] == "minimax" else self.vision_output
        scrollbar = output_box.verticalScrollBar()
        follow = scrollbar.value() >= scrollbar.maximum()
        cursor = QTextCursor(output_box.document())
        cursor.movePosition(QTextCursor.MoveOperation.End)
        cursor.insertText(delta)
        # Solo sigue el texto si el usuario no se ha desplazado hacia arriba
        if follow:
            scrollbar.setValue(scrollbar.maximum())

    def _handle_background_status(self, message):
        if not self._active_task:
            return
        self.current_busy_text = message
        self.statusBar().showMessage(f"Procesando: {message}")
        if self._active_task[0] == "minimax":
            self._append_minimax_log(message)

    def _handle_background_result(self, result):
        if not self._active_task:
            return
        target_key = self._active_task[0]
        self._set_busy("", False)
        if target_key == "minimax":
            self.minimax_output.setPlainText(result)
            self.statusBar().showMessage("Prompt generado con MiniMax H3.")
            self._append_minimax_log(f"Completado. {len(result)} caracteres generados.")
            self._save_minimax_history_entry(result)
        elif target_key == "vision":
            self.vision_output.setPlainText(result)
            self.statusBar().showMessage("Descripción visual generada.")
        QApplication.beep()
        self._active_task = None

    def _handle_background_error(self, error_text):
        self._set_busy("", False)
        if self._active_task and self._active_task[0] == "minimax":
            QMessageBox.critical(self, "Error al generar el prompt", f"No se pudo generar el prompt:\n{error_text}")
            self.statusBar().showMessage("Error al comunicarse con Ollama.")
            self._append_minimax_log(f"ERROR: {error_text}")
        elif self._active_task and self._active_task[0] == "vision":
            QMessageBox.critical(self, "Error al describir la imagen", f"No se pudo describir la imagen:\n{error_text}")
            self.statusBar().showMessage("Error al comunicarse con el modelo de visión.")
        self._active_task = None

    def _archive_history_images(self, entry_id, image_paths):
        if not image_paths:
            return []
        target_dir = get_minimax_history_images_dir() / entry_id
        saved = []
        try:
            target_dir.mkdir(parents=True, exist_ok=True)
            for index, path in enumerate(image_paths):
                if not path or not os.path.exists(path):
                    continue
                ext = os.path.splitext(path)[1] or ".png"
                dest = target_dir / f"img_{index}{ext}"
                shutil.copyfile(path, dest)
                saved.append(str(dest))
        except Exception:
            pass
        return saved

    def _save_minimax_history_entry(self, output_text):
        entry_id = str(uuid.uuid4())
        clips = self._get_clips()
        entry = {
            "id": entry_id,
            "timestamp": datetime.now().isoformat(timespec="seconds"),
            "model": self.minimax_model.currentText(),
            "input": self.minimax_input.toPlainText(),
            "clips": [text for text, _ in clips],
            "clip_durations": [seconds for _, seconds in clips],
            "duration": self.minimax_general_field.duration.currentData(),
            "creativity": self.minimax_creativity.currentData(),
            "output": output_text,
            "images": self._archive_history_images(entry_id, self.selected_minimax_images),
            "favorite": False,
        }
        self.minimax_history.insert(0, entry)
        self._trim_minimax_history()
        save_minimax_history(self.minimax_history)
        self._refresh_minimax_history_list()

    def _trim_minimax_history(self):
        """Descarta las entradas más antiguas que no sean favoritas, junto con sus imágenes."""
        excess = len(self.minimax_history) - HISTORY_MAX_ENTRIES
        if excess <= 0:
            return
        removable = [e for e in self.minimax_history[1:] if not e.get("favorite")]
        removed_ids = {e.get("id") for e in removable[-excess:]}
        self.minimax_history = [e for e in self.minimax_history if e.get("id") not in removed_ids]
        for entry_id in removed_ids:
            self._delete_history_images(entry_id)

    def _delete_history_images(self, entry_id):
        if entry_id:
            shutil.rmtree(get_minimax_history_images_dir() / entry_id, ignore_errors=True)

    def _clear_history_container(self):
        layout = self.minimax_history_container_layout
        while layout.count() > 1:
            child = layout.takeAt(0)
            widget = child.widget()
            if widget:
                widget.deleteLater()

    def _make_history_entry_widget(self, entry):
        widget = HistoryEntryWidget(entry)
        widget.clicked.connect(self._load_minimax_history_item)
        widget.deleteRequested.connect(self._delete_minimax_history_entry)
        widget.favoriteToggled.connect(self._toggle_minimax_history_favorite)
        return widget

    def _history_populator(self, entries):
        def populate(section):
            for entry in entries:
                section.add_widget(self._make_history_entry_widget(entry))
        return populate

    def _refresh_minimax_history_list(self):
        self._clear_history_container()
        layout = self.minimax_history_container_layout

        if not self.minimax_history:
            empty = QLabel("Aún no hay prompts en el historial.")
            empty.setObjectName("preview-empty")
            empty.setAlignment(Qt.AlignCenter)
            empty.setWordWrap(True)
            layout.insertWidget(layout.count() - 1, empty)
            return

        favorites = [e for e in self.minimax_history if e.get("favorite")]
        if favorites:
            fav_section = CollapsibleSection("★ Favoritos", self._history_populator(favorites))
            layout.insertWidget(layout.count() - 1, fav_section)

        groups = []
        groups_by_day = {}
        for entry in self.minimax_history:
            try:
                day = datetime.fromisoformat(entry.get("timestamp", "")).date()
            except Exception:
                day = datetime.now().date()
            if day not in groups_by_day:
                groups_by_day[day] = []
                groups.append(day)
            groups_by_day[day].append(entry)

        for index, day in enumerate(groups):
            entries = groups_by_day[day]
            section = CollapsibleSection(
                f"{history_day_label(day)} ({len(entries)})",
                self._history_populator(entries),
                expanded=(index == 0),
            )
            layout.insertWidget(layout.count() - 1, section)

    def _delete_minimax_history_entry(self, entry_id):
        entry = next((e for e in self.minimax_history if e.get("id") == entry_id), None)
        if not entry:
            return
        confirm = QMessageBox.question(
            self,
            "Eliminar entrada",
            "¿Seguro que quieres eliminar esta entrada del historial?",
            QMessageBox.Yes | QMessageBox.No,
        )
        if confirm != QMessageBox.Yes:
            return
        self.minimax_history = [e for e in self.minimax_history if e.get("id") != entry_id]
        save_minimax_history(self.minimax_history)
        self._delete_history_images(entry_id)
        self._refresh_minimax_history_list()
        self.statusBar().showMessage("Entrada eliminada del historial.")

    def _toggle_minimax_history_favorite(self, entry_id, is_favorite):
        entry = next((e for e in self.minimax_history if e.get("id") == entry_id), None)
        if not entry:
            return
        entry["favorite"] = is_favorite
        save_minimax_history(self.minimax_history)
        self._refresh_minimax_history_list()

    def _load_minimax_history_item(self, entry_id):
        entry = next((e for e in self.minimax_history if e.get("id") == entry_id), None)
        if not entry:
            return
        clips = (entry.get("clips") or [])[:MAX_CLIPS]
        duration = entry.get("duration", 0)
        # Las primeras entradas con clips guardaban una sola duración para todos
        durations = entry.get("clip_durations") or [duration] * len(clips)
        self.minimax_general_field.set_value(entry.get("input", ""), duration)
        for index, field in enumerate(self.minimax_clip_fields):
            if index < len(clips):
                field.set_value(clips[index], durations[index] if index < len(durations) else 0)
            else:
                field.set_value("", 0)
        self.minimax_clip_count.setCurrentIndex(max(len(clips), 1) - 1)
        creativity_index = self.minimax_creativity.findData(entry.get("creativity", DEFAULT_CREATIVITY))
        if creativity_index < 0:
            creativity_index = self.minimax_creativity.findData(DEFAULT_CREATIVITY)
        self.minimax_creativity.setCurrentIndex(creativity_index)
        self.minimax_output.setPlainText(entry.get("output", ""))
        restored_images = [p for p in entry.get("images", []) if os.path.exists(p)]
        self.selected_minimax_images = restored_images
        self._render_minimax_preview()
        if restored_images:
            self.statusBar().showMessage(f"Prompt del historial cargado con {len(restored_images)} imagen(es).")
        else:
            self.statusBar().showMessage("Prompt del historial cargado (sin imágenes).")

    def _update_clip_fields(self):
        count = self.minimax_clip_count.currentData()
        multiple = count > 1
        self.minimax_general_field.title.setText("Contexto general (opcional)" if multiple else "Descripción")
        self.minimax_general_field.duration.setVisible(not multiple)
        self.minimax_input.setPlaceholderText(
            "Personajes, ambiente, estilo y tono comunes a todos los clips..."
            if multiple
            else "Describe el objetivo, contexto, tono y restricciones del prompt..."
        )
        for number, field in enumerate(self.minimax_clip_fields, start=1):
            field.setVisible(multiple and number <= count)

    def _update_creativity_tooltip(self):
        self.minimax_creativity.setToolTip(self.minimax_creativity.currentData(Qt.ToolTipRole))

    def _get_clips(self):
        """(texto, segundos) de los clips visibles; lista vacía si solo hay uno."""
        count = self.minimax_clip_count.currentData()
        if count == 1:
            return []
        return [field.value() for field in self.minimax_clip_fields[:count]]

    def edit_cloud_key(self):
        """Devuelve True si se ha guardado una clave."""
        dialog = CloudKeyDialog(*load_cloud_key(), parent=self)
        if dialog.exec() != QDialog.Accepted:
            return False
        key, secret = dialog.values()
        save_json(get_cloud_key_path(), {"key": key, "secret": secret})
        if load_cloud_key() != (key, secret):
            QMessageBox.warning(
                self,
                "Clave no aplicada",
                "No se pudo guardar la clave, o las variables MODAL_PROXY_KEY y MODAL_PROXY_SECRET tienen prioridad.",
            )
            return False
        self.statusBar().showMessage("Clave de acceso a la nube guardada.")
        return True

    def generate_minimax_prompt(self):
        general_text = self.minimax_input.toPlainText().strip()
        clips = self._get_clips()
        if not general_text and not any(text for text, _ in clips) and not self.selected_minimax_images:
            QMessageBox.warning(self, "Falta contenido", "Añade texto o al menos una imagen antes de generar el prompt.")
            return

        if self._is_cloud_model(self.minimax_model.currentText()) and not all(load_cloud_key()):
            if not self.edit_cloud_key():
                return

        self.minimax_log.clear()
        creativity = self.minimax_creativity.currentData()
        duration = self.minimax_general_field.duration.currentData()
        prompt = build_minimax_prompt(general_text, clips, duration, creativity)
        self._start_background_task(
            self.minimax_model.currentText(),
            prompt,
            self.selected_minimax_images,
            "minimax",
            temperature=CREATIVITY_LEVELS[creativity][2],
        )

    def copy_minimax_output(self):
        text = self.minimax_output.toPlainText().strip()
        if not text:
            QMessageBox.warning(self, "Sin contenido", "Primero genera un prompt para poder copiarlo.")
            return
        QApplication.clipboard().setText(text)
        self.statusBar().showMessage("Prompt copiado al portapapeles.")

    def get_selected_precision(self):
        for value, radio in self.precision_values.items():
            if radio.isChecked():
                return value
        return "equilibrada"

    def generate_vision_description(self):
        if not self.selected_vision_image:
            QMessageBox.warning(self, "Falta imagen", "Selecciona una imagen antes de generar la descripción.")
            return

        precision_map = {
            "basica": "Describe the image in 1-2 brief sentences. Highlight the main subject, setting, and mood.",
            "equilibrada": "Describe the image in 3-5 clear sentences. Mention the main elements, colors, composition, lighting, and overall impression.",
            "detallada": "Provide a detailed observation of the image. Explain visible elements, composition, contrast, texture, lighting, style, and relevant details.",
            "muy_detallada": "Provide a very detailed and exhaustive description of the image, analyzing composition, perspective, lighting, palette, materials, subjects, expressions, visual context, and stylistic meaning.",
        }

        custom_prompt = self.vision_prompt.toPlainText().strip()
        precision_instruction = precision_map.get(self.get_selected_precision(), precision_map["equilibrada"])
        final_prompt = (
            "You are an expert visual analysis assistant. "
            f"{precision_instruction} "
            "Respond in English only and keep the description useful, precise, and natural. "
            "If visible text appears in the image, describe it when relevant. "
            f"Additional user prompt: {custom_prompt if custom_prompt else 'No additional instructions.'}"
        )

        self._start_background_task(self.get_vision_model_name(), final_prompt, [self.selected_vision_image], "vision")

    def get_vision_model_name(self):
        return (
            "orcarouter/Qwen3.8-27B-Uncensored:latest"
            if self.vision_model.currentText() == "Pro"
            else "lukey03/qwen3.5-9b-abliterated-vision:latest"
        )

    def copy_vision_output(self):
        text = self.vision_output.toPlainText().strip()
        if not text:
            QMessageBox.warning(self, "Sin contenido", "Primero genera una descripción para poder copiarla.")
            return
        QApplication.clipboard().setText(text)
        self.statusBar().showMessage("Descripción copiada al portapapeles.")


if __name__ == "__main__":
    app = QApplication(sys.argv)
    window = ModernApp()
    window.show()
    sys.exit(app.exec())
