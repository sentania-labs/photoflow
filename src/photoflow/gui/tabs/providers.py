"""AI features (Settings, Advanced): the connection cards, the four routing choices, and the AI index.

A connection owns its models. Add, Edit (short names, capabilities, the
key, what may be sent, Remove) and Check again are each one `AI_ACTION`
job through the engine, so the catalog is only ever touched on the worker
and the page and the console run the same function. Permissions are the
cloud checkboxes in Edit, with the exact wording one click away.

Two things this page never does: show a key, and send anything itself.
Check again asks the worker, which asks the endpoint the smallest possible
questions and never an image.
"""

from __future__ import annotations

import contextlib
from urllib.parse import urlsplit

from PySide6.QtCore import Qt, Signal
from PySide6.QtWidgets import (
    QCheckBox,
    QComboBox,
    QDialog,
    QDialogButtonBox,
    QFormLayout,
    QFrame,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QMessageBox,
    QPlainTextEdit,
    QPushButton,
    QScrollArea,
    QVBoxLayout,
    QWidget,
)

from photoflow.gui.connection_dialog import JOB_DESCRIPTIONS, PRIVACY, ConnectionDialog, key_check_message
from photoflow.gui import collisions
from photoflow.gui.engine import EVERY_SOURCE, Job, JobKind
from photoflow.gui.widgets import offer
from photoflow.gui.providers_model import AiRequest
from photoflow.providers import CLOUD, AiStatus, authorization_wording

__all__ = ["ProvidersTab"]




class _PermissionBox(QCheckBox):
    def nextCheckState(self) -> None:
        self.setCheckState(Qt.CheckState.Unchecked if self.checkState() == Qt.CheckState.Checked else Qt.CheckState.Checked)



class ProvidersTab(QWidget):
    #: Slice 21: the owner wants the Compare page (the window routes it).
    compare_requested = Signal()
    enabled_changed = Signal(bool)

    def __init__(self, controller, config, context, parent=None) -> None:
        super().__init__(parent)
        self.setStyleSheet("QCheckBox::indicator { width: 14px; height: 14px; border: 1px solid palette(mid); background: palette(base); } QCheckBox::indicator:checked { background: palette(highlight); border: 1px solid palette(highlight); } QCheckBox::indicator:indeterminate { background: palette(mid); }")
        self._controller = controller
        self._config = config
        self.status: AiStatus | None = None
        self._refresh_pending = False
        self._pending_actions = 0
        self._first_failure = ""
        self._build_connections_page()
        self._render_placeholder()
        if controller is not None:
            controller.job_finished.connect(self._on_job_finished)
            # Not the engine's idle state: only a change to the AI connections, or to the search words, greys a button here the documented contract.
            if hasattr(controller, "work_changed"):
                controller.work_changed.connect(self._sync_buttons)


    def _build_connections_page(self) -> None:
        outer = QVBoxLayout(self)
        heading = QLabel("<h2>AI</h2>")
        outer.addWidget(heading)
        self.enabled_toggle = QCheckBox("Enable AI features")
        self.enabled_toggle.setChecked(bool(getattr(getattr(self._config, "ai", None), "enabled", False)))
        self.enabled_toggle.toggled.connect(self._save_enabled)
        outer.addWidget(self.enabled_toggle)
        explanation = QLabel("Captions, search by meaning and event names. Faces are always handled on this PC. When off, nothing is sent automatically and these features pause; checking a connection asks you first.")
        explanation.setWordWrap(True)
        outer.addWidget(explanation)
        self.store_line = QLabel("")
        self.store_line.setProperty("lattice", "muted")
        self.store_line.setWordWrap(True)
        outer.addWidget(self.store_line)
        scroll = QScrollArea()
        scroll.setWidgetResizable(True)
        body = QWidget()
        self._body_layout = QVBoxLayout(body)
        self._body_layout.addWidget(QLabel("<h3>Connections</h3>"))
        migration = QLabel("Existing AI settings appear here as models. Models using the same address and key share a connection.")
        migration.setWordWrap(True)
        self._body_layout.addWidget(migration)
        self._cards = QVBoxLayout()
        self._body_layout.addLayout(self._cards)
        self.add_connection_button = QPushButton("Add a connection...")
        self.add_connection_button.clicked.connect(self._add_connection)
        self._body_layout.addWidget(self.add_connection_button)
        self._body_layout.addWidget(QLabel("<h3>Which model does what</h3>"))
        form = QFormLayout()
        self.routing_boxes = {}
        for label, key in (("Text", "text"), ("Vision", "vision"), ("Embeddings", "embeddings")):
            combo = QComboBox()
            combo.currentIndexChanged.connect(lambda _index, cap=key: self._save_route(cap))
            self.routing_boxes[key] = combo
            row = QHBoxLayout()
            row.addWidget(combo, 1)
            purpose = QLabel(JOB_DESCRIPTIONS[key])
            purpose.setWordWrap(True)
            row.addWidget(purpose, 1)
            form.addRow(label, row)
        self.faces_line = QLabel("Handled on this PC with the built-in models; no outside provider is used. Get them with Download face models on the People tab.")
        self.faces_line.setWordWrap(True)
        form.addRow("Faces", self.faces_line)
        self._body_layout.addLayout(form)
        self.text_routing_note = QLabel()
        self.text_routing_note.setWordWrap(True)
        self._body_layout.addWidget(self.text_routing_note)
        warning = QLabel("Changing the embeddings model makes the search index stale. PhotoFlow rebuilds it the next time it gets photos.")
        warning.setWordWrap(True)
        self._body_layout.addWidget(warning)
        index_row = QHBoxLayout()
        self.index_summary = QLabel()
        self.index_summary.setWordWrap(True)
        index_row.addWidget(self.index_summary, 1)
        self.forget_button = QPushButton("Forget the AI index...")
        self.forget_button.setToolTip(
            "Delete every caption and every embedding PhotoFlow has saved. Connections, keys and permissions stay; "
            "the next check builds the index again."
        )
        self.forget_button.clicked.connect(self._confirm_forget)
        index_row.addWidget(self.forget_button)
        self._body_layout.addLayout(index_row)
        self.page_message = QLabel()
        self.page_message.setWordWrap(True)
        self._body_layout.addWidget(self.page_message)
        self.compare_models_button = QPushButton("Compare models...")
        self.compare_models_button.clicked.connect(self.compare_requested.emit)
        self.compare_models_button.setEnabled(bool(getattr(getattr(self._config, "ai", None), "enabled", False)))
        self._body_layout.addWidget(self.compare_models_button)
        self._body_layout.addStretch()
        scroll.setWidget(body)
        outer.addWidget(scroll, 1)
        available = self._config is not None and self._controller is not None
        self.enabled_toggle.setEnabled(available)
        self._action_buttons = [self.add_connection_button, self.forget_button]
        self._sync_buttons()
        for combo in self.routing_boxes.values():
            combo.setEnabled(available)

    def _add_connection(self) -> None:
        dialog = ConnectionDialog(self, current_routes=self._current_routes(), audit=self._audit, confirm=self._confirm_send)
        if dialog.exec() and dialog.draft is not None:
            self._submit(AiRequest(action="add-connection", name=dialog.draft.name, connection=dialog.draft))

    def _audit(self, event: str, fields: dict) -> None:
        if self._config is None:
            return
        from photoflow import cli

        with contextlib.closing(cli.build_sink(self._config)) as sink:
            sink.emit(event, fields)

    def _current_routes(self) -> dict[str, str]:
        if self.status is None:
            return {}
        names = {pid: f"{name} · {alias}" for _, name, models in self.status.connections for pid, alias, _ in models}
        tasks = {"caption": "vision", "embed": "embeddings", "faces": "face", "search": "text"}
        choices = {choice.task: names.get(choice.profile.id, choice.profile.name) if choice.profile else "Nothing"
                   for choice in self.status.choices}
        result = {cap: choices.get(task, "Nothing") for task, cap in tasks.items()}
        if choices.get("suggest", result["text"]) != result["text"]:
            result["text"] = f"Search: {result['text']}; suggestions: {choices['suggest']}"
        return result

    def _save_enabled(self, enabled: bool) -> None:
        self._submit(AiRequest(action="settings", name="", enabled=enabled))

    def _confirm_forget(self) -> None:
        answer = QMessageBox.question(self, "Forget the AI index", "Remove saved captions and search data? PhotoFlow can rebuild them later.")
        if answer == QMessageBox.StandardButton.Yes:
            self._on_forget()

    def _save_route(self, capability: str) -> None:
        combo = self.routing_boxes[capability]
        if combo.signalsBlocked():
            return
        profile = combo.currentData()
        tasks = {"text": ("search", "suggest"), "vision": ("caption",), "embeddings": ("embed",)}
        self._submit(AiRequest(action="settings", name="", routes=tuple((task, profile or "") for task in tasks[capability])))

    # -- refresh -----------------------------------------------------------

    def reconfigure(self, config) -> None:
        """Adopt a config applied in place; the next refresh reads from it."""
        self._config = config

    def request_refresh(self) -> None:
        """Queue the status read. Coalesced: one in flight at a time; nothing with no config."""
        if self._config is None or self._controller is None or self._refresh_pending:
            return
        if self._controller.submit(Job(JobKind.AI_STATUS, EVERY_SOURCE)):
            self._refresh_pending = True

    def _on_job_finished(self, result) -> None:
        if result.job.kind == JobKind.AI_STATUS:
            self._refresh_pending = False
        if result.job.kind == JobKind.INDEX_FORGET:
            self.page_message.setText("Forgot the AI index: every caption and embedding is deleted." if result.ok else f"index forget: {result.message or result.status}")
            self.request_refresh()
            return
        if result.job.kind not in (JobKind.AI_STATUS, JobKind.AI_ACTION):
            return
        if isinstance(result.payload, AiStatus):
            self.render(result.payload)
        elif result.job.kind == JobKind.AI_STATUS:
            self.page_message.setText(f"Refresh failed: {result.message or result.status}")
        if result.job.kind == JobKind.AI_ACTION:
            self._pending_actions = max(0, self._pending_actions - 1)
            if result.job.ai.action == "check-connection":
                self.page_message.setText(result.message)
            else:
                if result.ok and result.job.ai.action == "settings" and isinstance(result.payload, AiStatus):
                    self.compare_models_button.setEnabled(result.payload.enabled)
                    self.enabled_changed.emit(result.payload.enabled)
                if not result.ok:
                    self._first_failure = self._first_failure or result.message or "Could not save the AI settings. Please try again."
                    self.request_refresh()
                self.page_message.setText(self._first_failure or "Saved.")
            if not self._pending_actions:
                self._first_failure = ""

    def _sync_buttons(self) -> None:
        """Offer the two buttons that start work, or grey them with the reason in the tip. Called whenever the work in hand changes."""
        missing = "" if self._config is not None and self._controller is not None else "Choose your photos folder in Settings first."
        for button, action in ((self.add_connection_button, collisions.AI_EDIT), (self.forget_button, collisions.FORGET_SEARCH_WORDS)):
            why = missing or collisions.blocked(self._controller, action)
            offer(button, not why, why)

    # -- rendering ---------------------------------------------------------

    def _render_placeholder(self) -> None:
        if self._config is None:
            self.page_message.setText("Set up your folders in Settings, then add the people whose photos you want under Whose photos.")

    def render(self, status: AiStatus) -> None:
        """Rebuild the cards, the routing choices and the lines from one `AiStatus`. UI thread only."""
        self.status = status
        store = f"Credentials: {status.credential_store}."
        if status.credential_fallback:
            store += " The encrypted-file fallback is in use because no OS keyring was found; no key is in the settings file or PhotoFlow's records."
        self.store_line.setText(store)
        self._render_connections(status)

    def _render_connections(self, status: AiStatus) -> None:
        self.enabled_toggle.blockSignals(True)
        self.enabled_toggle.setChecked(status.enabled)
        self.enabled_toggle.blockSignals(False)
        while self._cards.count():
            item = self._cards.takeAt(0)
            if item.widget() is not None:
                item.widget().deleteLater()
        by_id = {p.profile.id: p for p in status.profiles}
        labels = {}
        for connection_id, name, models in status.connections:
            entries = [(by_id[pid], alias) for pid, alias, _ in models if pid in by_id]
            if not entries:
                continue
            card = QFrame()
            card.setFrameShape(QFrame.Shape.StyledPanel)
            row = QHBoxLayout(card)
            details = QVBoxLayout()
            cloud = entries[0][0].locality == CLOUD
            title = QLabel(f"{name}  ·  {'cloud' if cloud else 'on your network'}")
            title.setTextFormat(Qt.TextFormat.PlainText)
            details.addWidget(title)
            for entry, alias in entries:
                labels[entry.profile.name] = (name, alias)
                text = QLabel(f"{alias}  ·  {entry.profile.model}  ·  {', '.join(entry.profile.capabilities)}")
                text.setTextFormat(Qt.TextFormat.PlainText)
                text.setWordWrap(True)
                details.addWidget(text)
            checked = entries[0][0].validation
            if checked is not None:
                from datetime import datetime

                try:
                    when = datetime.fromisoformat(checked.checked_at.replace("Z", "+00:00")).astimezone().strftime("%b %d, %Y %I:%M %p")
                except ValueError:
                    when = "recently"
                line = QLabel(f"Checked {when}: {'connected' if checked.ok else 'could not connect'}.")
                line.setTextFormat(Qt.TextFormat.PlainText)
                details.addWidget(line)
            if cloud:
                counts = [set(entry.authorized_kinds) for entry, _ in entries]
                shared = set.intersection(*counts) if counts else set()
                words = [text for key, text in PRIVACY if key in shared]
                summary = QLabel("May receive: " + (", ".join(words) if words else "nothing"))
                summary.setWordWrap(True)
                details.addWidget(summary)
            row.addLayout(details, 1)
            edit = QPushButton("Edit")
            edit.clicked.connect(lambda _checked=False, cid=connection_id: self._edit_connection(cid))
            row.addWidget(edit)
            if entries[0][0].profile.type != "local_onnx":
                check = QPushButton("Check again")
                check.clicked.connect(lambda _checked=False, cid=connection_id: self._check_connection(cid))
                row.addWidget(check)
            self._cards.addWidget(card)
        if not status.connections:
            self._cards.addWidget(QLabel("No connections yet. Add one to use AI features."))
        choices = {choice.task: choice.profile.name if choice.profile else "" for choice in status.choices}
        current_text = self._current_routes().get("text", "Nothing")
        self.text_routing_note.setText(current_text if choices.get("suggest", choices.get("search", "")) != choices.get("search", "") else "")
        for cap, task in (("text", "search"), ("vision", "caption"), ("embeddings", "embed")):
            combo = self.routing_boxes[cap]
            combo.blockSignals(True)
            combo.clear()
            combo.addItem("Nothing", "")
            for entry in status.profiles:
                if cap in entry.profile.capabilities:
                    connection, alias = labels.get(entry.profile.name, (entry.profile.name, entry.profile.name))
                    combo.addItem(f"{connection} · {alias}", entry.profile.name)
                    combo.setItemData(combo.count() - 1, entry.profile.model, Qt.ItemDataRole.ToolTipRole)
            combo.setCurrentIndex(max(0, combo.findData(choices.get(task, ""))))
            combo.blockSignals(False)
        if status.index is not None:
            self.index_summary.setText(f"AI index: {status.index.captioned} of {status.index.files} photos captioned, {status.index.embedded} ready for search.")
        else:
            self.index_summary.setText("AI index is not available yet.")

    def _edit_connection(self, connection_id: int) -> None:
        if self.status is None:
            return
        connection = next((entry for entry in self.status.connections if entry[0] == connection_id), None)
        if connection is None:
            return
        by_id = {p.profile.id: p for p in self.status.profiles}
        entries = [by_id[pid] for pid, _, _ in connection[2] if pid in by_id]
        if not entries:
            return
        dialog = QDialog(self)
        dialog.setWindowTitle(f"Edit {connection[1]}")
        dialog.resize(600, 700)
        layout = QVBoxLayout(dialog)
        layout.addWidget(QLabel("Models"))
        model_scroll = QScrollArea()
        model_scroll.setWidgetResizable(True)
        model_scroll.setMinimumHeight(200)
        model_container = QWidget()
        model_layout = QVBoxLayout(model_container)
        model_fields = []
        for pid, alias, origins in connection[2]:
            if pid not in by_id:
                continue
            entry = by_id[pid]
            card = QFrame()
            card.setFrameShape(QFrame.Shape.StyledPanel)
            card_layout = QVBoxLayout(card)
            identifier = QLabel(entry.profile.model)
            identifier.setTextFormat(Qt.TextFormat.PlainText)
            identifier.setWordWrap(True)
            identifier.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
            card_layout.addWidget(QLabel("Model on the server"))
            card_layout.addWidget(identifier)
            name = QLineEdit(alias)
            name.setAccessibleName(f"Short name for {entry.profile.model}")
            card_layout.addWidget(QLabel("Short name"))
            card_layout.addWidget(name)
            caps_row = QHBoxLayout()
            cap_boxes = {}
            for capability in ("text", "vision", "embeddings", "face"):
                box = QCheckBox(capability.title())
                box.setChecked(capability in entry.profile.capabilities)
                box.setProperty("origin", origins.get(capability, "your word"))
                box.toggled.connect(lambda _checked, b=box: b.setProperty("origin", "your word"))
                cap_boxes[capability] = box
                caps_row.addWidget(box)
                if capability == "face" and entry.profile.type != "local_onnx":
                    box.setVisible(False)
            card_layout.addLayout(caps_row)
            remove_model = QCheckBox("Remove this model")
            card_layout.addWidget(remove_model)
            model_layout.addWidget(card)
            model_fields.append((entry, name, cap_boxes, remove_model))
        model_scroll.setWidget(model_container)
        layout.addWidget(model_scroll, 1)
        note = QLabel("Removing a model or a capability clears any affected job choice. Its other models and permissions stay.")
        note.setWordWrap(True)
        layout.addWidget(note)
        key = QLineEdit()
        key.setEchoMode(QLineEdit.EchoMode.Password)
        key.setPlaceholderText("Leave empty to keep the current key")
        layout.addWidget(QLabel("Replace the API key"))
        layout.addWidget(key)
        if entries[0].profile.type != "local_onnx":
            add_models = QPushButton("Add models...")
            def open_models():
                wizard = ConnectionDialog(dialog, current_routes=self._current_routes(), audit=self._audit, confirm=self._confirm_send)
                profile = entries[0].profile
                wizard.provider.setCurrentIndex(wizard.provider.findData(profile.type))
                wizard.address.setText(profile.base_url)
                wizard.cloud.setChecked(profile.cloud_override)
                wizard.name.setText(connection[1])
                for field in (wizard.provider, wizard.address, wizard.cloud, wizard.name):
                    field.setEnabled(False)
                for radio in wizard.provider_choices.values():
                    radio.setEnabled(False)
                if wizard.exec() and wizard.draft is not None:
                    self._submit(AiRequest(action="add-connection", name=connection[1], connection=wizard.draft,
                                           connection_id=connection_id))
                    dialog.reject()
            add_models.clicked.connect(open_models)
            layout.addWidget(add_models)
        boxes = {}
        if entries[0].locality == CLOUD:
            title = QLabel("What PhotoFlow may send to this service")
            layout.addWidget(title)
            for kind, text in PRIVACY:
                box = _PermissionBox(text)
                allowed = [kind in entry.authorized_kinds for entry in entries]
                box.setTristate(True)
                box.setCheckState(Qt.CheckState.Checked if all(allowed) else Qt.CheckState.Unchecked if not any(allowed) else Qt.CheckState.PartiallyChecked)
                boxes[kind] = box
                layout.addWidget(box)
            exact = QPushButton("Show the exact wording")
            def show_exact():
                viewer = QDialog(dialog)
                viewer.setWindowTitle("What may be sent")
                viewer.resize(560, 420)
                inner = QVBoxLayout(viewer)
                text = QPlainTextEdit("\n\n".join(authorization_wording(entry.profile, kind) for entry in entries for kind, _ in PRIVACY))
                text.setReadOnly(True)
                inner.addWidget(text)
                viewer.exec()
            exact.clicked.connect(show_exact)
            layout.addWidget(exact)
        remove = QPushButton("Remove connection...")
        def remove_connection():
            answer = QMessageBox.question(dialog, "Remove connection", "Remove this connection and its models? Saved permissions will be revoked.")
            if answer == QMessageBox.StandardButton.Yes:
                for entry in entries:
                    self._submit(AiRequest(action="remove", name=entry.profile.name))
                dialog.reject()
        remove.clicked.connect(remove_connection)
        layout.addWidget(remove)
        buttons = QDialogButtonBox(QDialogButtonBox.StandardButton.Save | QDialogButtonBox.StandardButton.Cancel)
        error = QLabel()
        error.setWordWrap(True)
        layout.addWidget(error)
        def save():
            aliases = [name.text().strip() for _, name, _, removed in model_fields if not removed.isChecked()]
            if any(not alias for alias in aliases) or len(aliases) != len(set(aliases)):
                error.setText("Give each remaining model a different short name.")
                return
            removed_count = sum(removed.isChecked() for _, _, _, removed in model_fields)
            if removed_count:
                message = ("Removing the last model will remove this connection and its saved key. Continue?"
                           if removed_count == len(model_fields) else
                           "Remove the selected models and clear their job choices? Their saved sharing permissions will be revoked.")
                if QMessageBox.question(dialog, "Remove models", message,
                                        QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
                                        QMessageBox.StandardButton.No) != QMessageBox.StandardButton.Yes:
                    return
            dialog.accept()
        buttons.accepted.connect(save)
        buttons.rejected.connect(dialog.reject)
        layout.addWidget(buttons)
        if dialog.exec():
            edits = tuple((entry.profile.id, name.text().strip(),
                           {cap: box.property("origin") for cap, box in cap_boxes.items() if box.isChecked()},
                           remove_model.isChecked()) for entry, name, cap_boxes, remove_model in model_fields)
            removed_ids = {pid for pid, _, _, remove_model in edits if remove_model}
            self._submit(AiRequest(action="edit-models", name=connection[1], connection_id=connection_id, model_edits=edits))
            secret = key.text().strip()
            key.clear()
            if secret:
                for entry in entries:
                    if entry.profile.id not in removed_ids:
                        self._submit(AiRequest(action="set-key", name=entry.profile.name, secret=secret))
            if boxes and len(removed_ids) < len(entries):
                changes = tuple((kind, box.checkState() == Qt.CheckState.Checked) for kind, box in boxes.items()
                                if box.checkState() != Qt.CheckState.PartiallyChecked)
                self._submit(AiRequest(action="permissions", name=connection[1], connection_id=connection_id, permission_changes=changes))

    def _confirm_send(self, message: str) -> bool:
        ai_on = self.status.enabled if self.status is not None else bool(getattr(getattr(self._config, "ai", None), "enabled", False))
        if ai_on:
            return True
        answer = QMessageBox.question(self, "AI is off", f"AI is off. {message}\n\nSend it this one time?",
                                      QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No, QMessageBox.StandardButton.No)
        return answer == QMessageBox.StandardButton.Yes

    def _check_connection(self, connection_id: int) -> None:
        if self.status is not None:
            connection = next((entry for entry in self.status.connections if entry[0] == connection_id), None)
            by_id = {p.profile.id: p for p in self.status.profiles}
            first = by_id.get(connection[2][0][0]) if connection and connection[2] else None
            if first is not None:
                host = urlsplit(first.profile.base_url).hostname or first.profile.base_url
                if not self._confirm_send(key_check_message(host, first.has_credential, stored=True)):
                    return
        self.page_message.setText("Checking the connection...")
        self._submit(AiRequest(action="check-connection", name="", connection_id=connection_id))

    def _submit(self, request: AiRequest) -> None:
        if self._controller is None:
            return
        if self._controller.submit(Job(JobKind.AI_ACTION, EVERY_SOURCE, ai=request)):
            self._pending_actions += 1
        else:
            self.page_message.setText("photoflow is closing; nothing queued.")

    def _on_forget(self) -> None:
        """Slice 19: one `INDEX_FORGET` job; the catalog's captions and vectors go, audited."""
        if self._controller is None or self._config is None:
            return
        if not self._controller.submit(Job(JobKind.INDEX_FORGET, EVERY_SOURCE)):
            self.page_message.setText("photoflow is closing; the action was not queued")
