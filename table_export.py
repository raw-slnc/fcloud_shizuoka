# -*- coding: utf-8 -*-
"""表の右クリックの「CSVをエクスポート」「GPKGをエクスポート」。

どちらも書き出すのは表で選んだ行だけ（Ctrl+A で全部も選べる）。
  * CSV：表に見えている文字のまま（「選択列をコピー」と同じ列）。末尾に取得元・書き出し日を付ける
  * GPKG：元の型のまま。前回のファイルを覚えておき、そこへレイヤーを足していく（他者との共有・管理用）
"""
import csv
import datetime
import os

from qgis.PyQt.QtCore import Qt, QSettings, QMetaType
from qgis.PyQt.QtWidgets import (
    QComboBox, QDialog, QDialogButtonBox, QFileDialog, QFormLayout, QHBoxLayout, QLineEdit,
    QMessageBox, QPushButton, QRadioButton, QVBoxLayout, QWidget, QLabel,
)
from qgis.core import (
    QgsCoordinateTransform, QgsFeature, QgsFeatureRequest, QgsField, QgsFields, QgsGeometry,
    QgsMemoryProviderUtils, QgsProject, QgsProviderRegistry, QgsVectorFileWriter, QgsVectorLayer,
    QgsWkbTypes,
)

_KEY_GPKG = 'fcloud_shizuoka/export_gpkg_path'
_KEY_CSV_DIR = 'fcloud_shizuoka/export_csv_dir'
_TITLE_CSV = 'CSVをエクスポート'
_TITLE_GPKG = 'GPKGをエクスポート'
# 共有したデータの出どころが分かるように付ける列
PROVENANCE_FIELDS = ('取得元', '書き出し日')
# 書けない・読めないときに添える文。Windows では、ほかのソフトが開いているファイルに書けないことが多い
_BUSY_HINT = ('ほかのソフト（別の QGIS・Excel など）で開いていないか、同期ソフト（Nextcloud・OneDrive など）が'
              '同期中でないかを確かめてください。')


def today():
    return datetime.date.today().isoformat()


def _default_dir():
    return QgsProject.instance().homePath() or os.path.expanduser('~')


# ----------------------------------------------------------------------
# 選んだ行
# ----------------------------------------------------------------------

def selected_rows(table):
    """表で選んだ行の番号（上から順）。選ばれたセルの一覧（selectedIndexes）は作らない
    （Ctrl+A のあとでも、行数×列数の一覧を作らずに済ませるため）。"""
    sel = table.selectionModel()
    if sel is None or not sel.hasSelection():
        return []
    rows = set()
    for rng in sel.selection():
        rows.update(range(rng.top(), rng.bottom() + 1))
    return sorted(rows)


def selection_text(table, rows=None, whole_rows=False):
    """見出しと、選んだ行の表示どおりの文字。(見出しの一覧, 行の一覧)。
    whole_rows=True なら選んだ範囲の列ではなく、隠していない列をすべて使う。隠した列は入れない。"""
    sel = table.selectionModel()
    model = table.model()
    if sel is None or model is None:
        return [], []
    if rows is None:
        rows = selected_rows(table)
    if whole_rows:
        cols = range(model.columnCount())
    else:
        cols = set()
        for rng in sel.selection():
            cols.update(range(rng.left(), rng.right() + 1))
    cols = [c for c in sorted(cols) if not table.isColumnHidden(c)]

    def _header(c):
        h = model.headerData(c, Qt.Orientation.Horizontal, Qt.ItemDataRole.DisplayRole)
        return str(h).strip() if h is not None else ''

    def _cell(r, c):
        v = model.index(r, c).data(Qt.ItemDataRole.DisplayRole)
        return str(v).strip() if v is not None else ''

    return [_header(c) for c in cols], [[_cell(r, c) for c in cols] for r in rows]


# ----------------------------------------------------------------------
# CSV
# ----------------------------------------------------------------------

def export_csv(parent, table, base_name, source):
    """選んだ行を CSV に書き出す。書き出した (パス, 行数)、やめたときは None。"""
    rows = selected_rows(table)
    if not rows:
        QMessageBox.information(parent, _TITLE_CSV, '書き出す行を表で選んでください。')
        return None
    headers, data = selection_text(table, rows, whole_rows=True)
    headers = headers + list(PROVENANCE_FIELDS)
    stamp = today()
    data = [r + [source, stamp] for r in data]
    folder = QSettings().value(_KEY_CSV_DIR, '') or _default_dir()
    path, _ = QFileDialog.getSaveFileName(
        parent, _TITLE_CSV, os.path.join(folder, f'{base_name}-しぼりこみ.csv'), 'CSV (*.csv)')
    if not path:
        return None
    if not path.lower().endswith('.csv'):
        path += '.csv'
    try:
        # Excel で文字化けしないよう BOM 付き UTF-8 にする（森林簿タブの CSV 保存と同じ）
        with open(path, 'w', encoding='utf-8-sig', newline='') as f:
            csv.writer(f).writerows([headers] + data)
    except OSError as e:
        QMessageBox.warning(parent, _TITLE_CSV, f'書き出せませんでした。{_BUSY_HINT}\n\n{e}')
        return None
    QSettings().setValue(_KEY_CSV_DIR, os.path.dirname(path))
    return path, len(data)


# ----------------------------------------------------------------------
# GPKG：書き出し先
# ----------------------------------------------------------------------

def gpkg_layer_names(path):
    """GPKG の中のレイヤー名。ファイルが無ければ空。
    QGIS（OGR）に聞く（SQLite の URI に渡すと、パスの '#' '?' '%' や Windows の書き方で
    読み損ね、「レイヤーは無い」とみなして聞かずに上書きしてしまうおそれがあるため）。
    ファイルはあるのにレイヤーが1つも読めないときは None（呼び出し側で書き出しを止める）。"""
    if not path or not os.path.exists(path):
        return []
    md = QgsProviderRegistry.instance().providerMetadata('ogr')
    names = [s.name() for s in md.querySublayers(path)] if md is not None else []
    return names or None


def _split_source(source):
    """'path|layername=name' → (正規化したパス, レイヤー名)。"""
    parts = source.split('|')
    name = next((p[len('layername='):] for p in parts[1:] if p.startswith('layername=')), '')
    return os.path.normcase(os.path.abspath(parts[0])), name


def _same_target(layer, path, name):
    if not isinstance(layer, QgsVectorLayer) or layer.providerType() != 'ogr':
        return False
    lpath, lname = _split_source(layer.source())
    if lpath != os.path.normcase(os.path.abspath(path)):
        return False
    # レイヤー名の無い GPKG のソースは、1つだけ入っているレイヤーを指す
    return lname == name or (not lname and gpkg_layer_names(path) == [name])


# 書き出し方
MODE_NEW, MODE_APPEND, MODE_OVERWRITE = 'new', 'append', 'overwrite'


class _GpkgTargetDialog(QDialog):
    """書き出し先の GPKG ファイル・レイヤー名・書き出し方（新規／追加／上書き）を決める。
    レイヤー名の欄では、そのファイルの中のレイヤーを選べる（新しい名前も打てる）。
    既にある名前なら「追加」「上書き」、無い名前なら「新規」になる。"""

    def __init__(self, parent, path, layer_name, mode=MODE_APPEND):
        super().__init__(parent)
        self.setWindowTitle(_TITLE_GPKG)
        v = QVBoxLayout(self)
        note = QLabel('選んだ行を GPKG のレイヤーとして書き出します。同じファイルにレイヤーを足していけます。')
        note.setWordWrap(True)
        v.addWidget(note)
        form = QFormLayout()
        row = QWidget()
        h = QHBoxLayout(row)
        h.setContentsMargins(0, 0, 0, 0)
        self.ed_path = QLineEdit(path)
        self.ed_path.setMinimumWidth(360)
        self.ed_path.editingFinished.connect(self._refresh_names)
        btn = QPushButton('参照…')
        btn.clicked.connect(self._browse)
        h.addWidget(self.ed_path, 1)
        h.addWidget(btn)
        form.addRow('ファイル', row)
        self.cmb_name = QComboBox()
        self.cmb_name.setEditable(True)
        self.cmb_name.setInsertPolicy(QComboBox.InsertPolicy.NoInsert)
        form.addRow('レイヤー名', self.cmb_name)
        modes = QWidget()
        mh = QHBoxLayout(modes)
        mh.setContentsMargins(0, 0, 0, 0)
        self.rb_new = QRadioButton('新規')
        self.rb_append = QRadioButton('追加')
        self.rb_append.setToolTip('同じ表から書き出したレイヤーに行を足す。すでにあるものは飛ばす')
        self.rb_over = QRadioButton('上書き')
        self.rb_over.setToolTip('そのレイヤーの中身を、選んだ行で置き換える')
        for rb in (self.rb_new, self.rb_append, self.rb_over):
            mh.addWidget(rb)
        mh.addStretch()
        form.addRow('書き出し方', modes)
        v.addLayout(form)
        buttons = QDialogButtonBox(
            QDialogButtonBox.StandardButton.Ok | QDialogButtonBox.StandardButton.Cancel)
        buttons.accepted.connect(self.accept)
        buttons.rejected.connect(self.reject)
        v.addWidget(buttons)
        self._names = []
        self._wanted_mode = mode
        self._refresh_names()
        self.cmb_name.setEditText(layer_name)
        self.cmb_name.currentTextChanged.connect(self._update_modes)
        self._update_modes()

    def _refresh_names(self):
        text = self.cmb_name.currentText()
        self._names = gpkg_layer_names(self._path()) or []  # 読めないときは OK のあとで知らせる
        self.cmb_name.blockSignals(True)
        self.cmb_name.clear()
        self.cmb_name.addItems(self._names)
        self.cmb_name.setEditText(text)
        self.cmb_name.blockSignals(False)
        self._update_modes()

    def _update_modes(self, *_args):
        exists = self.cmb_name.currentText().strip() in self._names
        self.rb_new.setEnabled(not exists)
        self.rb_append.setEnabled(exists)
        self.rb_over.setEnabled(exists)
        if not exists:
            self.rb_new.setChecked(True)
        elif not (self.rb_append.isChecked() or self.rb_over.isChecked()):
            (self.rb_over if self._wanted_mode == MODE_OVERWRITE else self.rb_append).setChecked(True)

    def _path(self):
        path = self.ed_path.text().strip()
        if path and not path.lower().endswith('.gpkg'):
            path += '.gpkg'
        return path

    def _browse(self):
        start = self.ed_path.text().strip() or _default_dir()
        # 既存のファイルにはレイヤーを足すので、上書きの確認は出さない
        path, _ = QFileDialog.getSaveFileName(
            self, 'GPKG ファイル', start, 'GeoPackage (*.gpkg)',
            options=QFileDialog.Option.DontConfirmOverwrite)
        if path:
            self.ed_path.setText(path)
            self._refresh_names()

    def values(self):
        mode = (MODE_APPEND if self.rb_append.isChecked()
                else MODE_OVERWRITE if self.rb_over.isChecked() else MODE_NEW)
        return self._path(), self.cmb_name.currentText().strip(), mode


def ask_gpkg_target(parent, default_layer_name, protect=()):
    """書き出し先 (パス, レイヤー名, 書き出し方) を聞く。やめたら None。
    protect のレイヤー（書き出し元）そのものには、追加・上書きさせない。上書きは念のため確かめる。"""
    path = QSettings().value(_KEY_GPKG, '') or os.path.join(_default_dir(), 'fcloud_export.gpkg')
    name, mode = default_layer_name, MODE_APPEND
    while True:
        dlg = _GpkgTargetDialog(parent, path, name, mode)
        if dlg.exec() != QDialog.DialogCode.Accepted:
            return None
        path, name, mode = dlg.values()
        if not path or not name:
            QMessageBox.information(parent, _TITLE_GPKG, 'ファイルとレイヤー名を入れてください。')
            continue
        names = gpkg_layer_names(path)
        if names is None:
            # 中が分からないまま書くと、同じ名前のレイヤーを聞かずに置き換えるおそれがある
            QMessageBox.warning(parent, _TITLE_GPKG,
                                f'{os.path.basename(path)} を読めませんでした。{_BUSY_HINT}')
            continue
        exists = name in names
        if mode == MODE_NEW and exists:
            continue  # 画面を出している間に同じ名前ができた。追加か上書きを選び直してもらう
        if mode != MODE_NEW and not exists:
            mode = MODE_NEW
        if mode != MODE_NEW and any(_same_target(lyr, path, name) for lyr in protect if lyr is not None):
            QMessageBox.warning(parent, _TITLE_GPKG,
                                f'「{name}」は書き出し元のレイヤーなので、追加・上書きできません。名前を変えてください。')
            continue
        if mode != MODE_NEW and any(
                lyr.isEditable() for lyr in QgsProject.instance().mapLayers().values()
                if _same_target(lyr, path, name)):
            # 保存していない編集とぶつかる（Windows ではファイルのロックで書けないこともある）
            QMessageBox.warning(parent, _TITLE_GPKG,
                                f'「{name}」はプロジェクトで編集中です。編集を保存するか終えてから、もう一度書き出してください。')
            continue
        if mode == MODE_OVERWRITE and QMessageBox.question(
                parent, _TITLE_GPKG,
                f'「{name}」の中身を、選んだ行で置き換えます。よろしいですか？'
        ) != QMessageBox.StandardButton.Yes:
            continue
        QSettings().setValue(_KEY_GPKG, path)
        return path, name, mode


# ----------------------------------------------------------------------
# GPKG：書き出し
# ----------------------------------------------------------------------

def features_from_layer(layer, fids, extra=()):
    """レイヤーの地物 fids を、全部の列（元の型）と形のまま書き出す用に写す。
    fid の列は書き出し先が自分で付けるので外す。extra：末尾に足す (列名, 値) の並び（文字の列）。
    (列, 地物の一覧, 形の種類)。"""
    src_fields = layer.fields()
    keep = [i for i in range(src_fields.count()) if src_fields.at(i).name().lower() != 'fid']
    fields = QgsFields()
    for i in keep:
        fields.append(QgsField(src_fields.at(i)))
    for name, _value in extra:
        fields.append(QgsField(name, QMetaType.Type.QString))
    extra_values = [value for _name, value in extra]
    feats = []
    for f in layer.getFeatures(QgsFeatureRequest().setFilterFids(list(fids))):
        nf = QgsFeature(fields)
        attrs = f.attributes()
        nf.setAttributes([attrs[i] for i in keep] + extra_values)
        nf.setGeometry(to_multi(f.geometry()))
        feats.append(nf)
    return fields, feats, QgsWkbTypes.multiType(layer.wkbType())


def to_multi(geom):
    """形をマルチの形にした写し（1つのレイヤーに単一・マルチが混ざらないように）。空なら空のまま。"""
    if geom is None or geom.isNull():
        return QgsGeometry()
    g = QgsGeometry(geom)
    g.convertToMultiType()
    return g


def field_type_for(values):
    """値の並びから列の型を決める（すべて整数なら整数、数なら実数、それ以外は文字）。"""
    vals = [v for v in values if v is not None and str(v) not in ('', 'NULL', 'None')]
    if vals and all(isinstance(v, int) and not isinstance(v, bool) for v in vals):
        return QMetaType.Type.LongLong
    if vals and all(isinstance(v, (int, float)) and not isinstance(v, bool) for v in vals):
        return QMetaType.Type.Double
    return QMetaType.Type.QString


def convert_value(value, mtype):
    """列の型に合わせた値（空は NULL）。"""
    if value is None or str(value) in ('', 'NULL', 'None'):
        return None
    if mtype == QMetaType.Type.LongLong:
        return int(value)
    if mtype == QMetaType.Type.Double:
        return float(value)
    return str(value)


def write_gpkg(path, layer_name, fields, features, crs, wkb_type):
    """features を GPKG のレイヤーとして書く。書けたら None、だめならその理由。"""
    mem = QgsMemoryProviderUtils.createMemoryLayer(layer_name, fields, wkb_type, crs)
    mem.dataProvider().addFeatures(features)
    opts = QgsVectorFileWriter.SaveVectorOptions()
    opts.driverName = 'GPKG'
    opts.fileEncoding = 'UTF-8'
    opts.layerName = layer_name
    opts.actionOnExistingFile = (
        QgsVectorFileWriter.ActionOnExistingFile.CreateOrOverwriteLayer if os.path.exists(path)
        else QgsVectorFileWriter.ActionOnExistingFile.CreateOrOverwriteFile)
    err, msg = QgsVectorFileWriter.writeAsVectorFormatV3(
        mem, path, QgsProject.instance().transformContext(), opts)[:2]
    if err != QgsVectorFileWriter.WriterError.NoError:
        return msg or '書き出しに失敗しました'
    return None


def add_to_project(path, layer_name, mode=MODE_NEW):
    """書き出したレイヤーをプロジェクトに入れる。同じレイヤーがすでに入っていれば、入れ直さずに新しくする。
    上書きは列の構成が変わることがあるので、読み込み元から付け直す（凡例の位置・スタイルはそのまま）。
    追加は列が変わらないので、読み直すだけにする。"""
    found = None
    for lyr in QgsProject.instance().mapLayers().values():
        if not _same_target(lyr, path, layer_name):
            continue
        if mode == MODE_APPEND:
            lyr.dataProvider().reloadData()
            lyr.updateExtents()
        else:
            lyr.setDataSource(lyr.source(), lyr.name(), lyr.providerType())
        lyr.triggerRepaint()
        found = found or lyr
    if found is not None:
        return found
    lyr = QgsVectorLayer(f'{path}|layername={layer_name}', layer_name, 'ogr')
    if lyr.isValid():
        QgsProject.instance().addMapLayer(lyr)
        return lyr
    return None


def _text(value):
    """見比べるための文字（空・NULL は空文字）。"""
    return '' if value is None or str(value) in ('', 'NULL', 'None') else str(value)


def _row_key(names, values, geom, key_fields):
    """同じものかを見分けるかぎ。key_fields があればその列の値、無ければ取得元・書き出し日を
    除いた全部の列の値と形（座標は小数3桁で比べる）。"""
    by_name = dict(zip(names, values))
    if key_fields:
        return tuple(_text(by_name.get(k)) for k in key_fields)
    attrs = tuple(_text(by_name.get(n)) for n in names if n not in PROVENANCE_FIELDS)
    wkt = geom.asWkt(3) if geom is not None and not geom.isNull() else ''
    return attrs + (wkt,)


def append_features(path, layer_name, fields, features, crs, key_fields=None):
    """既存のレイヤーに行を足す。(足した数, 飛ばした数)。だめならその理由の文字。
    列の名前がそろっている（同じ表から書き出した）レイヤーにだけ足す。すでにあるものは飛ばす。"""
    lyr = QgsVectorLayer(f'{path}|layername={layer_name}', layer_name, 'ogr')
    if not lyr.isValid():
        return f'「{layer_name}」を開けませんでした'
    target = lyr.fields()
    t_names = [f.name() for f in target if f.name().lower() != 'fid']
    s_names = [f.name() for f in fields]
    if set(t_names) != set(s_names):
        return (f'「{layer_name}」とは列がそろっていないため、追加できません。'
                '同じ表から書き出したレイヤーにだけ追加できます。')
    xf = (QgsCoordinateTransform(crs, lyr.crs(), QgsProject.instance())
          if crs.isValid() and lyr.crs().isValid() and crs != lyr.crs() else None)
    have = set()
    for f in lyr.getFeatures():
        have.add(_row_key(t_names, [f[n] for n in t_names], f.geometry(), key_fields))
    new, skipped = [], 0
    for f in features:
        values = f.attributes()
        geom = QgsGeometry(f.geometry()) if f.hasGeometry() else QgsGeometry()
        if xf is not None and not geom.isNull():
            geom.transform(xf)
        key = _row_key(s_names, values, geom, key_fields)
        if key in have:
            skipped += 1
            continue
        have.add(key)  # 選んだ行の中の重なりも1つにする
        nf = QgsFeature(target)
        for n, v in zip(s_names, values):
            nf.setAttribute(target.indexOf(n), v)
        nf.setGeometry(geom)
        new.append(nf)
    if new:
        ok, _added = lyr.dataProvider().addFeatures(new)
        if not ok:
            return lyr.dataProvider().lastError() or '行を足せませんでした'
    return len(new), skipped


def write_and_add(parent, target, fields, features, crs, wkb_type, key_fields=None):
    """target＝(パス, レイヤー名, 書き出し方) に書いて、プロジェクトに入れる。
    (書いた数, 飛ばした数)。だめならその理由を出して None。
    key_fields：「追加」で同じものを見分ける列（無ければ全部の列の値と形）。"""
    path, layer_name, mode = target
    if mode == MODE_APPEND:
        result = append_features(path, layer_name, fields, features, crs, key_fields)
        err = result if isinstance(result, str) else None
    else:
        err = write_gpkg(path, layer_name, fields, features, crs, wkb_type)
        result = (len(features), 0)
    if err:
        QMessageBox.warning(parent, _TITLE_GPKG, f'書き出せませんでした。{_BUSY_HINT}\n\n{err}')
        return None
    add_to_project(path, layer_name, mode)
    return result


def done_text(target, written, skipped, unit='件', note=''):
    """書き出したあとに出す知らせの文。"""
    path, layer_name, mode = target
    verb = {MODE_APPEND: '追加しました', MODE_OVERWRITE: '上書きしました'}.get(mode, '書き出しました')
    extra = [note] if note else []
    if skipped:
        extra.append(f'すでにある {skipped:,} {unit}は飛ばしました')
    tail = f'（{"、".join(extra)}）' if extra else ''
    return f'{written:,} {unit}を {os.path.basename(path)} の「{layer_name}」に{verb}。{tail}'
