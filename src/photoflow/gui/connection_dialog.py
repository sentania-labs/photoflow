"""The four steps for adding an AI connection."""
from __future__ import annotations

import re
from collections.abc import Callable
from dataclasses import dataclass, field
from threading import Event, Thread
from urllib.parse import urlsplit

from PySide6.QtCore import QObject, Qt, Signal, Slot
from PySide6.QtWidgets import (
    QCheckBox,
    QComboBox,
    QDialog,
    QFormLayout,
    QGridLayout,
    QHBoxLayout,
    QHeaderView,
    QLabel,
    QLineEdit,
    QPlainTextEdit,
    QPushButton,
    QRadioButton,
    QStackedWidget,
    QTableWidget,
    QTableWidgetItem,
    QVBoxLayout,
    QWidget,
)

from photoflow.providers import (
    ModelListing,
    ProfileSpec,
    authorization_wording,
    default_base_url,
    detect_model_capabilities,
    list_connection_models,
    locality_for,
)

CAPABILITIES = ("text", "vision", "embeddings", "face")
JOBS = (("Text", "text"), ("Vision", "vision"), ("Embeddings", "embeddings"), ("Faces", "face"))
JOB_DESCRIPTIONS = {"text": "Event names, search terms and tags", "vision": "Captions from thumbnails",
                    "embeddings": "Search by meaning", "face": "Grouping people"}
PRIVACY = (
    ("thumbnail", "Small thumbnails of photos, for captions and search"),
    ("metadata", "Dates, counts and place names, for event suggestions"),
    ("crop", "Face crops, for grouping people"),
    ("full_image", "Full-size images"),
)



def key_check_message(host: str, key_sent: bool, *, stored: bool = False) -> str:
    sent = ("the saved API key" if stored else "the API key you entered") if key_sent else "a request for its list of models (no key)"
    return f"PhotoFlow will send {sent} to {host} to check the connection and list its models. Nothing else is sent."


def default_short_name(identifier: str) -> str:
    """Keep the model family and size when a server supplies a long identifier."""
    tail = identifier.rsplit("/", 1)[-1]
    match = re.match(r"^(.+?)[-_:](?:instruct[-_:])?(\d+(?:\.\d+)?[bBmM])(?:[-_:].*)?$", tail, re.IGNORECASE)
    return f"{match.group(1)}-{match.group(2)}" if match else tail


def detection_message(host: str, models: int) -> str:
    return (f"PhotoFlow will send its built-in test image and test sentence to {host}, once for each of the "
            f"{models} selected model(s). None of your photos or text is sent.")


# Threads outlive a closed dialog until their bounded network request returns.
_ACTIVE_THREADS = set()


@dataclass
class ConnectionModel:
    identifier: str
    name: str
    capabilities: dict[str, str] = field(default_factory=dict)


@dataclass
class ConnectionDraft:
    name: str
    provider_type: str
    base_url: str
    cloud_override: bool
    models: list[ConnectionModel]
    routes: dict[str, str]
    permissions: set[str]
    secret: str = field(repr=False)
    checked: bool = False
    version: str = ""


class _ListingWorker(QObject):
    finished = Signal(object)

    def __init__(self, provider_type: str, address: str, secret: str):
        super().__init__()
        self.provider_type, self.address, self.secret = provider_type, address, secret

    @Slot()
    def run(self):
        try:
            result = list_connection_models(self.provider_type, self.address, self.secret or None)
        except Exception:  # noqa: BLE001 - a failed check must leave the dialog usable
            result = ModelListing("unreachable")
        self.secret = ""
        self.finished.emit(result)


class _DetectWorker(QObject):
    finished = Signal(object)
    progress = Signal(str)

    def __init__(self, provider_type, address, secret, models, cancel):
        super().__init__()
        self.provider_type, self.address, self.secret, self.models = provider_type, address, secret, models
        self.cancel = cancel

    @Slot()
    def run(self):
        results = {}
        try:
            for index, model in enumerate(self.models, 1):
                if self.cancel.is_set():
                    break
                self.progress.emit(f"Checking {index} of {len(self.models)}: {model}")
                results[model] = detect_model_capabilities(self.provider_type, self.address, model, self.secret or None,
                                                           timeout=3.0, cancelled=self.cancel.is_set)
        except Exception:  # noqa: BLE001 - keep partial results and let the user retry
            pass
        finally:
            self.secret = ""
            self.finished.emit(results)


class ConnectionDialog(QDialog):
    """Collect a connection, check it, select models and choose privacy."""

    def __init__(self, parent=None, *, current_routes=None, audit: Callable[[str, dict], None] | None = None,
                 confirm: Callable[[str], bool] | None = None):
        super().__init__(parent)
        self._audit = audit
        self._confirm = confirm
        self.setWindowTitle("Add an AI connection")
        self.setModal(True)
        self.setStyleSheet("QCheckBox::indicator, QRadioButton::indicator { width: 14px; height: 14px; border: 1px solid palette(mid); background: palette(base); } QRadioButton::indicator { border-radius: 7px; } QCheckBox::indicator:checked, QRadioButton::indicator:checked { background: palette(highlight); border: 1px solid palette(highlight); }")
        self.setFixedWidth(600)
        self.draft: ConnectionDraft | None = None
        self._thread = None
        self._worker = None
        self._cancel = Event()
        self._listing = None
        self._origins = {}
        self._current_routes = current_routes or {}
        layout = QVBoxLayout(self)
        self.steps = QLabel()
        self.steps.setWordWrap(True)
        layout.addWidget(self.steps)
        self.pages = QStackedWidget()
        layout.addWidget(self.pages)
        self._provider_page()
        self._check_page()
        self._models_page()
        self._routing_page()
        self.error = QLabel()
        self.error.setWordWrap(True)
        layout.addWidget(self.error)
        buttons = QHBoxLayout()
        self.back = QPushButton("Cancel")
        self.back.clicked.connect(self._back)
        buttons.addWidget(self.back)
        buttons.addStretch()
        self.next = QPushButton("Next")
        self.next.clicked.connect(self._next)
        buttons.addWidget(self.next)
        layout.addLayout(buttons)
        self._show_step(0)

    def _provider_page(self):
        page = QWidget()
        form = QFormLayout(page)
        self.provider = QComboBox()
        for label, value in (("OpenAI", "openai"), ("Anthropic", "anthropic"), ("Custom URL", "openai_compatible")):
            self.provider.addItem(label, value)
        from photoflow.faces import models_status
        if models_status().ready:
            self.provider.addItem("Face models on this computer", "local_onnx")
        self.provider.setCurrentIndex(2)
        self.provider.hide()
        form.addRow(self.provider)
        self.provider_choices = {}
        for text, value in (("OpenAI", "openai"), ("Anthropic", "anthropic"),
                            ("Custom URL: vLLM, Ollama, LM Studio, or a compatible server", "openai_compatible"),
                            ("Face models on this computer", "local_onnx")):
            if self.provider.findData(value) < 0:
                continue
            radio = QRadioButton(text)
            radio.toggled.connect(lambda checked, kind=value: self.provider.setCurrentIndex(self.provider.findData(kind)) if checked else None)
            self.provider_choices[value] = radio
            form.addRow(radio)
        self.address = QLineEdit()
        self.address.setPlaceholderText("http://127.0.0.1:8000/v1")
        self.address_label = QLabel("Address")
        form.addRow(self.address_label, self.address)
        self.cloud = QCheckBox("Treat this connection as cloud")
        form.addRow("", self.cloud)
        self.locality_hint = QLabel()
        self.locality_hint.setWordWrap(True)
        form.addRow(self.locality_hint)
        self.cloud_notice = QLabel("This is a cloud service. Choose what PhotoFlow may send in the last step.")
        self.cloud_notice.setWordWrap(True)
        form.addRow(self.cloud_notice)
        self.name = QLineEdit()
        form.addRow("Name", self.name)
        self.provider.currentIndexChanged.connect(self._provider_changed)
        self.provider.currentIndexChanged.connect(self._invalidate_listing)
        self.address.textChanged.connect(self._invalidate_listing)
        self.address.textChanged.connect(self._provider_changed)
        self.cloud.toggled.connect(self._provider_changed)
        self.pages.addWidget(page)
        self._provider_changed()

    def _cloud_override(self):
        return self.provider.currentData() == "openai_compatible" and self.cloud.isChecked()

    def _provider_changed(self):
        choice = self.provider_choices.get(self.provider.currentData())
        if choice is not None and not choice.isChecked():
            choice.setChecked(True)
        custom = self.provider.currentData() == "openai_compatible"
        self.address.setVisible(custom)
        self.address_label.setVisible(custom)
        self.cloud.setVisible(custom)
        self.locality_hint.setVisible(custom)
        if custom:
            is_local = locality_for(self.address.text(), cloud_override=self._cloud_override()) == "local"
            self.locality_hint.setText("Data goes to the specified server on the local network." if is_local else
                                       "This address is treated as cloud. Choose what PhotoFlow may send in the last step.")
        self.cloud_notice.setVisible(not custom and self.provider.currentData() != "local_onnx")

    def _check_page(self):
        page = QWidget()
        layout = QVBoxLayout(page)
        layout.addWidget(QLabel("API key (optional for a server on your network)"))
        row = QHBoxLayout()
        self.key = QLineEdit()
        self.key.setEchoMode(QLineEdit.EchoMode.Password)
        self.key.textChanged.connect(self._invalidate_listing)
        row.addWidget(self.key)
        self.validate = QPushButton("Validate")
        self.validate.clicked.connect(self._validate)
        row.addWidget(self.validate)
        layout.addLayout(row)
        hint = QLabel("Validate checks the key and lists models. No photos are sent. The key is stored securely.")
        hint.setWordWrap(True)
        layout.addWidget(hint)
        self.check_status = QLabel()
        self.check_status.setWordWrap(True)
        layout.addWidget(self.check_status)
        layout.addStretch()
        self.pages.addWidget(page)

    def _models_page(self):
        page = QWidget()
        layout = QVBoxLayout(page)
        hint = QLabel("Choose models and give each a short name. Capabilities you select are your word.")
        hint.setWordWrap(True)
        layout.addWidget(hint)
        self.models = QTableWidget(0, 4)
        self.models.setHorizontalHeaderLabels(("Use", "Model", "Short name", "Capabilities"))
        self.models.horizontalHeader().setSectionResizeMode(1, QHeaderView.ResizeMode.Stretch)
        self.models.setColumnWidth(0, 40)
        self.models.setColumnWidth(2, 135)
        self.models.setColumnWidth(3, 235)
        self.models.setWordWrap(True)
        self.models.verticalHeader().setDefaultSectionSize(76)
        layout.addWidget(self.models)
        manual_row = QHBoxLayout()
        self.manual_model = QLineEdit()
        self.manual_model.setPlaceholderText("Add a model name")
        manual_row.addWidget(self.manual_model)
        manual_button = QPushButton("Add model")
        manual_button.clicked.connect(self._add_manual_model)
        manual_row.addWidget(manual_button)
        layout.addLayout(manual_row)
        self.detect = QPushButton("Detect capabilities for the selected models")
        self.detect.clicked.connect(self._detect)
        layout.addWidget(self.detect)
        self.detect_status = QLabel()
        self.detect_status.setWordWrap(True)
        layout.addWidget(self.detect_status)
        self.cancel_detect = QPushButton("Stop detecting")
        self.cancel_detect.clicked.connect(self._cancel_detection)
        self.cancel_detect.hide()
        layout.addWidget(self.cancel_detect)
        note = QLabel("Sends a tiny built-in test image and a sentence to each selected model. A cloud service may charge for this.")
        note.setWordWrap(True)
        layout.addWidget(note)
        self.pages.addWidget(page)

    def _routing_page(self):
        page = QWidget()
        form = QFormLayout(page)
        self.routes = {}
        for label, key in JOBS:
            if key == "face":
                continue  # faces always run on this PC; there is no provider choice
            box = QComboBox()
            self.routes[key] = box
            row = QHBoxLayout()
            row.addWidget(box, 1)
            purpose = QLabel(JOB_DESCRIPTIONS[key])
            purpose.setWordWrap(True)
            row.addWidget(purpose, 1)
            form.addRow(label, row)
        self.embedding_warning = QLabel("Changing the embeddings model makes the search index stale. PhotoFlow rebuilds it after the next sync.")
        self.embedding_warning.setWordWrap(True)
        form.addRow(self.embedding_warning)
        self.privacy_label = QLabel("What PhotoFlow may send to this cloud service")
        self.privacy_label.setWordWrap(True)
        form.addRow(self.privacy_label)
        self.permissions = {}
        for key, text in PRIVACY:
            box = QCheckBox(text)
            self.permissions[key] = box
            form.addRow(box)
        self.wording_button = QPushButton("Show the exact wording")
        self.wording_button.clicked.connect(self._show_wording)
        form.addRow(self.wording_button)
        self.pages.addWidget(page)

    def _show_wording(self):
        dialog = QDialog(self)
        dialog.setWindowTitle("What may be sent")
        dialog.resize(560, 420)
        layout = QVBoxLayout(dialog)
        text = QPlainTextEdit()
        text.setReadOnly(True)
        paragraphs = []
        for model in self._selected_models():
            profile = ProfileSpec("connection", self.provider.currentData(), model.identifier, self._address())
            for kind, _ in PRIVACY:
                paragraphs.append(authorization_wording(profile, kind))
        text.setPlainText("\n\n".join(paragraphs))
        layout.addWidget(text)
        close = QPushButton("Close")
        close.clicked.connect(dialog.accept)
        layout.addWidget(close)
        dialog.exec()

    def _show_step(self, step):
        self.pages.setCurrentIndex(step)
        self.setFixedWidth(850 if step == 2 else 600)
        labels = ("1 Provider", "2 Key and check", "3 Models", "4 Use for")
        self.steps.setText("  ·  ".join(f"<b>{label}</b>" if i == step else label for i, label in enumerate(labels)))
        self.back.setText("Cancel" if step == 0 else "Back")
        self.next.setText("Finish" if step == 3 else "Next")
        self.error.clear()

    def _back(self):
        step = self.pages.currentIndex()
        if self._thread is not None and step == 2:
            self._cancel_detection()
            return
        if step == 0:
            self.reject()
        elif step == 3 and self.provider.currentData() == "local_onnx":
            self._show_step(0)
        else:
            self._show_step(step - 1)

    def _address(self):
        return self.address.text().strip() if self.provider.currentData() == "openai_compatible" else default_base_url(self.provider.currentData())

    def _validate(self):
        if self._thread is not None:
            return
        inputs = self._connection_inputs()
        if not self._confirmed(key_check_message(self._host(inputs[1]), bool(inputs[2]))):
            return
        self._listing = None
        self.check_status.setText("Checking the key and listing models...")
        self.validate.setEnabled(False)
        self.key.setEnabled(False)
        self.next.setEnabled(False)
        self._worker = _ListingWorker(*inputs)
        self._worker.finished.connect(lambda result: self._validated(inputs, result))
        self._start_worker()

    @staticmethod
    def _host(address):
        return urlsplit(address).hostname or address

    def _confirmed(self, message):
        return self._confirm is None or self._confirm(message)

    def _record(self, event, inputs, **fields):
        if self._audit is not None:
            provider_type, address, secret = inputs
            self._audit(event, {"type": provider_type, "host": self._host(address),
                                "locality": locality_for(address), "key_sent": bool(secret), **fields})

    def _validated(self, inputs, result):
        if inputs == self._connection_inputs():
            self._listing_finished(result)
        self._record("ai.connection.validated", inputs, state=result.state)

    def _connection_inputs(self):
        return self.provider.currentData(), self._address(), self.key.text()

    def _start_worker(self):
        worker = self._worker
        self._thread = Thread(target=worker.run, daemon=True)
        pair = (self._thread, worker)
        _ACTIVE_THREADS.add(pair)
        worker.finished.connect(self._thread_finished)
        worker.finished.connect(lambda _result: _ACTIVE_THREADS.discard(pair))
        self._thread.start()

    def _thread_finished(self, _result):
        self._thread = None
        self._worker = None
        self.validate.setEnabled(True)
        self.key.setEnabled(True)
        self.detect.setEnabled(True)
        self.next.setEnabled(True)

    def _invalidate_listing(self):
        self._listing = None
        self._origins = {}
        if hasattr(self, "models"):
            self.models.setRowCount(0)
        if hasattr(self, "check_status"):
            self.check_status.clear()

    def _listing_finished(self, result):
        self._listing = result
        self._origins = {}
        self.models.setRowCount(0)
        self.error.clear()
        messages = {"connected": f"Connected. {len(result.models)} models available.",
                    "bad_key": "The key was not accepted. Check it and try again.",
                    "unreachable": "Can't reach this address. Is the server running?",
                    "unavailable": "This server could not list its models. You can enter a model name on the next step."}
        if result.state == "connected" and result.version:
            messages["connected"] += f" Server: {result.version}."
        self.check_status.setText(messages[result.state])
        if result.state == "connected":
            self._origins = {model: {cap: "reported" for cap in caps} for model, caps in result.reported.items()}
            self._fill_models(result.models)

    def _fill_models(self, models):
        self.models.setRowCount(len(models))
        shortened = [default_short_name(model) for model in models]
        names = [short if shortened.count(short) == 1 else model.rsplit("/", 1)[-1] for model, short in zip(models, shortened)]
        for row, model in enumerate(models):
            selected = QCheckBox()
            self.models.setCellWidget(row, 0, selected)
            item = QTableWidgetItem(model)
            item.setFlags(item.flags() & ~item.flags().ItemIsEditable)
            item.setToolTip(model)
            item.setData(Qt.ItemDataRole.AccessibleTextRole, model)
            self.models.setItem(row, 1, item)
            name = QLineEdit(names[row])
            name.setToolTip(model)
            name.setAccessibleName(f"Short name for {model}")
            self.models.setCellWidget(row, 2, name)
            caps = QWidget()
            grid = QGridLayout(caps)
            grid.setContentsMargins(2, 0, 2, 0)
            grid.setSpacing(2)
            for index, capability in enumerate(self._model_capabilities()):
                box = QCheckBox()
                box.setStyleSheet("font-size: 11px;")
                box.setObjectName(capability)
                box.setAccessibleName(f"{capability} capability for {model}")
                origin = self._origins.get(model, {}).get(capability)
                box.setChecked(bool(origin))
                box.setText(capability + (f" ({origin})" if origin else ""))
                box.toggled.connect(lambda checked, m=model, c=capability, b=box: self._cap_changed(m, c, b, checked))
                grid.addWidget(box, index // 2, index % 2)
            self.models.setCellWidget(row, 3, caps)

    def _model_capabilities(self):
        if self.provider.currentData() == "local_onnx":
            return CAPABILITIES
        return tuple(cap for cap in CAPABILITIES if cap != "face")

    def _cap_changed(self, model, capability, box, checked):
        origins = self._origins.setdefault(model, {})
        if checked:
            origins[capability] = "your word"
            box.setText(f"{capability} (your word)")
        else:
            origins.pop(capability, None)
            box.setText(capability)

    def _add_manual_model(self):
        model = self.manual_model.text().strip()
        if not model:
            return
        existing = [self.models.item(row, 1).text() for row in range(self.models.rowCount())]
        if model not in existing:
            selected = {row.identifier: row.name for row in self._selected_models()}
            existing.append(model)
            self._fill_models(existing)
            for row in range(self.models.rowCount()):
                identifier = self.models.item(row, 1).text()
                if identifier in selected:
                    self.models.cellWidget(row, 0).setChecked(True)
                    self.models.cellWidget(row, 2).setText(selected[identifier])
        self.manual_model.clear()

    def _detect(self):
        selected = self._selected_models()
        if not selected or self._thread is not None:
            return
        inputs = self._connection_inputs()
        if not self._confirmed(detection_message(self._host(inputs[1]), len(selected))):
            return
        self.detect.setEnabled(False)
        self.next.setEnabled(False)
        self._cancel = Event()
        self.detect_status.setText("Starting detection...")
        self.cancel_detect.show()
        self._worker = _DetectWorker(*inputs, [m.identifier for m in selected], self._cancel)
        models = [m.identifier for m in selected]
        self._worker.finished.connect(lambda results: self._probed(inputs, models, results))
        self._worker.progress.connect(self.detect_status.setText)
        self._start_worker()

    def _probed(self, inputs, models, results):
        self._detected(results if inputs == self._connection_inputs() else {})
        self._record("ai.connection.detected", inputs, models=models, completed=sorted(results),
                     payload="built-in test image and sentence")

    def _cancel_detection(self):
        self._cancel.set()
        self.detect_status.setText("Stopping after the current request...")
        self.cancel_detect.setEnabled(False)

    def _detected(self, results):
        self.detect_status.setText("Detection stopped. Completed results are shown." if self._cancel.is_set() else
                                   "Detection finished. Checked capabilities are marked tested." if any(results.values()) else
                                   "Detection could not check the selected models.")
        self.cancel_detect.hide()
        self.cancel_detect.setEnabled(True)
        for model, capabilities in results.items():
            self._origins.setdefault(model, {}).update(capabilities)
        for row in range(self.models.rowCount()):
            model = self.models.item(row, 1).text()
            for cap, origin in results.get(model, {}).items():
                box = self.models.cellWidget(row, 3).findChild(QCheckBox, cap)
                box.blockSignals(True)
                box.setChecked(True)
                box.setText(f"{cap} ({origin})")
                box.blockSignals(False)

    def _selected_models(self):
        selected = []
        for row in range(self.models.rowCount()):
            if not self.models.cellWidget(row, 0).isChecked():
                continue
            name = self.models.cellWidget(row, 2).text().strip()
            selected.append(ConnectionModel(self.models.item(row, 1).text(), name,
                            {cap: self._origins.get(self.models.item(row, 1).text(), {}).get(cap, "your word")
                             for cap in self._model_capabilities() if self.models.cellWidget(row, 3).findChild(QCheckBox, cap).isChecked()}))
        return selected

    def _next(self):
        step = self.pages.currentIndex()
        if step == 0:
            if not self.name.text().strip() or (self.provider.currentData() != "local_onnx" and not self._address()):
                self.error.setText("Enter a name and address for this connection.")
                return
            if self.provider.currentData() == "local_onnx":
                from photoflow.faces import LOCAL_MODEL_ID
                self._origins = {LOCAL_MODEL_ID: {"face": "tested"}}
                self._fill_models((LOCAL_MODEL_ID,))
                self.models.cellWidget(0, 0).setChecked(True)
                self.models.cellWidget(0, 2).setText("Faces")
                self._prepare_routes()
                self._show_step(3)
                return
        elif step == 1:
            if not self._listing or self._listing.state not in ("connected", "unavailable"):
                self.error.setText("Validate the connection first.")
                return
        elif step == 2:
            models = self._selected_models()
            if not models or any(not model.name for model in models):
                self.error.setText("Choose at least one model and give it a short name.")
                return
            if len({model.name for model in models}) != len(models):
                self.error.setText("Each model needs a different short name.")
                return
            self._prepare_routes()
        else:
            self.draft = ConnectionDraft(self.name.text().strip(), self.provider.currentData(), self._address(),
                self._cloud_override(), self._selected_models(), {key: box.currentData() for key, box in self.routes.items()},
                {key for key, box in self.permissions.items() if box.isVisible() and box.isChecked()}, self.key.text(),
                bool(self._listing and self._listing.state == "connected"), self._listing.version if self._listing else "")
            self.key.clear()
            self.accept()
            return
        self._show_step(step + 1)

    def _prepare_routes(self):
        for cap, combo in self.routes.items():
            combo.clear()
            combo.addItem(f"Keep: {self._current_routes.get(cap, 'Nothing')}", "")
            for model in self._selected_models():
                if cap in model.capabilities:
                    combo.addItem(f"{self.name.text().strip()} · {model.name}", model.name)
                    combo.setItemData(combo.count() - 1, model.identifier, Qt.ItemDataRole.ToolTipRole)
        is_cloud = self.provider.currentData() != "local_onnx" and locality_for(self._address(), cloud_override=self._cloud_override()) == "cloud"
        self.privacy_label.setVisible(is_cloud)
        self.wording_button.setVisible(is_cloud)
        for box in self.permissions.values():
            box.setVisible(is_cloud)

    def reject(self):
        self._cancel.set()
        self.key.clear()
        super().reject()
