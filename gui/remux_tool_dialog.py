import logging
import math
import os
import tempfile

from PyQt5 import QtCore, QtGui, QtWidgets

from gui.colors import Colors
from gui.icons import (ADD_FILES_ICON, KEEP_ALL_ICON, KEEP_NONE_ICON, PROCESS_ICON,
                       REMOVE_ALL_ICON, REMOVE_ICON, render_svg)
from remux import build_remux_args, probe_remux_input
from track import AttachmentTrack, AudioTrack, SubtitleTrack, VideoTrack
from utils import find_ffmpeg, find_ffprobe, pretty_duration

logger = logging.getLogger(__name__)


class RemuxTool(QtWidgets.QDialog):
    def __init__(self, start_files=None, parent=None):
        super().__init__(parent)
        self.inputs = []
        self.job = None
        self.setAcceptDrops(True)
        self.init_ui()

        ffmpeg = find_ffmpeg()
        ffprobe = find_ffprobe()
        self.ffmpeg = ffmpeg.ok()
        self.ffprobe = ffprobe.ok()
        if not self.ffmpeg or not self.ffprobe:
            self.status.setText('FFmpeg and FFprobe must be available in PATH.')
        else:
            self.open_files(start_files or [])
        self.update_controls()

    def init_ui(self):
        self.setWindowTitle('Remux Tool')
        self.resize(1100, 650)
        layout = QtWidgets.QVBoxLayout(self)

        toolbar = QtWidgets.QToolBar()
        toolbar.setMovable(False)
        toolbar.setFloatable(False)
        toolbar.setIconSize(QtCore.QSize(32, 32))
        toolbar.setToolButtonStyle(QtCore.Qt.ToolButtonTextUnderIcon)
        layout.addWidget(toolbar)

        def action(icon, label, callback):
            return toolbar.addAction(render_svg(icon, 32, Colors.get_icon_color()), label, callback)

        self.add_action = action(ADD_FILES_ICON, 'Add files', self.add_files)
        self.remove_action = action(REMOVE_ICON, 'Remove\nsource', self.remove_selected)
        self.remove_all_action = action(REMOVE_ALL_ICON, 'Remove all', self.remove_all)
        toolbar.addSeparator()
        self.keep_all_action = action(KEEP_ALL_ICON, 'Keep all\ntracks', lambda: self.set_all_tracks(True))
        self.keep_none_action = action(KEEP_NONE_ICON, 'Keep none\ntracks', lambda: self.set_all_tracks(False))

        self.tracks = QtWidgets.QTreeWidget()
        self.tracks.setHeaderLabels(['Source / Stream', 'Type', 'Codec', 'Language', 'Title / Filename', 'Details'])
        self.tracks.setSelectionMode(QtWidgets.QAbstractItemView.ExtendedSelection)
        self.tracks.setAlternatingRowColors(True)
        self.tracks.setUniformRowHeights(True)
        header = self.tracks.header()
        header.setStretchLastSection(False)
        header.setSectionResizeMode(0, QtWidgets.QHeaderView.Interactive)
        self.tracks.setColumnWidth(0, 300)
        for column in (1, 2, 3, 5):
            header.setSectionResizeMode(column, QtWidgets.QHeaderView.ResizeToContents)
        header.setSectionResizeMode(4, QtWidgets.QHeaderView.Stretch)
        self.tracks.itemChanged.connect(self.update_controls)
        self.tracks.itemSelectionChanged.connect(self.update_controls)
        layout.addWidget(self.tracks, 1)

        self.summary = QtWidgets.QLabel()
        layout.addWidget(self.summary)

        form = QtWidgets.QFormLayout()
        self.chapters = QtWidgets.QComboBox()
        self.chapters.addItem('No chapters', None)
        form.addRow('Chapters from', self.chapters)

        output_layout = QtWidgets.QHBoxLayout()
        self.output_path = QtWidgets.QLineEdit()
        self.output_path.setPlaceholderText('Choose an output video file')
        self.output_path.textChanged.connect(self.update_controls)
        output_layout.addWidget(self.output_path, 1)
        self.browse_button = QtWidgets.QPushButton('Browse…')
        self.browse_button.clicked.connect(self.browse_output)
        output_layout.addWidget(self.browse_button)
        form.addRow('Output file', output_layout)

        self.output_muxer = QtWidgets.QLineEdit()
        self.output_muxer.setPlaceholderText('Auto (use filename extension)')
        self.output_muxer.setToolTip('Optional FFmpeg muxer name, such as mxf_opatom.')
        form.addRow('Output format', self.output_muxer)
        layout.addLayout(form)

        self.progress = QtWidgets.QProgressBar()
        self.progress.setRange(0, 100)
        self.progress.setValue(0)
        layout.addWidget(self.progress)

        bottom = QtWidgets.QHBoxLayout()
        self.status = QtWidgets.QLabel('Add video files or drop them here.')
        self.status.setWordWrap(True)
        bottom.addWidget(self.status, 1)
        self.remux_button = QtWidgets.QPushButton(render_svg(PROCESS_ICON, 24, Colors.get_icon_color()), 'Remux')
        self.remux_button.clicked.connect(self.start_remux)
        self.remux_button.setAutoDefault(False)
        bottom.addWidget(self.remux_button)
        self.cancel_button = QtWidgets.QPushButton('Cancel remux')
        self.cancel_button.clicked.connect(self.cancel_remux)
        self.cancel_button.setAutoDefault(False)
        bottom.addWidget(self.cancel_button)
        layout.addLayout(bottom)

    def dragEnterEvent(self, event):
        if self.job is None and self.ffprobe and event.mimeData().hasUrls():
            event.acceptProposedAction()
        else:
            event.ignore()

    def dropEvent(self, event):
        if self.job is None and self.ffprobe:
            self.open_files([url.toLocalFile() for url in event.mimeData().urls() if url.isLocalFile()])
            event.acceptProposedAction()

    def add_files(self):
        paths, _ = QtWidgets.QFileDialog.getOpenFileNames(
            self, 'Add video files', '',
            'Common video files (*.mkv *.mp4 *.mov *.avi *.webm *.ts *.m2ts *.mpg *.mpeg *.flv *.wmv *.mxf)'
            ';;All files (*)')
        self.open_files(paths)

    @staticmethod
    def same_path(first, second):
        if os.path.normcase(os.path.realpath(first)) == os.path.normcase(os.path.realpath(second)):
            return True
        try:
            return os.path.samefile(first, second)
        except OSError:
            return False

    def open_files(self, paths):
        if self.job is not None or not self.ffprobe:
            return
        errors = []
        self.tracks.blockSignals(True)
        QtWidgets.QApplication.setOverrideCursor(QtCore.Qt.WaitCursor)
        try:
            for path in paths:
                if any(self.same_path(path, source.path) for source in self.inputs):
                    continue
                try:
                    source = probe_remux_input(self.ffprobe, path)
                except (OSError, ValueError, UnicodeError) as error:
                    logger.warning('Unable to open %s: %s', path, error)
                    errors.append(f'{path}\n{error}')
                    continue
                self.inputs.append(source)
                self.add_source_item(source)
        finally:
            self.tracks.blockSignals(False)
            QtWidgets.QApplication.restoreOverrideCursor()

        if self.inputs and not self.output_path.text():
            self.output_path.setText(os.path.splitext(self.inputs[0].path)[0] + '.remuxed.mkv')
        self.update_chapters()
        self.update_controls()
        if self.inputs:
            self.status.setText('Choose the tracks to include in the output.')
        if errors:
            QtWidgets.QMessageBox.warning(self, 'Unable to open files', '\n\n'.join(errors))

    def add_source_item(self, source):
        root = QtWidgets.QTreeWidgetItem(self.tracks, [os.path.basename(source.path)])
        root.setToolTip(0, source.path)
        root.setFlags(root.flags() | QtCore.Qt.ItemIsUserCheckable | QtCore.Qt.ItemIsAutoTristate)
        font = root.font(0)
        font.setBold(True)
        root.setFont(0, font)
        source_details = [pretty_duration(source.duration) if math.isfinite(source.duration) else 'unknown']
        colors = Colors.get_type_colors()
        track_types = {'video': VideoTrack, 'audio': AudioTrack, 'subtitle': SubtitleTrack,
                       'attachment': AttachmentTrack}
        for stream in source.streams:
            kind = stream.get('codec_type', 'unknown')
            tags = {key.lower(): value for key, value in stream.get('tags', {}).items()}
            dispositions = stream.get('disposition', {})
            cover_art = dispositions.get('attached_pic')
            width, height = stream.get('width'), stream.get('height')
            if cover_art and not (width and height):
                filename = tags.get('filename') or 'cover art'
                source_details.append(f'Skipped unreadable {filename}')
                continue

            details = []
            if width and height:
                details.append(f'{width} × {height}')
            if stream.get('channels'):
                channels = stream['channels']
                details.append(f'{channels} {"channel" if channels == 1 else "channels"}')
            if kind == 'attachment' and tags.get('mimetype'):
                details.append(tags['mimetype'])
            details.extend(name for name, enabled in dispositions.items() if enabled and name != 'attached_pic')
            item = QtWidgets.QTreeWidgetItem(root, [
                f'#{stream["index"]}', 'Cover art' if cover_art else kind.capitalize(), stream.get('codec_name', 'unknown'),
                tags.get('language', 'und'), tags.get('filename') or tags.get('title', ''),
                ', '.join(details),
            ])
            item.setData(0, QtCore.Qt.UserRole, stream['index'])
            item.setFlags(item.flags() | QtCore.Qt.ItemIsUserCheckable)
            item.setCheckState(0, QtCore.Qt.Checked)
            track_type = AttachmentTrack if cover_art else track_types.get(kind)
            if track_type:
                item.setBackground(1, QtGui.QColor(colors[track_type]))
        root.setText(5, ' · '.join(source_details))
        root.setExpanded(True)

    def update_chapters(self):
        previous = self.chapters.currentData()
        had_sources = self.chapters.count() > 1
        self.chapters.clear()
        self.chapters.addItem('No chapters', None)
        for source in self.inputs:
            if source.chapter_count:
                self.chapters.addItem(f'{os.path.basename(source.path)} ({source.chapter_count})', source.path)
                self.chapters.setItemData(self.chapters.count() - 1, source.path, QtCore.Qt.ToolTipRole)
        index = self.chapters.findData(previous)
        if not had_sources or index == -1:
            index = 1 if self.chapters.count() > 1 else 0
        self.chapters.setCurrentIndex(index)

    def selected_streams(self):
        selected = {}
        for index, source in enumerate(self.inputs):
            root = self.tracks.topLevelItem(index)
            selected[source.path] = [root.child(i).data(0, QtCore.Qt.UserRole)
                                     for i in range(root.childCount())
                                     if root.child(i).checkState(0) == QtCore.Qt.Checked]
        return selected

    def update_controls(self, *_):
        busy = self.job is not None
        selected = self.selected_streams()
        count = sum(len(indexes) for indexes in selected.values())
        total = sum(self.tracks.topLevelItem(index).childCount() for index in range(len(self.inputs)))
        self.summary.setText(f'{len(self.inputs)} files · {count} of {total} tracks selected')
        available = bool(getattr(self, 'ffmpeg', None) and getattr(self, 'ffprobe', None))
        self.add_action.setEnabled(not busy and available)
        self.remove_action.setEnabled(not busy and bool(self.tracks.selectedItems()))
        for action in (self.remove_all_action, self.keep_all_action, self.keep_none_action):
            action.setEnabled(not busy and bool(self.inputs))
        for widget in (self.tracks, self.chapters, self.output_path, self.browse_button, self.output_muxer):
            widget.setEnabled(not busy)
        self.remux_button.setEnabled(not busy and available and count > 0 and bool(self.output_path.text().strip()))
        self.cancel_button.setEnabled(busy)

    def set_all_tracks(self, keep):
        self.tracks.blockSignals(True)
        for index in range(self.tracks.topLevelItemCount()):
            self.tracks.topLevelItem(index).setCheckState(0, QtCore.Qt.Checked if keep else QtCore.Qt.Unchecked)
        self.tracks.blockSignals(False)
        self.update_controls()

    def remove_selected(self):
        indexes = {self.tracks.indexOfTopLevelItem(item.parent() or item) for item in self.tracks.selectedItems()}
        self.tracks.blockSignals(True)
        for index in sorted(indexes, reverse=True):
            self.tracks.takeTopLevelItem(index)
            del self.inputs[index]
        self.tracks.blockSignals(False)
        self.update_chapters()
        self.update_controls()

    def remove_all(self):
        self.tracks.blockSignals(True)
        self.tracks.clear()
        self.inputs.clear()
        self.tracks.blockSignals(False)
        self.update_chapters()
        self.update_controls()

    def browse_output(self):
        output, _ = QtWidgets.QFileDialog.getSaveFileName(
            self, 'Save remuxed video', self.output_path.text(), 'All files (*)',
            options=QtWidgets.QFileDialog.DontConfirmOverwrite)
        if output:
            if not os.path.splitext(output)[1] and not self.output_muxer.text().strip():
                output += '.mkv'
            self.output_path.setText(output)

    def start_remux(self):
        if self.job is not None:
            return
        output = os.path.abspath(self.output_path.text().strip())
        try:
            if any(self.same_path(output, source.path) for source in self.inputs):
                raise ValueError('The output file must be different from every source file.')
            # Validate the stream selection before requesting overwrite confirmation.
            selected = self.selected_streams()
            muxer = self.output_muxer.text().strip()
            args, duration = build_remux_args(self.inputs, selected, self.chapters.currentData(), output, muxer)
            overwrite = os.path.lexists(output)
            if overwrite:
                if not os.path.isfile(output):
                    raise ValueError('The output path is not a regular file.')
                answer = QtWidgets.QMessageBox.question(self, 'Replace file?', f'Replace {output}?',
                                                        QtWidgets.QMessageBox.Yes | QtWidgets.QMessageBox.No,
                                                        QtWidgets.QMessageBox.No)
                if answer != QtWidgets.QMessageBox.Yes:
                    return
            # Keep the output basename for format detection and stage any sidecar files here as well.
            temporary_dir = tempfile.TemporaryDirectory(prefix='.trimmer-', dir=os.path.dirname(output))
        except (OSError, ValueError) as error:
            QtWidgets.QMessageBox.warning(self, 'Unable to remux', str(error))
            return

        self.output = output
        self.temporary_dir = temporary_dir
        self.temporary = os.path.join(temporary_dir.name, os.path.basename(output))
        self.overwrite = overwrite
        self.duration = duration if math.isfinite(duration) else 0
        self.cancelled = False
        self.progress_buffer = b''
        self.progress_report = {}
        self.error_output = ''
        args[-1] = self.temporary

        self.job = QtCore.QProcess(self)
        self.job.readyReadStandardOutput.connect(self.read_progress)
        self.job.readyReadStandardError.connect(self.read_error)
        self.job.finished.connect(self.job_finished)
        self.job.errorOccurred.connect(self.process_error)
        self.progress.setRange(0, 100 if self.duration > 0 else 0)
        self.progress.setFormat('%p%')
        self.progress.setValue(0)
        self.status.setText('Remuxing selected tracks…')
        self.update_controls()
        logger.debug('Running remux: %s', [self.ffmpeg, *args])
        self.job.start(self.ffmpeg, args)

    def read_progress(self):
        self.progress_buffer += bytes(self.job.readAllStandardOutput())
        lines = self.progress_buffer.split(b'\n')
        self.progress_buffer = lines.pop()
        for line in lines:
            key, _, value = line.decode('ascii', errors='replace').strip().partition('=')
            value = value.strip()
            if key == 'progress':
                self.update_progress(self.progress_report)
                self.progress_report.clear()
            elif value and value != 'N/A':
                self.progress_report[key] = value

    def update_progress(self, report):
        if self.duration > 0:
            try:
                percentage = int(int(report.get('out_time_us', '')) / 1_000_000 / self.duration * 100)
            except ValueError:
                pass
            else:
                self.progress.setValue(max(self.progress.value(), min(99, percentage)))

        fps = report.get('fps')
        speed = report.get('speed')
        details = []
        if fps is not None:
            fps_text = f'FPS: {fps}'
            if speed is not None:
                fps_text += f' ({speed} of realtime)'
            details.append(fps_text)
        elif speed is not None:
            details.append(f'{speed} of realtime')
        if (frame := report.get('frame')) is not None:
            details.append(f'{frame} frames processed')

        self.progress.setFormat(' · '.join(['%p%', *details]))
        if self.duration <= 0 and details and not self.cancelled:
            self.status.setText(' · '.join(details))

    def read_error(self):
        self.error_output += bytes(self.job.readAllStandardError()).decode('utf-8', errors='replace')
        self.error_output = self.error_output[-65536:]

    def process_error(self, error):
        if error == QtCore.QProcess.FailedToStart:
            self.finish_remux(False, self.job.errorString())

    def job_finished(self, exit_code, exit_status):
        self.read_progress()
        self.read_error()
        success = exit_status == QtCore.QProcess.NormalExit and exit_code == 0
        self.finish_remux(success, self.error_output.strip() or f'FFmpeg exited with code {exit_code}.')

    def finish_remux(self, success, error):
        if self.cancelled:
            success = False
        if success:
            try:
                if (os.listdir(self.temporary_dir.name) != [os.path.basename(self.output)]
                        or not os.path.isfile(self.temporary)):
                    raise ValueError('The selected format must produce a single output file.')
                if not self.overwrite and os.path.lexists(self.output):
                    raise FileExistsError(f'Output file already exists: {self.output}')
                os.replace(self.temporary, self.output)
            except (OSError, ValueError) as exception:
                success = False
                error = str(exception)

        try:
            self.temporary_dir.cleanup()
        except OSError as exception:
            logger.warning('Unable to remove temporary directory %s: %s', self.temporary_dir.name, exception)
            if not success:
                error += f'\nUnable to remove temporary files: {exception}'
                self.cancelled = False

        self.job.deleteLater()
        self.job = None
        self.progress.setRange(0, 100)
        if not success:
            self.progress.setFormat('%p%')
        self.progress.setValue(100 if success else 0)
        self.update_controls()
        if success:
            self.status.setText(f'Saved {self.output}')
        elif self.cancelled:
            self.status.setText('Remux cancelled.')
        else:
            self.status.setText('Remux failed.')
            logger.error('Remux failed: %s', error)
            QtWidgets.QMessageBox.critical(self, 'Remux failed', error)

    def cancel_remux(self):
        if self.job is not None:
            self.cancelled = True
            self.status.setText('Cancelling remux…')
            self.cancel_button.setEnabled(False)
            self.job.kill()

    def reject(self):
        if self.job is not None:
            answer = QtWidgets.QMessageBox.question(self, 'Cancel remux?', 'Cancel the current remux?',
                                                    QtWidgets.QMessageBox.Yes | QtWidgets.QMessageBox.No,
                                                    QtWidgets.QMessageBox.No)
            if answer == QtWidgets.QMessageBox.Yes:
                self.cancel_remux()
            return
        super().reject()

    def closeEvent(self, event):
        if self.job is not None:
            event.ignore()
            self.reject()
        else:
            super().closeEvent(event)
