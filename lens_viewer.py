"""レンズ評価ビューア: メインGUIでレンズを読み込み、サブGUIにOpticStudioの計算結果を表示する。"""
import csv
import itertools
import json
import math
import os
import sys
import tempfile
import textwrap
import threading
import time

# conda環境を有効化せずに起動しても PyQt5 のDLLが見つかるようにする
if not getattr(sys, 'frozen', False):
    os.environ['PATH'] = os.path.join(sys.prefix, 'Library', 'bin') + os.pathsep + os.environ.get('PATH', '')

from PyQt5.QtCore import QSize, Qt, QThread, QTimer, pyqtSignal
from PyQt5.QtGui import QColor, QCursor
from PyQt5.QtWidgets import (
    QAbstractItemView, QApplication, QCheckBox, QComboBox, QDialog, QDockWidget, QDoubleSpinBox, QFileDialog,
    QFormLayout, QGridLayout, QGroupBox, QHBoxLayout, QHeaderView, QLabel, QLineEdit, QListWidget, QListWidgetItem, QMainWindow,
    QMenu, QMessageBox, QPushButton, QRadioButton, QScrollArea, QSizePolicy, QSpinBox, QStackedWidget, QTableWidget, QTableWidgetItem, QToolBar, QToolButton, QToolTip, QVBoxLayout, QWidget)
from matplotlib.backends.backend_agg import FigureCanvasAgg
from matplotlib.backends.backend_qt5agg import FigureCanvasQTAgg, NavigationToolbar2QT
from matplotlib.figure import Figure

import glass
import plots
import ppt
from bridge import DATA, Zemax, ZemaxError

SETTINGS = os.path.join(DATA, 'settings.json')
TRACK = 'ズーム/フォーカス軌道'
SAMPLINGS = ['S_64x64', 'S_128x128', 'S_256x256', 'S_512x512', 'S_1024x1024']
DISTORTIONS = [('F-Tan(θ)', 'F_TanTheta'), ('F-θ', 'F_Theta')]
FIELD_TYPES = [('実像高', 'RealImageHeight'), ('近軸像高', 'ParaxialImageHeight'), ('角度 (°)', 'Angle'), ('物体高', 'ObjectHeight')]
AIMINGS = [('レンズデータのまま', None), ('オフ', 'Off'), ('近軸', 'Paraxial'), ('実光線', 'Real')]
MAIN_PARTS = ['surfaces', 'paraxial', 'rays', 'spherical', 'field', 'fan']   # 先に表示する項目
EXTENSIONS = ('.zos', '.zmx', '.seq')
# (グループ名, [(スケールのキー, 表示名, 最小値)])
SCALES = [
    ('レンズ断面図', [('z_min', 'Z 最小〜最大', None), ('z_max', None, None), ('y_max', 'Y ±', 1e-4)]),
    ('縦収差図', [('sa', '球面収差 ±', 1e-4), ('ast', '非点収差 ±', 1e-4), ('dist', '歪曲収差 ± (%)', 1e-4),
              ('lon_h', '像高 最大', 1e-4)]),
    ('横収差図', [('fan', '横収差 ± (µm)', 1e-4)]),
    ('像高 vs MTF', [('mtf_h', '像高 最大', 1e-4), ('mtf_min', 'MTF 最小〜最大', 0), ('mtf_max', None, 0)]),
    ('ガラスマップ', [('vd_min', 'νd 最小〜最大', 0), ('vd_max', None, 0), ('nd_min', 'nd 最小〜最大', 1), ('nd_max', None, 1)]),
    (TRACK, [('trk_min', '位置 最小〜最大', None), ('trk_max', None, None), ('trk_move', '移動量 ±', 1e-4)]),
]


class Lens:
    """読み込んだレンズ1本分の状態。"""
    ids = itertools.count(1)

    def __init__(self, path):
        self.id = next(self.ids)
        self.path = path
        self.gen = 0                # 計算条件の世代。古い世代の結果は捨てる
        self.load_id = 0            # ファイルを読み直すたびに変える番号
        self.settings = self.good = None    # 計算条件, 表示中の結果を計算した条件
        self.ui = {}                # この条件を作った画面の入力
        self.cache = {}             # {ズーム番号: 結果}
        self.names = {1: '1'}       # {ズーム番号: 表示名}
        self.wanted = 1             # 表示するズーム番号
        self.warnings = []
        self.fresh = True           # この条件での結果がまだない
        self.paused = False         # 中止またはエラーの後。表示に必要な分だけ計算する
        self.pending = set()        # 依頼済みの (ズーム番号, 項目)
        self.track = ''             # 選んだ軌道の名前

    @property
    def freqs(self):
        return self.good['freqs'] if self.good else []

    def tracks(self):
        """軌道の一覧。まだ描けないときは理由の文章。"""
        done = sum(c in self.cache for c in self.names)
        if done < len(self.names):
            return '軌道は全ポジションの計算が終わると表示します（%d / %d）' % (done, len(self.names))
        return plots.find_tracks(self.cache, self.names)

    def chosen_track(self):
        """選んだ軌道。なければ最初の軌道か、描けない理由の文章。"""
        t = self.tracks()
        return t if isinstance(t, str) else next((q for q in t if q['label'] == self.track), t[0])


class Worker(QThread):
    """OpticStudioとの通信を1本のスレッドで順番に処理する。"""
    ready = pyqtSignal(dict)
    done = pyqtSignal(dict, dict, dict)     # 依頼, 読み込み情報, 計算結果
    failed = pyqtSignal(dict, str)

    def __init__(self):
        super().__init__()
        self.jobs = []
        self.cond = threading.Condition()
        self.current = None                 # 表示中のレンズ。この計算を優先する
        self.zemax = self.opened = None

    def put(self, job):
        """依頼を加える。空の辞書は起動だけ、None は終了。"""
        with self.cond:
            self.jobs.append(job)
            self.cond.notify()

    def drop(self, lens=None):
        """そのレンズの（省略時はすべての）未着手の依頼を取り消す。"""
        with self.cond:
            self.jobs = [j for j in self.jobs if j is None or lens and j.get('lens') is not lens]

    def _rank(self, job):
        if not job:
            return -1, False
        lens, main = job['lens'], job['parts'][0] != 'mtf'
        # (表示中のレンズか, 選択中のズームか): (各図, MTF)。MTFは時間がかかるので、切り替えに要る各図を先にする
        table = {(True, True): (0, 3), (True, False): (1, 6), (False, True): (2, 4), (False, False): (5, 7)}
        rank = table[lens is self.current, job['config'] == lens.wanted][0 if main else 1]
        return rank, (job['path'], job['load_id']) != self.opened       # 同じ順位なら、開いているレンズを先に

    def _take(self):
        with self.cond:
            while not self.jobs:
                self.cond.wait()
            if None in self.jobs:
                return None
            return self.jobs.pop(min(range(len(self.jobs)), key=lambda i: self._rank(self.jobs[i]) + (i,)))

    def abort(self):
        """計算中のOpticStudioを強制終了する。次の計算時に自動で起動し直す。"""
        if self.zemax:
            self.zemax.proc.kill()

    def run(self):
        zemax = info = None
        while True:
            job = self._take()
            if job is None:
                break
            try:
                if zemax is None or zemax.proc.poll() is not None:
                    self.opened = None
                    old, zemax = zemax, None
                    if old:
                        old.close()         # 中止した後の片付け
                    try:
                        zemax = Zemax()
                    except Exception:
                        job = dict(job, fatal=True)
                        raise
                    self.zemax = zemax
                    self.ready.emit(zemax.info)
                if job:
                    if (job['path'], job['load_id']) != self.opened:
                        self.opened = None
                        info = zemax.load(job['path'])
                        self.opened = (job['path'], job['load_id'])
                    job = dict(job, config=min(job['config'], info['configs']))
                    result = zemax.analyze(config=job['config'], parts=job['parts'], **job['settings'])
                    if result['system']['afocal']:
                        raise ZemaxError('アフォーカル系には対応していません（収差の単位が異なるため）。')
                    self.done.emit(job, info, result)
            except Exception as e:
                self.failed.emit(job, str(e))
        if zemax:
            zemax.close()


class ScaleBox(QDoubleSpinBox):
    """上下ボタンの刻みが値の約1/10になる入力欄（1.5なら0.1、30なら1）"""

    def stepBy(self, steps):
        v = abs(self.value())
        self.setSingleStep(10.0 ** max(-4, math.floor(math.log10(v) + 1e-9) - 1) if v else 0.1)
        super().stepBy(steps)


class Canvas(FigureCanvasQTAgg):
    def wheelEvent(self, e):
        super().wheelEvent(e)
        e.ignore()                      # 図の上でも、外側のスクロール領域を動かせるようにする


class Plot(QWidget):
    def __init__(self):
        super().__init__()
        self.figure = Figure(facecolor='white')
        self.canvas = Canvas(self.figure)
        self.canvas.setMinimumSize(200, 150)
        self.canvas.mpl_connect('motion_notify_event', self._hover)
        self.canvas.mpl_connect('resize_event', lambda e: getattr(self.figure, 'refit', lambda: None)())
        lay = QVBoxLayout(self)
        lay.setContentsMargins(0, 0, 0, 0)
        lay.setSpacing(0)
        lay.addWidget(self.canvas, 1)
        self.tools = NavigationToolbar2QT(self.canvas, self)
        lay.addWidget(self.tools)

    def _hover(self, e):
        """断面図のレンズやガラスマップの点にカーソルが乗ったら説明を出す。"""
        pick = getattr(self.figure, 'pick', None)
        text = pick(e.x, e.y) if pick and e.xdata is not None else None
        if text:
            QToolTip.showText(QCursor.pos(), text, self.canvas)
            return
        if e.xdata is not None:
            for path, text, ax in reversed(getattr(self.figure, 'hover', [])):
                if e.inaxes is ax and path.contains_point((e.xdata, e.ydata)):
                    QToolTip.showText(QCursor.pos(), text, self.canvas)
                    return
        QToolTip.hideText()


class GlassMap(Plot):
    """ガラスマップ。表示するメーカーと、廃止された硝材を出すかを選べる。"""
    changed = pyqtSignal()

    def __init__(self):
        super().__init__()
        self.catalogs = {}
        self.makers = {}
        button = QToolButton(text='メーカー ', popupMode=QToolButton.InstantPopup)
        menu = QMenu(button)
        for i, (name, _) in enumerate(glass.MAKERS):
            a = menu.addAction(name)
            a.setCheckable(True)
            a.setChecked(i < 2)
            a.toggled.connect(lambda _: self.changed.emit())
            self.makers[name] = a
        button.setMenu(menu)
        self.obsolete = QCheckBox('旧硝材も表示', toggled=lambda _: self.changed.emit())
        row = QHBoxLayout()
        row.setContentsMargins(6, 2, 6, 2)
        row.addWidget(button)
        row.addWidget(self.obsolete)
        row.addStretch(1)
        self.layout().insertLayout(0, row)

    def selected(self):
        """{メーカー: (記号の番号, 硝材)}。記号はメーカーごとに固定する。"""
        return {n: (i, self.catalogs[n]) for i, (n, a) in enumerate(self.makers.items()) if a.isChecked() and n in self.catalogs}


class TrackPlot(Plot):
    """ズーム/フォーカス軌道。どの軌道を描くか、横軸と縦軸の取り方を選べる。"""
    changed = pyqtSignal()
    picked = pyqtSignal(str)

    def __init__(self):
        super().__init__()
        self.kind = 'zoom'
        self.move = {'zoom': 0, 'focus': 1, 'all': 0}      # フォーカスの移動は小さいので、移動量を既定にする
        self.choice, self.axis = QComboBox(), QComboBox()
        self.choice.setSizeAdjustPolicy(QComboBox.AdjustToContents)
        self.choice.currentIndexChanged.connect(lambda i: i >= 0 and self.picked.emit(self.choice.itemText(i)))
        self.axis.addItems(['像面からの位置', '移動量'])
        self.axis.currentIndexChanged.connect(self._moved)
        self.even = QCheckBox('縦軸を等間隔にする', checked=True, toggled=lambda _: self.changed.emit())
        self.even.setToolTip('外すと、ズームは焦点距離（対数）、フォーカスは物体距離（逆数）に比例した間隔になります。')
        row = QHBoxLayout()
        row.setContentsMargins(6, 2, 6, 2)
        for q in (self.choice, QLabel('　横軸'), self.axis, self.even):
            row.addWidget(q)
        row.addStretch(1)
        self.layout().insertLayout(0, row)

    def _moved(self, i):
        self.move[self.kind] = i
        self.changed.emit()

    def set_tracks(self, tracks, track):
        """選択肢を作り直す（変更の通知は出さない）。"""
        names = [] if isinstance(tracks, str) else [t['label'] for t in tracks]
        for w in (self.choice, self.axis):
            w.blockSignals(True)
        if [self.choice.itemText(i) for i in range(self.choice.count())] != names:
            self.choice.clear()
            self.choice.addItems(names)
        if names:
            self.kind = track['kind']
            self.choice.setCurrentIndex(names.index(track['label']))
            self.axis.setCurrentIndex(self.move[self.kind])
        for w in (self.choice, self.axis):
            w.blockSignals(False)
            w.setEnabled(bool(names))
        self.even.setEnabled(bool(names))

    def options(self):
        """図の描き方。比較ウィンドウでも同じものを使う。"""
        return dict(self.move), self.even.isChecked()


def paint_track(fig, track, sc, options, current):
    move, even = options
    plots.draw_track(fig, track, sc, not isinstance(track, str) and bool(move[track['kind']]), even, current)


class ZoomBar(QWidget):
    """ズームの一覧と ◀ ▶"""
    moved = pyqtSignal(int)             # ズーム番号

    def __init__(self, width=0):
        super().__init__()
        self.combo = QComboBox(minimumWidth=width)
        self.combo.setSizeAdjustPolicy(QComboBox.AdjustToContents)
        self.combo.setFocusPolicy(Qt.StrongFocus)
        self.combo.wheelEvent = lambda e: e.ignore()        # スクロール中に切り替わらないようにする
        self.combo.currentIndexChanged.connect(self._changed)
        self.prev = QToolButton(text='◀', clicked=lambda: self._step(-1))
        self.next = QToolButton(text='▶', clicked=lambda: self._step(1))
        lay = QHBoxLayout(self)
        lay.setContentsMargins(0, 0, 0, 0)
        lay.setSpacing(2)
        for w in (self.prev, self.combo, self.next):
            lay.addWidget(w)

    def _step(self, d):
        self.combo.setCurrentIndex(max(0, min(self.combo.count() - 1, self.combo.currentIndex() + d)))

    def _changed(self, i):
        self._buttons()
        if i >= 0:
            self.moved.emit(i + 1)

    def _buttons(self):
        i, n = self.combo.currentIndex(), self.combo.count()
        self.combo.setEnabled(n > 1)
        self.prev.setEnabled(i > 0)
        self.next.setEnabled(i < n - 1)

    def set(self, names, config):
        """一覧と現在位置を設定する（変更の通知は出さない）。"""
        self.combo.blockSignals(True)
        if [self.combo.itemText(i) for i in range(self.combo.count())] != names:
            self.combo.clear()
            self.combo.addItems(names)
        self.combo.setCurrentIndex(config - 1)
        self.combo.blockSignals(False)
        self._buttons()


class Table(QTableWidget):
    def __init__(self):
        super().__init__()
        self.setEditTriggers(QAbstractItemView.NoEditTriggers)
        self.verticalHeader().hide()
        self.verticalHeader().setDefaultSectionSize(22)

    def fill(self, head, rows, colors=None):
        """colors は行ごとの背景色（なければ None）。"""
        # 列幅は最後に1回だけ合わせる（自動調整のまま1マスずつ入れると数秒かかる）
        self.setUpdatesEnabled(False)
        self.horizontalHeader().setSectionResizeMode(QHeaderView.Interactive)
        self.setColumnCount(len(head))
        self.setHorizontalHeaderLabels(head)
        self.setRowCount(len(rows))
        for i, row in enumerate(rows):
            for j, v in enumerate(row):
                item = QTableWidgetItem(v)
                number = v.replace('*', '').replace('.', '').replace('-', '').replace('e', '').replace('+', '').isdigit() or v == '∞'
                item.setTextAlignment(int(Qt.AlignVCenter | (Qt.AlignRight if number else Qt.AlignLeft)))
                if colors and colors[i]:
                    item.setBackground(QColor(colors[i]))
                    item.setForeground(QColor(plots.INK))
                self.setItem(i, j, item)
        self.resizeColumnsToContents()
        self.setUpdatesEnabled(True)


class SubWindow(QMainWindow):
    """図表を並べるサブGUI。各パネルは切り離し・並べ替え・非表示ができる。"""
    zoom_changed = pyqtSignal(int)
    lens_changed = pyqtSignal(int)

    def __init__(self):
        super().__init__()
        self.setWindowTitle('レンズ評価図')
        self.setDockNestingEnabled(True)
        self.resize(1500, 900)
        self.layout_, self.lon, self.fan, self.mtf = Plot(), Plot(), Plot(), Plot()
        self.glass, self.track = GlassMap(), TrackPlot()
        self.rdn, self.coef = Table(), Table()
        self.coef.hide()
        table = QWidget()
        lay = QVBoxLayout(table)
        lay.setContentsMargins(0, 0, 0, 0)
        lay.addWidget(self.rdn, 3)
        lay.addWidget(self.coef, 1)
        self.paraxial, self.lenses = Table(), Table()
        para = QWidget()
        lay = QVBoxLayout(para)
        lay.setContentsMargins(0, 0, 0, 0)
        lay.addWidget(self.paraxial, 1)
        lay.addWidget(self.lenses, 1)
        self.plots = [('断面図', self.layout_), ('縦収差図', self.lon), ('横収差図', self.fan), ('像高vsMTF', self.mtf),
                      ('ガラスマップ', self.glass), ('軌道', self.track)]
        d = {}
        for name, w in [('レンズ断面図', self.layout_), ('RDN', table), ('近軸量・焦点距離', para), ('ガラスマップ', self.glass), (TRACK, self.track),
                        ('縦収差図', self.lon), ('横収差図', self.fan), ('像高 vs MTF', self.mtf)]:
            d[name] = QDockWidget(name, self)
            d[name].setObjectName(name)
            d[name].setWidget(w)
            self.addDockWidget(Qt.TopDockWidgetArea, d[name])
        # 左: 断面図・軌道、中央: 横収差図、右上: RDNなど、右下: 縦収差図・MTF
        self.splitDockWidget(d['レンズ断面図'], d['横収差図'], Qt.Horizontal)
        self.splitDockWidget(d['横収差図'], d['RDN'], Qt.Horizontal)
        self.splitDockWidget(d['RDN'], d['縦収差図'], Qt.Vertical)
        self.tabifyDockWidget(d['レンズ断面図'], d[TRACK])
        self.tabifyDockWidget(d['縦収差図'], d['像高 vs MTF'])
        self.tabifyDockWidget(d['RDN'], d['近軸量・焦点距離'])
        self.tabifyDockWidget(d['近軸量・焦点距離'], d['ガラスマップ'])
        self.docks, self.arranged = d, False
        menu = self.menuBar().addMenu('表示')
        for k in d.values():
            menu.addAction(k.toggleViewAction())

        bar = QToolBar('レンズ', self, objectName='レンズ', movable=False)
        self.addToolBar(bar)
        self.lens = QComboBox(minimumWidth=380)
        self.lens.setSizeAdjustPolicy(QComboBox.AdjustToContents)
        self.lens.currentIndexChanged.connect(lambda i: i >= 0 and self.lens_changed.emit(i))
        self.remove_btn = QPushButton('一覧から外す')
        self.compare_btn = QPushButton('レンズを比較…')
        self.export_btn = QPushButton('PowerPointに出力…')
        for w in (QLabel(' レンズ '), self.lens, self.remove_btn, self.compare_btn, self.export_btn):
            bar.addWidget(w)
        self.addToolBarBreak()
        bar = QToolBar('ズーム', self, objectName='ズーム', movable=False)
        self.addToolBar(bar)
        self.zooms = ZoomBar(160)
        self.zoom = self.zooms.combo
        self.zooms.moved.connect(self.zoom_changed)
        self.summary = QLabel()
        self.summary.setTextInteractionFlags(Qt.TextSelectableByMouse)
        for w in (QLabel(' ズーム '), self.zooms, QLabel('　'), self.summary):
            bar.addWidget(w)

    def showEvent(self, e):
        super().showEvent(e)
        if not self.arranged:           # 大きさの割り振りは、表示してからでないと効かない
            self.arranged = True
            for k in ('レンズ断面図', 'RDN', '像高 vs MTF'):
                self.docks[k].raise_()
            QTimer.singleShot(0, self._arrange)     # 前に出した後で割り振らないと、図が枠の大きさに追従しない

    def _arrange(self):
        d = self.docks
        self.resizeDocks([d['レンズ断面図'], d['横収差図'], d['RDN']], [740, 540, 637], Qt.Horizontal)
        self.resizeDocks([d['RDN'], d['像高 vs MTF']], [463, 466], Qt.Vertical)

    def set_lenses(self, names, paths, index):
        """レンズの一覧と選択位置を設定する（変更の通知は出さない）。"""
        self.lens.blockSignals(True)
        self.lens.clear()
        self.lens.addItems(names)
        for i, p in enumerate(paths):
            self.lens.setItemData(i, p, Qt.ToolTipRole)
        self.lens.setCurrentIndex(index)
        self.lens.setToolTip(paths[index] if 0 <= index < len(paths) else '')
        self.lens.blockSignals(False)
        self.lens.setEnabled(len(names) > 1)
        self.remove_btn.setEnabled(bool(names))
        self.export_btn.setEnabled(bool(names))
        self.compare_btn.setEnabled(len(names) > 1)
        self.compare_btn.setToolTip('' if len(names) > 1 else 'レンズデータを2本以上開くと使えます。')

    def clear(self, text):
        for _, p in self.plots:
            plots.blank(p.figure, text)
            p.canvas.draw_idle()
        for t in (self.rdn, self.coef, self.paraxial, self.lenses):
            t.setRowCount(0)
        self.summary.setText('')


class NameLabel(QLabel):
    """幅に入らない名前は中央を省略して表示する。"""

    def __init__(self):
        super().__init__()
        self.setSizePolicy(QSizePolicy.Ignored, QSizePolicy.Fixed)
        self.setStyleSheet('font-weight: bold; padding: 0px 6px; background: #f0f0f0;')
        self.setFixedHeight(self.fontMetrics().height() + 10)
        self.name = ''

    def set_name(self, name):
        self.name = name
        self.setToolTip(name)
        self._fit()

    def _fit(self):
        self.setText(self.fontMetrics().elidedText(self.name, Qt.ElideMiddle, self.width() - 14))

    def resizeEvent(self, e):
        super().resizeEvent(e)
        self._fit()


class Cell(QWidget):
    """比較ウィンドウの1マス。レンズ1本のグラフ1つ。"""

    def __init__(self, width, height):
        super().__init__()
        self.label, self.plot, self.zooms = NameLabel(), Plot(), ZoomBar()
        self.zooms.combo.setMaximumWidth(150)
        self.plot.canvas.setMinimumSize(width, height)
        self.plot.tools.setIconSize(QSize(16, 16))
        self.plot.tools.setFixedHeight(28)
        lay = QVBoxLayout(self)
        lay.setContentsMargins(0, 0, 0, 0)
        lay.setSpacing(0)
        head = QHBoxLayout()
        head.setSpacing(2)
        head.addWidget(self.label, 1)
        head.addWidget(self.zooms)
        lay.addLayout(head)
        lay.addWidget(self.plot, 1)
        self.drawn = None               # 描いたときの (データ, 条件)

    def draw(self, data, state, paint):
        """前回と同じ内容なら描き直さない。"""
        state = state + (self.plot.canvas.width() // 40,)       # 凡例の列数は幅で変わる
        if self.drawn and self.drawn[1] == state and len(self.drawn[0]) == len(data) and all(a is b for a, b in zip(self.drawn[0], data)):
            return
        self.drawn = data, state
        paint(self.plot.figure)
        self.plot.canvas.draw_idle()


class CompareWindow(QMainWindow):
    """選んだグラフを、レンズごとに並べて比べるウィンドウ。ズームはレンズごとに切り替えられ、サブGUIと連動する。"""
    changed = pyqtSignal()
    zoom_changed = pyqtSignal(object, int)          # レンズ, ズーム番号
    export = pyqtSignal()
    LIMIT = 8
    # グラフ名（スケールのグループ名と同じ）: (使う結果の項目, 最小の幅, 最小の高さ)
    CHARTS = {'レンズ断面図': (('surfaces', 'paraxial', 'rays'), 385, 260), '縦収差図': (('spherical', 'field'), 385, 310),
              '横収差図': (('fan',), 385, 460), '像高 vs MTF': (('mtf',), 385, 290), 'ガラスマップ': (('surfaces', 'paraxial'), 385, 360),
              TRACK: (('surfaces', 'paraxial'), 385, 500)}
    TABLE = '近軸量（表）'
    DEFAULT = ['レンズ断面図', '縦収差図', '像高 vs MTF']

    def __init__(self):
        super().__init__()
        self.setWindowTitle('レンズ比較')
        self.resize(1500, 900)
        self.lenses = []
        self.chosen = set()         # 比べるレンズ
        self.known = set()          # 一覧に出したことのあるレンズ
        self.cells = {}             # {(レンズ, グラフ名): Cell}
        self.placed = None          # 並べてあるレンズ, グラフ, 向き
        self.view = None            # メインGUIの表示設定
        self.list, self.charts = QListWidget(), QListWidget()
        self.list.itemChanged.connect(self._checked)
        for name in list(self.CHARTS) + [self.TABLE]:
            self.charts.addItem(checkable(name, name in self.DEFAULT))
        self.charts.itemChanged.connect(lambda _: self.changed.emit())
        self.charts.setFixedHeight(22 * self.charts.count() + 8)
        self.direction = QComboBox()
        self.direction.addItems(['横に並べる', '縦に並べる'])
        self.direction.currentIndexChanged.connect(lambda _: self.changed.emit())
        side = QWidget()
        lay = QVBoxLayout(side)
        lay.addWidget(QLabel('比べるグラフ'))
        lay.addWidget(self.charts)
        lay.addWidget(QLabel('レンズの並べ方'))
        lay.addWidget(self.direction)
        lay.addWidget(QLabel('比べるレンズ（%d本まで）' % self.LIMIT))
        lay.addWidget(self.list, 1)
        lay.addWidget(QPushButton('PowerPointに出力…', clicked=lambda: self.export.emit()))
        dock = QDockWidget('表示の選択', self, objectName='表示の選択')
        dock.setWidget(side)
        self.addDockWidget(Qt.LeftDockWidgetArea, dock)
        self.resizeDocks([dock], [270], Qt.Horizontal)
        self.menuBar().addMenu('表示').addAction(dock.toggleViewAction())
        self.menuBar().addAction('PowerPointに出力…', lambda: self.export.emit())
        self.table = Table()
        self.note = QLabel(alignment=Qt.AlignCenter)
        host = QWidget()
        host.setStyleSheet('.QWidget { background: white; }')
        self.grid = QGridLayout(host)
        self.grid.setContentsMargins(4, 4, 4, 4)
        self.grid.setSpacing(6)
        self.grid.addWidget(self.note, 0, 0)
        self.grid.addWidget(self.table, 1, 0)
        self.area = QScrollArea(widgetResizable=True)
        self.area.setWidget(host)
        self.setCentralWidget(self.area)
        # 大きさが決まってから描く。続けて変わる間は待つ
        self.timer = QTimer(self, singleShot=True, interval=60)
        self.timer.timeout.connect(self._draw)

    def selected(self):
        """選んであるグラフの名前"""
        items = [self.charts.item(i) for i in range(self.charts.count())]
        return [i.text() for i in items if i.checkState() == Qt.Checked]

    def set_selected(self, names, direction):
        for i in range(self.charts.count()):
            self.charts.item(i).setCheckState(Qt.Checked if self.charts.item(i).text() in names else Qt.Unchecked)
        self.direction.setCurrentIndex(direction)

    def set_lenses(self, lenses, names):
        self.lenses = lenses
        self.chosen &= set(lenses)
        for l in lenses:
            if l not in self.known and len(self.chosen) < self.LIMIT:
                self.chosen.add(l)
        self.known = set(lenses)
        self.list.blockSignals(True)
        self.list.clear()
        for l, n in zip(lenses, names):
            item = checkable(n, l in self.chosen)
            item.setToolTip(l.path)
            self.list.addItem(item)
        self.list.blockSignals(False)

    def _checked(self, item):
        lens = self.lenses[self.list.row(item)]
        if item.checkState() != Qt.Checked:
            self.chosen.discard(lens)
        elif lens not in self.chosen:
            if len(self.chosen) >= self.LIMIT:
                self.list.blockSignals(True)
                item.setCheckState(Qt.Unchecked)
                self.list.blockSignals(False)
                self.statusBar().showMessage('一度に比べられるのは%d本までです。' % self.LIMIT, 5000)
                return
            self.chosen.add(lens)
        self.changed.emit()

    def refresh(self, view):
        self.view = view
        lenses, charts = [l for l in self.lenses if l in self.chosen], self.selected()
        kinds, table = [c for c in charts if c in self.CHARTS], self.TABLE in charts
        self._place(lenses, kinds, table)
        names = {l: self.list.item(i).text() for i, l in enumerate(self.lenses)}
        zooms = {l: [l.names[i] for i in sorted(l.names)] for l in lenses}
        for (l, _), cell in self.cells.items():
            cell.label.set_name(names[l])
            cell.zooms.set(zooms[l], l.wanted)
            cell.zooms.setVisible(len(zooms[l]) > 1)
        ready = [l for l in lenses if l.cache.get(l.wanted)]
        if table and ready:
            head, rows = plots.paraxial_table({i: l.cache[l.wanted] for i, l in enumerate(lenses) if l in ready}, {
                i: '\n'.join(textwrap.wrap(names[l], 26)) for i, l in enumerate(lenses)})      # 長い名前は折り返す
            for j in range(self.table.columnCount()):
                self.table.removeCellWidget(0, j)
            zoom = any(len(z) > 1 for z in zooms.values())
            self.table.fill(head, ([['ズームポジション'] + ['–'] * len(lenses)] if zoom else []) + rows)
            for j, l in enumerate(lenses, 1):
                self.table.horizontalHeaderItem(j).setToolTip(names[l])
                if len(zooms[l]) > 1:
                    bar = ZoomBar()
                    bar.set(zooms[l], l.wanted)
                    # 切り替えるとこの表を作り直すので、通知の処理が終わってから伝える
                    bar.moved.connect(lambda c, l=l: self.zoom_changed.emit(l, c), Qt.QueuedConnection)
                    self.table.item(0, j).setText('')
                    self.table.setCellWidget(0, j, bar)
            self.table.resizeColumnsToContents()
            self.table.setFixedHeight(self.table.horizontalHeader().sizeHint().height() + self.table.verticalHeader().length() + 24)
        self.table.setVisible(bool(table and ready))
        waiting = len(lenses) - len(ready)
        self.statusBar().showMessage('%d本のレンズを計算しています…' % waiting if waiting else '')
        self.timer.start()

    def _place(self, lenses, kinds, table):
        """選択が変わったときだけ、マスを作り直して並べる。"""
        down = self.direction.currentIndex() == 1
        if self.placed == (lenses, kinds, table, down):
            return
        self.placed = lenses, kinds, table, down
        for i in range(self.grid.rowCount()):
            self.grid.setRowStretch(i, 0)
        for i in range(self.grid.columnCount()):
            self.grid.setColumnStretch(i, 0)
        for key in [k for k in self.cells if k[0] not in lenses or k[1] not in kinds]:
            cell = self.cells.pop(key)
            self.grid.removeWidget(cell)
            cell.hide()
            cell.deleteLater()
        for a, l in enumerate(lenses):
            for b, kind in enumerate(kinds):
                _, width, height = self.CHARTS[kind]
                if (l, kind) not in self.cells:
                    self.cells[l, kind] = Cell(width, height)
                    self.cells[l, kind].zooms.moved.connect(lambda c, l=l: self.zoom_changed.emit(l, c))
                    self.cells[l, kind].plot.canvas.mpl_connect('resize_event', lambda e: self.timer.start())
                row, col = (a, b) if down else (b, a)
                self.grid.addWidget(self.cells[l, kind], row, col)
                # 同じグラフどうしは必ず同じ大きさにする
                self.grid.setRowStretch(row, 1 if down else height)
                self.grid.setColumnStretch(col, width if down else 1)
        rows, cols = (len(lenses), len(kinds)) if down else (len(kinds), len(lenses))
        self.grid.addWidget(self.table, max(1, rows), 0, 1, max(1, cols))
        if table and not kinds:
            self.grid.setRowStretch(2, 1)       # 表だけなら上に詰める
        self.note.setText('左の一覧で、比べるレンズとグラフを選んでください。')
        self.note.setVisible(not lenses or not kinds and not table)

    def _draw(self):
        v = self.view
        results = {l: l.cache.get(l.wanted) for l in {k[0] for k in self.cells}}
        ready = [l for l in results if results[l]]
        freqs = sorted({f for l in ready for f in l.freqs})         # 同じ空間周波数は、どのレンズでも同じ色にする
        tracks = {l: l.chosen_track() for l in ready} if any(kind == TRACK for _, kind in self.cells) else {}
        scales = dict(zip(ready, shared_scales([(l, results[l]) for l in ready], v, tracks)))
        options = {'レンズ断面図': v['drop_vig'], '縦収差図': v['all_waves'], '像高 vs MTF': freqs,
                   'ガラスマップ': (sorted(v['glasses']), v['obsolete'])}
        for (l, kind), cell in self.cells.items():
            r = results[l]
            if not r:
                cell.draw((), ('wait',), lambda f: plots.blank(f, '計算しています…'))
                continue
            parts, sc = self.CHARTS[kind][0], scales[l]
            state = ([sc.get(k) for k, _, _ in dict(SCALES)[kind]], [r['errors'].get(p) for p in parts], options.get(kind))
            data = [r['system']['waves']] + [r.get(p) for p in parts]
            if kind == TRACK:           # 全ポジションの結果を使う
                t = tracks[l]
                state += (sc.get('trk_h'), v['track'], l.wanted, t if isinstance(t, str) else t['label'])
                data += [q.get(p) for _, q in sorted(l.cache.items()) for p in parts]
            cell.draw(data, state, lambda f: paint_chart(f, kind, l, r, sc, v, freqs, tracks.get(l), l.wanted))


def paint_chart(fig, kind, lens, r, sc, v, freqs, track, current):
    """比較ウィンドウとPowerPoint出力で使う図。freqs は色を割り当てる空間周波数の順番、current は軌道図で目立たせるポジション。"""
    if kind == 'レンズ断面図':
        plots.draw_layout(fig, r, sc, v['drop_vig'])
    elif kind == '縦収差図':
        plots.draw_longitudinal(fig, r, sc, v['all_waves'], brief=True)
    elif kind == '横収差図':
        plots.draw_fan(fig, r, sc)
    elif kind == '像高 vs MTF':
        plots.draw_mtf(fig, r, sc, lens.freqs, freqs)
    elif kind == 'ガラスマップ':
        plots.draw_glass_map(fig, r, sc, v['glasses'], v['obsolete'])
    else:
        paint_track(fig, track, sc, v['track'], current)


def shared_scales(items, v, tracks):
    """items: [(レンズ, 結果)]。全部でそろえたスケールを同じ順に返す。"""
    if not items:
        return []
    extra = []
    for l, _ in items:                  # 軌道図は、横軸の取り方が同じ図どうしでそろえる
        t = tracks.get(l)
        skip = () if not isinstance(t, dict) else ('trk_min', 'trk_max', 'trk_h') if v['track'][0][t['kind']] else ('trk_move',)
        extra.append({k: a for k, a in plots.track_scales(t).items() if k not in skip} if isinstance(t, dict) else {})
    return plots.common_scales([r for _, r in items], v['scale'], v['manual'], v['base'] or items[0][1], extra)


def checkable(name, on):
    item = QListWidgetItem(name)
    item.setFlags(Qt.ItemIsEnabled | Qt.ItemIsUserCheckable | Qt.ItemIsSelectable)
    item.setCheckState(Qt.Checked if on else Qt.Unchecked)
    return item


class ExportDialog(QDialog):
    """PowerPointに出力する設定画面。ここでの選択は、ほかのウィンドウの表示には影響しない。"""
    ONCE = ('ガラスマップ', TRACK)         # ズームで変わらない図。最後に1回だけ出す
    ORDERS = ['ズームごと（全グラフ → 次のズーム）', 'グラフごと（全ズーム → 次のグラフ）']
    LAYOUTS = ['レンズを1ページに並べる', 'レンズごとにページを分ける']
    SCALINGS = ['ページごとにそろえる（比較ウィンドウと同じ）', '全ページで共通（ズームどうしも比べられる）']
    target, append = '', False          # 前回出力した資料, 前回「今ある資料」を選んだか

    def __init__(self, main, parent, chosen):
        """chosen: 最初に選んでおくレンズ"""
        super().__init__(parent, Qt.WindowTitleHint | Qt.WindowCloseButtonHint)
        self.setWindowTitle('PowerPointに出力')
        self.setWindowModality(Qt.ApplicationModal)
        self.main, self.saved = main, main.export
        self.running = self.cancelled = False
        self.lenses, titles = main.compare.lenses, main._titles()
        names = [*CompareWindow.CHARTS, CompareWindow.TABLE]
        self.charts, self.lens_list, self.zooms = QListWidget(), QListWidget(), QListWidget()
        for n in names:
            self.charts.addItem(checkable(n, n in self.saved.get('charts', names)))
        for l, n in zip(self.lenses, titles):
            self.lens_list.addItem(checkable(n, l in chosen))
            self.lens_list.item(self.lens_list.count() - 1).setToolTip(l.path)
        for z in range(1, max(len(l.names) for l in self.lenses) + 1):
            self.zooms.addItem(checkable('ポジション %d' % z, True))
        lists = QHBoxLayout()
        for label, w, wide in (('グラフ', self.charts, 2), ('ズームポジション', self.zooms, 2), ('レンズ（1ページに並ぶ順）', self.lens_list, 3)):
            col, row = QVBoxLayout(), QHBoxLayout()
            row.addWidget(QLabel(label), 1)
            for text, state in (('全選択', Qt.Checked), ('全解除', Qt.Unchecked)):
                row.addWidget(QToolButton(text=text, clicked=lambda _, w=w, s=state: self._all(w, s)))
            col.addLayout(row)
            col.addWidget(w)
            w.itemChanged.connect(lambda _: self._info())
            lists.addLayout(col, wide)
        self.order, self.layout_, self.scaling, self.where = QComboBox(), QComboBox(), QComboBox(), QComboBox()
        for w, items, key in ((self.order, self.ORDERS, 'order'), (self.layout_, self.LAYOUTS, 'layout'), (self.scaling, self.SCALINGS, 'scaling')):
            w.addItems(items)
            w.setCurrentIndex(self.saved.get(key, 0))
            w.currentIndexChanged.connect(lambda _: self._info())
        self.scaling.setToolTip('「自動」にしたスケールのそろえ方です。\nメインGUIで「自動」を外した項目は、どちらでもその指定値になります。')
        self.title = QLineEdit(placeholderText='なし（例: 試作A 比較）')
        self.title.setText(self.saved.get('title', ''))
        self.where.addItems(ppt.opened())
        self.where.setCurrentIndex(max(0, self.where.findText(ExportDialog.target)))
        self.where.currentIndexChanged.connect(lambda _: self._info())
        self.browse = QPushButton('ファイルを選択…', clicked=self._browse, autoDefault=False)
        self.template, self.recent = QComboBox(), [p for p in self.saved.get('recent', []) if os.path.isfile(p)]
        self.template.addItem('標準（白紙）', '')
        for p in dict.fromkeys(self.recent + ppt.templates()):
            self._add_template(p)
        self.template.setCurrentIndex(max(0, self.template.findData(self.saved.get('template', ''))))
        self.template.currentIndexChanged.connect(lambda _: self._info())
        self.pick = QPushButton('ファイルを選択…', clicked=self._pick, autoDefault=False)
        self.keep = QCheckBox('テンプレートに入っているスライド（表紙など）を残す', checked=self.saved.get('keep', False))
        self.to_new, self.to_old = QRadioButton('新しい資料を作る'), QRadioButton('今ある資料の末尾に追加する')
        (self.to_old if ExportDialog.append and self.where.count() else self.to_new).setChecked(True)
        self.to_new.toggled.connect(lambda _: self._info())
        row = QHBoxLayout()
        row.addWidget(self.to_new)
        row.addSpacing(24)
        row.addWidget(self.to_old)
        row.addStretch(1)
        self.places = QStackedWidget()          # 選んだ出力先に使う欄だけを見せる
        for label, w, btn, note in (('テンプレート', self.template, self.pick, self.keep),
                                    ('追加する資料', self.where, self.browse, QLabel('デザインはこの資料に合わせます。保存するまで、元のファイルは変わりません。'))):
            page = QWidget()
            grid = QGridLayout(page)
            grid.setContentsMargins(0, 0, 0, 0)
            grid.addWidget(QLabel(label), 0, 0)
            grid.addWidget(w, 0, 1)
            grid.addWidget(btn, 0, 2)
            grid.addWidget(note, 1, 1, 1, 2)
            grid.setColumnStretch(1, 1)
            grid.setRowMinimumHeight(1, self.keep.sizeHint().height())
            self.places.addWidget(page)
        self.places.setSizePolicy(QSizePolicy.Preferred, QSizePolicy.Fixed)
        form = QFormLayout()
        for label, w in (('ページの順番', self.order), ('1ページの内容', self.layout_), ('自動スケール', self.scaling),
                         ('タイトルの先頭に付ける文字', self.title), ('出力先', row), ('', self.places)):
            form.addRow(label, w)
        self.info = QLabel(wordWrap=True)
        self.info.setMinimumHeight(self.info.fontMetrics().height() * 4)
        self.go = QPushButton('出力', clicked=self.run, default=True)
        self.quit = QPushButton('閉じる', clicked=self.reject, autoDefault=False)
        buttons = QHBoxLayout()
        buttons.addStretch(1)
        buttons.addWidget(self.go)
        buttons.addWidget(self.quit)
        lay = QVBoxLayout(self)
        self.settings = QWidget()
        inner = QVBoxLayout(self.settings)
        inner.setContentsMargins(0, 0, 0, 0)
        inner.addLayout(lists)
        inner.addLayout(form)
        lay.addWidget(self.settings)
        lay.addWidget(self.info)
        lay.addLayout(buttons)
        self.resize(860, 620)
        self._info()

    @staticmethod
    def _all(w, state):
        for i in range(w.count()):
            w.item(i).setCheckState(state)

    @staticmethod
    def _checked(w):
        return [i for i in range(w.count()) if w.item(i).checkState() == Qt.Checked]

    def _browse(self):
        p, _ = QFileDialog.getOpenFileName(self, '追加先のPowerPointファイル', self.main.last_dir, 'PowerPoint (*.pptx *.pptm *.ppt)')
        if p:
            p = os.path.normpath(p)
            if self.where.findText(p) < 0:
                self.where.addItem(p)
            self.where.setCurrentIndex(self.where.findText(p))

    def _add_template(self, path):
        self.template.addItem(os.path.basename(path), path)
        self.template.setItemData(self.template.count() - 1, path, Qt.ToolTipRole)

    def _pick(self):
        now = self.template.currentData()
        p, _ = QFileDialog.getOpenFileName(self, 'テンプレート', os.path.dirname(now) if now else ppt.template_folder(),
                                           'テンプレート、テーマ、PowerPoint (*.potx *.potm *.pot *.thmx *.pptx *.pptm *.ppt)')
        if p:
            p = os.path.normpath(p)
            self.recent = [p] + [q for q in self.recent if q != p][:7]
            if self.template.findData(p) < 0:
                self._add_template(p)
            self.template.setCurrentIndex(self.template.findData(p))

    def pages(self):
        """[(グラフ名, ズーム番号, [(レンズ, 使うズーム番号)])]。ズームで変わらない図のズーム番号は None。"""
        kinds = [self.charts.item(i).text() for i in self._checked(self.charts)]
        zooms = [i + 1 for i in self._checked(self.zooms)]
        lenses = [self.lenses[i] for i in self._checked(self.lens_list)]
        split, loop = self.layout_.currentIndex() == 1, [k for k in kinds if k not in self.ONCE]
        pairs = [(k, z) for z in zooms for k in loop] if self.order.currentIndex() == 0 else [(k, z) for k in loop for z in zooms]
        out = []
        for k, z in pairs + [(k, None) for k in kinds if k in self.ONCE]:
            if z is None:
                cells = [(l, l.wanted) for l in lenses]
            elif split:
                cells = [(l, z) for l in lenses if z in l.names]
            else:           # 単焦点は、どのズームのページにも並べる
                cells = [(l, z if z in l.names else 1 if len(l.names) == 1 else None) for l in lenses]
                if not any(z in l.names for l in lenses):
                    continue
            out += [(k, z, [c]) for c in cells] if split else [(k, z, cells)] if cells else []
        return out

    def _info(self):
        n = len(self.pages())
        new = self.to_new.isChecked()
        self.places.setCurrentIndex(0 if new else 1)
        path, doc = self.template.currentData() or '', self.where.currentText()
        self.template.setToolTip(path)
        self.where.setToolTip(doc)
        self.keep.setVisible(bool(path) and not path.lower().endswith('.thmx'))
        if not n:
            text = '出力するグラフ、ズームポジション、レンズを選んでください。'
        elif new:
            text = '%sで新しい資料を作り、スライドを %d 枚出力します。' % ('「%s」のデザイン' % os.path.basename(path) if path else '白紙', n)
        elif doc:
            text = '「%s」の末尾に、スライドを %d 枚追加します。' % (os.path.basename(doc), n)
        else:
            text = '追加する資料を選んでください（PowerPointで開いている資料が一覧に出ます）。'
        self.info.setText(text + '\nガラスマップと軌道はズームで変わらないので、最後に1回だけ出力します。\n'
                          '図のスケールや軌道の横軸などは、メインGUIとサブGUIの現在の設定を使います。')
        self.go.setEnabled(n > 0 and (new or bool(doc)))

    # ------------------------------------------------------------- 出力
    def _pause(self, text):
        """進み具合を表示し、画面の操作を受け付ける。中止されていれば False。"""
        self.info.setText(text)
        QApplication.processEvents()
        return not self.cancelled

    def _compute(self, needs):
        """足りない計算を待つ。needs: {(レンズ, ズーム番号, 'mtf' か 'surfaces')}。中止されたら False。"""
        asked = set()
        while True:
            left = []
            for l, c, p in needs:
                r = None if l.fresh else l.cache.get(c)
                if not r or p == 'mtf' and r.get('mtf') is None and 'mtf' not in r['errors']:
                    left.append((l, c, p))
            if not left:
                return True
            for l, c, p in left:
                if l not in self.main.lenses:
                    raise ppt.PptError('計算できなかったレンズがあります: %s' % os.path.basename(l.path))
                if l.pending:
                    continue
                if (l, c, p) in asked:
                    raise ppt.PptError('計算が終わりませんでした: %s' % os.path.basename(l.path))
                asked.add((l, c, p))
                main = l.fresh or not l.cache.get(c)
                self.main._request(l, l.wanted if l.fresh else c, MAIN_PARTS if main else ['mtf'])
                if main and p == 'mtf':
                    asked.discard((l, c, p))        # 各図のあとで、もう一度MTFを依頼する
            if not self._pause('OpticStudioの計算を待っています…（残り %d 件）' % len(left)):
                return False
            time.sleep(0.03)

    def run(self):
        new, old = self.to_new.isChecked(), self.where.currentText()
        pages, target = self.pages(), ppt.NEW if new else old
        ExportDialog.append = not new
        self.remember()
        self.running, self.cancelled = True, False
        self.settings.setEnabled(False)
        self.go.setEnabled(False)
        self.quit.setText('中止')
        done, error, pres = 0, None, None
        try:
            needs = set()
            for k, z, cells in pages:
                for l, c in cells:
                    every = l.names if k == TRACK else [c] if c else []
                    needs |= {(l, i, 'mtf' if k == '像高 vs MTF' else 'surfaces') for i in every}
            view = self.main.view()
            if view is None:
                raise ppt.PptError('スケールの最小値は最大値より小さくしてください。')
            if self._compute(needs):
                with tempfile.TemporaryDirectory() as folder:
                    draw = self._painter(pages, view, folder)
                    for i, page in enumerate(pages):
                        if not self._pause('出力しています… %d / %d' % (i + 1, len(pages))):
                            break
                        if pres is None:
                            pres = ppt.open_target(target, self.template.currentData(), self.keep.isChecked())
                        draw(pres, *page)
                        done += 1
                if pres is not None:
                    ExportDialog.target = pres.FullName
        except Exception as e:          # PowerPointの操作は、失敗のしかたが多様なのでまとめて受ける
            error = e
        self.running = False
        self.settings.setEnabled(True)
        self.quit.setText('閉じる')
        names = ppt.opened()
        self.where.clear()
        self.where.addItems(names + ([old] if old not in names and os.path.isfile(old) else []))
        self.where.setCurrentIndex(max(0, self.where.findText(ExportDialog.target if done else old)))
        self._info()
        text = ('中止しました。' if self.cancelled else '') + '%d枚のスライドを出力しました。' % done
        self.info.setText(text + ('\nまだ保存されていません。PowerPointで確認して保存してください。' if done else ''))
        if error is not None:
            QMessageBox.critical(self, '出力できませんでした', '%s\n\n%s\n\nPowerPointで文字の入力中やダイアログの表示中なら、終えてからやり直してください。' % (text, error))

    def _painter(self, pages, v, folder):
        """1ページを描いて貼り付ける関数を返す。"""
        used = [(l, c) for _, _, cells in pages for l, c in cells if c]
        used = list(dict.fromkeys(used))
        tracks = {l: l.chosen_track() for l, _ in used} if any(k == TRACK for k, _, _ in pages) else {}
        freqs = sorted({f for l, _ in used for f in l.freqs})
        common = dict(zip(used, shared_scales([(l, l.cache[c]) for l, c in used], v, tracks)))
        names = dict(zip(self.lenses, self.main._titles()))
        head = self.title.text().strip()
        each = self.scaling.currentIndex() == 0

        def zoom_text(l, c):
            return 'ズーム %s　f = %.4g %s' % (l.names[c], l.cache[c]['system']['efl'], plots.unit(l.cache[c])) if len(l.names) > 1 \
                else 'f = %.4g %s' % (l.cache[c]['system']['efl'], plots.unit(l.cache[c]))

        def draw(pres, kind, z, cells):
            title = kind.replace('（表）', '') + (' — ズーム %d' % z if z and any(len(l.names) > 1 for l, _ in cells) else '')
            with ppt.Page(pres, (head + '　' if head else '') + title) as page:
                if kind == CompareWindow.TABLE:
                    page.table(*plots.paraxial_table({i: l.cache[c] for i, (l, c) in enumerate(cells) if c}, {
                        i: names[l] + ('\nズーム ' + l.names[c] if c and len(l.names) > 1 else '') for i, (l, c) in enumerate(cells)}))
                    return
                there = [(l, c) for l, c in cells if c]
                scales = dict(zip(there, shared_scales([(l, l.cache[c]) for l, c in there], v, tracks))) if each else common
                _, low_w, low_h = CompareWindow.CHARTS[kind]
                if kind == '横収差図':            # 視野の数だけ段がある
                    low_h = max([low_h] + [130 + 62 * len(l.cache[c]['system']['fields']) for l, c in there])
                label = 34.0                    # レンズ名の高さ (pt)

                def zoomed(cols):               # 画面と同じ文字の大きさを1としたときの、貼り付ける倍率
                    rows = math.ceil(len(cells) / cols)
                    return min(1.5, page.width / cols / (low_w * 0.72), (page.height / rows - label) / (low_h * 0.72))
                cols = max(range(1, len(cells) + 1), key=lambda n: (round(zoomed(n), 3), n))
                rows, k = math.ceil(len(cells) / cols), zoomed(cols)
                w, h = page.width / cols, page.height / rows
                for i, (l, c) in enumerate(cells):
                    x, y = page.left + w * (i % cols), page.top + h * (i // cols)
                    note = zoom_text(l, c) if c and kind not in self.ONCE else ''
                    page.text(names[l] + ('\r' + note if note else ''), x, y, w, label, max(7, min(12, int(1.75 * w / len(names[l])))))
                    fig = Figure(figsize=(w / 72 / k, (h - label) / 72 / k), facecolor='white')
                    FigureCanvasAgg(fig)
                    if c:
                        paint_chart(fig, kind, l, l.cache[c], scales[l, c], v, freqs, tracks.get(l), None)
                    else:
                        plots.blank(fig, 'このズームポジションはありません。')
                    path = os.path.join(folder, 'graph.png')
                    fig.savefig(path, dpi=200 * k)
                    page.picture(path, x, y + label, w, h - label, '%s %s %s' % (names[l], title, note))
        return draw

    def remember(self):
        self.main.export = dict(charts=[self.charts.item(i).text() for i in self._checked(self.charts)], order=self.order.currentIndex(),
                                layout=self.layout_.currentIndex(), scaling=self.scaling.currentIndex(), title=self.title.text(),
                                template=self.template.currentData(), recent=self.recent, keep=self.keep.isChecked())

    def reject(self):
        """閉じる、×、Esc。出力中なら中止する。"""
        if self.running:
            self.cancelled = True
        else:
            self.remember()
            super().reject()


class MainWindow(QMainWindow):
    def __init__(self):
        super().__init__()
        self.setWindowTitle('レンズ評価ビューア')
        self.setAcceptDrops(True)
        self.lenses = []            # 読み込んだレンズ
        self.cur = None             # 表示中のレンズ
        self.result = None          # 表示中の結果
        self.loads = itertools.count(1)
        self.sub = SubWindow()
        self.sub.zoom_changed.connect(self.set_zoom)
        self.sub.lens_changed.connect(lambda i: self.select(self.lenses[i]))
        self.sub.remove_btn.clicked.connect(lambda: self.remove(self.cur))
        self.sub.compare_btn.clicked.connect(self.show_compare)
        self.sub.glass.changed.connect(lambda: self.redraw('ガラスマップ'))
        self.sub.track.changed.connect(lambda: self.redraw(TRACK))
        self.sub.track.picked.connect(self._pick_track)
        self.compare = CompareWindow()
        self.compare.changed.connect(self._refresh_compare)
        self.compare.zoom_changed.connect(lambda l, c: self.set_zoom(c, l))
        self.compare.export.connect(lambda: ExportDialog(self, self.compare, self.compare.chosen).exec_())
        self.sub.export_btn.clicked.connect(self.export_current)
        self.export = {}            # PowerPoint出力の前回の設定
        self._build()
        self._restore()
        self.worker = Worker()
        self.worker.ready.connect(self._ready)
        self.worker.done.connect(self._done)
        self.worker.failed.connect(self._failed)
        self.worker.start()
        self._status('OpticStudioを起動しています…')
        self.worker.put({})             # 空のジョブで先に起動だけしておく

    # ------------------------------------------------------------- 画面
    def _build(self):
        # レンズデータ
        self.path = QLineEdit(readOnly=True, placeholderText='.zos / .zmx / CODE V .seq を開くか、ここへドロップ（複数可）')
        self.open_btn = QPushButton('開く…', clicked=self.open_file)
        self.reload_btn = QPushButton('再読み込み', clicked=lambda: self.run(reload=True))
        self.info = QLabel('—', textInteractionFlags=Qt.TextSelectableByMouse)
        self.info.setWordWrap(True)
        g1 = QGroupBox('レンズデータ')
        row = QHBoxLayout()
        for w in (self.path, self.open_btn, self.reload_btn):
            row.addWidget(w)
        v = QVBoxLayout(g1)
        v.addLayout(row)
        v.addWidget(self.info)

        # 計算条件
        self.breaks = QLineEdit(placeholderText='自動（例: 14, 16）')
        self.breaks.setToolTip('群を分ける面番号。その面の後ろの空気間隔で分けます。\n空欄なら、ズームで変化する間隔（単焦点は絞り）で分けます。')
        self.aiming = QComboBox()
        self.aiming.addItems([n for n, _ in AIMINGS])
        self.rays = QSpinBox(minimum=1, maximum=51, value=5)
        self.freq = QLineEdit('10, 30, 50')
        self.sampling = QComboBox()
        self.sampling.addItems([s[2:] for s in SAMPLINGS])
        self.sampling.setCurrentIndex(1)
        self.density = QSpinBox(minimum=5, maximum=100, value=10)
        self.distortion = QComboBox()
        self.distortion.addItems([n for n, _ in DISTORTIONS])
        self.calc_btn = QPushButton('この条件で計算', clicked=lambda: self.run())
        self.all_btn = QPushButton('すべてのレンズをこの条件で計算', clicked=self.run_all)
        self.all_btn.setToolTip('像高・波長・群の区切りは、レンズごとの指定を保ちます。')
        self.abort_btn = QPushButton('中止', clicked=self.abort, enabled=False)
        g2 = QGroupBox('計算条件（変更後は「この条件で計算」）')
        f = QFormLayout(g2)
        f.addRow('断面図の光線本数／視野', self.rays)
        f.addRow('MTF 空間周波数（本/mm、最大6個）', self.freq)
        f.addRow('MTF サンプリング', self.sampling)
        f.addRow('MTF 視野の分割数', self.density)
        f.addRow('歪曲収差の基準', self.distortion)
        f.addRow('光線エイミング', self.aiming)
        f.addRow('群の区切り（面番号）', self.breaks)
        f.addRow(self.calc_btn)
        f.addRow(self.all_btn)
        f.addRow(self.abort_btn)

        # 視野と波長
        self.own_field = QCheckBox('視野を指定する', toggled=self._own_toggled)
        self.field_type = QComboBox()
        self.field_type.addItems([n for n, _ in FIELD_TYPES])
        self.field_values = QLineEdit()
        self.own_wave = QCheckBox('波長を指定する', toggled=self._own_toggled)
        self.wave_values, self.wave_weights = QLineEdit(), QLineEdit()
        self.wave_primary = QSpinBox(minimum=1, maximum=24)
        g5 = QGroupBox('像高・波長（チェックを外すとレンズデータの値）')
        f5 = QFormLayout(g5)
        f5.addRow(self.own_field)
        f5.addRow('種類', self.field_type)
        f5.addRow('値（カンマ区切り）', self.field_values)
        f5.addRow(self.own_wave)
        f5.addRow('波長 (nm)', self.wave_values)
        f5.addRow('重み', self.wave_weights)
        f5.addRow('主波長（何番目か）', self.wave_primary)
        self._own_toggled()

        # スケール
        self.scale, self.auto = {}, {}
        g3 = QGroupBox('図のスケール（すぐに反映）')
        v3 = QVBoxLayout(g3)
        for title, items in SCALES:
            box = QGroupBox(title)
            form = QFormLayout(box)
            auto = QCheckBox('自動', checked=True)
            auto.toggled.connect(self._auto_toggled)
            self.auto[title] = auto
            form.addRow(auto)
            for key, label, low in items:
                s = ScaleBox(decimals=4,minimum=-1e6 if low is None else low, maximum=1e6, enabled=False)
                s.setKeyboardTracking(False)
                s.valueChanged.connect(lambda _, t=title: self.redraw(t))
                self.scale[key] = s
                if label:
                    row = QHBoxLayout()
                    form.addRow(label, row)
                row.addWidget(s)        # 表示名のない項目は前の項目と同じ行に置く
            v3.addWidget(box)
        self.scale['trk_min'].setValue(-100)        # 単焦点だけを開いている間も、最小 < 最大にしておく
        self.scale['trk_max'].setValue(5)

        # 表示
        self.drop_vig = QCheckBox('ケラレ光線を断面図に描かない', checked=True, toggled=lambda: self.redraw('レンズ断面図'))
        self.all_waves = QCheckBox('非点収差を全波長で描く', toggled=lambda: self.redraw('縦収差図'))
        self.digits = QSpinBox(minimum=0, maximum=10, value=4, valueChanged=lambda _: self.redraw('RDN'))
        g4 = QGroupBox('表示')
        f4 = QFormLayout(g4)
        f4.addRow(self.drop_vig)
        f4.addRow(self.all_waves)
        f4.addRow('RDN の小数桁数', self.digits)
        self.show_btn = QPushButton('サブGUIを表示', clicked=self.show_sub)
        self.compare_btn = QPushButton('レンズを比較…', clicked=self.show_compare)
        self.save_btn = QPushButton('図表をすべて保存…', clicked=self.save_all)
        left, right, body, root = QVBoxLayout(), QVBoxLayout(), QHBoxLayout(), QVBoxLayout()
        for w in (g2, g5, g4, self.show_btn, self.compare_btn, self.save_btn):
            left.addWidget(w)
        left.addStretch(1)
        right.addWidget(g3)
        right.addStretch(1)
        body.addLayout(left, 1)
        body.addLayout(right, 1)
        root.addWidget(g1)
        root.addLayout(body)
        c = QWidget()
        c.setLayout(root)
        self.setCentralWidget(c)
        self._enable()

    @property
    def cache(self):
        return self.cur.cache if self.cur else {}

    @property
    def busy(self):
        return sum(len(l.pending) for l in self.lenses)

    def _ready(self, info):
        self._status('OpticStudioに接続しました（%s）。' % info['license'] +
                     ('計算しています…' if self.busy else 'レンズデータを開いてください。'))
        if not self.sub.glass.catalogs:
            try:
                self.sub.glass.catalogs = glass.load(info['glass_dir'])
            except OSError as e:
                self._status('硝材カタログを読めません: %s' % e)

    def _status(self, text):
        self.statusBar().showMessage(text)

    def _enable(self):
        idle = self.cur is not None and not (self.cur.fresh and self.cur.pending)
        for w in (self.reload_btn, self.calc_btn):
            w.setEnabled(idle)
        self.all_btn.setEnabled(len(self.lenses) > 1)
        self.compare_btn.setEnabled(len(self.lenses) > 1)
        for w in (self.show_btn, self.save_btn):
            w.setEnabled(self.result is not None)

    def _own_toggled(self, *_):
        for box, ws in ((self.own_field, (self.field_type, self.field_values)),
                        (self.own_wave, (self.wave_values, self.wave_weights, self.wave_primary))):
            for w in ws:
                w.setEnabled(box.isChecked())
        if self.result:
            self._show_conditions(self.result)

    def _show_conditions(self, r):
        """指定していない項目には、レンズデータの値を表示しておく。"""
        s = r['system']
        if not self.own_field.isChecked() and not r['own_field']:
            t = [v for _, v in FIELD_TYPES]
            if s['field_type'] in t:
                self.field_type.setCurrentIndex(t.index(s['field_type']))
            axis = 0 if all(y == 0 for _, y in s['fields']) else 1
            self.field_values.setText(', '.join('%.6g' % f[axis] for f in s['fields']))
        if not self.own_wave.isChecked() and not r['own_wave']:
            self.wave_values.setText(', '.join('%.7g' % (w * 1000) for w in s['waves']))
            self.wave_weights.setText(', '.join('%g' % w for w in s['weights']))
            self.wave_primary.setValue(s['primary'])

    # --------------------------------------------------------- 読み込みと計算
    def open_file(self):
        p, _ = QFileDialog.getOpenFileNames(self, 'レンズデータを開く（複数選択可）', self.last_dir,
                                            'レンズデータ (*.zos *.zmx *.seq);;Zemax (*.zos *.zmx);;CODE V (*.seq)')
        if p:
            self.load(*p)

    def load(self, *paths):
        """レンズを読み込んで一覧に加え、最初の1本を表示する。読み込み済みのファイルは読み直す。"""
        try:
            common = self.conditions(own=False)
        except ValueError as e:
            QMessageBox.warning(self, '入力エラー', str(e))
            return
        self.last_dir = os.path.dirname(paths[0])
        ui, first = self._ui(own=False), None
        for p in paths:
            p = os.path.abspath(p)
            lens = next((l for l in self.lenses if os.path.normcase(l.path) == os.path.normcase(p)), None)
            if lens is None:
                lens = Lens(p)
                self.lenses.append(lens)
            first = first or lens
            self._start(lens, *self._merge(lens, common, ui), reload=True)
        self.select(first)

    # 画面の入力のうち、全レンズに共通の項目とレンズごとの項目
    def _ui(self, own=True):
        ui = dict(freq=self.freq.text(), rays=self.rays.value(), density=self.density.value(), sampling=self.sampling.currentIndex(),
                  distortion=self.distortion.currentIndex(), aiming=self.aiming.currentIndex())
        if own:
            ui.update(breaks=self.breaks.text(), own_field=self.own_field.isChecked(), own_wave=self.own_wave.isChecked(),
                      field_type=self.field_type.currentIndex(), field_values=self.field_values.text(),
                      wave_values=self.wave_values.text(), wave_weights=self.wave_weights.text(), wave_primary=self.wave_primary.value())
        return ui

    def _set_ui(self, ui):
        for k in ('own_field', 'own_wave'):
            getattr(self, k).setChecked(ui.get(k, False))
        self.breaks.setText(ui.get('breaks', ''))
        for k, v in ui.items():
            w = getattr(self, k)
            if isinstance(w, QLineEdit):
                w.setText(v)
            elif isinstance(w, QComboBox):
                w.setCurrentIndex(v)
            elif isinstance(w, QSpinBox):
                w.setValue(v)

    @staticmethod
    def _merge(lens, common, ui):
        """共通の計算条件に、そのレンズだけの指定（像高・波長・群の区切り）を合わせる。"""
        old = lens.settings or {}
        o = dict(old.get('override') or {}, aiming=(common['override'] or {}).get('aiming'))
        o = {k: o.get(k) for k in ('fields', 'waves', 'aiming')}
        return dict(common, group_breaks=old.get('group_breaks'), override=o if any(o.values()) else None), dict(lens.ui, **ui)

    @staticmethod
    def numbers(edit, ok, message):
        try:
            v = [float(t) for t in edit.text().replace('、', ',').replace('，', ',').split(',') if t.strip()]
        except ValueError:
            v = None
        if v is None or not all(math.isfinite(x) for x in v) or not ok(v):
            raise ValueError(message)
        return v

    def conditions(self, own=True):
        """画面の入力から計算条件を作る。own=False ならレンズごとの項目を除く。誤りがあれば ValueError。"""
        freqs = self.numbers(self.freq, lambda v: 1 <= len(v) <= 6 and all(0 < x < 1e5 for x in v),
                             '空間周波数は正の数をカンマ区切りで1〜6個入力してください（例: 10, 30, 50）。')
        breaks = self.numbers(self.breaks, lambda v: all(x == int(x) and x > 0 for x in v),
                              '群の区切りは面番号をカンマ区切りで入力してください（例: 14, 16）。空欄なら自動です。') if own else []
        o = dict(fields=None, waves=None, aiming=AIMINGS[self.aiming.currentIndex()][1])
        if own and self.own_field.isChecked():
            v = self.numbers(self.field_values, lambda v: 1 <= len(v) <= 12 and any(v),
                             '視野の値はカンマ区切りで1〜12個、0以外を1つ以上入力してください（例: 0, 10.8, 21.6）。')
            o['fields'] = dict(type=FIELD_TYPES[self.field_type.currentIndex()][1], values=v)
        if own and self.own_wave.isChecked():
            w = self.numbers(self.wave_values, lambda v: 1 <= len(v) <= 24 and all(150 <= x <= 20000 for x in v),
                             '波長は nm 単位で、カンマ区切りで1〜24個入力してください（例: 486.1, 587.6, 656.3）。')
            g = self.numbers(self.wave_weights, lambda v: len(v) == len(w) and all(x >= 0 for x in v) and any(v),
                             '重みは波長と同じ個数（%d個）を、0以上の数で入力してください。' % len(w))
            if self.wave_primary.value() > len(w):
                raise ValueError('主波長は1〜%dの番号で指定してください。' % len(w))
            o['waves'] = dict(values=[x / 1000 for x in w], weights=g, primary=self.wave_primary.value())
        return dict(layout_rays=self.rays.value(), fan_rays=50, distortion=DISTORTIONS[self.distortion.currentIndex()][1],
                    sampling=SAMPLINGS[self.sampling.currentIndex()], field_density=self.density.value(), freqs=freqs,
                    group_breaks=[int(b) for b in breaks] or None, override=o if any(o.values()) else None)

    def run(self, reload=False):
        """表示中のレンズを画面の条件で計算する。"""
        if not self.cur:
            return self.open_file()
        if not self.calc_btn.isEnabled():
            return None                 # 読み込み中
        try:
            settings = self.conditions()
        except ValueError as e:
            QMessageBox.warning(self, '入力エラー', str(e))
            return None
        self._start(self.cur, settings, self._ui(), reload)
        self._enable()
        self._progress()
        return None

    def run_all(self):
        """すべてのレンズを画面の条件で計算する。像高・波長・群の区切りはレンズごとの指定を保つ。"""
        try:
            common, mine = self.conditions(own=False), self.conditions()
        except ValueError as e:
            QMessageBox.warning(self, '入力エラー', str(e))
            return
        for l in self.lenses:
            if l is self.cur:
                self._start(l, mine, self._ui())
            else:
                self._start(l, *self._merge(l, common, self._ui(own=False)))
        self._enable()
        self._progress()

    def _start(self, lens, settings, ui, reload=False):
        lens.gen += 1
        self.worker.drop(lens)
        lens.pending.clear()
        lens.settings, lens.ui, lens.fresh, lens.paused = settings, ui, True, False
        if reload:
            lens.load_id = next(self.loads)
        self._request(lens, lens.wanted, MAIN_PARTS)

    def _request(self, lens, config, parts):
        if (config, parts[0]) not in lens.pending:
            lens.pending.add((config, parts[0]))
            self.worker.put(dict(lens=lens, gen=lens.gen, path=lens.path, load_id=lens.load_id, settings=lens.settings,
                                 config=config, parts=parts))

    def _want(self, lens):
        """まだ結果のない項目を依頼する。順番はWorkerが表示中のものを優先して決める。"""
        if lens.fresh:
            if not lens.pending:
                self._request(lens, lens.wanted, MAIN_PARTS)
            return
        for c in [lens.wanted] if lens.paused else lens.names:
            r = lens.cache.get(c)
            if r is None:
                self._request(lens, c, MAIN_PARTS)
            elif r.get('mtf') is None and 'mtf' not in r['errors']:
                self._request(lens, c, ['mtf'])

    def _titles(self):
        """一覧に出す名前。同じファイル名があればフォルダー名も付ける。"""
        base = [os.path.basename(l.path) for l in self.lenses]
        return [n if base.count(n) == 1 else os.path.join(os.path.basename(os.path.dirname(l.path)), n) for l, n in zip(self.lenses, base)]

    def select(self, lens):
        """表示するレンズを切り替える。"""
        self.cur = self.worker.current = lens
        self.result = None
        names = self._titles()
        self.sub.set_lenses(names, [l.path for l in self.lenses], self.lenses.index(lens) if lens else -1)
        self.compare.set_lenses(list(self.lenses), names)
        self.path.setText(lens.path if lens else '')
        self.sub.setWindowTitle('レンズ評価図' + (' — ' + os.path.basename(lens.path) if lens else ''))
        self._set_ui(lens.ui if lens else {})
        if lens and lens.wanted in lens.cache:
            self._show()
        else:
            self.info.setText('—')
            self.sub.clear('計算しています…' if lens else 'レンズデータを開いてください。')
            self.sub.zooms.set([lens.names[i] for i in sorted(lens.names)] if lens else [], lens.wanted if lens else 0)
            self.sub.track.set_tracks('', None)
        if lens:
            self._want(lens)
        self._enable()
        self._progress()
        self._refresh_compare()

    def remove(self, lens):
        """レンズを一覧から外す（ファイルには触れない）。"""
        i = self.lenses.index(lens)
        self.worker.drop(lens)
        self.lenses.remove(lens)
        if lens is self.cur:
            self.select(self.lenses[min(i, len(self.lenses) - 1)] if self.lenses else None)
        else:
            self.select(self.cur)

    def _progress(self):
        busy, lens = self.busy, self.cur
        self.abort_btn.setEnabled(busy > 0)
        r = self.result
        if lens and lens.pending:
            self._status('OpticStudioで計算しています…' if lens.fresh or not lens.cache.get(lens.wanted)
                         else 'MTFを計算しています…' if (lens.wanted, 'mtf') in lens.pending
                         else '残りのズームポジションを計算しています…（表示中の図は完成しています）')
        elif busy:
            self._status('ほかのレンズを計算しています…（表示中の図は完成しています）')
        elif r:
            problems = lens.warnings + list(r['errors'].values()) + ([r['system']['status']] if r['system']['status'] else [])
            self._status('計算が終わりました。' + ('　注意: ' + ' ／ '.join(problems) if problems else ''))
        elif not lens:
            self._status('レンズデータを開いてください。')

    def _done(self, job, info, r):
        lens = job['lens']
        if lens not in self.lenses or job['gen'] != lens.gen:
            return
        c = job['config']
        if lens.fresh:                  # この条件での最初の結果
            lens.pending.clear()
            lens.fresh, lens.cache, lens.good = False, {}, lens.settings
            lens.warnings = info['warnings']
            lens.names = {i + 1: '%d%s' % (i + 1, ': ' + n if n else '') for i, n in enumerate(info['labels'])}
            lens.wanted = min(lens.wanted, info['configs'])
        lens.pending.discard((c, job['parts'][0]))
        o = job['settings']['override'] or {}
        r.update(own_field=bool(o.get('fields')), own_wave=bool(o.get('waves')), origins=info['origins'])
        if c in lens.cache:
            errors = dict(lens.cache[c]['errors'], **r['errors'])
            r = dict(lens.cache[c], **{k: r.get(k) for k in job['parts']})
            r['errors'] = errors
        lens.cache[c] = r
        self._want(lens)
        if lens is self.cur:
            if c == lens.wanted:
                first = self.result is None
                self._show()
                if first:
                    self.show_sub()
            elif self.result:
                self._fill_paraxial()
                if job['parts'][0] != 'mtf':
                    self._show_track()
        if c == lens.wanted or job['parts'][0] != 'mtf' and TRACK in self.compare.selected():
            self._refresh_compare()
        self._enable()
        self._progress()

    def _show(self):
        """表示中のレンズの、選んだズームの結果を表示する。"""
        lens = self.cur
        r = self.result = lens.cache[lens.wanted]
        s = r['system']
        self.info.setText('%s\n%s\n視野 %s ／ 波長 %s' % (
            s['name'] or '（無題）', plots.summary(r),
            ', '.join(plots.field_name(r, i) for i in range(len(s['fields']))),
            ', '.join(plots.wave_name(w) for w in s['waves'])))
        self._show_conditions(r)
        self.sub.zooms.set([lens.names[i] for i in sorted(lens.names)], lens.wanted)
        self.sub.summary.setText(plots.summary(r))
        self._fill_paraxial()
        self._apply_auto()

    def _fill_paraxial(self):
        self.sub.paraxial.fill(*plots.paraxial_table(self.cur.cache, self.cur.names))
        self.sub.lenses.fill(*plots.lens_table(self.result))

    def _pick_track(self, label):
        self.cur.track = label
        self._show_track()

    def _show_track(self):
        """軌道図だけを、自動スケールを決め直して描く。"""
        self._apply_auto(TRACK)

    def set_zoom(self, config, lens=None):
        """サブGUIか比較ウィンドウでズームが切り替えられた。計算済みならすぐ表示する。"""
        lens = lens or self.cur
        if not lens or lens.fresh and not lens.cache:
            return
        lens.wanted = config
        if lens is not self.cur:
            pass                        # 比較ウィンドウだけに出ているレンズ
        elif config in lens.cache:
            self._show()
        else:
            self.result = None
            self.sub.clear('計算しています…')
        self._want(lens)
        self._enable()
        self._progress()
        self._refresh_compare()

    def _stop(self, lens):
        """依頼を取り消して、最後に計算できた状態へ戻す。結果が1つもなければ False を返す。"""
        self.worker.drop(lens)
        lens.pending.clear()
        lens.gen += 1
        lens.paused = True
        if lens.cache:
            lens.fresh, lens.settings = False, lens.good
        return bool(lens.cache)

    def _failed(self, job, text):
        if job.get('fatal'):            # OpticStudioを起動できない
            self._stop_all()
        elif job:
            lens = job['lens']
            if lens not in self.lenses or job['gen'] != lens.gen:
                return
            if len(self.lenses) > 1:
                text = '%s\n\n%s' % (os.path.basename(lens.path), text)
            if not self._stop(lens):
                self.remove(lens)       # 読み込めなかったファイルは一覧に残さない
            self._enable()
            self._progress()
        self._status('エラーが発生しました。')
        QMessageBox.critical(self, 'エラー', text)

    def _stop_all(self):
        kept = [l for l in self.lenses if self._stop(l)]
        self.lenses = kept
        lens = self.cur if self.cur in kept else kept[0] if kept else None
        if lens is not self.cur:
            self.cur = lens
        pending, self._want = self._want, lambda lens: None     # 止めた直後に計算を再開しない
        try:
            self.select(lens)
        finally:
            self._want = pending

    def abort(self):
        self._stop_all()
        self.worker.abort()
        self._status('計算を中止しました。次の計算時にOpticStudioを起動し直します。')

    # ------------------------------------------------------------- 比較
    def export_current(self):
        """表示中のレンズをPowerPointに出力する。"""
        if not self.cur or not self.cur.cache:      # ズームポジションの数も、最初の結果が出るまで分からない
            QMessageBox.information(self.sub, 'PowerPointに出力', '最初の図が表示されてから、もう一度押してください。')
            return
        ExportDialog(self, self.sub, {self.cur}).exec_()

    def show_compare(self):
        self.compare.show()
        self.compare.raise_()
        self._refresh_compare()

    def view(self):
        """比較の図に使う現在の表示設定。スケールに誤りがあれば None。"""
        sc = self._scales()
        if not sc:
            return None
        manual = {k for title, items in SCALES if not self.auto[title].isChecked() for k, _, _ in items}
        return dict(scale=sc, manual=manual, base=self.result, drop_vig=self.drop_vig.isChecked(), all_waves=self.all_waves.isChecked(),
                    glasses=self.sub.glass.selected(), track=self.sub.track.options(), obsolete=self.sub.glass.obsolete.isChecked())

    def _refresh_compare(self):
        if self.compare.isVisible():
            v = self.view()
            if v:
                self.compare.refresh(v)

    # ------------------------------------------------------------- スケール
    def _auto_toggled(self):
        for title, items in SCALES:
            for key, _, _ in items:
                self.scale[key].setEnabled(not self.auto[title].isChecked())
        self._apply_auto()

    def _apply_auto(self, only=None):
        """自動にしたグループの値を結果から決めて入力欄へ入れ、描き直す。only は redraw と同じ。"""
        if not self.result:
            return
        a, track = {} if only == TRACK else plots.auto_scales(self.result), self.cur.chosen_track()
        self.sub.track.set_tracks(self.cur.tracks(), track)
        if isinstance(track, dict):
            a.update(plots.track_scales(track))
        for title, items in SCALES:
            if self.auto[title].isChecked():
                for key, _, _ in items:
                    if key in a:
                        s = self.scale[key]
                        s.blockSignals(True)
                        s.setValue(a[key])
                        s.blockSignals(False)
        self.redraw(only)

    def _scales(self):
        """入力欄のスケール。最小値と最大値が逆なら None を返す。"""
        sc = {k: w.value() for k, w in self.scale.items()}
        if any(sc[k + '_min'] >= sc[k + '_max'] for k in ('z', 'mtf', 'vd', 'nd', 'trk')):
            self._status('スケールの最小値は最大値より小さくしてください。')
            return None
        return sc

    def redraw(self, only=None):
        """only に図の名前を渡すとその図だけ、省略するとすべて描き直す。"""
        r = self.result
        if not r:
            return
        sc = self._scales()
        if not sc:
            return
        if only != 'RDN':
            self._refresh_compare()
        w, track = self.sub, self.cur.chosen_track()
        if isinstance(track, dict):
            sc = dict(sc, trk_h=plots.track_scales(track)['trk_h'])
        for name, p, draw in (
                ('レンズ断面図', w.layout_, lambda f: plots.draw_layout(f, r, sc, self.drop_vig.isChecked())),
                ('縦収差図', w.lon, lambda f: plots.draw_longitudinal(f, r, sc, self.all_waves.isChecked())),
                ('横収差図', w.fan, lambda f: plots.draw_fan(f, r, sc)),
                ('像高 vs MTF', w.mtf, lambda f: plots.draw_mtf(f, r, sc, self.cur.freqs)),
                ('ガラスマップ', w.glass, lambda f: plots.draw_glass_map(f, r, sc, w.glass.selected(), w.glass.obsolete.isChecked())),
                (TRACK, w.track, lambda f: paint_track(f, track, sc, w.track.options(), self.cur.wanted))):
            if only in (None, name):
                draw(p.figure)
                p.canvas.draw_idle()
        if only not in (None, 'RDN'):
            return
        head, rows, extra = plots.rdn_table(r, self.digits.value())
        colors = plots.group_colors(r)
        w.rdn.fill(head, rows, [colors.get(row[0]) for row in rows])
        w.coef.fill(['面', '係数', '値'], extra, [colors.get(row[0]) for row in extra])
        w.coef.setVisible(bool(extra))

    # --------------------------------------------------------------- 出力
    def show_sub(self):
        if self.sub.arranged:
            self.sub.show()
        else:
            self.sub.showMaximized()    # 最初は画面いっぱいに表示する
        self.sub.raise_()

    def save_all(self):
        d = QFileDialog.getExistingDirectory(self, '保存先フォルダー', self.last_dir)
        if d:
            try:
                names = self.save_to(d)
                self._status('%d個のファイルを保存しました: %s' % (len(names), d))
            except OSError as e:
                QMessageBox.critical(self, '保存エラー', str(e))

    def save_to(self, folder):
        """図をPNGとSVG、近軸量・軌道・RDNをCSVで保存する。既存ファイルがあれば連番を付けて残す。"""
        base = os.path.splitext(os.path.basename(self.cur.path))[0]
        tracks = self.cur.tracks()
        figures = [(n, p) for n, p in self.sub.plots if p is not self.sub.track or not isinstance(tracks, str)]
        files = [n + e for n, _ in figures for e in ('.png', '.svg')] + ([] if isinstance(tracks, str) else ['軌道.csv']) + ['近軸量.csv', 'RDN.csv']
        tag, n = base, 1
        while any(os.path.exists(os.path.join(folder, '%s_%s' % (tag, f))) for f in files):
            n += 1
            tag = '%s(%d)' % (base, n)
        out = [os.path.join(folder, '%s_%s' % (tag, f)) for f in files]
        for i, (_, p) in enumerate(figures):
            for path in out[2 * i:2 * i + 2]:
                p.figure.savefig(path, dpi=300)
            p.canvas.draw_idle()
        head, rows, extra = plots.rdn_table(self.result, self.digits.value())
        with open(out[-1], 'w', newline='', encoding='utf-8-sig') as f:
            w = csv.writer(f)
            w.writerows([head] + rows)
            if extra:
                w.writerows([[], ['面', '係数', '値']] + extra)
        with open(out[-2], 'w', newline='', encoding='utf-8-sig') as f:
            w = csv.writer(f)
            for head, rows in (plots.paraxial_table(self.cache, self.cur.names), plots.lens_table(self.result)):
                w.writerows([head] + rows + [[]])
        if not isinstance(tracks, str):
            with open(out[-3], 'w', newline='', encoding='utf-8-sig') as f:
                for t in tracks:
                    head, rows = plots.track_table(t)
                    csv.writer(f).writerows([[t['label']], head] + rows + [[]])
        return out

    # ------------------------------------------------------------ 設定の保存
    def _restore(self):
        self.last_dir = ''
        try:
            with open(SETTINGS, encoding='utf-8') as f:
                s = json.load(f)
            self.last_dir = s['last_dir']
            self.rays.setValue(s['rays'])
            self.freq.setText(s['freq'])
            self.sampling.setCurrentIndex(s['sampling'])
            self.density.setValue(s['density'])
            self.distortion.setCurrentIndex(s['distortion'])
            self.digits.setValue(s['digits'])
            self.aiming.setCurrentIndex(s.get('aiming', 0))
            self.drop_vig.setChecked(s['drop_vig'])
            self.all_waves.setChecked(s['all_waves'])
            for k, a in self.sub.glass.makers.items():
                a.setChecked(k in s.get('makers', ['HOYA', 'OHARA']))
            self.sub.glass.obsolete.setChecked(s.get('obsolete', False))
            self.compare.set_selected(s.get('compare', CompareWindow.DEFAULT), s.get('compare_down', 0))
            self.export = s.get('export', {})
            self.sub.track.move.update(s.get('track_move', {}))
            self.sub.track.even.setChecked(s.get('track_even', True))
            for k, v in s['scale'].items():
                self.scale[k].setValue(v)
            for k, v in s['auto'].items():
                self.auto[k].setChecked(v)
        except (OSError, ValueError, KeyError, TypeError):
            pass                        # 初回起動、または設定ファイルが壊れているときは既定値

    def _store(self):
        s = dict(last_dir=self.last_dir, rays=self.rays.value(), freq=self.freq.text(),
                 sampling=self.sampling.currentIndex(), density=self.density.value(),
                 distortion=self.distortion.currentIndex(), digits=self.digits.value(), aiming=self.aiming.currentIndex(),
                 drop_vig=self.drop_vig.isChecked(), all_waves=self.all_waves.isChecked(),
                 makers=[k for k, a in self.sub.glass.makers.items() if a.isChecked()], obsolete=self.sub.glass.obsolete.isChecked(),
                 compare=self.compare.selected(), compare_down=self.compare.direction.currentIndex(),
                 export=self.export, track_move=self.sub.track.move, track_even=self.sub.track.even.isChecked(),
                 scale={k: w.value() for k, w in self.scale.items()},
                 auto={k: w.isChecked() for k, w in self.auto.items()})
        os.makedirs(DATA, exist_ok=True)
        with open(SETTINGS, 'w', encoding='utf-8') as f:
            json.dump(s, f, ensure_ascii=False, indent=1)

    # --------------------------------------------------------------- イベント
    def dragEnterEvent(self, e):
        u = e.mimeData().urls()
        if u and all(q.toLocalFile().lower().endswith(EXTENSIONS) for q in u):
            e.acceptProposedAction()

    def dropEvent(self, e):
        self.load(*[os.path.normpath(q.toLocalFile()) for q in e.mimeData().urls()])

    def closeEvent(self, e):
        try:
            self._store()
        except OSError:
            pass
        self.hide()
        self.sub.close()
        self.compare.close()
        if self.abort_btn.isEnabled():
            self.worker.abort()         # 計算中に閉じたときは待たずに終わらせる
        self.worker.put(None)
        self.worker.wait(60000)         # OpticStudioの終了を待つ
        e.accept()


def main():
    QApplication.setAttribute(Qt.AA_EnableHighDpiScaling)
    app = QApplication(sys.argv)
    w = MainWindow()
    w.show()
    if len(sys.argv) > 1:
        w.load(*sys.argv[1:])
    return app.exec_()


if __name__ == '__main__':
    sys.exit(main())
