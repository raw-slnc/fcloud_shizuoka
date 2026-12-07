# -*- coding: utf-8 -*-
"""森林資源情報タブ（G空間情報センター「静岡県森林資源解析データ」）。

森林クラウドには無いオープンデータを取得し、プロジェクトのフォルダの
fcapital_data_shizuoka/shared/ に GPKG として保存して表示する。
取得（ZIP のダウンロード）は QgsFileDownloader、GPKG への変換はワーカースレッドで行い、
QGIS の画面を止めない。表示するデータ（種類）は常に1つ。
"""
import datetime
import html
import json
import os
import re

from qgis.PyQt.QtWidgets import (
    QWidget, QVBoxLayout, QHBoxLayout, QLabel, QPushButton, QComboBox, QMessageBox,
    QStackedWidget, QTextBrowser, QCheckBox, QSpinBox, QDialog,
)
from qgis.PyQt import sip
from qgis.PyQt.QtCore import (
    Qt, QUrl, QThread, pyqtSignal, QModelIndex, QItemSelectionModel, QTimer, QSettings,
)
from qgis.PyQt.QtNetwork import QNetworkRequest, QNetworkReply

from qgis.core import (
    QgsProject, QgsVectorLayer, QgsRasterLayer, QgsNetworkAccessManager,
    QgsFileDownloader, QgsVectorLayerCache, QgsFeatureRequest, QgsGeometry,
)
from qgis.gui import (
    QgsAttributeTableModel, QgsAttributeTableFilterModel,
)

from . import si_export
from . import table_export
from .constants import (
    _FCDS_API_PACKAGE_SHOW, _FCDS_DATASETS, _FCDS_KEIKU_CODE, _FCDS_SHARED_SUBDIR,
    _FCDS_SPECIES_COLORS, _FCDS_SPECIES_NORM, _FCDS_SPECIES_RULES,
    _FCDS_TYPES,
)

# ZIP 名：市町（面積の大きい順）_R○計測(林相識別図以外)_番号 ／ 市町_R○計測_林相識別図_番号[-分割]
# 「林相識別図-1-4」のような表記揺れも許す
_ZIP_NAME_RE = re.compile(
    r'^(?P<city>.+?)_(?P<yr>R\d+)計測'
    r'(?P<kind>\(林相識別図以外\)|_林相識別図)[_-]?(?P<no>\d+)(?:-(?P<part>\d+))?\.zip$')

# 林相識別図以外 ZIP の中のレイヤー（フォルダ名, ファイル名に含むものを優先する語, 除外語, 出力レイヤー名）。
# フォルダの中身は ZIP によって違う（03 がメッシュでなく小班ごとの集計のもの、ファイル名に
# 「メッシュ」が無いものがある）。優先する語を含むファイルが無ければ、フォルダの中の残りを使う
_ZIP_LAYERS = {
    'species': ('01_樹種ポリゴン', '樹種ポリゴン', '林小班', '樹種ポリゴン'),
    'mesh':    ('03_森林資源量集計ポリゴン', 'メッシュ', '林小班', 'メッシュ'),
    'points':  ('02_単木ポイント', '単木ポイント', None, '単木ポイント'),
}

# 変換方式の版。2：文字コード（CP932）を明示する前に作った GPKG は文字化けしているので取得し直す。
# 3：樹種_統一 の作り方を判定ルール（_FCDS_SPECIES_RULES）に変えた
_CONV_VERSION = 3

_GROUP_NAME = '森林資源情報'
# 以前の版のグループ名。片付け・入れ替えのときに一緒に探す
_GROUP_NAME_OLD = '森林資源情報（オープンデータ）'
_TAB_INDEX = 6
_STYLE_DIR = os.path.join(os.path.dirname(os.path.abspath(__file__)), 'styles')

# 終了待ちの上限を超えた変換スレッドを、完了まで生存させる。
# 実行中の QThread が Python の参照切れで破棄されると QGIS ごと落ちるため。
_OD_ORPHANED_WORKERS = set()


# データの形（メッシュかポリゴンか）を見分けるフォルダ。どちらに格子のデータが入っているかは解析範囲によって違う
_SHAPE_FOLDERS = ('mesh', 'species')


def _classify_areas(areas):
    """先頭の地物の面積（㎡）から、データの形を決める。
    ほとんど（9割以上）が 10m・20m 四方のセルの面積ならメッシュ、そうでなければポリゴン。"""
    sizes = [round(a) for a in areas]
    for cell, a in ((10, 100), (20, 400)):
        if sizes and sum(1 for s in sizes if s == a) >= len(sizes) * 0.9:
            return {'shape': 'grid', 'cell': cell}
    return {'shape': 'polygon', 'cell': None}


def _is_stand_summary(fmt):
    """樹種の列の形式（_FCDS_SPECIES_RULES の名前）が、県が小班ごとに集計したデータのものか。"""
    return bool(fmt) and fmt.startswith('小班集計')


def _shape_label(info):
    """データの形の表示名（メッシュ（20m×20m）／ポリゴン）。
    メッシュの無いデータの樹種ポリゴン・小班集計の名前は、_od_shape_label で付ける。"""
    if info and info.get('shape') == 'grid':
        cell = info.get('cell')
        return f'メッシュ（{cell}m×{cell}m）' if cell else 'メッシュ'
    return 'ポリゴン'


def _species_rule(names):
    """列の名前から樹種の列の形式を決める。（形式, 樹種_統一 の元にする列）。当てはまらなければ None。"""
    for label, required, sources in _FCDS_SPECIES_RULES:
        if all(c in names for c in required):
            return label, [c for c in sources if c in names]
    return None


def _is_od_group(name):
    return (name == _GROUP_NAME or name.startswith(_GROUP_NAME + '：')
            or name.startswith(_GROUP_NAME_OLD))


def _normalize_zip_name(name):
    return name.replace('（', '(').replace('）', ')')


class _ConvertWorker(QThread):
    """ダウンロード済み ZIP を GPKG（ベクタ）／TIFF（林相識別図）に変換する。"""
    progress = pyqtSignal(str)
    finished_ok = pyqtSignal(dict)
    failed = pyqtSignal(str)

    def __init__(self, job):
        super().__init__()
        self.job = job

    def run(self):
        try:
            from osgeo import gdal
            gdal.UseExceptions()
            # ZIP 内の日本語ファイル名は Shift_JIS（このスレッドだけに効かせる）
            gdal.SetThreadLocalConfigOption('CPL_ZIP_ENCODING', 'CP932')
            job = self.job
            result = {'key': job['key'], 'layers': [], 'rasters': [], 'formats': {}, 'type': job['type']}
            if job.get('zip_vec'):
                result['layers'], result['formats'] = self._convert_vectors(gdal, job, result)
            for zpath in job.get('zip_rinso', []):
                result['rasters'] += self._extract_rinso(zpath, job['rinso_dir'])
            self.finished_ok.emit(result)
        except Exception as e:  # noqa: BLE001 - 変換失敗は理由を画面に出して続行させる
            self.failed.emit(str(e))

    @staticmethod
    def _find_shp(files, t):
        """ZIP の中の Shapefile のうち、フォルダ t（_ZIP_LAYERS のキー）のもの。無ければ None。"""
        folder, prefer, avoid, _out = _ZIP_LAYERS[t]
        cand = [f for f in files if folder in f
                and (avoid is None or avoid not in os.path.basename(f))]
        cand.sort(key=lambda f: prefer not in os.path.basename(f))
        return cand[0] if cand else None

    def _open_shp(self, gdal, vz, shp):
        # QGIS 内では Shapefile の文字コード自動判定が切られているため、DBF の文字コードを明示する
        return gdal.OpenEx(vz + '/' + shp, gdal.OF_VECTOR,
                           open_options=['ENCODING=' + self._shp_encoding(gdal, vz + '/' + shp)])

    def _classify_folders(self, gdal, vz, files, real=None):
        """ZIP の中の各フォルダのデータの形（メッシュかポリゴンか）。先頭の地物の面積だけを見る（変換しない）。
        樹種の列の形式（format）も列の名前から決めておく。メッシュの無いデータで、まだ変換していないポリゴンが
        樹種ポリゴンか小班集計かを、種類の欄で見分けられるように。"""
        shapes = {}
        for t in _SHAPE_FOLDERS:
            shp = self._find_shp(files, t)
            if shp is None:
                continue
            # real：照合に使う名前 → ZIP の中の実際の名前（下調べで、文字化けした名前を直して照合したとき）
            src = self._open_shp(gdal, vz, (real or {}).get(shp, shp))
            lyr = src.GetLayer(0)
            defn = lyr.GetLayerDefn()
            rule = _species_rule([defn.GetFieldDefn(i).GetName() for i in range(defn.GetFieldCount())])
            areas = []
            for f in lyr:
                g = f.GetGeometryRef()
                if g is not None:
                    areas.append(g.GetArea())
                if len(areas) >= 300:
                    break
            src = None
            shapes[t] = {**_classify_areas(areas), 'format': rule[0] if rule else ''}
        return shapes

    def _convert_vectors(self, gdal, job, result):
        vz = '/vsizip/' + job['zip_vec']
        files = [f for f in gdal.ReadDirRecursive(vz) or [] if f.lower().endswith('.shp')]
        done = []
        formats = {}  # 出力レイヤー名 → 樹種の列の形式（判定ルールの名前）
        types = list(job['types'])
        if job.get('want'):
            # 「メッシュ」「ポリゴン」を選んだとき：ZIP の中のフォルダの形を見て、選んだ形のものを変換する
            self.progress.emit('データの形を確認中')
            shapes = self._classify_folders(gdal, vz, files)
            result['shapes'] = shapes
            folder = next((t for t in _SHAPE_FOLDERS
                           if shapes.get(t, {}).get('shape') == job['want']), None)
            no_grid = not any(i.get('shape') == 'grid' for i in shapes.values() if i)
            if job['want'] == 'polygon' and no_grid:
                # メッシュの無いデータ：ポリゴンに当たるのは小班集計（メッシュ相当は樹種ポリゴン）
                folder = next((t for t in _SHAPE_FOLDERS if shapes.get(t, {}).get('shape') == 'polygon'
                               and _is_stand_summary(shapes[t].get('format'))), folder)
            if folder is None and job['want'] == 'grid' and any(shapes.values()):
                # メッシュの無いデータ（小山町 R1 など）：メッシュの代わりになる樹種ポリゴン（小班集計でないポリゴン）を
                # 取り出す。取得し直さずに済むように、同じ ZIP から
                folder = next((t for t in _SHAPE_FOLDERS if shapes.get(t, {}).get('shape') == 'polygon'
                               and not _is_stand_summary(shapes[t].get('format'))), None)
                if folder is not None:
                    result['substituted'] = True
            if folder is None:
                result['missing'] = job['want']
                types = []
            else:
                types = [folder]
                result['type'] = folder
        for t in types:
            if t not in _ZIP_LAYERS:
                continue
            out_name = _ZIP_LAYERS[t][3]
            shp = self._find_shp(files, t)
            if shp is None:
                continue
            src = self._open_shp(gdal, vz, shp)
            lyr = src.GetLayer(0)
            defn = lyr.GetLayerDefn()
            names = [defn.GetFieldDefn(i).GetName() for i in range(defn.GetFieldCount())]
            rule = _species_rule(names)
            # SQL を挟むと GDAL が件数を数えられず進み具合が出ないので、変換はそのまま行い、
            # 樹種名をそろえた列はあとから足す
            self.progress.emit(f'変換中：{out_name}')
            # 座標系（.prj）の無い ZIP がある（掛川市・島田市・森町 R2 など）。そのときは
            # 静岡県の平面直角座標系 第VIII系（JGD2011）とみなす
            srs_opt = {} if lyr.GetSpatialRef() else {'srcSRS': 'EPSG:6676'}
            opts = gdal.VectorTranslateOptions(
                format='GPKG', layerName=out_name,
                dim='XY', explodeCollections=(t == 'points'),
                accessMode='overwrite' if os.path.exists(job['gpkg']) else None,
                layerCreationOptions=['SPATIAL_INDEX=YES'], dstSRS='EPSG:6676', **srs_opt,
                callback=self._pct_progress(out_name))
            gdal.VectorTranslate(job['gpkg'], src, options=opts)
            src = None
            if rule:
                self._add_species_norm(gdal, job['gpkg'], out_name, rule[1])
            done.append(out_name)
            formats[out_name] = rule[0] if rule else ''
        return done, formats

    @staticmethod
    def _shp_encoding(gdal, shp):
        """DBF の文字コード。.cpg があればそれ（UTF-8 のものがある）、無ければ CP932。"""
        cpg = shp[:-4] + '.cpg'
        if gdal.VSIStatL(cpg) is not None:
            f = gdal.VSIFOpenL(cpg, 'rb')
            try:
                text = gdal.VSIFReadL(1, 64, f).decode('ascii', 'ignore').strip().upper()
            finally:
                gdal.VSIFCloseL(f)
            if text.replace('-', '') == 'UTF8':
                return 'UTF-8'
        return 'CP932'

    def _add_species_norm(self, gdal, gpkg, lname, sources):
        """樹種名の表記をそろえた 樹種_統一 列を足す（色分けに使う）。
        元にする列は前のものから使い、空なら次の列を使う。"""
        from osgeo import ogr
        self.progress.emit(f'変換中：{lname}（樹種名の整理）')
        ds = gdal.OpenEx(gpkg, gdal.OF_VECTOR | gdal.OF_UPDATE)
        try:
            ds.GetLayerByName(lname).CreateField(ogr.FieldDefn('樹種_統一', ogr.OFTString))
            src = 'COALESCE(' + ', '.join(f"NULLIF(TRIM(\"{c}\"), '')" for c in sources) + ', NULL)'
            cases = ' '.join(f"WHEN '{k}' THEN '{v}'" for k, v in _FCDS_SPECIES_NORM.items())
            # SQL に入るのはプラグインで決めたレイヤー名・対応表と、データの列名だけ（利用者の入力は入らない）
            ds.ExecuteSQL(f'UPDATE "{lname}" SET "樹種_統一" = CASE {src} {cases} ELSE {src} END')  # nosec B608
        finally:
            ds = None

    def _extract_rinso(self, zpath, out_dir):
        """林相識別図を ZIP から取り出し、見た目を変えずに軽い形式へ変換する。
        元は値 0〜255 の16ビット無圧縮（範囲外は 256）なので、8ビット・可逆圧縮（DEFLATE）・
        ピラミッド付きにし、範囲外は透明（アルファ）にする。画素の値は変わらない。"""
        import zipfile
        from osgeo import gdal
        os.makedirs(out_dir, exist_ok=True)
        out = []
        with zipfile.ZipFile(zpath) as z:
            for info in z.infolist():
                name = info.filename
                if not (info.flag_bits & 0x800):
                    name = name.encode('cp437').decode('cp932')
                base = os.path.basename(name)
                if not base.lower().endswith('.tif'):
                    continue  # 位置情報（.tfw）は変換後の GeoTIFF に含まれるので使わない
                raw = os.path.join(out_dir, '_raw_' + base)
                dst = os.path.join(out_dir, base)
                self.progress.emit(f'展開中：{base}')
                with z.open(info) as fsrc, open(raw, 'wb') as fdst:
                    while True:
                        buf = fsrc.read(1 << 20)
                        if not buf:
                            break
                        fdst.write(buf)
                tfw = info.filename[:-4] + '.tfw'
                try:
                    data = z.read(tfw)  # GeoTIFF に位置情報が無い場合に備えて、変換元の横に置く
                    with open(raw[:-4] + '.tfw', 'wb') as f:
                        f.write(data)
                except KeyError:
                    pass
                self.progress.emit(f'変換中：{base}')
                self._compress_rinso(gdal, raw, dst, self._pct_progress(base))
                for p in (raw, raw[:-4] + '.tfw'):
                    if os.path.exists(p):
                        os.remove(p)
                out.append(dst)
        return out

    def _pct_progress(self, base):
        """GDAL の進み具合（0〜1）を、1% 変わるごとにステータスへ送る。"""
        last = [-1]

        def cb(complete, _message, _data):
            pct = int(complete * 100)
            if pct != last[0]:
                last[0] = pct
                self.progress.emit(f'変換中：{base}  {pct}%')
            return 1
        return cb

    @staticmethod
    def _compress_rinso(gdal, src, dst, callback=None):
        vrt = '/vsimem/_fcds_rinso.vrt'
        gdal.Warp(vrt, src, format='VRT', outputType=gdal.GDT_Byte, srcNodata=256, dstAlpha=True)
        # 細かい模様の多い画像で、強く圧縮しても容量はほとんど変わらないので弱め（LEVEL=1）にして時間を減らす
        common = ['COMPRESS=DEFLATE', 'LEVEL=1', 'PREDICTOR=YES', 'NUM_THREADS=ALL_CPUS', 'BIGTIFF=IF_SAFER']
        try:
            if gdal.GetDriverByName('COG') is not None:
                gdal.Translate(dst, vrt, format='COG',
                               colorInterpretation=['red', 'green', 'blue', 'alpha'],
                               creationOptions=common + ['OVERVIEWS=AUTO'], callback=callback)
            else:
                # COG に対応していない GDAL：同じ圧縮のタイル化 GeoTIFF にして、ピラミッドを別に作る
                common = [o.replace('LEVEL=', 'ZLEVEL=') for o in common]
                gdal.Translate(dst, vrt, format='GTiff',
                               colorInterpretation=['red', 'green', 'blue', 'alpha'],
                               creationOptions=common + ['TILED=YES'], callback=callback)
                ds = gdal.Open(dst, gdal.GA_Update)
                ds.BuildOverviews('AVERAGE', [2, 4, 8, 16, 32])
                ds = None
        finally:
            gdal.Unlink(vrt)


class _StatsWorker(QThread):
    """取得したデータ（GPKG の1レイヤー）の全体の統計を求める。形状は読まず、SQL で件数・合計・平均を出す。
    数百万件の点でも画面を止めないよう別スレッドで行う。"""
    finished_ok = pyqtSignal(str, str, dict)  # (データのキー, レイヤー名, 統計)
    failed = pyqtSignal(str, str, str)

    # レイヤーごとの集計（合計する項目, 平均する項目）。樹種は 樹種_統一 → 解析樹種 → 樹種 の順に探す。
    # 項目ごとに、ZIP によって違う列名を並べ、上から順にある列で求める。
    # 「#」の入った名前は、# を 1〜3 にした列の和（小班ごとの集計の第1〜第3樹種・林相。
    # 「合計材積#」＝合計材積1〜3、「第#_合計材」＝第1_合計材〜第3_合計材）、「a*b」は列の積
    _SPEC = {
        'メッシュ': (
            {'合計材積': ('合計材積', '材積合計', '合計材積#', '第#_合計材'),
             '立木本数': ('立木本数', '立木本数#', '第#_立木本', '立木密度*面積_ha'),
             '面積_ha': ('面積_ha', '面積ha', '小班面積', '第#_面積_h', '第#_面積ha')},
            {'平均樹高': ('平均樹高', '樹高'), '平均直径': ('平均直径', '胸高直径')}),
        '単木ポイント': (
            {'単木材積': ('単木材積', '材積')},
            {'樹高': ('樹高',), '胸高直径': ('胸高直径', '胸高直')}),
    }
    # 小班ごとの集計の平均（第1〜第3樹種・林相の平均を、立木本数で重み付けして求める）。
    # 項目ごとに（平均の列, 本数の列）を並べ、上から順にある列で求める
    _STAND_AVG = {
        '平均樹高': (('平均樹高#', '立木本数#'), ('第#_平均樹', '第#_立木本')),
        '平均直径': (('平均直径#', '立木本数#'), ('第#_平均DB', '第#_立木本'), ('第#_平均胸', '第#_立木本')),
    }
    # 小班ごとの集計の、第1〜第3樹種・林相ごとの（材積の列, 面積の列）
    _STAND_AREA = (('合計材積#', '面積_ha#'), ('第#_合計材', '第#_面積_h'), ('第#_合計材', '第#_面積ha'))
    # 単木ポイントで、同じ位置に樹種の違う点がこの割合以上あれば、立木1本ごとのデータではないと判断する
    _OVERLAP_RATIO = 0.1
    # 統計の求め方の版。変えたら、取得済みの記録に残した統計を求め直す
    # 4：統計を出すかどうか・集計の決まりを、レイヤー名でなくデータの形（メッシュ）で決める
    # 5：小班集計（第#_合計材 などの列）の統計、単木ポイントの同じ位置の重なりを数える
    _VERSION = 5

    @staticmethod
    def _numbered(name, cols):
        """「#」の入った列名を 1〜3 にした列のうち、ある列の (番号, 列名)。"""
        return [(i, name.replace('#', str(i))) for i in (1, 2, 3) if name.replace('#', str(i)) in cols]

    @classmethod
    def _forest_area_expr(cls, sums, cols):
        """対象の森林（材積の入っているところ）の面積の式。小班ごとの集計は第1〜第3樹種・林相ごとに見る。"""
        for vol_name, area_name in cls._STAND_AREA:
            vols = dict(cls._numbered(vol_name, cols))
            areas = dict(cls._numbered(area_name, cols))
            parts = [f'CASE WHEN IFNULL("{vols[i]}", 0) > 0 THEN IFNULL("{areas[i]}", 0) ELSE 0 END'
                     for i in (1, 2, 3) if i in vols and i in areas]
            if parts:
                return ' + '.join(parts)
        vol, area = sums.get('合計材積'), sums.get('面積_ha')
        if vol and area:
            return f'CASE WHEN ({vol}) > 0 THEN {area} ELSE 0 END'
        return None

    @classmethod
    def _stand_avg_exprs(cls, cols):
        """小班ごとの集計の平均（本数による加重平均）の式 [(項目, 本数×値の和の式, 本数の和の式)]。"""
        out = []
        for key, alts in cls._STAND_AVG.items():
            for val_name, n_name in alts:
                vals = dict(cls._numbered(val_name, cols))
                ns = dict(cls._numbered(n_name, cols))
                idx = [i for i in (1, 2, 3) if i in vals and i in ns]
                if idx:
                    out.append((key,
                                ' + '.join(f'IFNULL("{ns[i]}", 0) * IFNULL("{vals[i]}", 0)' for i in idx),
                                ' + '.join(f'IFNULL("{ns[i]}", 0)' for i in idx)))
                    break
        return out

    @classmethod
    def _source_expr(cls, alts, cols):
        """項目を求める SQL の式。どの列も無ければ None。"""
        for a in alts:
            if '#' in a:
                parts = [f'IFNULL("{c}", 0)' for _i, c in cls._numbered(a, cols)]
                if parts:
                    return ' + '.join(parts)
            elif '*' in a:
                x, y = a.split('*')
                if x in cols and y in cols:
                    return f'"{x}" * "{y}"'
            elif a in cols:
                return f'"{a}"'
        return None

    @classmethod
    def _aggregate(cls, con, lname, where='', spec=None, cell_ha=None):
        """件数・合計・平均・樹種ごとの件数を SQL で求める。where は絞り込みの条件（' WHERE …'）。
        spec：集計の決まり（_SPEC のキー。データの形がメッシュなら 'メッシュ'）。None ならレイヤー名。
        cell_ha：メッシュの1セルの面積（ha）。面積の列が無いメッシュでは、セルの数 × この面積を面積にする。"""
        spec = spec or lname
        cols = {r[1] for r in con.execute(f'PRAGMA table_info("{lname}")')}
        sum_spec, avg_spec = cls._SPEC.get(spec, ({}, {}))
        sums = [(k, e) for k, alts in sum_spec.items()
                if (e := cls._source_expr(alts, cols))]
        avgs = [(k, e) for k, alts in avg_spec.items()
                if (e := cls._source_expr(alts, cols))]
        if spec == 'メッシュ' and cell_ha and '面積_ha' not in dict(sums):
            sums.append(('面積_ha', repr(float(cell_ha))))
        wavgs = []  # 小班ごとの集計の加重平均 [(項目, 本数×値の和, 本数の和)]
        if spec == 'メッシュ':
            # haあたり・平均の分母は対象の森林（材積の入っているセル・樹種）にする。
            # 広葉樹などのセルは材積・本数・樹高が 0 で、土地の面積で割ると値が薄まる
            forest = cls._forest_area_expr(dict(sums), cols)
            if forest:
                sums.append(('森林面積', forest))
            vol = dict(sums).get('合計材積')
            if vol:
                avgs = [(k, f'CASE WHEN ({vol}) > 0 THEN {e} END') for k, e in avgs]
            # 小班ごとの集計は、第1〜第3樹種・林相の平均を本数で重み付けして平均する
            have = dict(avgs)
            wavgs = [w for w in cls._stand_avg_exprs(cols) if w[0] not in have]
        sel = (['COUNT(*)'] + [f'SUM({e})' for _, e in sums]
               + [f'AVG({e})' for _, e in avgs]
               + [f'SUM({e})' for _, ne, ce in wavgs for e in (ne, ce)])
        # SQL に入るのはプラグインで決めたレイヤー名・項目・条件と、データの列名だけ（利用者の入力は入らない）
        row = con.execute(f'SELECT {", ".join(sel)} FROM "{lname}"{where}').fetchone()  # nosec B608
        out = {'v': cls._VERSION, 'count': row[0], 'sum': {}, 'avg': {}, 'species': []}
        # 小班ごとの集計（メッシュの代わりに入っている ZIP がある）は、数える単位が小班
        if ('KEY1' in cols and '解析樹種1' in cols) or '第1_林相名' in cols:
            out['unit'] = '小班'
        for i, (k, _) in enumerate(sums):
            out['sum'][k] = row[1 + i]
        for i, (k, _) in enumerate(avgs):
            out['avg'][k] = row[1 + len(sums) + i]
        base = 1 + len(sums) + len(avgs)
        for i, (k, _ne, _ce) in enumerate(wavgs):
            num, den = row[base + 2 * i], row[base + 2 * i + 1]
            out['avg'][k] = num / den if den else None
        if wavgs:
            out['avg_weighted'] = True  # 平均は本数による加重平均
        sp = next((c for c in ('樹種_統一', '解析樹種', '樹種') if c in cols), None)
        if sp:
            out['species'] = [
                [name if name not in (None, '') else '不明', n]
                for name, n in con.execute(
                    f'SELECT "{sp}", COUNT(*) FROM "{lname}"{where} GROUP BY 1 ORDER BY 2 DESC')]  # nosec B608
        return out

    def __init__(self, key, gpkg, lname, spec=None, cell_ha=None, fp_src=None):
        super().__init__()
        self.key, self.gpkg, self.lname = key, gpkg, lname
        self.spec, self.cell_ha = spec, cell_ha
        # 計画図との重なりに使う範囲を作るレイヤー（メッシュはそれ自身、単木ポイントは同じ GPKG の面のデータ）
        self.fp_src = fp_src

    def run(self):
        import sqlite3
        try:
            from pathlib import Path
            uri = Path(self.gpkg).resolve().as_uri() + '?mode=ro'  # 読むだけ（書き込まない）
            con = sqlite3.connect(uri, uri=True)
            try:
                out = self._aggregate(con, self.lname, spec=self.spec, cell_ha=self.cell_ha)
                if self.spec == '単木ポイント':
                    out['overlap'] = self._point_overlap(con, self.lname)
                tables = {r[0] for r in con.execute("SELECT name FROM sqlite_master WHERE type='table'")}
                fp_src = self.fp_src if self.fp_src in tables else None
            finally:
                con.close()
            if fp_src:
                out['footprint'] = self._grid_footprint(self.gpkg, fp_src)
                out['footprint_src'] = fp_src
            self.finished_ok.emit(self.key, self.lname, out)
        except Exception as e:  # noqa: BLE001 - 集計できなくても表示は続けられるので理由だけ伝える
            self.failed.emit(self.key, self.lname, str(e))

    @staticmethod
    def _point_overlap(con, lname):
        """単木ポイントのうち、同じ位置に樹種の違う点が重なっているところの数 {'places', 'points'}。
        位置は空間索引（R木）の座標で見る（形状は読まない）。求められなければ None。"""
        cols = {r[1] for r in con.execute(f'PRAGMA table_info("{lname}")')}
        sp = next((c for c in ('樹種_統一', '解析樹種', '樹種') if c in cols), None)
        row = con.execute('SELECT column_name FROM gpkg_geometry_columns WHERE table_name = ?',
                          (lname,)).fetchone()
        if sp is None or row is None:
            return None
        # SQL に入るのはデータの表・列の名前だけ（利用者の入力は入らない）
        r = con.execute(
            f'SELECT COUNT(*), IFNULL(SUM(n), 0) FROM ('  # nosec B608
            f'SELECT COUNT(*) AS n FROM "rtree_{lname}_{row[0]}" AS r JOIN "{lname}" AS t ON t.rowid = r.id '
            f'GROUP BY r.minx, r.miny HAVING COUNT(DISTINCT t."{sp}") > 1)').fetchone()
        return {'places': r[0], 'points': r[1]}

    @staticmethod
    def _grid_footprint(gpkg, lname, cell=20.0):
        """面のレイヤー（メッシュ・樹種ポリゴン）のある範囲の形（WKT、座標系はレイヤーのもの）。
        地物を1つずつ形としてまとめると重いので、20m の画像に焼き付けてから輪郭を取る。"""
        from osgeo import gdal, ogr
        src = gdal.OpenEx(gpkg, gdal.OF_VECTOR)
        lyr = src.GetLayerByName(lname)
        xmin, xmax, ymin, ymax = lyr.GetExtent()
        w = max(1, int(round((xmax - xmin) / cell)))
        h = max(1, int(round((ymax - ymin) / cell)))
        mem = gdal.GetDriverByName('MEM').Create('', w, h, 1, gdal.GDT_Byte)
        mem.SetGeoTransform((xmin, cell, 0, ymax, 0, -cell))
        srs = lyr.GetSpatialRef()
        if srs is not None:
            mem.SetProjection(srs.ExportToWkt())
        gdal.Rasterize(mem, src, layers=[lname], burnValues=[1])
        band = mem.GetRasterBand(1)
        # メモリ上のベクタは、GDAL 3.11 より前は Memory、以後は MEM という名前
        drv = ogr.GetDriverByName('Memory') or ogr.GetDriverByName('MEM')
        vds = drv.CreateDataSource('fp')
        out = vds.CreateLayer('fp')
        out.CreateField(ogr.FieldDefn('v', ogr.OFTInteger))
        gdal.Polygonize(band, band, out, 0)
        multi = ogr.Geometry(ogr.wkbMultiPolygon)
        for f in out:
            g = f.GetGeometryRef()
            if g is not None:
                multi.AddGeometry(g)
        fp = multi.UnionCascaded() if multi.GetGeometryCount() else None
        wkt = fp.Simplify(cell / 2).ExportToWkt() if fp is not None else ''
        vds = mem = src = None
        return wkt


class _PlanStatsWorker(QThread):
    """計画図で選んだ小班の範囲にあるメッシュ（単木ポイント）の統計を求める。
    小班をセルの大きさの画像に焼き付け、セル（点）の中心がその画素に入るかで選んでから SQL で集計する。
    形状どうしの判定をしないので、数万件の小班・数十万件のセルでも画面を止めずに求められる。"""
    finished_ok = pyqtSignal(int, dict)  # (世代, 統計)
    failed = pyqtSignal(int, str)
    progress = pyqtSignal(int, int, str)  # (世代, 進み具合 0〜100, いまの段階)

    # 焼き付ける画像の画素数の上限。超えるときは画素を粗くする（境界の振り分けがおおよそになる）
    _MAX_PIXELS = 25_000_000

    def __init__(self, gen, gpkg, lname, wkbs, extent, fp_wkb=None, spec=None, cell_ha=None,
                 inner_points=False):
        super().__init__()
        self.gen, self.gpkg, self.lname = gen, gpkg, lname
        # 集計の決まり（_StatsWorker._SPEC のキー）。None なら統計を求めず、選んだ地物を返す（ポリゴン）
        self.spec, self.cell_ha = spec, cell_ha
        # True：外接範囲の中心でなく、面の内側に必ず来る点で振り分ける（小班集計。曲がった形・細長い形・
        # 分かれた面では、外接範囲の中心が面の外に出て、隣の小班に入ってしまうため）
        self.inner_points = inner_points
        self.wkbs = wkbs        # 小班の形（データの座標系の WKB）
        self.extent = extent    # 小班の外接範囲 (xmin, ymin, xmax, ymax)
        self.fp_wkb = fp_wkb    # データのある範囲の形（無ければ None。面積を範囲の中に限るのに使う）
        self.cancelled = False  # 新しい選択で要らなくなったら立てる（区切りごとに見て止める）

    def run(self):
        import math
        import sqlite3
        try:
            from pathlib import Path
            from osgeo import gdal, ogr
            uri = Path(self.gpkg).resolve().as_uri() + '?mode=ro'  # 読むだけ（書き込まない）
            con = sqlite3.connect(uri, uri=True)
            try:
                geom_col = con.execute(
                    'SELECT column_name FROM gpkg_geometry_columns WHERE table_name = ?',
                    (self.lname,)).fetchone()[0]
                xmin, ymin, xmax, ymax = self.extent
                # 進み具合の目安：範囲の読み込み 0〜20、小班の焼き付け 20〜60、振り分け 60〜85、集計 85〜100
                self.progress.emit(self.gen, 0, 'データの範囲を読み込み中')
                # 地物の範囲は空間索引（R木）から読む。形状そのものは読まない
                # SQL に入るのはデータの表・列の名前だけ（利用者の入力は入らない）
                rows = con.execute(
                    f'SELECT id, minx, maxx, miny, maxy FROM "rtree_{self.lname}_{geom_col}" '  # nosec B608
                    'WHERE maxx >= ? AND minx <= ? AND maxy >= ? AND miny <= ?',
                    (xmin, xmax, ymin, ymax)).fetchall()
                if self.cancelled:
                    return
                # メッシュ（10m・20m の正方形）は、画素をセルに合わせる（画素の中心＝セルの中心）。
                # それ以外（点・小班ごとの集計）は、範囲から決めた細かさの画素で中心の位置を見る
                widths = sorted(round(r[2] - r[1], 1) for r in rows[:200])
                cell = widths[len(widths) // 2] if widths else 0
                grid = cell in (10.0, 20.0)
                area = max(xmax - xmin, 1.0) * max(ymax - ymin, 1.0)
                res = max(cell if grid else 1.0, math.sqrt(area / self._MAX_PIXELS))
                approx = not grid or res > cell
                if grid and not approx and rows:
                    # セルの1つの角を基準に、範囲を覆うように格子の原点を決める
                    x0, y0 = rows[0][1], rows[0][4]
                    gx = x0 - math.ceil((x0 - xmin) / res) * res
                    gy = y0 + math.ceil((ymax - y0) / res) * res
                else:
                    gx, gy = xmin, ymax
                w = max(1, int(math.ceil((xmax - gx) / res)))
                h = max(1, int(math.ceil((gy - ymin) / res)))
                self.progress.emit(self.gen, 20, '小班を焼き付け中')

                mem = gdal.GetDriverByName('MEM').Create('', w, h, 1, gdal.GDT_Byte)
                mem.SetGeoTransform((gx, res, 0, gy, 0, -res))
                # メモリ上のベクタは、GDAL 3.11 より前は Memory、以後は MEM という名前
                drv = ogr.GetDriverByName('Memory') or ogr.GetDriverByName('MEM')
                vds = drv.CreateDataSource('plan')
                vl = vds.CreateLayer('plan', geom_type=ogr.wkbMultiPolygon)
                defn = vl.GetLayerDefn()
                for wkb in self.wkbs:
                    f = ogr.Feature(defn)
                    f.SetGeometry(ogr.CreateGeometryFromWkb(wkb))
                    vl.CreateFeature(f)
                if self.cancelled:
                    return
                last = [-1]

                def on_rasterize(complete, _message, _data):
                    pct = 20 + int(complete * 40)
                    if pct != last[0]:
                        last[0] = pct
                        self.progress.emit(self.gen, pct, '小班を焼き付け中')
                    return 0 if self.cancelled else 1  # 0 を返すと GDAL が止める

                # 既定（ALL_TOUCHED なし）では、中心が小班の中にある画素だけが焼き付けられる。
                # 小班は 2、データのある範囲は 1 を足して焼き付ける（両方＝3、小班だけ＝2、範囲だけ＝1）
                gdal.RasterizeLayer(mem, [1], vl, burn_values=[2], callback=on_rasterize)
                if self.cancelled:
                    return
                if self.fp_wkb:
                    fl = vds.CreateLayer('fp', geom_type=ogr.wkbMultiPolygon)
                    f = ogr.Feature(fl.GetLayerDefn())
                    f.SetGeometry(ogr.CreateGeometryFromWkb(self.fp_wkb))
                    fl.CreateFeature(f)
                    gdal.RasterizeLayer(mem, [1], fl, burn_values=[1], options=['MERGE_ALG=ADD'])
                mask = mem.GetRasterBand(1).ReadRaster()
                vds = mem = None
                # 選んだ範囲のうちデータにかかる部分の面積（重なった小班も場所として1回だけ数える）
                inside = mask.count(3) if self.fp_wkb else mask.count(2)
                area_ha = inside * res * res / 10000

                con.execute('CREATE TEMP TABLE _fcds_sel (fid INTEGER PRIMARY KEY)')
                inner = self._inner_points(ogr) if self.inner_points else {}
                if self.cancelled:
                    return
                keep = []
                n = len(rows)
                step = max(1, n // 25)
                for i, (fid, x1, x2, y1, y2) in enumerate(rows):
                    if i % step == 0:
                        if self.cancelled:
                            return
                        self.progress.emit(self.gen, 60 + int(25 * i / n), '小班の中にあるものを振り分け中')
                    px, py = inner.get(fid, ((x1 + x2) / 2, (y1 + y2) / 2))
                    col = int((px - gx) // res)
                    row = int((gy - py) // res)
                    if 0 <= col < w and 0 <= row < h and mask[row * w + col] >= 2:
                        keep.append((fid,))
                self.progress.emit(self.gen, 85, '集計中')
                if self.spec is None:
                    # 統計を求めないデータ（ポリゴン）は、選んだ地物を表に出す
                    out = {'fids': [k[0] for k in keep]}
                else:
                    con.executemany('INSERT INTO _fcds_sel VALUES (?)', keep)
                    if self.cancelled:
                        return
                    # GPKG の主キー（整数）は SQLite の rowid と同じなので、列名を調べて埋め込まず rowid で絞る
                    out = _StatsWorker._aggregate(
                        con, self.lname, ' WHERE rowid IN (SELECT fid FROM temp._fcds_sel)',
                        spec=self.spec, cell_ha=self.cell_ha)
                out['approx'] = approx
                out['res'] = res
                out['area_ha'] = area_ha
            finally:
                con.close()
            if not self.cancelled:
                self.finished_ok.emit(self.gen, out)
        except Exception as e:  # noqa: BLE001 - 集計できなくても表示は続けられるので理由だけ伝える
            if not self.cancelled:
                self.failed.emit(self.gen, str(e))

    def _inner_points(self, ogr):
        """小班の外接範囲にかかる地物の、面の内側に必ず来る点 {fid: (x, y)}。"""
        xmin, ymin, xmax, ymax = self.extent
        ds = ogr.Open(self.gpkg)
        out = {}
        try:
            lyr = ds.GetLayerByName(self.lname)
            lyr.SetSpatialFilterRect(xmin, ymin, xmax, ymax)
            lyr.SetIgnoredFields([lyr.GetLayerDefn().GetFieldDefn(i).GetName()
                                  for i in range(lyr.GetLayerDefn().GetFieldCount())])
            for f in lyr:
                if self.cancelled:
                    break
                g = f.GetGeometryRef()
                if g is None or g.IsEmpty():
                    continue
                p = g.PointOnSurface()
                if p is not None and not p.IsEmpty():
                    out[f.GetFID()] = (p.GetX(), p.GetY())
        finally:
            ds = None
        return out


class _RangeCombo(QComboBox):
    """「集計範囲」の欄。開くたびに選択肢を作り直す（レイヤーパネルの並び・追加・削除をそのまま映す）。"""

    def __init__(self, before_popup, parent=None):
        super().__init__(parent)
        self._before_popup = before_popup

    def showPopup(self):  # noqa: N802 - Qt の関数名
        self._before_popup()
        super().showPopup()


class _SpeciesPlanWorker(QThread):
    """計画図で選んだ小班の範囲の、林相（樹種ポリゴン）ごとの面積と、単木ポイントの本数・材積を求める。
    wkbs が None なら、データ全体（樹種ポリゴンの範囲すべて）で求め、計画図との重なりに使う範囲の形も添える。
    小班と樹種ポリゴンを同じ画像に焼き付け、画素を数えて面積を出す。単木ポイントは空間索引の位置で、
    その画素が小班の中か、林相が点の樹種と合うかを見る。形状どうしの判定をしないので軽い。"""
    finished_ok = pyqtSignal(int, dict)  # (世代, 統計)
    failed = pyqtSignal(int, str)
    progress = pyqtSignal(int, int, str)  # (世代, 進み具合 0〜100, いまの段階)

    _MAX_PIXELS = 25_000_000  # 焼き付ける画像の画素数の上限（_PlanStatsWorker と同じ）
    _CHUNK = 200_000          # 単木ポイントを一度に読む件数

    def __init__(self, gen, gpkg, poly_lname, point_lname, wkbs, extent, match_species=None):
        super().__init__()
        self.gen, self.gpkg = gen, gpkg
        self.poly_lname = poly_lname    # 樹種ポリゴンのレイヤー名
        self.point_lname = point_lname  # 単木ポイントのレイヤー名（無ければ None）
        self.wkbs = wkbs                # 小班の形（データの座標系の WKB）。None ならデータ全体
        self.extent = extent            # 小班の外接範囲 (xmin, ymin, xmax, ymax)。None なら樹種ポリゴンの範囲
        # 点の樹種と林相が合うものだけを数えるか。None なら単木ポイントの重なりを数えて決める
        # （立木1本ごとのデータでないと判断したときだけ合わせる）
        self.match_species = match_species
        self.cancelled = False

    def run(self):
        import math
        import sqlite3
        try:
            import numpy as np
            from pathlib import Path
            from osgeo import gdal, ogr
            gdal.UseExceptions()
            whole = self.wkbs is None
            src = ogr.Open(self.gpkg)
            pl = src.GetLayerByName(self.poly_lname)
            if self.extent is None:
                exmin, exmax, eymin, eymax = pl.GetExtent()
                self.extent = (exmin, eymin, exmax, eymax)
            xmin, ymin, xmax, ymax = self.extent
            area = max(xmax - xmin, 1.0) * max(ymax - ymin, 1.0)
            res = max(1.0, math.sqrt(area / self._MAX_PIXELS))
            w = max(1, int(math.ceil((xmax - xmin) / res)))
            h = max(1, int(math.ceil((ymax - ymin) / res)))
            gt = (xmin, res, 0, ymax, 0, -res)
            mem = gdal.GetDriverByName('MEM')
            inside = None  # 小班の中の画素（データ全体なら None＝すべて）
            if not whole:
                self.progress.emit(self.gen, 0, '小班を焼き付け中')
                plan = mem.Create('', w, h, 1, gdal.GDT_Byte)
                plan.SetGeoTransform(gt)
                # メモリ上のベクタは、GDAL 3.11 より前は Memory、以後は MEM という名前
                drv = ogr.GetDriverByName('Memory') or ogr.GetDriverByName('MEM')
                vds = drv.CreateDataSource('plan')
                vl = vds.CreateLayer('plan', geom_type=ogr.wkbMultiPolygon)
                for wkb in self.wkbs:
                    f = ogr.Feature(vl.GetLayerDefn())
                    f.SetGeometry(ogr.CreateGeometryFromWkb(wkb))
                    vl.CreateFeature(f)
                # 既定（ALL_TOUCHED なし）では、中心が小班の中にある画素だけが焼き付けられる
                gdal.RasterizeLayer(plan, [1], vl, burn_values=[1])
                inside = np.frombuffer(plan.GetRasterBand(1).ReadRaster(), dtype=np.uint8).astype(bool)
                vds = plan = None
                if self.cancelled:
                    return

            # 樹種ポリゴンを、林相（樹種_統一）ごとの番号で焼き付ける（0＝林相の無いところ）
            self.progress.emit(self.gen, 20, '林相を焼き付け中')
            names = sorted({f.GetField('樹種_統一') or '不明' for f in pl})
            pl.ResetReading()
            pl.SetSpatialFilterRect(xmin, ymin, xmax, ymax)
            sp = mem.Create('', w, h, 1, gdal.GDT_Byte)
            sp.SetGeoTransform(gt)
            for code, name in enumerate(names[:254], start=1):
                if self.cancelled:
                    return
                # SQL に入るのは決まった列名と、データの値（引用符を重ねて埋め込む）だけ
                val = name.replace("'", "''")
                pl.SetAttributeFilter("\"樹種_統一\" IS NULL OR \"樹種_統一\" = ''" if name == '不明'
                                      else f"\"樹種_統一\" = '{val}'")
                gdal.RasterizeLayer(sp, [1], pl, burn_values=[code])
            pl.SetAttributeFilter(None)
            species = np.frombuffer(sp.GetRasterBand(1).ReadRaster(), dtype=np.uint8)
            sp = src = None
            px_ha = res * res / 10000
            counts = np.bincount(species if whole else species[inside], minlength=len(names) + 1)
            rinso = sorted(((names[c - 1], float(n) * px_ha) for c, n in enumerate(counts) if c and n),
                           key=lambda x: -x[1])
            covered = float(counts[1:].sum()) * px_ha
            out = {'res': res, 'area_ha': covered if whole else float(inside.sum()) * px_ha,
                   'covered_ha': covered, 'rinso': rinso}
            if self.cancelled:
                return
            if whole:
                # 計画図との重なり（市町・林班・小班数）に使う、データのある範囲の形
                self.progress.emit(self.gen, 30, 'データのある範囲を調べ中')
                out['footprint'] = _StatsWorker._grid_footprint(self.gpkg, self.poly_lname)
                out['footprint_src'] = self.poly_lname
                if self.cancelled:
                    return

            if self.point_lname:
                self.progress.emit(self.gen, 40, '単木ポイントを読み込み中')
                uri = Path(self.gpkg).resolve().as_uri() + '?mode=ro'  # 読むだけ（書き込まない）
                con = sqlite3.connect(uri, uri=True)
                try:
                    out['points'] = self._points(con, np, inside, species, names, xmin, ymax, res, w, h)
                finally:
                    con.close()
            if not self.cancelled:
                self.finished_ok.emit(self.gen, out)
        except Exception as e:  # noqa: BLE001 - 集計できなくても表示は続けられるので理由だけ伝える
            if not self.cancelled:
                self.failed.emit(self.gen, str(e))

    def _points(self, con, np, inside, species, names, x0, y1, res, w, h):
        """選んだ範囲の単木ポイントの、樹種ごとの本数・材積・樹高と胸高直径の和。"""
        lname = self.point_lname
        cols = {r[1] for r in con.execute(f'PRAGMA table_info("{lname}")')}
        sp_col = next((c for c in ('樹種_統一', '解析樹種', '樹種') if c in cols), None)
        geom = con.execute('SELECT column_name FROM gpkg_geometry_columns WHERE table_name = ?',
                           (lname,)).fetchone()
        if sp_col is None or geom is None:
            return None
        match = self.match_species
        if match is None:
            self.progress.emit(self.gen, 40, '単木ポイントの重なりを数え中')
            ov = _StatsWorker._point_overlap(con, lname)
            n_all = con.execute(f'SELECT COUNT(*) FROM "{lname}"').fetchone()[0]  # nosec B608
            match = bool(ov and n_all and ov['points'] >= n_all * _StatsWorker._OVERLAP_RATIO)
        sums, avgs = _StatsWorker._SPEC['単木ポイント']
        vol = _StatsWorker._source_expr(sums['単木材積'], cols) or '0'
        hgt = _StatsWorker._source_expr(avgs['樹高'], cols) or 'NULL'
        dbh = _StatsWorker._source_expr(avgs['胸高直径'], cols) or 'NULL'
        code = {n: i for i, n in enumerate(names, start=1)}
        xmax, ymin = x0 + w * res, y1 - h * res
        bbox = 'WHERE r.maxx >= ? AND r.minx <= ? AND r.maxy >= ? AND r.miny <= ?'
        rtree = f'"rtree_{lname}_{geom[0]}"'
        # 進み具合（50〜99%）を、読んだ点の数で出すために、範囲の中の点の数を先に数える
        total = con.execute(f'SELECT COUNT(*) FROM {rtree} AS r {bbox}',  # nosec B608
                            (x0, xmax, ymin, y1)).fetchone()[0] or 1
        self.progress.emit(self.gen, 50, '単木ポイントを振り分け中')
        # SQL に入るのはデータの表・列の名前と、プラグインで決めた式だけ（利用者の入力は入らない）
        cur = con.execute(
            f'SELECT r.minx, r.miny, t."{sp_col}", {vol}, {hgt}, {dbh} '  # nosec B608
            f'FROM {rtree} AS r JOIN "{lname}" AS t ON t.rowid = r.id {bbox}',
            (x0, xmax, ymin, y1))
        by = {}  # 樹種 → [本数, 材積, 樹高の和, 樹高の数, 直径の和, 直径の数]
        dropped = 0
        done = 0
        while True:
            if self.cancelled:
                return None
            rows = cur.fetchmany(self._CHUNK)
            if not rows:
                break
            done += len(rows)
            self.progress.emit(self.gen, 50 + min(49, done * 49 // total), '単木ポイントを振り分け中')
            for x, y, s, v, ht, d in rows:
                c = int((x - x0) // res)
                r = int((y1 - y) // res)
                if not (0 <= c < w and 0 <= r < h):
                    continue
                i = r * w + c
                if inside is not None and not inside[i]:
                    continue
                if match and species[i] != code.get(s, -1):
                    dropped += 1  # 林相と樹種が合わない点（同じ木を別の樹種で計算した点）
                    continue
                b = by.setdefault(s or '不明', [0, 0.0, 0.0, 0, 0.0, 0])
                b[0] += 1
                b[1] += v or 0
                if ht is not None:
                    b[2] += ht
                    b[3] += 1
                if d is not None:
                    b[4] += d
                    b[5] += 1
        return {'match': match, 'dropped': dropped, 'by': by}


class _ShapeProbeWorker(QThread):
    """一覧の番号ごとに、ZIP の中のフォルダのデータの形（メッシュかポリゴンか）と樹種の列の形式を調べる。
    ZIP 全体は取得せず、HTTP の範囲指定で ZIP の目次と各 Shapefile の先頭だけを読む（1件 数秒）。
    取得する前から「種類」の欄を、そのデータに合わせて出せるように。"""
    found = pyqtSignal(str, str, dict)  # (番号のキー, ZIP のリソースID, {フォルダ: 形})
    _PARALLEL = 6  # 同時に調べる数（1件は数秒で、ほとんどが通信の待ち時間）

    # ZIP の中を見る処理は、取得のときの変換と同じものを使う
    _find_shp = staticmethod(_ConvertWorker._find_shp)
    _shp_encoding = staticmethod(_ConvertWorker._shp_encoding)
    _open_shp = _ConvertWorker._open_shp
    _classify_folders = _ConvertWorker._classify_folders

    def __init__(self, items):
        super().__init__()
        self.items = items  # [(番号のキー, ZIP のリソースID, ZIP の URL)]
        self.cancelled = False

    def _probe(self, url):
        from osgeo import gdal
        gdal.UseExceptions()
        # ZIP 内の日本語ファイル名は Shift_JIS（取得のときの変換と同じ。この処理のスレッドだけに効かせる）
        gdal.SetThreadLocalConfigOption('CPL_ZIP_ENCODING', 'CP932')
        if self.cancelled:
            return None
        vz = '/vsizip//vsicurl/' + url
        raw = [f for f in gdal.ReadDirRecursive(vz) or [] if f.lower().endswith('.shp')]
        # 同じ ZIP を前に文字コードの指定なしで読んでいると、GDAL が覚えている名前が文字化けしたまま
        # （CP437 として読んだ Shift_JIS）になる。照合は直した名前で行い、開くときは元の名前を使う
        real = {}
        for f in raw:
            try:
                fixed = f.encode('cp437').decode('cp932')
            except (UnicodeEncodeError, UnicodeDecodeError):
                fixed = f
            real[fixed] = f
        return self._classify_folders(gdal, vz, list(real), real)

    def run(self):
        from concurrent.futures import ThreadPoolExecutor, as_completed
        with ThreadPoolExecutor(max_workers=self._PARALLEL) as pool:
            futures = {pool.submit(self._probe, url): (key, vid) for key, vid, url in self.items}
            for fut in as_completed(futures):
                if self.cancelled:
                    for f in futures:
                        f.cancel()
                    return
                key, vid = futures[fut]
                try:
                    shapes = fut.result()
                except Exception as e:  # noqa: BLE001 - 調べられなければ、これまでどおり取得のときに調べる
                    print(f'[fcloud] 種類の下調べができません（{key}）: {e}')
                    shapes = None
                if shapes and not self.cancelled:
                    self.found.emit(key, vid, shapes)


class OpendataMixin:

    # ------------------------------------------------------------------
    # タブ構築
    # ------------------------------------------------------------------

    def _build_tab_opendata(self):
        self._od_catalog = []          # [{dataset, keiku, city, yr, no, vec, rinso:[...], key}]
        self._od_catalog_pending = 0
        self._od_catalog_parts = []
        self._od_current_job = None
        self._od_downloader = None
        self._od_download_label = ''
        self._od_pending_failure = None
        self._od_worker = None
        self._od_shutting_down = False
        self._od_shown = None          # 表示中 (key, type)。常に1つ
        self._od_keiku_applied_layer = None  # 計画区の初期値を合わせた計画図レイヤー
        self._od_attr = None           # 属性テーブルの (cache, model, filter)
        self._od_layer = None          # 表示中のベクタレイヤー
        self._od_left_saved = None     # 左パネル「クラウド情報」の退避

        w = QWidget()
        v = QVBoxLayout(w)
        v.setSpacing(4)

        row = QHBoxLayout()
        row.addWidget(QLabel('計画区:'))
        self.combo_od_keiku = QComboBox()
        self.combo_od_keiku.setToolTip('計画図レイヤーの計画区を初期値にする')
        row.addWidget(self.combo_od_keiku)
        row.addWidget(QLabel('種類:'))
        self.combo_od_type = QComboBox()  # 選択肢は番号（解析範囲）ごとに作る（_od_fill_types）
        self.combo_od_type.setToolTip(
            'メッシュは格子（10m・20m 四方）のデータ、ポリゴンはそれ以外の形のデータ。\n'
            'メッシュの無い解析範囲では、ポリゴンを樹種ポリゴン・小班集計（県が小班ごとに集計したもの）に分けて出す。\n'
            '林相識別図は 0.5m の画像で、1件あたり数百MB〜2GB程度あります')
        row.addWidget(self.combo_od_type)
        row.addWidget(QLabel('集計範囲:'))
        self.combo_od_range = _RangeCombo(self._od_fill_range)
        self.combo_od_range.setToolTip(self._OD_RANGE_TIP)
        self.combo_od_range.setEnabled(False)  # データを表示するまでは使えない
        self.combo_od_range.addItem('計画図レイヤー', '')
        row.addWidget(self.combo_od_range)
        row.addWidget(QLabel('番号:'))
        self.combo_od_no = QComboBox()
        self.combo_od_no.setToolTip('計測年度－番号（解析範囲にかかる市町）')
        row.addWidget(self.combo_od_no, 1)
        self.btn_od_catalog = QPushButton('一覧を更新')
        self.btn_od_catalog.setToolTip('G空間情報センターからデータの一覧を取得し直す（データ本体は取得しない）')
        self.btn_od_fetch_show = QPushButton('取得し表示')
        self.btn_od_fetch_show.setToolTip('選んだデータを取得（取得済みならそのまま）して表示する。表示するのは常に1つ')
        row.addWidget(self.btn_od_catalog)
        row.addWidget(self.btn_od_fetch_show)
        v.addLayout(row)

        # 中身は QGIS の属性テーブルのモデルだが、表は森林簿タブと同じふつうの表にする。
        # QGIS の属性テーブル部品は、クリック・十字キーで行を選ばず、Ctrl+A でレイヤーの選択を変える
        # （選択が変わると表を作り直すので、全選択の途中で部品が消えて落ちる）
        from qgis.PyQt.QtWidgets import QAbstractItemView, QTableView
        self.tbl_od = QTableView()
        self.tbl_od.setSelectionBehavior(QAbstractItemView.SelectionBehavior.SelectRows)
        self.tbl_od.setSelectionMode(QAbstractItemView.SelectionMode.ExtendedSelection)
        self.tbl_od.setEditTriggers(QAbstractItemView.EditTrigger.NoEditTriggers)
        self.tbl_od.setAlternatingRowColors(True)
        self._od_table_fid = None      # 表で選んだ地物（QGIS の選択状態とは別に持つ）
        # ほかのタブの表と同じ操作（Ctrl+C・右クリックの「選択列をコピー」・Shift+ホイールの横送り）
        self._enable_table_shortcuts(self.tbl_od)
        self._register_table_export(
            self.tbl_od, self._od_export_base_name, self._od_export_source, self._od_export_gpkg)
        self.tbl_od.setToolTip('地図で選んだ、表示中のレイヤーの地物（ポリゴンは、何も選んでいなければ全件）')
        # 表の場所は、ベクタのデータなら属性の表、林相識別図（画像）ならその画像の情報を出す
        self.txt_od_rinso = QTextBrowser()
        self.txt_od_rinso.setOpenLinks(False)
        self.stack_od = QStackedWidget()
        self.stack_od.addWidget(self.tbl_od)        # 0：属性の表
        self.stack_od.addWidget(self.txt_od_rinso)  # 1：林相識別図の情報
        v.addWidget(self.stack_od, 1)

        bottom = QHBoxLayout()
        # 長い状態表示は省略し、パネルを横に広げない（全文はツールチップ）
        from .dock_widget import _ElidedLabel
        self.lbl_od_status = _ElidedLabel('「一覧を更新」を押してください')
        self.lbl_od_status.setStyleSheet('font-size: 10px;')  # 通常の文字色（ダークテーマでも読める）
        bottom.addWidget(self.lbl_od_status, 1)
        # 選んだ小班の範囲の統計を求めている間だけ出す（終わったら隠す）
        from qgis.PyQt.QtWidgets import QProgressBar
        self.bar_od_progress = QProgressBar()
        self.bar_od_progress.setRange(0, 100)
        self.bar_od_progress.setMaximumWidth(220)
        self.bar_od_progress.setMaximumHeight(14)
        self.bar_od_progress.setTextVisible(True)
        self.bar_od_progress.setVisible(False)
        bottom.addWidget(self.bar_od_progress)
        # すぐ終わる集計で一瞬だけ出てちらつかないよう、少し待っても終わらないときに出す
        self._od_progress_timer = QTimer(w)
        self._od_progress_timer.setSingleShot(True)
        self._od_progress_timer.setInterval(300)
        self._od_progress_timer.timeout.connect(lambda: self.bar_od_progress.setVisible(True))
        # 拡大したときにメッシュ・樹種ポリゴンの外周線が小班の線と紛らわしいので、消せるようにする。
        # どの縮尺から紛らわしいかは使い方によるので、利用者が決めて QGIS の設定に覚えさせる
        st = QSettings()
        self.chk_od_outline = QCheckBox('縮尺')
        self.chk_od_outline.setChecked(st.value('fcloud_shizuoka/od_outline_hide', False, type=bool))
        self.spin_od_outline = QSpinBox()
        self.spin_od_outline.setRange(100, 1000000)
        self.spin_od_outline.setSingleStep(500)
        self.spin_od_outline.setPrefix('1:')
        self.spin_od_outline.setGroupSeparatorShown(True)
        self.spin_od_outline.setValue(st.value('fcloud_shizuoka/od_outline_scale', 12000, type=int))
        tip = 'この縮尺より拡大したとき（分母がこの値以下）、メッシュ・樹種ポリゴンの外周線を消す'
        for wdg in (self.chk_od_outline, self.spin_od_outline):
            wdg.setToolTip(tip)
            bottom.addWidget(wdg)
        bottom.addWidget(QLabel('より拡大したら外周線を消す'))
        src = QLabel('オープンデータ（G空間情報センター）')
        src.setStyleSheet('color: gray; font-size: 10px;')
        bottom.addWidget(src, 0, Qt.AlignmentFlag.AlignRight)
        # 表示中のメッシュから地位指数マップを書き出す（Morizon Next などの「地位指数マップ」に使う）
        self.btn_od_si = QPushButton('地位指数マップ')
        self.btn_od_si.setToolTip('表示中のメッシュ（スギ・ヒノキ）の樹高と、小班の林齢から、地位指数を求めて GeoTIFF に書き出す')
        self.btn_od_si.setEnabled(False)
        self.btn_od_si.clicked.connect(self._od_export_site_index)
        bottom.addWidget(self.btn_od_si)
        self._od_si_worker = None
        v.addLayout(bottom)

        self.btn_od_catalog.clicked.connect(self._od_fetch_catalog)
        self.btn_od_fetch_show.clicked.connect(self._od_fetch_and_show)
        self.combo_od_keiku.activated.connect(lambda _: self._od_fill_no(focus_left=True))
        self.combo_od_keiku.currentIndexChanged.connect(lambda _: self._od_fill_no())
        self.combo_od_no.activated.connect(lambda _: self._od_render_left(focus_left=True))
        self.combo_od_no.currentIndexChanged.connect(lambda _: (self._od_fill_types(), self._od_render_left()))
        self.combo_od_type.activated.connect(self._od_on_type_chosen)
        self.combo_od_range.currentIndexChanged.connect(lambda _: self._od_on_range_changed())
        self.chk_od_outline.toggled.connect(lambda _: self._od_on_outline_setting())
        self.spin_od_outline.editingFinished.connect(self._od_on_outline_setting)
        self._od_fill_keiku()
        return w

    # ------------------------------------------------------------------
    # 保存場所
    # ------------------------------------------------------------------

    def _od_shared_dir(self):
        """{プロジェクトのフォルダ}/fcapital_data_shizuoka/shared/。未保存なら None。"""
        home = QgsProject.instance().absolutePath()
        if not home:
            return None
        return os.path.join(home, _FCDS_SHARED_SUBDIR)

    def _od_index_path(self):
        d = self._od_shared_dir()
        return os.path.join(d, 'index.json') if d else None

    def _od_load_index(self):
        """取得済みの記録。古い変換方式（文字化け）のものは除く。
        選択のたびに呼ばれるので、ファイルの更新時刻が変わったときだけ読み直す。"""
        p = self._od_index_path()
        if not p or not os.path.exists(p):
            return {}
        try:
            mtime = os.path.getmtime(p)
        except OSError:
            return {}
        cached = getattr(self, '_od_index_cache', None)
        if cached and cached[0] == p and cached[1] == mtime:
            return dict(cached[2])
        try:
            with open(p, encoding='utf-8') as f:
                idx = json.load(f)
        except (OSError, ValueError):
            return {}
        idx = {k: v for k, v in idx.items() if v.get('conv') == _CONV_VERSION}
        self._od_index_cache = (p, mtime, idx)
        return dict(idx)

    def _od_save_index(self, idx):
        p = self._od_index_path()
        if not p:
            return
        os.makedirs(os.path.dirname(p), exist_ok=True)
        with open(p, 'w', encoding='utf-8') as f:
            json.dump(idx, f, ensure_ascii=False, indent=1)
        self._od_index_cache = None

    def _od_catalog_cache_path(self):
        d = self._od_shared_dir()
        return os.path.join(d, 'catalog.json') if d else None

    # ------------------------------------------------------------------
    # タブの出入り（左パネルの「クラウド情報」→「資源情報」）
    # ------------------------------------------------------------------

    def _od_on_tab_shown(self):
        if not self._od_catalog:
            p = self._od_catalog_cache_path()
            if p and os.path.exists(p):
                try:
                    with open(p, encoding='utf-8') as f:
                        self._od_catalog = json.load(f)
                except (OSError, ValueError):
                    self._od_catalog = []
                if self._od_catalog:
                    self._od_fill_keiku()
                    self._od_set_status(f'保存済みの一覧を読み込みました（{len(self._od_catalog)} 件）')
                    self._od_start_probe()
        self._od_apply_layer_keiku()
        if self._od_left_saved is None:
            self._od_left_saved = (list(self._cloud_info_parts), self._cloud_owner_feat)
        self.left_tab.setTabText(1, '資源情報')
        self._od_fill_range()
        self._od_refresh_table()
        self._od_render_left()
        self._od_update_buttons()
        self._od_update_bottom_ts()

    def _od_on_tab_hidden(self):
        self.left_tab.setTabText(1, 'クラウド情報')
        if self._od_left_saved is not None:
            self._cloud_info_parts, self._cloud_owner_feat = self._od_left_saved
            self._od_left_saved = None
            self._render_cloud_info()

    def _od_render_left(self, focus_left=False):
        """選んだデータの内容（と、属性テーブルで選んだ地物）を左パネル（資源情報）に出す。
        focus_left: このタブでの操作によるときは左パネルを「資源情報」に切り替える。"""
        if self.cloud_tab.currentIndex() != _TAB_INDEX:
            self._od_update_buttons()
            return
        if focus_left:
            self.left_tab.setCurrentIndex(1)
        e = self._od_current_entry()
        if e is None:
            self.cloud_info_browser.setHtml(
                '<p style="color:gray;padding:8px;">「一覧を更新」でデータの一覧を取得してください</p>'
                if not self._od_catalog else '')
            self._od_update_buttons()
            return
        got = self._od_load_index().get(e['key'])
        parts = len(e['rinso'])
        if not parts:
            rinso = 'なし（この解析範囲には作られていません）'
        else:
            size = self._od_size_text(e['rinso'])
            detail = '、'.join(x for x in ((f'{parts}分割' if parts > 1 else ''), size) if x)
            rinso = f'あり（{detail}）' if detail else 'あり'
        rows = [
            ('計画区', e['keiku']),
            ('範囲にかかる市町', e['city']),
            ('計測年度', e['yr']),
            ('番号', e['no']),
            ('林相識別図', rinso),
            ('データセット', f"静岡県森林資源解析データ（{e['keiku']}計画区）"),
            ('データセット更新日', e.get('modified', '')),
            ('取得状況', f"取得済み {got['fetched_at']}" if got else '未取得'),
        ]
        if got:
            kinds = ([self._od_lname_label(e['key'], n) for n in got.get('layers', [])]
                     + (['林相識別図'] if got.get('rasters') else []))
            rows.append(('取得済みの種類', '、'.join(kinds) or '—'))
        if self._od_shown and self._od_shown[0] == e['key']:
            rows.append(('表示中', self._od_shown_label()))
        body = ['<table style="border-collapse:collapse;width:100%;">',
                self._info_title_row('森林資源情報（オープンデータ）')]
        for k, val in rows:
            body.append(
                f'<tr><td style="color:gray;padding:1px 4px;white-space:nowrap;vertical-align:top;">'
                f'{html.escape(k)}</td><td style="padding:1px 4px;">{html.escape(str(val))}</td></tr>')
        body.append('</table>')
        body += self._od_selected_feature_html()
        self.cloud_info_browser.setHtml(''.join(body))
        self._od_update_buttons()

    @staticmethod
    def _od_size_text(items):
        """一覧に載っている容量（バイト）の合計を「合計 約2.3GB」の形にする。不明なら空。"""
        total = 0
        for it in items:
            try:
                total += int(it.get('size') or 0)
            except (TypeError, ValueError):
                return ''
        if total <= 0:
            return ''
        if total >= 1e9:
            return f'合計 約{total / 1e9:.1f}GB'
        return f'合計 約{total / 1e6:.0f}MB'

    def _od_selected_feature_html(self):
        layer = self._od_shown_layer()
        if layer is None:
            return []
        if self._od_table_fid is not None:
            f = next(layer.getFeatures(QgsFeatureRequest().setFilterFid(self._od_table_fid)), None)
            n = 1
        elif layer.selectedFeatureCount():
            f = next(layer.getSelectedFeatures(QgsFeatureRequest().setLimit(1)), None)
            n = layer.selectedFeatureCount()
        else:
            return []
        if f is None:
            return []
        title = f'選択中の地物（{layer.name()}）' + (f'　{n} 件中の1件' if n > 1 else '')
        out = ['<table style="border-collapse:collapse;width:100%;margin-top:6px;">',
               self._info_title_row(html.escape(title))]
        for fld in layer.fields():
            name = fld.name()
            if name == 'fid':
                continue
            val = f[name]
            if val is None or str(val) in ('', 'NULL'):
                continue
            out.append(
                f'<tr><td style="color:gray;padding:1px 4px;white-space:nowrap;vertical-align:top;">'
                f'{html.escape(name)}</td><td style="padding:1px 4px;">{html.escape(str(val))}</td></tr>')
        out.append('</table>')
        return out

    # ------------------------------------------------------------------
    # 一覧（CKAN API）
    # ------------------------------------------------------------------

    def _od_keiku_of_layer(self, layer):
        """計画図レイヤーの計画区（データセットID）。計画区名称 → KEY1 の先頭3桁の順に見る。"""
        names = layer.fields().names()
        f = next(layer.getFeatures(QgsFeatureRequest().setLimit(1)), None)
        if f is None:
            return None
        if '計画区名称' in names and f['計画区名称']:
            name = str(f['計画区名称'])
            for keiku, ds_id in _FCDS_DATASETS:
                if name.startswith(keiku):
                    return ds_id
        if 'KEY1' in names and f['KEY1']:
            return _FCDS_KEIKU_CODE.get(str(f['KEY1'])[:3])
        return None

    def _od_apply_layer_keiku(self):
        """計画図レイヤーを切り替えた後、最初に開いたときだけ計画区の初期値を合わせる。"""
        layer = self._connected_layer
        if layer is None or not self._od_catalog:
            return
        try:
            lid = layer.id()
        except RuntimeError:
            return  # レイヤーが削除済み
        if lid == self._od_keiku_applied_layer:
            return
        ds_id = self._od_keiku_of_layer(layer)
        self._od_keiku_applied_layer = lid
        i = self.combo_od_keiku.findData(ds_id) if ds_id else -1
        if i >= 0:
            self.combo_od_keiku.setCurrentIndex(i)

    def _od_fetch_catalog(self):
        if self._od_catalog_pending:
            return
        self._od_catalog_parts = []
        self._od_catalog_pending = len(_FCDS_DATASETS)
        self._od_update_buttons()
        self._od_set_status('一覧を取得中…')
        for keiku, ds_id in _FCDS_DATASETS:
            req = QNetworkRequest(QUrl(_FCDS_API_PACKAGE_SHOW + ds_id))
            reply = QgsNetworkAccessManager.instance().get(req)
            self._pending_replies.append(reply)
            reply.finished.connect(lambda r=reply, k=keiku, d=ds_id: self._od_on_catalog_reply(r, k, d))

    def _od_on_catalog_reply(self, reply, keiku, ds_id):
        if reply in self._pending_replies:
            self._pending_replies.remove(reply)
        try:
            if reply.error() == QNetworkReply.NetworkError.NoError:
                data = json.loads(bytes(reply.readAll()).decode('utf-8'))
                self._od_catalog_parts += self._od_parse_package(data.get('result', {}), keiku, ds_id)
            else:
                self._od_catalog_parts.append({'error': f'{keiku}: {reply.errorString()}'})
        except ValueError:
            self._od_catalog_parts.append({'error': f'{keiku}: 一覧の形式を読み取れません'})
        finally:
            reply.deleteLater()
        self._od_catalog_pending -= 1
        if self._od_catalog_pending > 0:
            return
        errors = [p['error'] for p in self._od_catalog_parts if 'error' in p]
        entries = [p for p in self._od_catalog_parts if 'error' not in p]
        if entries:
            # 前の一覧で調べたデータの形は、ZIP が変わっていなければ引き継ぐ
            prev = {(e['key'], (e.get('vec') or {}).get('id'), (e.get('vec') or {}).get('size')):
                    (e.get('vec') or {}).get('shapes') for e in self._od_catalog or []}
            for e in entries:
                v = e.get('vec')
                if v and prev.get((e['key'], v.get('id'), v.get('size'))):
                    v['shapes'] = prev[(e['key'], v.get('id'), v.get('size'))]
            self._od_catalog = entries
            p = self._od_catalog_cache_path()
            if p:
                os.makedirs(os.path.dirname(p), exist_ok=True)
                with open(p, 'w', encoding='utf-8') as f:
                    json.dump(entries, f, ensure_ascii=False)
            self._od_fill_keiku()
            self._od_apply_layer_keiku()
        self._od_render_left()
        if errors:
            self._od_set_status('一覧の取得に一部失敗：' + ' / '.join(errors), warn=True)
        else:
            self._od_set_status(f'一覧を更新しました（{len(entries)} 件）')
        self._od_start_probe()

    # ------------------------------------------------------------------
    # データの形の下調べ（取得する前に、ZIP の中のフォルダの形を調べておく）
    # ------------------------------------------------------------------

    def _od_probe_shapes_of(self, key):
        """一覧で下調べした、番号 key の ZIP の中のフォルダの形 {フォルダ: 形}。無ければ None。"""
        e = next((x for x in self._od_catalog or [] if x.get('key') == key), None)
        return ((e or {}).get('vec') or {}).get('shapes') or None

    def _od_shapes_of(self, key):
        """番号 key の ZIP の中のフォルダの形 ({フォルダ: 形}, すべて見たか)。
        取得のときに見たもの（取得済みの記録）、無ければ一覧で下調べしたもの。"""
        rec = self._od_load_index().get(key) if key else None
        if rec and rec.get('shapes_complete'):
            return rec.get('shapes') or {}, True
        probe = self._od_probe_shapes_of(key) if key else None
        if probe:
            return {**probe, **((rec or {}).get('shapes') or {})}, True
        return (rec or {}).get('shapes') or {}, False

    def _od_start_probe(self):
        """形がまだわからない番号の ZIP を、裏で下調べする（一覧を読み込んだ・更新したとき）。"""
        if getattr(self, '_od_shutting_down', False):
            return
        worker = getattr(self, '_od_probe_worker', None)
        if worker is not None and worker.isRunning():
            return
        idx = self._od_load_index()
        items = [(e['key'], e['vec'].get('id') or '', e['vec']['url']) for e in self._od_catalog or []
                 if e.get('vec') and e['vec'].get('url') and not e['vec'].get('shapes')
                 and not (idx.get(e['key']) or {}).get('shapes_complete')]
        if not items:
            return
        # 選んでいる番号を先に調べる
        current = self.combo_od_no.currentData()
        items.sort(key=lambda it: it[0] != current)
        worker = _ShapeProbeWorker(items)
        # 終わるまで参照を持っておく（実行中の QThread が捨てられると QGIS ごと落ちる）
        _OD_ORPHANED_WORKERS.add(worker)
        worker.finished.connect(lambda w=worker: _OD_ORPHANED_WORKERS.discard(w))
        worker.found.connect(self._od_on_probe_found)
        self._od_probe_worker = worker
        worker.start()

    def _od_on_probe_found(self, key, vid, shapes):
        if getattr(self, '_od_shutting_down', False):
            return
        e = next((x for x in self._od_catalog or [] if x.get('key') == key), None)
        if e is None or not e.get('vec') or (e['vec'].get('id') or '') != vid:
            return  # 調べているあいだに一覧が変わった
        e['vec']['shapes'] = shapes
        p = self._od_catalog_cache_path()
        if p and os.path.isdir(os.path.dirname(p)):
            try:
                with open(p, 'w', encoding='utf-8') as f:
                    json.dump(self._od_catalog, f, ensure_ascii=False)
            except OSError:
                pass  # 次に一覧を読んだときに調べ直すだけ
        if self.combo_od_no.currentData() == key and not self._od_current_job:
            self._od_fill_types()

    @staticmethod
    def _od_parse_package(pkg, keiku, ds_id):
        groups = {}
        for r in pkg.get('resources', []):
            name = _normalize_zip_name(r.get('name') or '')
            m = _ZIP_NAME_RE.match(name)
            if not m:
                continue
            key = (m['city'], m['yr'], m['no'])
            g = groups.setdefault(key, {
                'dataset': ds_id, 'keiku': keiku, 'city': m['city'], 'yr': m['yr'],
                'no': m['no'], 'vec': None, 'rinso': [],
                'modified': pkg.get('metadata_modified', '')[:10]})
            item = {'name': r.get('name'), 'url': r.get('url'), 'id': r.get('id'),
                    'size': r.get('size')}
            if '以外' in m['kind']:
                g['vec'] = item
            else:
                item['part'] = m['part'] or ''
                g['rinso'].append(item)
        for g in groups.values():
            g['rinso'].sort(key=lambda it: it.get('part') or '')
            g['key'] = f"{g['dataset']}__{g['city']}_{g['yr']}_{g['no']}"
        return list(groups.values())

    # ------------------------------------------------------------------
    # コンボ（計画区 → 番号）
    # ------------------------------------------------------------------

    @staticmethod
    def _od_refill(combo, items):
        """items: [(表示, data)]。直前の選択（data）が残っていれば保つ。"""
        prev = combo.currentData()
        combo.blockSignals(True)
        combo.clear()
        for text, data in items:
            combo.addItem(text, data)
        i = combo.findData(prev) if prev is not None else -1
        combo.setCurrentIndex(i if i >= 0 else (0 if items else -1))
        combo.blockSignals(False)

    def _od_fill_keiku(self):
        have = {e['dataset'] for e in self._od_catalog}
        items = [(k, d) for k, d in _FCDS_DATASETS if not self._od_catalog or d in have]
        self._od_refill(self.combo_od_keiku, items)
        self._od_fill_no()

    def _od_fill_no(self, focus_left=False):
        ds = self.combo_od_keiku.currentData()
        es = [e for e in self._od_catalog if e['dataset'] == ds]
        es.sort(key=lambda e: (e['city'], int(e['yr'][1:]), int(e['no'])))
        self._od_refill(self.combo_od_no, [(f"{e['yr']}-{e['no']}（{e['city']}）", e['key']) for e in es])
        self._od_fill_types()
        self._od_render_left(focus_left=focus_left)

    def _od_type_items(self, key):
        """「種類」の欄の選択肢 [(表示, data)]。data は次のどれか。
        'grid@mesh' のような「データの形@フォルダ」：取得済みなどで、どのフォルダがその形かわかっているもの。
        'grid'・'polygon'：まだわからないもの（ZIP を取得したときに形を見てフォルダを決める）。
        'points'・'rinso'：単木ポイント・林相識別図。"""
        rec = self._od_load_index().get(key) if key else None
        known_shapes, complete = self._od_shapes_of(key)  # complete：ZIP の中のフォルダの形をすべて見たか
        shapes = {}
        for f in _SHAPE_FOLDERS:
            info = known_shapes.get(f) or (self._od_layer_shape(key, f) if rec else None)
            if info:
                shapes[f] = info
        items = []
        for kind, label in _FCDS_TYPES:
            if kind not in ('grid', 'polygon'):
                items.append((label, kind))
                continue
            known = [f for f in _SHAPE_FOLDERS if shapes.get(f, {}).get('shape') == kind]
            if kind == 'grid' and len(known) > 1:
                # 2つのフォルダがどちらもメッシュのもの（静岡市 R3_5）：同じ格子で、森林資源量集計ポリゴン（mesh）が
                # 樹種ポリゴンの項目をすべて持ち、材積なども持つので、そちらだけを出す
                known = ['mesh'] if 'mesh' in known else known[:1]
            # メッシュの無いデータのポリゴンは「樹種ポリゴン」「小班集計」の順に出す
            named = [(self._od_shape_label(key, f, shapes[f]) if kind == 'polygon' else label, f'{kind}@{f}')
                     for f in known]
            items += sorted(named, key=lambda it: it[0] == '小班集計')
            if not known and not complete:
                items.append((label, kind))
        return items

    @staticmethod
    def _od_type_role(text):
        """種類の表示名の役割。'base'：メッシュ・樹種ポリゴン（メッシュの無いデータではメッシュ相当）、
        'poly'：ポリゴン・小班集計。それ以外は None。"""
        if text.startswith('メッシュ') or text == '樹種ポリゴン':
            return 'base'
        if text in ('ポリゴン', '小班集計'):
            return 'poly'
        return None

    def _od_on_type_chosen(self, _index):
        """種類の欄をご本人が選んだ：番号を切り替えても、これを保つ。"""
        self._od_type_chosen = (self.combo_od_type.currentText(), self.combo_od_type.currentData() or '')
        self._od_render_left(focus_left=True)

    def _od_fill_types(self):
        """「種類」の欄を、選んでいる番号（解析範囲）のデータに合わせて作り直す。直前に選んでいた種類は保つ。"""
        # ご本人が種類の欄で選んだもの（_od_on_type_chosen）を保つ。その種類の無い番号で仮に別のものを
        # 出しても、ある番号に戻れば選んだものに戻す
        chosen = getattr(self, '_od_type_chosen', None)
        if chosen:
            prev_text, prev = chosen
        else:
            prev_text, prev = self.combo_od_type.currentText(), self.combo_od_type.currentData() or ''
        prev_role = self._od_type_role(prev_text)
        items = self._od_type_items(self.combo_od_no.currentData())
        combo = self.combo_od_type
        combo.blockSignals(True)
        combo.clear()
        for text, data in items:
            combo.addItem(text, data)
        # 役割で保つ：メッシュ ↔ 樹種ポリゴン（基礎）、ポリゴン ↔ 小班集計。メッシュの有無で同じ data
        # （polygon@species）が別の役割になるので、data より先に役割で合わせる
        i = next((n for n, (t, _d) in enumerate(items) if prev_role and self._od_type_role(t) == prev_role), -1)
        if i < 0:
            i = combo.findData(prev)
        if i < 0:
            kind = prev.split('@')[0]
            i = next((n for n, (_t, d) in enumerate(items) if d.split('@')[0] == kind), 0)
        combo.setCurrentIndex(i if items else -1)
        combo.blockSignals(False)

    def _od_current_entry(self):
        key = self.combo_od_no.currentData()
        return next((e for e in self._od_catalog if e['key'] == key), None)

    def _od_update_buttons(self):
        busy = bool(self._od_current_job)
        self.btn_od_catalog.setEnabled(not self._od_catalog_pending and not busy)
        self.btn_od_fetch_show.setEnabled(self._od_current_entry() is not None and not busy)
        self._od_update_si_button()
        for c in (self.combo_od_keiku, self.combo_od_type, self.combo_od_no):
            c.setEnabled(bool(self._od_catalog) and not busy)

    def _od_set_status(self, text, warn=False):
        if getattr(self, '_od_shutting_down', False):
            return
        label = getattr(self, 'lbl_od_status', None)
        if label is None or sip.isdeleted(label):
            return
        label.setStyleSheet(
            'color: #b00020; font-size: 10px;' if warn else 'font-size: 10px;')
        label.setText(text)

    def _od_update_bottom_ts(self):
        if self.cloud_tab.currentIndex() != _TAB_INDEX:
            return
        idx = self._od_load_index()
        if not self._od_shared_dir():
            self.lbl_cache_ts.setText('保存先：プロジェクト未保存')
        elif idx:
            newest = max(v.get('fetched_at', '') for v in idx.values())
            self.lbl_cache_ts.setText(f'取得済み {len(idx)} 件（最新 {newest}）')
        else:
            self.lbl_cache_ts.setText('取得済み：なし')

    # ------------------------------------------------------------------
    # 取得し表示
    # ------------------------------------------------------------------

    def _od_fetch_and_show(self):
        e = self._od_current_entry()
        if e is None:
            return
        self.left_tab.setCurrentIndex(1)
        shared = self._od_shared_dir()
        if not shared:
            QMessageBox.information(
                self, '森林資源情報',
                'データはプロジェクトのフォルダに保存します。\n先にプロジェクトを保存してください。')
            return
        kind, _sep, folder = (self.combo_od_type.currentData() or '').partition('@')
        got = self._od_load_index().get(e['key'], {})
        want = None  # 「メッシュ」「ポリゴン」で、どのフォルダかまだわからないとき：取得した ZIP の中で形を見て決める
        if kind in ('grid', 'polygon'):
            if folder:
                t = folder
            else:
                t, want = None, kind
        else:
            t = kind
        if t == 'rinso':
            if not e['rinso']:
                self._od_set_status('この解析範囲には林相識別図がありません', warn=True)
                return
            need = not got.get('rasters')
            if need and QMessageBox.question(
                    self, '森林資源情報',
                    f'林相識別図（{len(e["rinso"])} ファイル、{self._od_size_text(e["rinso"]) or "容量不明"}）を'
                    '取得します。展開後はさらに容量が必要です。取得しますか？'
            ) != QMessageBox.StandardButton.Yes:
                return
        elif want:
            if not e['vec']:
                self._od_set_status('この解析範囲にはベクタのデータ（メッシュ・ポリゴン）がありません', warn=True)
                return
            need = True
        else:
            need = _ZIP_LAYERS[t][3] not in got.get('layers', [])
        types = [t] if t in _ZIP_LAYERS else []
        # メッシュの無いデータの樹種ポリゴンは、単木ポイントが無いと統計がそろわないので、一緒に取得するよう案内する
        if self._od_species_lacks_points(e['key'], t):
            if need:
                if self._od_ask_points('fetch', self._OD_POINTS_FETCH_TEXT):
                    types.append('points')
            elif self._od_ask_points('show', (
                    'この解析範囲にはメッシュが無いため、本数・材積・樹高・胸高直径などの統計は'
                    '単木ポイントから出します。単木ポイントを取得していないので、樹種ポリゴンの統計が完全ではありません。\n\n'
                    '単木ポイントを取得しますか？（データの ZIP'
                    f'（{(self._od_size_text([e["vec"]] if e["vec"] else []) or "容量不明").replace("合計 ", "")}）'
                    'を取得し直します）')):
                need, types = True, ['points']
        if not need:
            self._od_show(e, t)   # 取得済み
            return
        tmp = os.path.join(shared, '_download')
        job = {'key': e['key'], 'entry': e, 'type': t,
               'types': types, 'want': want,
               'gpkg': os.path.join(shared, e['key'] + '.gpkg'),
               'rinso_dir': os.path.join(shared, 'rinso', e['key']),
               'downloads': [], 'zip_rinso': []}
        if (t in _ZIP_LAYERS or want) and e['vec']:
            job['zip_vec'] = os.path.join(tmp, e['vec']['id'] + '.zip')
            job['downloads'].append((e['vec']['url'], job['zip_vec']))
        if t == 'rinso':
            for it in e['rinso']:
                p = os.path.join(tmp, it['id'] + '.zip')
                job['zip_rinso'].append(p)
                job['downloads'].append((it['url'], p))
        self._od_remove_display()
        self._od_current_job = job
        self._od_update_buttons()
        self._od_next_download()

    _OD_POINTS_FETCH_TEXT = (
        'この解析範囲にはメッシュが無いため、本数・材積・樹高・胸高直径などの統計は'
        '単木ポイントから出します。樹種ポリゴンだけでは、統計が完全になりません。\n\n'
        '単木ポイントも一緒に取得しますか？（同じ ZIP から取り出すので、ダウンロードは増えません）')

    _OD_POINTS_ASK_KEYS = {
        'fetch': 'fcloud_shizuoka/od_points_with_species_on_fetch',  # 樹種ポリゴンを取得するとき
        'show': 'fcloud_shizuoka/od_points_with_species_on_show',    # 取得済みの樹種ポリゴンを表示するとき
    }

    def _od_species_lacks_points(self, key, t):
        """メッシュの無いデータ（小山町 R1 など）の樹種ポリゴンで、同じ番号の単木ポイントを取得していないか。"""
        if t not in _SHAPE_FOLDERS or not self._od_no_mesh(key):
            return False
        if self._od_shape_label(key, t) != '樹種ポリゴン':
            return False
        rec = self._od_load_index().get(key) or {}
        return _ZIP_LAYERS['points'][3] not in rec.get('layers', [])

    def _od_ask_points(self, which, text):
        """単木ポイントも取得するかを聞く。True なら取得する。
        「次回から表示しない」を付けて答えたときは、その答えを覚えて、次からは聞かずにそうする。"""
        key = self._OD_POINTS_ASK_KEYS[which]
        saved = QSettings().value(key, '', type=str)
        if saved in ('yes', 'no'):
            return saved == 'yes'
        box = QMessageBox(self)
        box.setIcon(QMessageBox.Icon.Question)
        box.setWindowTitle('森林資源情報')
        box.setText(text)
        ok = box.addButton('単木ポイントも取得' if which == 'fetch' else '単木ポイントを取得',
                           QMessageBox.ButtonRole.AcceptRole)
        box.addButton('取得しない', QMessageBox.ButtonRole.RejectRole)
        box.setDefaultButton(ok)
        chk = QCheckBox('次回から表示しない（いまの答えを次からも使う）')
        box.setCheckBox(chk)
        box.exec()
        answer = box.clickedButton() is ok
        if chk.isChecked():
            QSettings().setValue(key, 'yes' if answer else 'no')
        return answer

    def _od_next_download(self):
        if self._od_shutting_down:
            return
        job = self._od_current_job
        if not job['downloads']:
            self._od_start_convert(job)
            return
        url, path = job['downloads'].pop(0)
        os.makedirs(os.path.dirname(path), exist_ok=True)
        label = f"{job['entry']['city']}_{job['entry']['yr']}_{job['entry']['no']}"
        self._od_download_label = label
        self._od_set_status(f'取得中：{label}')
        dl = QgsFileDownloader(QUrl(url), path, delayStart=True)
        # QgsFileDownloader は終わると自分で消える（deleteLater）。Python 側が持ち主のままだと、
        # 次のダウンロードへ差し替えた時点で合図の最中に破棄され、二重破棄にもなって QGIS ごと落ちる。
        # 持ち主を C++ 側に渡して、破棄は QGIS に任せる
        sip.transferto(dl, None)
        dl.downloadProgress.connect(self._od_download_progress)
        # 次の処理は、終わった合図の処理を抜けてから始める
        dl.downloadCompleted.connect(self._od_download_completed)
        dl.downloadError.connect(self._od_download_error)
        dl.downloadCanceled.connect(self._od_download_canceled)
        self._od_downloader = dl
        dl.startDownload()

    def _od_download_progress(self, received, total):
        if self._od_shutting_down:
            return
        text = f'取得中：{self._od_download_label}  {received / 1e6:.0f}'
        self._od_set_status(
            text + (f' / {total / 1e6:.0f} MB' if total > 0 else ' MB'))

    def _od_download_completed(self, *_args):
        if not self._od_shutting_down:
            QTimer.singleShot(0, self._od_next_download)

    def _od_download_error(self, errors):
        self._od_queue_download_failure(
            f'{self._od_download_label}：' + '; '.join(errors))

    def _od_download_canceled(self):
        self._od_queue_download_failure(
            f'{self._od_download_label}：中止しました')

    def _od_queue_download_failure(self, message):
        if self._od_shutting_down:
            return
        self._od_pending_failure = message
        QTimer.singleShot(0, self._od_deliver_download_failure)

    def _od_deliver_download_failure(self):
        if self._od_shutting_down or self._od_pending_failure is None:
            return
        message = self._od_pending_failure
        self._od_pending_failure = None
        self._od_job_failed(message)

    def _od_start_convert(self, job):
        if self._od_shutting_down:
            return
        self._od_set_status('変換中…')
        old = self._od_worker
        if old is not None and old.isRunning():
            old.wait()
        # スレッドの参照は次の変換まで持ち続ける（終わりきる前に破棄すると落ちるため）
        self._od_worker = _ConvertWorker(job)
        # bound method として接続し、画面破棄時に Qt が自動切断できるようにする。
        self._od_worker.progress.connect(self._od_set_status)
        self._od_worker.finished_ok.connect(self._od_job_done)
        self._od_worker.failed.connect(self._od_job_failed)
        self._od_worker.start()

    def _od_job_done(self, result):
        if self._od_shutting_down:
            return
        job = self._od_current_job
        idx = self._od_load_index()
        old = idx.get(job['key'], {})
        e = job['entry']
        layers = sorted(set(old.get('layers', [])) | set(result['layers']))
        idx[job['key']] = {
            'keiku': e['keiku'], 'city': e['city'], 'yr': e['yr'], 'no': e['no'],
            'dataset': e['dataset'], 'conv': _CONV_VERSION,
            'gpkg': os.path.basename(job['gpkg']) if layers else None,
            'layers': layers,
            'formats': {**old.get('formats', {}), **result.get('formats', {})},
            # ZIP の中のフォルダごとのデータの形（メッシュかポリゴンか）。ZIP の中を見たときはすべてのフォルダがわかる
            'shapes': {**(self._od_probe_shapes_of(job['key']) or {}), **old.get('shapes', {}),
                       **result.get('shapes', {})},
            'shapes_complete': bool(old.get('shapes_complete') or 'shapes' in result
                                    or self._od_probe_shapes_of(job['key'])),
            'rasters': sorted(set(old.get('rasters', [])) | {
                os.path.relpath(p, self._od_shared_dir()) for p in result['rasters']}),
            'fetched_at': datetime.datetime.now().strftime('%Y-%m-%d %H:%M'),
            'source_modified': e.get('modified', ''),
        }
        self._od_save_index(idx)
        self._od_current_job = self._od_downloader = None
        t = result.get('type') or job['type']
        if result.get('substituted'):
            # メッシュの代わりに樹種ポリゴンを取り出した：単木ポイントも同じ ZIP から取り出すか聞く
            # （統計をそろえるのに要る）。取り出すなら、ZIP を消さずにもう一度変換する
            if (self._od_species_lacks_points(job['key'], t) and job.get('zip_vec')
                    and os.path.exists(job['zip_vec']) and self._od_ask_points('fetch', self._OD_POINTS_FETCH_TEXT)):
                again = {**job, 'type': t, 'types': ['points'], 'want': None, 'downloads': [], 'zip_rinso': []}
                self._od_current_job = again
                self._od_update_buttons()
                self._od_start_convert(again)
                return
        self._od_cleanup_downloads(job)
        self._od_fill_types()  # 形がわかったので、「種類」の欄をこのデータに合わせる
        if t in _SHAPE_FOLDERS:
            # 表示するデータを種類の欄でも選んでおく（メッシュの代わりに樹種ポリゴンを出したときなど）
            i = self.combo_od_type.findData(f'polygon@{t}')
            if i < 0:
                i = self.combo_od_type.findData(f'grid@{t}')
            if i >= 0:
                self.combo_od_type.blockSignals(True)
                self.combo_od_type.setCurrentIndex(i)
                self.combo_od_type.blockSignals(False)
        if result.get('missing'):
            label = dict(_FCDS_TYPES).get(result['missing'], '')
            self._od_set_status(f'このデータには{label}がありません', warn=True)
            self._od_render_left()
            self._od_update_buttons()
            return
        self._od_show(e, t)
        if result.get('substituted'):
            self._od_set_status('この解析範囲にはメッシュが無いため、メッシュの代わりになる樹種ポリゴンを表示しました')

    def _od_job_failed(self, msg):
        if self._od_shutting_down:
            return
        job = self._od_current_job
        if job:
            self._od_cleanup_downloads(job)
        self._od_current_job = self._od_downloader = None
        self._od_set_status('失敗：' + msg, warn=True)
        self._od_render_left()

    def _od_cleanup_downloads(self, job):
        for p in [job.get('zip_vec')] + list(job.get('zip_rinso', [])):
            if p and os.path.exists(p):
                try:
                    os.remove(p)
                except OSError:
                    pass  # 次回の取得で上書きされるので残っても支障はない

    def _od_cancel_all(self):
        """プラグイン終了時：進行中の取得を止め、属性テーブルを外す。"""
        self._od_shutting_down = True
        probe = getattr(self, '_od_probe_worker', None)
        if probe is not None:
            probe.cancelled = True
        self._od_cancel_plan_stats()
        self._od_set_attr_layer(None)
        downloader = self._od_downloader
        if downloader is not None:
            try:
                for signal in (
                        downloader.downloadProgress, downloader.downloadCompleted,
                        downloader.downloadError, downloader.downloadCanceled):
                    try:
                        signal.disconnect()
                    except TypeError:
                        pass
                downloader.cancelDownload()
            except RuntimeError:
                pass  # 既に破棄済み
            self._od_downloader = None
        worker = self._od_worker
        if worker is not None:
            # 破棄済み画面へ、待機中・待機後のシグナルを送らない。
            for signal in (worker.progress, worker.finished_ok, worker.failed):
                try:
                    signal.disconnect()
                except (TypeError, RuntimeError):
                    pass
            _OD_ORPHANED_WORKERS.add(worker)
            worker.finished.connect(
                lambda w=worker: _OD_ORPHANED_WORKERS.discard(w))
            if worker.isRunning():
                worker.wait(3000)
            if not worker.isRunning():
                _OD_ORPHANED_WORKERS.discard(worker)
            self._od_worker = None
        si_worker = self._od_si_worker
        if si_worker is not None:
            # 地位指数マップの書き出しも、破棄済み画面へシグナルを送らないよう同じように切り離す
            si_worker.cancel()
            for signal in (si_worker.progress, si_worker.finished_ok, si_worker.failed, si_worker.finished):
                try:
                    signal.disconnect()
                except (TypeError, RuntimeError):
                    pass
            _OD_ORPHANED_WORKERS.add(si_worker)
            si_worker.finished.connect(
                lambda w=si_worker: _OD_ORPHANED_WORKERS.discard(w))
            if si_worker.isRunning():
                si_worker.wait(3000)
            if not si_worker.isRunning():
                _OD_ORPHANED_WORKERS.discard(si_worker)
            self._od_si_worker = None

    # ------------------------------------------------------------------
    # 表示（常に1つ）
    # ------------------------------------------------------------------

    def _od_clear_group(self, grp):
        ids = [n.layerId() for n in grp.findLayers()]
        if ids:
            QgsProject.instance().removeMapLayers(ids)
        for child in list(grp.children()):
            grp.removeChildNode(child)

    def _od_show(self, e, t):
        shared = self._od_shared_dir()
        rec = self._od_load_index().get(e['key'])
        if not shared or not rec:
            self._od_render_left()
            return
        self._od_set_attr_layer(None)  # レイヤーを外す前に属性テーブルを切り離す
        self._clear_selection_highlights()
        root = QgsProject.instance().layerTreeRoot()
        # グループ名は表示中のデータ名を後ろに付けて変えるので、先頭の一致で探す
        groups = [g for g in root.findGroups(True) if _is_od_group(g.name())]
        visible = groups[0].itemVisibilityChecked() if groups else True
        for old in groups:             # 前に表示していたデータは外す
            self._od_clear_group(old)
            old.parent().removeChildNode(old)
        # グループは選択中の計画図レイヤーの直下に作る（見つからなければ最上段）
        plan_id = self.layer_combo.currentData() or ''
        plan_node = root.findLayer(plan_id)
        if plan_node and plan_node.parent():
            parent = plan_node.parent()
            pos = next(i for i, c in enumerate(parent.children())
                       if getattr(c, 'layerId', lambda: None)() == plan_id)
            grp = parent.insertGroup(pos + 1, _GROUP_NAME)
        else:
            grp = root.insertGroup(0, _GROUP_NAME)
        grp.setItemVisibilityChecked(visible)
        shown = None
        if t in _ZIP_LAYERS:
            lname = _ZIP_LAYERS[t][3]
            gpkg = os.path.join(shared, rec['gpkg']) if rec.get('gpkg') else None
            if gpkg and lname in rec.get('layers', []):
                # 凡例の名前・スタイルはデータの形（メッシュ／ポリゴン）で決める（GPKG のレイヤー名は県のフォルダの区分）
                lyr = QgsVectorLayer(f'{gpkg}|layername={lname}', self._od_lname_label(e['key'], lname), 'ogr')
                if lyr.isValid():
                    style = t
                    if t in _SHAPE_FOLDERS:
                        info = self._od_layer_shape(e['key'], t)
                        style = 'mesh' if info and info.get('shape') == 'grid' else 'species'
                    self._od_style_layer(lyr, style)
                    QgsProject.instance().addMapLayer(lyr, False)
                    grp.addLayer(lyr).setExpanded(False)  # 凡例（樹種の一覧）は閉じておく
                    shown = lyr
        else:
            for rel in rec.get('rasters', []):
                path = os.path.join(shared, rel)
                if not os.path.exists(path):
                    continue
                r = QgsRasterLayer(path, '林相識別図_' + os.path.splitext(os.path.basename(path))[0][-6:])
                if r.isValid():
                    r.setOpacity(1.0)
                    QgsProject.instance().addMapLayer(r, False)
                    grp.addLayer(r).setExpanded(False)
                    shown = shown or r
        grp.setName(f"{_GROUP_NAME}：{e['city']}_{e['yr']}計測_{e['no']}")
        self._od_shown = (e['key'], t) if shown else None
        # 先に表のページにしておく。レイヤーを表に結び付けると、何も選んでいなければ
        # 統計のページに切り替わるので、そのあとで戻さない
        self.stack_od.setCurrentIndex(0)
        if isinstance(shown, QgsVectorLayer):
            self._od_set_attr_layer(shown)
        if shown is not None and t not in _ZIP_LAYERS:
            self._od_show_rinso_info(e['key'], rec, shared)
        label = self._od_shown_label() if shown else self._od_lname_label(e['key'], _ZIP_LAYERS.get(t, ('',) * 4)[3])
        # 色分けがふつうと違うとき（小班ごとの集計・樹種の列が無い）は、そのことを添える
        note = ''
        if t in _ZIP_LAYERS:
            fmt = (rec.get('formats') or {}).get(_ZIP_LAYERS[t][3])
            if fmt == '':
                note = '・樹種の列が無いため色分けなし'
            elif fmt and fmt.startswith('小班集計'):
                note = f'・{fmt}で色分け'
        self._od_set_status(
            f"表示しました：{e['city']}_{e['yr']}_{e['no']}（{label}{note}）" if shown
            else f'{label}を表示できませんでした', warn=not shown)
        self._od_render_left()
        self._od_update_bottom_ts()
        self._od_update_si_button()
        if shown is not None:
            # データの範囲にズームする。ただし同じ範囲（計画区・市町・計測年・番号が同じ）で種類を
            # 切り替えたときは、地図にその範囲が見えていれば動かさない（ほかの場所へ動かしていればズームする）。
            # 取得の前に表示を片付けるので、同じ範囲かは表示中のデータではなく、最後にズームした範囲で見る
            box = self._od_group_extent(grp)
            canvas = self.iface.mapCanvas()
            same = e['key'] == getattr(self, '_od_zoomed_key', None)
            if box is not None and not (same and canvas.extent().intersects(box)):
                box.scale(1.05)  # 端の地物が地図の枠にかからないよう少し広げる
                canvas.setExtent(box)
            self._od_zoomed_key = e['key']
            self._od_activate_next_layer(shown, e['dataset'])
        self._refresh_map_canvas()

    def _od_activate_next_layer(self, shown, dataset):
        """「取得し表示」のあと、次に地図で選ぶレイヤーをアクティブにする。
        メッシュ・単木ポイントは計画図で選んだ小班の範囲の統計を出すので、計画図レイヤー（パネル上部で
        選んでいる gpkg・shp）の計画区（KEY1 の先頭3桁など）が表示したデータの計画区 dataset と同じなら
        計画図レイヤーを、違う・無いなら表示したレイヤーにする。範囲で小班を探さないので、空間インデックスの
        無い大きな shp でも待たない。ポリゴンは表示したレイヤー。林相識別図（画像）は変えない。"""
        if not isinstance(shown, QgsVectorLayer):
            return
        target = shown
        if getattr(self, '_od_layer_is_grid', False) or getattr(self, '_od_layer_is_species', False):
            custom = self._od_custom_range_layer()
            plan = self._connected_layer
            if custom is not None:
                target = custom  # 集計範囲に選んだレイヤーで範囲を選ぶ
            elif (plan is not None and not sip.isdeleted(plan) and plan.isValid()
                    and self._od_keiku_of_layer(plan) == dataset):
                target = plan
        # 選ぶレイヤーの描画がオフなら（入っているグループがオフの場合も）オンにする。
        # 見えないレイヤーをアクティブにしても、地図で選べないため
        node = QgsProject.instance().layerTreeRoot().findLayer(target.id())
        if node is not None and not node.isVisible():
            node.setItemVisibilityCheckedParentRecursive(True)
        self.iface.setActiveLayer(target)

    # ------------------------------------------------------------------
    # 表の右クリックの書き出し（table_export）
    # ------------------------------------------------------------------

    def _od_export_base_name(self):
        layer = self._od_shown_layer()
        return layer.name() if layer is not None else '森林資源情報'

    def _od_export_source(self):
        label = self._od_shown_label() if self._od_shown else ''
        return f'G空間情報センター 静岡県森林資源解析データ {label}'.strip()

    def _od_export_gpkg(self):
        """表で選んだ地物を、全部の列（元の型）と形のまま GPKG に書き出す。"""
        layer = self._od_shown_layer()
        attr = self._od_attr
        if layer is None or attr is None:
            return
        filt = attr[2]
        fids = [filt.rowToId(filt.index(r, 0)) for r in table_export.selected_rows(self.tbl_od)]
        if not fids:
            return
        target = table_export.ask_gpkg_target(
            self, f'{layer.name()}-しぼりこみ', protect=[layer])
        if target is None:
            return
        extra = list(zip(table_export.PROVENANCE_FIELDS,
                         (self._od_export_source(), table_export.today())))
        fields, feats, wkb = table_export.features_from_layer(layer, fids, extra)
        # 「追加」で同じものかは、全部の列の値と形で見分ける（fid は書き出さないため）
        done = table_export.write_and_add(self, target, fields, feats, layer.crs(), wkb)
        if done:
            self.iface.messageBar().pushSuccess(
                'GPKGをエクスポート', table_export.done_text(target, *done))

    def _od_group_extent(self, grp):
        """表示したデータの範囲（グループの中のレイヤーの範囲を合わせたもの。地図の座標系）。
        求められなければ None。ズームは「取得し表示」の操作なので、表の行を選んだときの
        「画面ロック」「選択時のズームを無効化」は見ない。"""
        from qgis.core import QgsCoordinateTransform, QgsCsException, QgsRectangle
        canvas = self.iface.mapCanvas()
        dest = canvas.mapSettings().destinationCrs()
        box = None
        for node in grp.findLayers():
            lyr = node.layer()
            if lyr is None or not lyr.isValid():
                continue
            ext = QgsRectangle(lyr.extent())
            if ext.isEmpty():
                continue
            if lyr.crs().isValid() and dest.isValid() and lyr.crs() != dest:
                try:
                    ext = QgsCoordinateTransform(lyr.crs(), dest, QgsProject.instance()).transformBoundingBox(ext)
                except QgsCsException:
                    continue  # 地図の座標系に移せない範囲は使わない
            if box is None:
                box = ext
            else:
                box.combineExtentWith(ext)
        if box is None or box.isEmpty():
            return None
        return box

    # ------------------------------------------------------------------
    # 地位指数マップの書き出し（si_export）
    # ------------------------------------------------------------------

    def _od_si_source(self):
        """表示中のデータが地位指数を求められるメッシュなら、その情報の辞書。できなければ (None, 理由)"""
        if not self._od_shown:
            return None, 'メッシュを表示すると使えます'
        key, t = self._od_shown
        info = self._od_layer_shape(key, t) if t in _SHAPE_FOLDERS else None
        if not info or info.get('shape') != 'grid':
            return None, 'メッシュ（10m・20m 四方）のデータを表示すると使えます'
        rec = self._od_load_index().get(key) or {}
        layer = self._od_shown_layer()
        if layer is None or not rec.get('gpkg'):
            return None, 'メッシュを表示し直してください'
        names = layer.fields().names()
        hcol = si_export.height_column(names)
        if '樹種_統一' not in names or hcol is None:
            return None, 'このメッシュには樹種または樹高の列が無いため使えません'
        return {
            'mesh_gpkg': os.path.join(self._od_shared_dir(), rec['gpkg']),
            'mesh_layer': _ZIP_LAYERS[t][3], 'mesh_name': layer.name(), 'cell': info.get('cell') or 20,
            'height_column': hcol, 'key': key,
            # 古い ZIP は森林計測年の列が空。データの計測年度（R○）で補う
            'fallback_measure_year': si_export.reiwa_year(key.rsplit('_', 2)[-2] if key.count('_') >= 2 else ''),
        }, ''

    def _od_update_si_button(self):
        button = getattr(self, 'btn_od_si', None)
        if button is None or sip.isdeleted(button):
            return
        source, reason = self._od_si_source()
        running = self._od_si_worker is not None
        button.setEnabled(source is not None and not running)
        button.setToolTip(
            '地位指数マップを書き出しています' if running else
            '表示中のメッシュ（スギ・ヒノキ）の樹高と、小班の林齢から、地位指数を求めて GeoTIFF に書き出す'
            + ('' if source else f'\n（{reason}）'))

    def _od_export_site_index(self):
        source, reason = self._od_si_source()
        if source is None:
            QMessageBox.information(self, '地位指数マップ', reason)
            return
        out_dir = os.path.join(QgsProject.instance().absolutePath(), 'fcapital_data_shizuoka', 'site_index')
        dialog = si_export.SiteIndexDialog(self, source['mesh_name'],
                                           os.path.join(out_dir, f"{source['key']}_地位指数.tif"))
        if dialog.exec() != QDialog.DialogCode.Accepted:
            return
        job = dict(source, **dialog.job)
        worker = si_export.SiteIndexWorker(job)
        worker.progress.connect(lambda pct: (self.bar_od_progress.setVisible(True), self.bar_od_progress.setValue(pct)))
        worker.finished_ok.connect(self._od_si_done)
        worker.failed.connect(self._od_si_failed)
        worker.finished.connect(self._od_si_finished)
        self._od_si_worker = worker
        self._od_update_si_button()
        self._od_set_status('地位指数マップを書き出しています…')
        worker.start()

    def _od_si_finished(self):
        self._od_si_worker = None
        if not getattr(self, '_od_shutting_down', False):
            self.bar_od_progress.setVisible(False)
            self._od_update_si_button()

    def _od_si_done(self, path, counts):
        target = counts.get('target', 0)
        lines = [
            f"書き出しました：{path}",
            '',
            f"スギ・ヒノキのマス：{target:,}",
            f"地位指数を求めたマス：{counts.get('written', 0):,}",
            f"値なし（林齢なし）：{counts.get('no_age', 0):,}",
            f"値なし（計測時の林齢 {si_export.MIN_AGE} 年未満）：{counts.get('young', 0):,}",
            f"値なし（樹高と林齢が合わない）：{counts.get('mismatch', 0):,}",
        ]
        if 'register_other' in counts:
            lines += ['', f"地位指数を求めたマスのうち、森林簿の樹種がスギ・ヒノキでない小班：{counts['register_other']:,}",
                      '（樹種はメッシュの判定を優先し、計算からは外していません。樹種の調査が必要な場所の目安です）']
        measure_max = counts.get('measure_max')
        if measure_max and datetime.date.today().year - measure_max >= si_export.OLD_MEASURE_YEARS:
            lines += ['', f'森林計測年が {measure_max} 年と古いデータです。今の地位の判断に使うときは注意してください。']
        self._od_set_status(f'地位指数マップを書き出しました：{os.path.basename(path)}')
        QMessageBox.information(self, '地位指数マップ', '\n'.join(lines))

    def _od_si_failed(self, message):
        self._od_set_status('地位指数マップを書き出せませんでした', warn=True)
        QMessageBox.warning(self, '地位指数マップ', f'地位指数マップを書き出せませんでした。\n\n{message}')

    def _od_style_layer(self, lyr, t):
        """解析元（下田市・南伊豆町・松崎町）のレイヤーから書き出したスタイルを当て、
        色分けの列を樹種名をそろえた 樹種_統一 に差し替える。
        t：スタイルの種類（mesh＝メッシュ、species＝ポリゴン、points＝単木ポイント）。"""
        qml = os.path.join(_STYLE_DIR, f'{t}.qml')
        if os.path.exists(qml):
            lyr.loadNamedStyle(qml)
        r = lyr.renderer()
        if hasattr(r, 'setClassAttribute') and lyr.fields().indexOf('樹種_統一') >= 0:
            r.setClassAttribute('樹種_統一')
            if t != 'points':  # 単木ポイントはスギ・ヒノキ類だけなので足さない
                self._od_add_missing_categories(r)
        if t != 'points':
            self._od_apply_outline_rule(lyr)
        # 選択の色：「選択された地物の色を上書き」で、計画図レイヤーと同じ色（プロジェクトの選択色の塗り35%）にそろえる。
        # このプラグインが表示して片付けるレイヤーなので、元の設定は覚えない
        if hasattr(lyr, 'selectionProperties'):
            from qgis.core import Qgis
            sp = lyr.selectionProperties()
            sp.setSelectionColor(self._plugin_selection_color())
            sp.setSelectionRenderingMode(Qgis.SelectionRenderingMode.CustomColor)

    def _od_apply_outline_rule(self, lyr):
        """「この縮尺より拡大したら外周線を消す」を、区分ごとの記号の線のスタイルに当てる（データ定義の上書き）。
        オフなら上書きを外す。凡例は変わらない。"""
        from qgis.core import QgsProperty, QgsSymbolLayer
        r = lyr.renderer()
        if not hasattr(r, 'categories'):
            return
        key = QgsSymbolLayer.Property.StrokeStyle
        if self.chk_od_outline.isChecked():
            # 地図の縮尺は 1:5,000 にしても 5000.000000000006 のように端数が付くので、丸めてから比べる
            prop = QgsProperty.fromExpression(
                f"CASE WHEN round(@map_scale) <= {self.spin_od_outline.value()} THEN 'no' ELSE 'solid' END")
        else:
            prop = QgsProperty()
        for i, cat in enumerate(r.categories()):
            sym = cat.symbol().clone()
            for k in range(sym.symbolLayerCount()):
                sl = sym.symbolLayer(k)
                if hasattr(sl, 'strokeStyle'):  # 塗り（外周線のある記号）だけ
                    sl.setDataDefinedProperty(key, prop)
            r.updateCategorySymbol(i, sym)

    def _od_on_outline_setting(self):
        """外周線の設定を変えた。QGIS の設定に覚えさせ、表示中のメッシュ・樹種ポリゴンに当て直す。"""
        st = QSettings()
        st.setValue('fcloud_shizuoka/od_outline_hide', self.chk_od_outline.isChecked())
        st.setValue('fcloud_shizuoka/od_outline_scale', self.spin_od_outline.value())
        layer = self._od_shown_layer()
        if layer is None or not self._od_shown or self._od_shown[1] not in ('mesh', 'species'):
            return
        self._od_apply_outline_rule(layer)
        layer.triggerRepaint()

    @staticmethod
    def _od_add_missing_categories(r):
        """スタイルに無い樹種の区分（森林外など）を、空の値の区分の前に足す。
        記号は先頭の区分のものを写して色だけ変える（塗りの不透明度は先頭の区分に合わせる）。"""
        from qgis.core import QgsRendererCategory
        from qgis.PyQt.QtGui import QColor
        cats = r.categories()
        if not cats:
            return

        def is_null(v):
            return v is None or (hasattr(v, 'isNull') and v.isNull())
        have = {c.value() for c in cats if not is_null(c.value())}
        added = []
        for name, color in _FCDS_SPECIES_COLORS:
            if name in have:
                continue
            sym = cats[0].symbol().clone()
            c = QColor(color)
            c.setAlpha(cats[0].symbol().color().alpha())
            sym.setColor(c)
            added.append(QgsRendererCategory(name, sym, name))
        if not added:
            return
        nulls = [c for c in cats if is_null(c.value())]
        keep = [c for c in cats if not is_null(c.value())]
        r.deleteAllCategories()
        for c in keep + added + nulls:
            r.addCategory(c)

    # ------------------------------------------------------------------
    # 林相識別図の情報（表の場所に出す）
    # ------------------------------------------------------------------

    def _od_show_rinso_info(self, key, rec, shared):
        """林相識別図の画像からわかる情報と、計画図との重なりを表の場所に出す。"""
        self.stack_od.setCurrentIndex(1)
        image = self._od_ensure_rinso_image(key, rec, shared)
        overlap, has_plan, src, missing = self._od_number_overlap(key, rec, shared)
        self.txt_od_rinso.setHtml(self._od_rinso_html(image, overlap, has_plan, src, missing))

    def _od_ensure_rinso_image(self, key, rec, shared):
        """林相識別図の画像の情報。一度求めたら取得済みの記録（index.json）に残し、次からは読むだけにする。"""
        image = (rec.get('rinso_info') or {}).get('image')
        if image:
            return image
        paths = [os.path.join(shared, rel) for rel in rec.get('rasters', [])
                 if os.path.exists(os.path.join(shared, rel))]
        self._od_set_status('林相識別図の情報を調べています…')
        self._od_repaint()
        image = self._od_rinso_image_info(paths)
        idx = self._od_load_index()
        if key in idx:
            idx[key]['rinso_info'] = {'image': image}
            self._od_save_index(idx)
        return image

    def _od_number_overlap(self, key, rec, shared):
        """同じ番号のデータと計画図の重なり（市町・林班の範囲・小班数）。（結果, 計画図があるか, 範囲の出所, 無い理由）。
        メッシュ・単木ポイント・林相識別図で共通に1つだけ持つ。範囲は、統計と一緒に求めたメッシュ（または
        樹種ポリゴン）の範囲、無ければ林相識別図のデータのある範囲を使う。
        計画図レイヤーが変わったときだけ求め直し、取得済みの記録に残す。"""
        plan = self._connected_layer
        try:
            if plan is None or sip.isdeleted(plan):
                return None, False, '', None
            plan_key = f'{plan.source()}|{plan.subsetString()}'
        except RuntimeError:
            return None, False, '', None  # 計画図レイヤーが削除済み
        footprint = fp_crs = None
        src = ''
        wkt, fp_lname = self._od_record_footprint(key, rec)
        if wkt:
            footprint, fp_crs = QgsGeometry.fromWkt(wkt), 'EPSG:6676'
            src = f"{self._od_lname_label(key, fp_lname)}のある範囲"
        cached = rec.get('overlap') or {}
        if cached.get('key') == plan_key and (footprint is None or cached.get('src') == src):
            return cached, True, cached.get('src', ''), None
        if footprint is None and rec.get('rasters'):
            paths = [os.path.join(shared, rel) for rel in rec['rasters']
                     if os.path.exists(os.path.join(shared, rel))]
            self._od_set_status('林相識別図のデータのある範囲を調べています…')
            self._od_repaint()
            footprint, fp_crs = self._od_rinso_footprint(paths)
            src = '林相識別図のデータのある範囲'
        if footprint is None:
            return None, True, '', 'メッシュ・単木ポイントの統計を求めるか、林相識別図を表示すると表示します'
        self._od_set_status('計画図との重なりを調べています…')
        self._od_repaint()
        result = self._od_rinso_plan_overlap(footprint, fp_crs, plan)
        result['key'], result['src'] = plan_key, src
        idx = self._od_load_index()
        if key in idx:
            idx[key]['overlap'] = result
            self._od_save_index(idx)
        return result, True, src, None

    def _od_repaint(self):
        """重い処理の前に、状態表示を描き直しておく（操作は受け付けない）。"""
        from qgis.PyQt.QtCore import QEventLoop
        from qgis.PyQt.QtWidgets import QApplication
        QApplication.processEvents(QEventLoop.ProcessEventsFlag.ExcludeUserInputEvents)

    @staticmethod
    def _od_rinso_alpha_overview(ds):
        """透明度のバンドの縮小版のうち、長い辺が 1,500 画素以上で最も小さいもの。
        （縮小版, 縮小の倍率）。透明度のバンドか縮小版が無ければ (None, None)。"""
        from osgeo import gdal
        alpha = None
        for i in range(1, ds.RasterCount + 1):
            band = ds.GetRasterBand(i)
            if band.GetColorInterpretation() == gdal.GCI_AlphaBand:
                alpha = band
                break
        if alpha is None or alpha.GetOverviewCount() == 0:
            return None, None
        best = None
        for i in range(alpha.GetOverviewCount()):
            ov = alpha.GetOverview(i)
            if max(ov.XSize, ov.YSize) < 1500:
                continue
            if best is None or ov.XSize < best.XSize:
                best = ov
        if best is None:  # どれも小さいときは一番大きい縮小版
            best = max((alpha.GetOverview(i) for i in range(alpha.GetOverviewCount())),
                       key=lambda o: o.XSize)
        return best, ds.RasterXSize / best.XSize

    def _od_rinso_image_info(self, paths):
        """分割ごとの大きさ・解像度・バンド数・座標系・容量、外接範囲、データのある面積。"""
        from osgeo import gdal
        parts = []
        xmin = ymin = xmax = ymax = None
        data_m2 = 0.0
        approx_px = None
        crs = ''
        bands = 0
        size = 0
        for path in paths:
            ds = gdal.Open(path)
            if ds is None:
                continue
            gt = ds.GetGeoTransform()
            px = abs(gt[1])
            w, h = ds.RasterXSize, ds.RasterYSize
            x0, y1 = gt[0], gt[3]
            x1, y0 = x0 + w * gt[1], y1 + h * gt[5]
            xmin = x0 if xmin is None else min(xmin, x0)
            xmax = x1 if xmax is None else max(xmax, x1)
            ymin = min(y0, y1) if ymin is None else min(ymin, y0, y1)
            ymax = max(y0, y1) if ymax is None else max(ymax, y0, y1)
            bands = sum(1 for i in range(1, ds.RasterCount + 1)
                        if ds.GetRasterBand(i).GetColorInterpretation() != gdal.GCI_AlphaBand)
            srs = ds.GetSpatialRef()
            if srs is not None and not crs:
                code = srs.GetAuthorityCode(None)
                crs = f'EPSG:{code}（{srs.GetName()}）' if code else srs.GetName()
            ov, scale = self._od_rinso_alpha_overview(ds)
            if ov is not None:
                arr = ov.ReadAsArray()
                data_m2 += float((arr > 0).sum()) * (px * scale) ** 2
                approx_px = px * scale
            else:
                data_m2 += w * h * px * px
            try:
                size += os.path.getsize(path)
            except OSError:
                pass
            name = os.path.splitext(os.path.basename(path))[0][-6:]
            parts.append({'name': name, 'w': w, 'h': h, 'px': px,
                          'km': [round(w * px / 1000, 2), round(h * px / 1000, 2)]})
            ds = None
        return {
            'parts': parts, 'bands': bands, 'crs': crs, 'size': size,
            'extent': [xmin, ymin, xmax, ymax] if xmin is not None else None,
            'data_ha': round(data_m2 / 10000, 1), 'approx_px': approx_px,
        }

    def _od_rinso_footprint(self, paths):
        """データのある範囲（透明でない画素）の形と、その座標系（WKT）。縮小版の透明度から作る。
        縮小版が無い分割は、画像の四角形で代える。"""
        from osgeo import gdal, ogr
        geoms = []
        wkt = ''
        for path in paths:
            ds = gdal.Open(path)
            if ds is None:
                continue
            wkt = wkt or ds.GetProjection()
            gt = ds.GetGeoTransform()
            ov, scale = self._od_rinso_alpha_overview(ds)
            if ov is None:
                x0, y1 = gt[0], gt[3]
                x1, y0 = x0 + ds.RasterXSize * gt[1], y1 + ds.RasterYSize * gt[5]
                from qgis.core import QgsRectangle
                geoms.append(QgsGeometry.fromRect(QgsRectangle(x0, y0, x1, y1)))
                ds = None
                continue
            # 縮小版はそれだけでは位置を持たないので、位置付きの一時画像に写してから形にする
            mask = (ov.ReadAsArray() > 0).astype('uint8')
            mem = gdal.GetDriverByName('MEM').Create('', ov.XSize, ov.YSize, 1, gdal.GDT_Byte)
            mem.SetGeoTransform((gt[0], gt[1] * scale, 0, gt[3], 0, gt[5] * scale))
            band = mem.GetRasterBand(1)
            band.WriteArray(mask)
            # メモリ上のベクタは、GDAL 3.11 より前は Memory、以後は MEM という名前
            drv = ogr.GetDriverByName('Memory') or ogr.GetDriverByName('MEM')
            vds = drv.CreateDataSource('fp')
            lyr = vds.CreateLayer('fp')
            lyr.CreateField(ogr.FieldDefn('v', ogr.OFTInteger))
            gdal.Polygonize(band, band, lyr, 0)
            for f in lyr:
                g = f.GetGeometryRef()
                if g is not None:
                    geoms.append(QgsGeometry.fromWkt(g.ExportToWkt()))
            vds = mem = ds = None
        if not geoms:
            return None, wkt
        return QgsGeometry.unaryUnion(geoms), wkt

    def _od_rinso_plan_overlap(self, footprint, fp_wkt, plan):
        """データのある範囲に重なる計画図の小班から、市町・林班の範囲・小班数を集める。"""
        if footprint is None or footprint.isEmpty():
            return {'cities': [], 'count': 0}
        from qgis.core import QgsCoordinateReferenceSystem, QgsCoordinateTransform
        fp = QgsGeometry(footprint)
        # 'EPSG:6676' のような書き方と WKT のどちらでも受け取る
        img_crs = QgsCoordinateReferenceSystem(fp_wkt) if fp_wkt else plan.crs()
        if img_crs.isValid() and plan.crs() != img_crs:
            fp.transform(QgsCoordinateTransform(img_crs, plan.crs(), QgsProject.instance()))
        names = plan.fields().names()
        city_f = next((n for n in ('市町村名称', '市町村名', '市町村CD') if n in names), None)
        rin_f = next((n for n in ('林班_森林簿', '林班', 'RIN') if n in names), None)
        key_f = 'KEY1' if 'KEY1' in names else None
        engine = QgsGeometry.createGeometryEngine(fp.constGet())
        engine.prepareGeometry()
        req = QgsFeatureRequest().setFilterRect(fp.boundingBox())
        attrs = [n for n in (city_f, rin_f, key_f) if n]
        req.setSubsetOfAttributes(attrs, plan.fields())
        cities = {}
        count = 0
        for f in plan.getFeatures(req):
            g = f.geometry()
            if g is None or g.isEmpty() or not engine.intersects(g.constGet()):
                continue
            count += 1
            city = f[city_f] if city_f else None
            rin = f[rin_f] if rin_f else None
            if (city in (None, '') or rin in (None, '')) and key_f and f[key_f]:
                k = str(f[key_f])  # 計画区・市町村・林班…を3桁ずつ並べた番号
                city = city if city not in (None, '') else f'市町村CD {int(k[3:6])}'
                rin = rin if rin not in (None, '') else k[6:9]
            city = str(city) if city not in (None, '') else '不明'
            rins = cities.setdefault(city, set())
            try:
                rins.add(int(str(rin)))
            except (TypeError, ValueError):
                pass
        out = []
        for city, rins in sorted(cities.items(), key=lambda kv: len(kv[1]), reverse=True):
            out.append({'name': city, 'min': min(rins) if rins else None,
                        'max': max(rins) if rins else None, 'n': len(rins)})
        return {'cities': out, 'count': count}

    def _od_rinso_html(self, img, overlap, has_plan, src, missing):
        def row(k, val):
            return (f'<tr><td style="color:gray;padding:1px 4px;white-space:nowrap;vertical-align:top;">'
                    f'{html.escape(k)}</td><td style="padding:1px 4px;">{html.escape(str(val))}</td></tr>')

        img = img or {}
        parts = img.get('parts') or []
        out = ['<table style="border-collapse:collapse;width:100%;">', self._info_title_row('林相識別図')]
        if parts:
            px = parts[0]['px']
            out.append(row('画像', f"{len(parts)}分割　{px:g}m／画素　{img.get('bands', 0)}バンド"))
            for p in parts:
                out.append(row(f"分割 {p['name']}",
                               f"{p['w']:,} × {p['h']:,} 画素（{p['km'][0]:g} × {p['km'][1]:g} km）"))
        ext = img.get('extent')
        if ext:
            out.append(row('範囲', f'東西 {(ext[2] - ext[0]) / 1000:.1f} km × '
                                 f'南北 {(ext[3] - ext[1]) / 1000:.1f} km（外接範囲）'))
        if img.get('data_ha'):
            approx = img.get('approx_px')
            note = f'（約 {approx:.0f}m の縮小版から求めたおおよその値）' if approx else ''
            out.append(row('データのある面積', f"約 {img['data_ha']:,.0f} ha{note}"))
        if img.get('crs'):
            out.append(row('座標系', img['crs']))
        if img.get('size'):
            out.append(row('容量', f"{img['size'] / 1e9:.2f} GB（取得・変換後）"))
        out.append('</table>')

        title = f'計画図との重なり（{src}）' if src else '計画図との重なり'
        out += self._od_plan_overlap_html(title, overlap, has_plan, missing)
        return ''.join(out)

    @staticmethod
    def _od_info_row(k, val):
        return (f'<tr><td style="color:gray;padding:1px 4px;white-space:nowrap;vertical-align:top;">'
                f'{html.escape(k)}</td><td style="padding:1px 4px;">{html.escape(str(val))}</td></tr>')

    def _od_plan_overlap_html(self, title, plan, has_plan, missing=None):
        """計画図との重なり（カバーする市町・林班の範囲・小班数）の表。
        missing：重なりを求める材料が無いときに出す文（あれば優先）。"""
        row = self._od_info_row
        out = ['<table style="border-collapse:collapse;width:100%;margin-top:6px;">',
               self._info_title_row(html.escape(title))]
        if missing:
            out.append(row('—', missing))
        elif not has_plan:
            out.append(row('—', '計画図レイヤーを選ぶと表示します'))
        elif not plan or not plan.get('count'):
            out.append(row('—', '重なる小班がありません'))
        else:
            cities = plan.get('cities', [])
            out.append(row('カバーする市町', '・'.join(c['name'] for c in cities)))
            for c in cities:
                if c['min'] is None:
                    continue
                span = f"{c['min']}" if c['min'] == c['max'] else f"{c['min']}〜{c['max']}"
                out.append(row(f"林班（{c['name']}）", f"{span}（{c['n']} 林班）"))
            out.append(row('かかる小班数', f"{plan['count']:,} 小班"))
        out.append('</table>')
        return out

    # ------------------------------------------------------------------
    # データの形（メッシュ・ポリゴン）
    # ------------------------------------------------------------------

    def _od_layer_shape(self, key, folder):
        """取得済みのフォルダ folder（_ZIP_LAYERS のキー）のデータの形 {'shape', 'cell'}。
        記録に無ければ（以前の版で取得したデータ）、GPKG の先頭の地物の面積から求めて記録に残す。"""
        if folder not in _SHAPE_FOLDERS:
            return None
        idx = self._od_load_index()
        rec = idx.get(key)
        if not rec:
            return None
        info = (rec.get('shapes') or {}).get(folder)
        if info:
            return info
        lname = _ZIP_LAYERS[folder][3]
        if lname not in rec.get('layers', []) or not rec.get('gpkg'):
            return None
        lyr = QgsVectorLayer(f"{os.path.join(self._od_shared_dir(), rec['gpkg'])}|layername={lname}", lname, 'ogr')
        if not lyr.isValid():
            return None
        areas = [f.geometry().area() for f in lyr.getFeatures(
            QgsFeatureRequest().setLimit(300).setNoAttributes()) if f.hasGeometry()]
        info = _classify_areas(areas)
        rec.setdefault('shapes', {})[folder] = info
        self._od_save_index(idx)
        return info

    def _od_stats_spec(self):
        """表示中のデータの統計の決まり (集計の決まり, 1セルの面積 ha)。
        統計を出すのはデータの形がメッシュのものと単木ポイント、小班集計。ほかのポリゴンは (None, None)。
        小班集計はメッシュと同じ項目で集計する（集計の決まりはメッシュ。数える単位は小班）。"""
        if not self._od_shown:
            return None, None
        key, t = self._od_shown
        if t == 'points':
            return '単木ポイント', None
        info = self._od_layer_shape(key, t)
        if info and info.get('shape') == 'grid':
            cell = info.get('cell')
            return 'メッシュ', (cell * cell / 10000 if cell else None)
        if self._od_is_stand_summary():
            return 'メッシュ', None
        return None, None

    def _od_record_footprint(self, key, rec, prefer=None):
        """統計と一緒に記録した、データのある範囲の形 (WKT, 範囲を作ったレイヤー名)。無ければ (None, None)。
        prefer（表示中のデータのレイヤー名）の範囲、次に基礎のデータ（メッシュ、メッシュの無いデータでは
        樹種ポリゴン）の範囲を優先する。"""
        base = self._od_base_lname(key, rec)
        stats = sorted((rec.get('stats') or {}).items(),
                       key=lambda kv: (kv[1].get('footprint_src', kv[0]) != prefer,
                                       kv[1].get('footprint_src', kv[0]) != base))
        for lname, st in stats:
            if st.get('footprint') and not self._od_stale_footprint(key, rec, lname, st):
                return st['footprint'], st.get('footprint_src', lname)
        return None, None

    def _od_stale_footprint(self, key, rec, lname, st):
        """単木ポイントの統計の、データのある範囲が、今の決まり（_od_footprint_src）と違うレイヤーで作られたか。
        メッシュの無いデータ（小山町 R1 など）で、以前は小班集計の範囲で作っていたもの。"""
        if lname != _ZIP_LAYERS['points'][3] or not st.get('footprint') or not self._od_no_mesh(key):
            return False
        return st.get('footprint_src') != self._od_footprint_src(key, 'points', rec)

    def _od_base_lname(self, key, rec):
        """番号のデータの範囲を表す基礎のデータのレイヤー名。メッシュ、メッシュの無いデータ（小山町 R1 など）では
        樹種ポリゴン（小班集計は集計済みのデータなので使わない）。取得していなければ None。"""
        no_mesh = self._od_no_mesh(key)
        for f in _SHAPE_FOLDERS:
            lname = _ZIP_LAYERS[f][3]
            if lname not in rec.get('layers', []):
                continue
            info = self._od_layer_shape(key, f)
            if info and info.get('shape') == 'grid':
                return lname
            if no_mesh and not _is_stand_summary(self._od_format(key, f)):
                return lname
        return None

    def _od_footprint_src(self, key, t, rec):
        """計画図との重なりに使う範囲を作るレイヤー。メッシュはそれ自身、単木ポイントは同じ GPKG の面のデータ
        （基礎のデータを優先。点からは範囲の形を作りにくいので、面のデータで代える）。"""
        if t != 'points':
            return _ZIP_LAYERS[t][3]
        base = self._od_base_lname(key, rec)
        if base:
            return base
        folders = [f for f in _SHAPE_FOLDERS if _ZIP_LAYERS[f][3] in rec.get('layers', [])]
        folders.sort(key=lambda f: (self._od_layer_shape(key, f) or {}).get('shape') != 'grid')
        return _ZIP_LAYERS[folders[0]][3] if folders else None

    # ------------------------------------------------------------------
    # データ全体の統計（何も選んでいないとき、表の場所に出す）
    # ------------------------------------------------------------------

    def _od_show_data_stats(self):
        """表示中のデータ（メッシュ・単木ポイント）全体の統計を表の場所に出す。
        統計は初回だけ別スレッドで求め、取得済みの記録に残して次からは読むだけにする。"""
        if not self._od_shown:
            return
        key, t = self._od_shown
        if t not in _ZIP_LAYERS:
            return
        lname = _ZIP_LAYERS[t][3]
        spec, cell_ha = self._od_stats_spec()
        if spec is None:
            return  # ポリゴンは統計を出さない
        shared = self._od_shared_dir()
        rec = self._od_load_index().get(key) if shared else None
        if not rec or not rec.get('gpkg'):
            return
        self.stack_od.setCurrentIndex(1)
        stats = (rec.get('stats') or {}).get(lname)
        if stats is not None and stats.get('v') != _StatsWorker._VERSION:
            stats = None  # 求め方が古い統計は求め直す
        if stats is not None and self._od_stale_footprint(key, rec, lname, stats):
            stats = None  # データのある範囲を、今の決まりと違うレイヤーで作った統計は求め直す
        # 計画図との重なりは同じ番号のデータで共通（どれか1つで求めてあれば使う）
        plan, has_plan, src, missing = None, False, '', None
        if stats is not None:
            plan, has_plan, src, missing = self._od_number_overlap(key, rec, shared)
        self.txt_od_rinso.setHtml(self._od_stats_html(spec, stats, plan, has_plan, src, missing))
        if stats is None:
            self._od_start_stats(key, os.path.join(shared, rec['gpkg']), lname,
                                 spec, cell_ha, self._od_footprint_src(key, t, rec))

    def _od_start_stats(self, key, gpkg, lname, spec, cell_ha, fp_src):
        running = getattr(self, '_od_stats_running', None)
        if running is None:
            running = self._od_stats_running = set()
        if (key, lname) in running:
            return
        running.add((key, lname))
        worker = _StatsWorker(key, gpkg, lname, spec, cell_ha, fp_src)
        # 終わるまで参照を持っておく（実行中の QThread が捨てられると QGIS ごと落ちる）
        _OD_ORPHANED_WORKERS.add(worker)
        worker.finished.connect(lambda w=worker: _OD_ORPHANED_WORKERS.discard(w))
        worker.finished_ok.connect(self._od_stats_done)
        worker.failed.connect(self._od_stats_failed)
        self._od_set_status(f'{self._od_shown_label()}の全体の統計を求めています…')
        worker.start()

    def _od_lname_label(self, key, lname):
        """GPKG のレイヤー名（県のフォルダの区分）を、画面に出す名前（メッシュ／ポリゴン／単木ポイント）にする。"""
        folder = next((t for t, v in _ZIP_LAYERS.items() if v[3] == lname), None)
        if folder in _SHAPE_FOLDERS:
            return self._od_shape_label(key, folder)
        return dict((k, label) for k, label in _FCDS_TYPES).get(folder, lname)

    def _od_shown_label(self):
        """表示中のデータの表示名（メッシュ（20m×20m）／小班集計／ポリゴン／単木ポイント／林相識別図）。"""
        if not self._od_shown:
            return ''
        key, t = self._od_shown
        if t in _SHAPE_FOLDERS:
            return self._od_shape_label(key, t)
        return dict((k, label) for k, label in _FCDS_TYPES).get(t, '')

    def _od_format(self, key, folder):
        """取得済みのフォルダ folder（_ZIP_LAYERS のキー）の樹種の列の形式。わからなければ None。"""
        if folder not in _ZIP_LAYERS:
            return None
        rec = self._od_load_index().get(key) if key else None
        fmt = ((rec or {}).get('formats') or {}).get(_ZIP_LAYERS[folder][3])
        if fmt is None:
            # まだ変換していないフォルダは、ZIP の中を見たときに列の名前から決めた形式
            fmt = (self._od_shapes_of(key)[0].get(folder) or {}).get('format')
        return fmt

    def _od_no_mesh(self, key):
        """解析範囲 key のデータにメッシュが無いか（ZIP の中のフォルダの形をすべて見て、格子のデータが無い）。
        小班集計・樹種ポリゴンの統計は、メッシュの無いデータ（小山町 R1 など）で、メッシュ＋計画図の
        代わりに出すもの。メッシュのあるデータでは、メッシュで同じことがわかるので出さない。"""
        shapes, complete = self._od_shapes_of(key)
        if not complete:
            return False
        known = [shapes[f] for f in _SHAPE_FOLDERS if shapes.get(f)]
        return bool(known) and all(i.get('shape') != 'grid' for i in known)

    def _od_shape_label(self, key, folder, info=None):
        """フォルダ folder のデータの表示名。メッシュの無いデータ（小山町 R1 など）のポリゴンは、
        県が小班ごとに集計したものを「小班集計」、それ以外を「樹種ポリゴン」とする。
        メッシュのあるデータでは、メッシュ（20m×20m）／ポリゴン。"""
        info = info or self._od_layer_shape(key, folder)
        if (info and info.get('shape') == 'grid') or not self._od_no_mesh(key):
            return _shape_label(info)
        return '小班集計' if _is_stand_summary(self._od_format(key, folder)) else '樹種ポリゴン'

    def _od_is_stand_summary(self):
        """表示中のデータが、メッシュの無いデータの、県が小班ごとに集計したポリゴン（小班集計）か。"""
        if not self._od_shown:
            return False
        key, t = self._od_shown
        if t not in _SHAPE_FOLDERS or not self._od_no_mesh(key):
            return False
        info = self._od_layer_shape(key, t)
        return not (info and info.get('shape') == 'grid') and _is_stand_summary(self._od_format(key, t))

    def _od_stats_done(self, key, lname, stats):
        getattr(self, '_od_stats_running', set()).discard((key, lname))
        if getattr(self, '_od_shutting_down', False) or sip.isdeleted(self.txt_od_rinso):
            return
        idx = self._od_load_index()
        if key in idx:
            idx[key].setdefault('stats', {})[lname] = stats
            self._od_save_index(idx)
        # まだ同じデータを表示していて、表が空（何も選んでいない）なら出し直す
        # （選んだ小班の範囲の統計を出しているときは、そのままにする）
        if (self._od_shown and self._od_shown[0] == key and self._od_attr is None
                and getattr(self, '_od_table_mode', None) != 'plan_stats'
                and _ZIP_LAYERS.get(self._od_shown[1], (None,) * 4)[3] == lname):
            self._od_show_data_stats()
            self._od_set_status(self._od_range_hint())

    def _od_stats_failed(self, key, lname, message):
        getattr(self, '_od_stats_running', set()).discard((key, lname))
        if getattr(self, '_od_shutting_down', False):
            return
        self._od_set_status(f'{self._od_shown_label()}の全体の統計を求められませんでした：{message}', warn=True)

    def _od_stats_html(self, spec, stats, plan, has_plan, src, missing):
        """spec：集計の決まり（'メッシュ'／'単木ポイント'）。"""
        out = ['<table style="border-collapse:collapse;width:100%;">',
               self._info_title_row(html.escape(f'データ全体の統計（{self._od_shown_label()}）'))]
        out += self._od_stats_rows(spec, stats, '求めています…（初回だけ時間がかかります）')
        out.append('</table>')
        title = f'計画図との重なり（{src}）' if src else '計画図との重なり'
        out += self._od_plan_overlap_html(title, plan, has_plan,
                                          '求めています…' if stats is None else missing)
        if self._od_is_stand_summary():
            out.append('<p style="color:gray;margin-top:8px;">県が小班ごとに集計した値（第1〜第3の樹種・林相）を'
                       '足し合わせています。</p>')
        out.append(f'<p style="color:gray;margin-top:8px;">{html.escape(self._od_range_hint())}。'
                   '地図で地物を選ぶと、その地物を表に出します。</p>')
        out += self._od_points_judgement_html(spec, stats)
        return ''.join(out)

    def _od_points_judgement_html(self, spec, stats=None):
        """単木ポイントが立木1本ごとのデータでないと判断したときの注意（統計の最後に赤字で出す）。
        判断はデータ全体の統計と一緒に求めた、同じ位置の重なりの数による。"""
        if spec != '単木ポイント':
            return []
        if stats is None or 'overlap' not in stats:
            key = self._od_shown[0] if self._od_shown else None
            rec = self._od_load_index().get(key) if key else None
            stats = ((rec or {}).get('stats') or {}).get(_ZIP_LAYERS['points'][3])
        ov = (stats or {}).get('overlap')
        n = (stats or {}).get('count') or 0
        if not ov or not n or ov.get('points', 0) < n * _StatsWorker._OVERLAP_RATIO:
            return []
        text = (f"解析判断結果（このプラグインによる判断）：この単木ポイントは、立木1本ごとのデータではないと判断しました。"
                f"同じ位置に樹種の違う点が重なっているところが {ov['places']:,} か所あります"
                f"（全 {n:,} 点のうち {ov['points']:,} 点、{ov['points'] / n:.0%}）。"
                f"1本の木を樹種ごとに計算した点が入っており、小班集計などを求めるための計算用のデータと見られます。"
                f"点の数・材積の合計は、実際の立木より多くなります。県の説明で確かめたものではありません。")
        return [f'<p style="color:#c00000;margin-top:8px;">{html.escape(text)}</p>']

    def _od_stats_rows(self, lname, stats, pending, show_area=True, per_ha=None):
        """統計の表の行（件数・面積・材積・本数・平均・樹種）。stats が None なら pending の文を出す。
        lname：集計の決まり（'メッシュ'／'単木ポイント'）。
        show_area=False：「メッシュデータの面積」を出さない（同じ広さを別の行で出しているとき）。
        per_ha：haあたり（ha材積・立木密度）の分母にする面積。None なら材積のある森林の面積で割る。"""
        row = self._od_info_row
        out = []
        if stats is None:
            out.append(row('—', pending))
        else:
            n = stats.get('count') or 0
            sums, avgs = stats.get('sum', {}), stats.get('avg', {})
            unit = stats.get('unit') or ('セル' if lname == 'メッシュ' else '本')
            out.append(row(f'{unit}数', f'{n:,} {unit}'))
            area = sums.get('面積_ha')
            # 面積の列の合計。メッシュの代わりに小班ごとの集計が入っているデータでは小班の面積の合計
            area_name = '小班集計データの面積' if unit == '小班' else f'{lname}データの面積'
            if area and show_area:
                out.append(row(area_name, f'{area:,.1f} ha'))
            # データ全体の統計では、haあたりの分母は対象の森林（材積の入っているところ）。土地全体の面積ではない
            forest = sums.get('森林面積')
            if forest:
                out.append(row('材積のある森林の面積', f'{forest:,.1f} ha'))
            vol = sums.get('合計材積', sums.get('単木材積'))
            if vol is not None:
                out.append(row('材積合計', f'{vol:,.0f} m³'))
            # 選んだ範囲の統計は、範囲の面積で割る（小班で見るときは小班の面積あたりが知りたい値。
            # 材積のある森林の面積で割ると、広葉樹ばかりの小班でも材積のある数セルの値になる）
            # データ全体の統計では、メッシュデータの面積（メッシュ全体）で割った値も並べる。厳密ではないが、
            # 選んだ範囲の統計（範囲の面積で割る）と同じ見方で比べられる
            if per_ha is not None:
                denoms = [('範囲の面積あたり', per_ha)]
            else:
                denoms = [('材積のある森林あたり', forest), (f'{area_name}あたり', area)]
            denoms = [(label, d) for label, d in denoms if d]
            if vol is not None:
                for label, d in denoms:
                    out.append(row(f'ha材積（{label}）', f'{vol / d:,.0f} m³/ha'))
            trees = sums.get('立木本数')
            if trees is not None:
                out.append(row('立木本数', f'{trees:,.0f} 本'))
                for label, d in denoms:
                    out.append(row(f'立木密度（{label}）', f'{trees / d:,.0f} 本/ha'))
            # 小班ごとの集計は、第1〜第3樹種・林相の平均を立木本数で重み付けして平均している
            cell = '立木本数による加重平均' if stats.get('avg_weighted') else f'材積のある{unit}の平均'
            labels = {'平均樹高': ('平均樹高', 'm', cell), '平均直径': ('平均直径', 'cm', cell),
                      '樹高': ('樹高', 'm', '平均'), '胸高直径': ('胸高直径', 'cm', '平均')}
            for col, val in avgs.items():
                if val is not None and col in labels:
                    label, u, note = labels[col]
                    out.append(row(label, f'{val:.1f} {u}（{note}）'))
            species = stats.get('species') or []
            if species and n:
                text = '、'.join(f'{name} {cnt:,}（{cnt / n:.0%}）' for name, cnt in species)
                # 小班ごとの集計は、小班の第1の樹種・林相で数える
                out.append(row('第1の樹種（小班数）' if unit == '小班' else f'樹種（{unit}数）', text))
        return out

    # ------------------------------------------------------------------
    # 計画図で選んだ小班の範囲の統計（表の場所に出す）
    # ------------------------------------------------------------------

    def _od_plan_selected_count(self):
        plan = self._od_range_layer()
        try:
            return plan.selectedFeatureCount() if plan is not None and not sip.isdeleted(plan) else 0
        except RuntimeError:
            return 0  # 計画図レイヤーが削除済み

    def _od_plan_mask_geoms(self, layer, rec):
        """選択中の小班のうち、このデータの範囲にかかるものの形（表示中のレイヤーの座標系）。
        データの範囲（統計と一緒に求めた形、無ければレイヤーの範囲）から先に小班を絞るので、
        計画図の全件を選んでいても、読むのは範囲の中の小班だけになる。"""
        from qgis.core import QgsCoordinateTransform
        plan = self._od_range_layer()  # 計画図レイヤー、または集計範囲に選んだレイヤー
        selected = set(plan.selectedFeatureIds())
        key, t = self._od_shown
        wkt, _src = self._od_record_footprint(key, rec, _ZIP_LAYERS.get(t, (None,) * 4)[3])
        fp = QgsGeometry.fromWkt(wkt) if wkt else None  # 表示中のレイヤーと同じ座標系
        to_plan = to_layer = None
        if plan.crs() != layer.crs():
            to_plan = QgsCoordinateTransform(layer.crs(), plan.crs(), QgsProject.instance())
            to_layer = QgsCoordinateTransform(plan.crs(), layer.crs(), QgsProject.instance())
        engine = None
        fp_layer = QgsGeometry(fp) if fp is not None and not fp.isEmpty() else None
        if fp_layer is not None:
            if to_plan is not None:
                fp.transform(to_plan)
            bbox = fp.boundingBox()
            engine = QgsGeometry.createGeometryEngine(fp.constGet())
            engine.prepareGeometry()
        else:
            bbox = layer.extent()
            if to_plan is not None:
                bbox = to_plan.transformBoundingBox(bbox)
        req = QgsFeatureRequest().setNoAttributes()
        # 選んだ小班が少なければ選んだものだけ、多ければ範囲の中の小班から選んだものを拾う
        if len(selected) <= 2000:
            req.setFilterFids(list(selected))
            feats = (f for f in plan.getFeatures(req) if bbox.intersects(f.geometry().boundingBox()))
        else:
            req.setFilterRect(bbox)
            feats = (f for f in plan.getFeatures(req) if f.id() in selected)
        out = []
        for f in feats:
            g = f.geometry()
            if g is None or g.isEmpty():
                continue
            if engine is not None and not engine.intersects(g.constGet()):
                continue
            g = QgsGeometry(g)
            if to_layer is not None:
                g.transform(to_layer)
            out.append(g)
        # 全件を選んでいるか（件数ではなく「計画図の全体」と書くため）
        whole = len(selected) >= plan.featureCount()
        return out, whole, fp_layer

    def _od_show_plan_stats(self, layer):
        """計画図で選んだ小班の範囲にある、表示中のデータの統計を表の場所に出す（集計は別スレッド）。"""
        self._od_table_mode = 'plan_stats'
        key, t = self._od_shown
        lname = _ZIP_LAYERS[t][3]
        shared = self._od_shared_dir()
        rec = self._od_load_index().get(key) if shared else None
        self.stack_od.setCurrentIndex(1)
        if not rec or not rec.get('gpkg'):
            self.txt_od_rinso.setHtml('')
            return
        try:
            geoms, whole, fp = self._od_plan_mask_geoms(layer, rec)
        except RuntimeError:
            return  # 計画図レイヤーが削除済み
        gen = self._od_plan_gen
        spec, cell_ha = self._od_stats_spec()  # ポリゴンは統計を求めず、小班の中の地物を表に出す
        self._od_plan_ctx = (gen, spec, whole, bool(geoms))
        # ポリゴンは統計を出さず、見つけた地物を表に出す（見つけるまで表の場所は空にしておく）
        self.txt_od_rinso.setHtml(self._od_plan_stats_html(None) if spec else '')
        if not geoms:
            self._od_set_status('選択中の範囲は、このデータの範囲にかかりません')
            return
        self._od_set_status('選択中の範囲の統計を求めています…' if spec
                            else '選択中の小班の中にある地物を探しています…')
        box = self._od_union_bbox(geoms)
        worker = _PlanStatsWorker(
            gen, os.path.join(shared, rec['gpkg']), lname, [bytes(g.asWkb()) for g in geoms],
            (box.xMinimum(), box.yMinimum(), box.xMaximum(), box.yMaximum()),
            bytes(fp.asWkb()) if fp is not None else None, spec, cell_ha,
            inner_points=self._od_is_stand_summary())
        # 終わるまで参照を持っておく（実行中の QThread が捨てられると QGIS ごと落ちる）
        _OD_ORPHANED_WORKERS.add(worker)
        worker.finished.connect(lambda w=worker: _OD_ORPHANED_WORKERS.discard(w))
        worker.finished_ok.connect(self._od_plan_stats_done)
        worker.failed.connect(self._od_plan_stats_failed)
        worker.progress.connect(self._od_plan_stats_progress)
        self._od_plan_worker = worker
        self.bar_od_progress.setValue(0)
        self.bar_od_progress.setFormat('%p%')
        self._od_progress_timer.start()
        worker.start()

    def _od_show_species_plan_stats(self, layer):
        """計画図で選んだ小班の範囲の、林相（樹種ポリゴン）ごとの面積と、同じ GPKG の単木ポイントの
        本数・材積などを、メッシュの選択中の範囲の統計と同じ形で表の場所に出す（集計は別スレッド）。"""
        self._od_table_mode = 'plan_stats'
        key, t = self._od_shown
        shared = self._od_shared_dir()
        rec = self._od_load_index().get(key) if shared else None
        self.stack_od.setCurrentIndex(1)
        if not rec or not rec.get('gpkg'):
            self.txt_od_rinso.setHtml('')
            return
        try:
            geoms, whole, _fp = self._od_plan_mask_geoms(layer, rec)
        except RuntimeError:
            return  # 計画図レイヤーが削除済み
        gen = self._od_plan_gen
        point_lname = _ZIP_LAYERS['points'][3]
        has_points = point_lname in rec.get('layers', [])
        self._od_plan_ctx = (gen, 'species', whole, bool(geoms))
        self.txt_od_rinso.setHtml(self._od_species_plan_html(None, has_points))
        if not geoms:
            self._od_set_status('選択中の範囲は、このデータの範囲にかかりません')
            return
        self._od_set_status('選択中の範囲の統計を求めています…')
        box = self._od_union_bbox(geoms)
        self._od_start_species_worker(_SpeciesPlanWorker(
            gen, os.path.join(shared, rec['gpkg']), _ZIP_LAYERS[t][3], point_lname if has_points else None,
            [bytes(g.asWkb()) for g in geoms],
            (box.xMinimum(), box.yMinimum(), box.xMaximum(), box.yMaximum()), self._od_points_match(rec)))

    @staticmethod
    def _od_points_match(rec):
        """単木ポイントの重なりを数えてあれば、その判断（点の樹種と林相が合うものだけを数えるか）。
        無ければ None（集計のときに数える）。"""
        stats = rec.get('stats') or {}
        pst = stats.get(_ZIP_LAYERS['points'][3])
        if pst and pst.get('v') == _StatsWorker._VERSION and pst.get('overlap') is not None:
            n = pst.get('count') or 0
            return bool(n and pst['overlap'].get('points', 0) >= n * _StatsWorker._OVERLAP_RATIO)
        # 樹種ポリゴン全体の統計を出したときに決めた判断（無いと、小班を選ぶたびに単木ポイント全体の
        # 重なりを数え直すことになり、数百万点では選ぶたびに数秒かかる）
        sst = stats.get(_ZIP_LAYERS['species'][3])
        if sst and sst.get('v') == _StatsWorker._VERSION and sst.get('has_points'):
            match = ((sst.get('species') or {}).get('points') or {}).get('match')
            if match is not None:
                return bool(match)
        return None

    def _od_show_species_data_stats(self):
        """樹種ポリゴン（メッシュの無いデータで、メッシュの代わりのもの）全体の統計を、メッシュと同じく
        何も選んでいないときに表の場所に出す。林相ごとの面積と、同じ GPKG の単木ポイントの本数・材積など。
        初回だけ別スレッドで求め、取得済みの記録に残して次からは読むだけにする
        （単木ポイントをあとから取得したときは求め直す）。"""
        key, t = self._od_shown
        shared = self._od_shared_dir()
        rec = self._od_load_index().get(key) if shared else None
        self.stack_od.setCurrentIndex(1)
        if not rec or not rec.get('gpkg'):
            self.txt_od_rinso.setHtml('')
            return
        lname = _ZIP_LAYERS[t][3]
        point_lname = _ZIP_LAYERS['points'][3]
        has_points = point_lname in rec.get('layers', [])
        gen = self._od_plan_gen
        self._od_plan_ctx = (gen, 'species_data', True, True)
        st = (rec.get('stats') or {}).get(lname)
        if (st and st.get('v') == _StatsWorker._VERSION and st.get('species') is not None
                and st.get('has_points') == has_points):
            self.txt_od_rinso.setHtml(self._od_species_data_html(st['species'], has_points))
            self._od_set_status(self._od_range_hint())
            return
        self.txt_od_rinso.setHtml(self._od_species_data_html(None, has_points))
        self._od_set_status(f'{self._od_shown_label()}の全体の統計を求めています…')
        self._od_start_species_worker(_SpeciesPlanWorker(
            gen, os.path.join(shared, rec['gpkg']), lname, point_lname if has_points else None,
            None, None, self._od_points_match(rec)))

    def _od_start_species_worker(self, worker):
        # 終わるまで参照を持っておく（実行中の QThread が捨てられると QGIS ごと落ちる）
        _OD_ORPHANED_WORKERS.add(worker)
        worker.finished.connect(lambda w=worker: _OD_ORPHANED_WORKERS.discard(w))
        worker.finished_ok.connect(self._od_plan_stats_done)
        worker.failed.connect(self._od_plan_stats_failed)
        worker.progress.connect(self._od_plan_stats_progress)
        self._od_plan_worker = worker
        self.bar_od_progress.setValue(0)
        self.bar_od_progress.setFormat('%p%')
        self._od_progress_timer.start()
        worker.start()

    def _od_species_data_html(self, stats, has_points):
        """樹種ポリゴン全体の統計（メッシュのデータ全体の統計にあたるもの）。"""
        row = self._od_info_row
        out = ['<table style="border-collapse:collapse;width:100%;">',
               self._info_title_row(html.escape(f'データ全体の統計（{self._od_shown_label()}）'))]
        if stats is None:
            out.append(row('林相のある面積', '求めています…（初回だけ時間がかかります）'))
        else:
            out.append(row('林相のある面積', f"約 {stats.get('covered_ha') or 0:,.1f} ha"))
            out += self._od_species_rows(stats, has_points)
        out.append('</table>')
        key = self._od_shown[0] if self._od_shown else None
        shared = self._od_shared_dir()
        rec = self._od_load_index().get(key) if key and shared else None
        if stats is not None and rec:
            plan, has_plan, src, missing = self._od_number_overlap(key, rec, shared)
            title = f'計画図との重なり（{src}）' if src else '計画図との重なり'
            out += self._od_plan_overlap_html(title, plan, has_plan, missing)
        else:
            out += self._od_plan_overlap_html('計画図との重なり', None, False, '求めています…')
        if stats is not None:
            note = (f'林相の面積は、樹種ポリゴンを約 {stats.get("res", 0):.1f}m の細かさの画像に焼き付けて'
                    '数えたおおよその値です。')
            note += self._od_species_points_note(stats, has_points)
            out.append(f'<p style="color:gray;margin-top:8px;">{html.escape(note)}</p>')
        out.append(f'<p style="color:gray;margin-top:8px;">{html.escape(self._od_range_hint())}。'
                   '地図で地物を選ぶと、その地物を表に出します。</p>')
        return ''.join(out)

    @staticmethod
    def _od_species_points_note(stats, has_points):
        """樹種ポリゴンの統計の、単木ポイントの数え方の注意。"""
        pts = (stats or {}).get('points') or {}
        note = ''
        if pts.get('match'):
            note += (f'単木ポイントは立木1本ごとのデータではないと判断したため（解析判断結果）、'
                     f'点の樹種と林相が合うものだけを数えています（合わない {pts.get("dropped", 0):,} 点は除外）。')
        if not has_points:
            note += '同じ番号の単木ポイントを取得すると、本数・材積も出します。'
        return note

    def _od_species_plan_html(self, stats, has_points):
        """樹種ポリゴン＋計画図の統計。メッシュの選択中の範囲の統計と同じ行に、林相ごとの面積を足す。
        has_points：同じ GPKG に単木ポイントがあるか（あれば本数・材積・樹高・直径を出す）。"""
        _gen, _kind, whole, n_in = self._od_plan_ctx
        row = self._od_info_row
        scope = f'{self._od_range_word()}の全体' if whole else '選択中の範囲'
        out = ['<table style="border-collapse:collapse;width:100%;">',
               self._info_title_row(html.escape(f'{scope}の統計（{self._od_shown_label()}）'))]
        if not n_in:
            out.append(row('このデータにかかる部分', 'ありません'))
        elif stats is None:
            out.append(row('このデータにかかる部分', '求めています…'))
        else:
            # このデータにかかる部分＝選んだ範囲のうち林相（樹種ポリゴン）のある部分。haあたりの分母もこれにする
            area = stats.get('covered_ha') or 0
            out.append(row('このデータにかかる部分', f'約 {area:,.1f} ha'))
            rest = (stats.get('area_ha') or 0) - area
            if rest >= 0.01:
                out.append(row('選んだ範囲のうち林相の無い部分', f'約 {rest:,.2f} ha'))
            out += self._od_species_rows(stats, has_points)
        out.append('</table>')
        if n_in and stats is not None:  # 求めているあいだは、細かさがまだ決まっていないので出さない
            unit = '小班' if self._od_custom_range_layer() is None else '地物'
            note = (f'林相の面積は、選んだ{unit}と樹種ポリゴンを約 '
                    f'{(stats or {}).get("res", 0):.1f}m の細かさの画像に重ねて数えたおおよその値です。'
                    f'単木ポイントは、点の位置が選んだ{unit}の中にあるものを数えています。')
            note += self._od_species_points_note(stats, has_points)
            out.append(f'<p style="color:gray;margin-top:8px;">{html.escape(note)}</p>')
        out.append('<p style="color:gray;margin-top:8px;">地図で地物を選ぶと、その地物を表に出します。</p>')
        return ''.join(out)

    def _od_species_rows(self, stats, has_points):
        """樹種ポリゴンの統計の行（単木ポイントの本数・材積・樹高・直径・樹種、林相ごとの面積と ha 材積）。
        haあたりの分母は、林相（樹種ポリゴン）のある面積。"""
        row = self._od_info_row
        area = stats.get('covered_ha') or 0
        out = []
        pts = stats.get('points')
        if pts and pts.get('by'):
            by = pts['by']
            n = sum(b[0] for b in by.values())
            vol = sum(b[1] for b in by.values())
            hs, hn = sum(b[2] for b in by.values()), sum(b[3] for b in by.values())
            ds, dn = sum(b[4] for b in by.values()), sum(b[5] for b in by.values())
            out.append(row('本数（単木ポイント）', f'{n:,} 本'))
            out.append(row('材積合計', f'{vol:,.0f} m³'))
            if area:
                out.append(row('ha材積（範囲の面積あたり）', f'{vol / area:,.0f} m³/ha'))
                out.append(row('立木密度（範囲の面積あたり）', f'{n / area:,.0f} 本/ha'))
            if hn:
                out.append(row('樹高', f'{hs / hn:.1f} m（平均）'))
            if dn:
                out.append(row('胸高直径', f'{ds / dn:.1f} cm（平均）'))
            if n:
                ranked = sorted(by.items(), key=lambda x: -x[1][0])
                text = '、'.join(f'{name} {b[0]:,}（{b[0] / n:.0%}）' for name, b in ranked)
                out.append(row('樹種（本数）', text))
        elif has_points:
            out.append(row('本数（単木ポイント）', '0 本'))
        # 林相ごとの面積（スギ・ヒノキ以外の広葉樹林・竹林なども、樹種ポリゴンから出す）
        rinso = stats.get('rinso') or []
        if rinso and area:
            text = '、'.join(f'{name} {ha:,.2f} ha（{ha / area:.0%}）' for name, ha in rinso)
            out.append(row('林相（面積）', text))
            by = (pts or {}).get('by') or {}
            for name, ha in rinso:
                b = by.get(name)
                if b and ha > 0:
                    out.append(row(f'ha材積（{name}の林相の面積あたり）', f'{b[1] / ha:,.0f} m³/ha'))
        return out

    def _od_plan_stats_progress(self, gen, pct, text):
        ctx = getattr(self, '_od_plan_ctx', None)
        if (getattr(self, '_od_shutting_down', False) or ctx is None or ctx[0] != gen
                or sip.isdeleted(self.bar_od_progress)):
            return
        self.bar_od_progress.setValue(pct)
        self.bar_od_progress.setToolTip(text)
        what = ('データ全体の統計を求めています' if ctx[1] == 'species_data'
                else '選択中の範囲の統計を求めています' if ctx[1] else '選択中の小班の中にある地物を探しています')
        self._od_set_status(f'{what}…（{text}）')

    def _od_hide_progress(self):
        bar = getattr(self, 'bar_od_progress', None)
        if bar is None or sip.isdeleted(bar):
            return
        timer = getattr(self, '_od_progress_timer', None)
        if timer is not None and not sip.isdeleted(timer):
            timer.stop()
        bar.setVisible(False)

    @staticmethod
    def _od_union_bbox(geoms):
        box = QgsGeometry(geoms[0]).boundingBox()
        for g in geoms[1:]:
            box.combineExtentWith(g.boundingBox())
        return box

    def _od_cancel_plan_stats(self):
        worker = getattr(self, '_od_plan_worker', None)
        if worker is not None:
            worker.cancelled = True
            self._od_plan_worker = None
        self._od_hide_progress()

    def _od_plan_stats_done(self, gen, stats):
        ctx = getattr(self, '_od_plan_ctx', None)
        if (getattr(self, '_od_shutting_down', False) or ctx is None or ctx[0] != gen
                or sip.isdeleted(self.txt_od_rinso)):
            return
        self._od_plan_worker = None
        self._od_hide_progress()
        if 'fids' in stats:
            layer = self._od_shown_layer()
            if layer is not None:
                self._od_build_table(layer, stats['fids'], 'plan')
            return
        if ctx[1] == 'species_data':
            # 樹種ポリゴン全体の統計：取得済みの記録に残す（計画図との重なりの範囲の形もここから使う）
            key, t = self._od_shown
            idx = self._od_load_index()
            rec = idx.get(key) or {}
            has_points = _ZIP_LAYERS['points'][3] in rec.get('layers', [])
            fp = stats.pop('footprint', None)
            fp_src = stats.pop('footprint_src', None)
            if key in idx:
                entry = {'v': _StatsWorker._VERSION, 'species': stats, 'has_points': has_points}
                if fp:
                    entry.update(footprint=fp, footprint_src=fp_src)
                idx[key].setdefault('stats', {})[_ZIP_LAYERS[t][3]] = entry
                self._od_save_index(idx)
            self.txt_od_rinso.setHtml(self._od_species_data_html(stats, has_points))
            self._od_set_status(self._od_range_hint())
            return
        if ctx[1] == 'species':
            rec = self._od_load_index().get(self._od_shown[0]) if self._od_shown else None
            has_points = _ZIP_LAYERS['points'][3] in (rec or {}).get('layers', [])
            self.txt_od_rinso.setHtml(self._od_species_plan_html(stats, has_points))
        else:
            self.txt_od_rinso.setHtml(self._od_plan_stats_html(stats))
        self._od_set_status(f'{self._od_range_word()}の全体の統計' if ctx[2] else '選択中の範囲の統計')

    def _od_plan_stats_failed(self, gen, message):
        ctx = getattr(self, '_od_plan_ctx', None)
        if getattr(self, '_od_shutting_down', False) or ctx is None or ctx[0] != gen:
            return
        self._od_plan_worker = None
        self._od_hide_progress()
        what = 'データ全体の統計' if ctx[1] == 'species_data' else '選択中の範囲の統計'
        self._od_set_status(f'{what}を求められませんでした：{message}', warn=True)

    def _od_plan_stats_html(self, stats):
        _gen, lname, whole, n_in = self._od_plan_ctx  # lname：集計の決まり（'メッシュ'／'単木ポイント'／None）
        row = self._od_info_row
        scope = f'{self._od_range_word()}の全体' if whole else '選択中の範囲'
        out = ['<table style="border-collapse:collapse;width:100%;">',
               self._info_title_row(html.escape(f'{scope}の統計（{self._od_shown_label()}）'))]
        # 小班の数は出さない（同じ場所に枝番・整理番号違いの小班が重なっていることがあり、
        # 数えると場所としての広さと合わない）。広さは面積で出す
        if not n_in:
            out.append(row('このデータにかかる部分', 'ありません'))
        elif stats is None:
            out.append(row('このデータにかかる部分', '求めています…'))
        else:
            out.append(row('このデータにかかる部分', f"約 {stats.get('area_ha', 0):,.1f} ha"))
        if n_in:
            out += self._od_stats_rows(lname, stats, '求めています…', show_area=False,
                                       per_ha=(stats or {}).get('area_ha'))
        out.append('</table>')
        if n_in and self._od_is_stand_summary():
            note = ('小班集計の面の内側の点が、選んだ小班の中にあるものを、小班ごとまるごと集計しています'
                    '（1つの小班が複数の面に分かれているものは、それぞれの面で振り分け）。')
            if stats is not None and stats.get('approx'):
                note += f'点の位置は約 {stats.get("res", 0):.1f}m の細かさで見たおおよそのものです。'
            out.append(f'<p style="color:gray;margin-top:8px;">{html.escape(note)}</p>')
            caution = ('小班集計の形は、計測したときの森林計画図の小班です。その後に計画図の小班が変わったところ'
                       '（小班が無くなった・番号や形が変わった）では、選んだ小班と小班集計がずれることがあります。')
            out.append(f'<p style="color:#c00000;margin-top:4px;">{html.escape(caution)}</p>')
        elif n_in:
            what = 'セル' if lname == 'メッシュ' else '地物'
            unit = '小班' if self._od_custom_range_layer() is None else '選んだ地物'
            note = (f'{what}の中心が{unit}の中にあるものを集計しています（境界の{what}は中心の位置で振り分け）。')
            if stats is not None and stats.get('approx'):
                note += f'中心の位置は約 {stats.get("res", 0):.1f}m の細かさで見たおおよそのものです。'
            out.append(f'<p style="color:gray;margin-top:8px;">{html.escape(note)}</p>')
        out.append('<p style="color:gray;margin-top:8px;">地図で地物を選ぶと、その地物を表に出します。</p>')
        out += self._od_points_judgement_html(lname)
        return ''.join(out)

    # ------------------------------------------------------------------
    # 属性テーブル（表示中のレイヤー）
    # ------------------------------------------------------------------

    def _od_drop_attr(self):
        """属性テーブルの部品（選択モデル・フィルタ・モデル・キャッシュ）を表から外して破棄する。
        外すだけだと、地図の合図につながったまま残り、レイヤーの削除後に落ちる原因になる。"""
        self.tbl_od.setModel(None)
        parts = self._od_attr
        self._od_attr = None
        if not parts:
            return
        cache, model, filt, sel = parts
        for obj in (sel, filt, model, cache):
            if obj is not None and not sip.isdeleted(obj):
                sip.delete(obj)

    def _od_shown_layer(self):
        layer = getattr(self, '_od_layer', None)
        if layer is None:
            return None
        try:
            return layer if layer.isValid() else None
        except RuntimeError:
            return None  # 削除済み

    def _od_set_attr_layer(self, layer):
        """表示中のレイヤーを切り替える（None で切り離す）。表の中身は計画図の選択で決まる。"""
        old = self._od_shown_layer()
        if old is not None:
            try:
                old.selectionChanged.disconnect(self._od_on_layer_selection)
            except (TypeError, RuntimeError):
                pass  # 未接続・削除済みは想定内
        self._od_drop_attr()
        self._od_layer = layer
        if layer is None:
            self._od_update_range_enabled()
            return
        self._od_layer_is_grid = self._od_is_grid_layer()
        self._od_layer_is_species = self._od_is_species_polygon()
        self._od_update_range_enabled()
        layer.willBeDeleted.connect(lambda: self._od_set_attr_layer(None))
        # 地図での選択が変わったら表を出し直す（表の行選択とは連動させない）
        layer.selectionChanged.connect(self._od_on_layer_selection)
        self._od_refresh_table()

    def _od_is_grid_layer(self):
        """計画図の選択で絞るレイヤーか。統計を出すデータ（メッシュ・単木ポイント）は絞り、
        それ以外（ポリゴン）は全件を表に出す。メッシュかどうかは統計と同じ判定（データの形）で決める。
        小班集計も、メッシュと同じく計画図で選んだ小班で絞って統計を出す。"""
        spec, _cell_ha = self._od_stats_spec()
        return spec is not None

    def _od_is_species_polygon(self):
        """表示中のデータが、メッシュの無いデータの、樹種の列のあるポリゴン（小班集計でない＝樹種ポリゴン）か。
        計画図で小班を選ぶと、その範囲の林相ごとの面積（と単木ポイントの本数・材積）を出す。
        メッシュのあるデータでは、メッシュ＋計画図で同じことがわかるので出さない（表だけ）。"""
        if not self._od_shown:
            return False
        key, t = self._od_shown
        if t not in _SHAPE_FOLDERS or not self._od_no_mesh(key) or self._od_is_stand_summary():
            return False
        info = self._od_layer_shape(key, t)
        return not (info and info.get('shape') == 'grid') and bool(self._od_format(key, t))

    def _od_follows_plan(self):
        """計画図の小班の選択に応じて、表の場所を出し直すレイヤーか（メッシュ・単木ポイント・小班集計・樹種ポリゴン）。"""
        return getattr(self, '_od_layer_is_grid', True) or getattr(self, '_od_layer_is_species', False)

    # ------------------------------------------------------------------
    # 集計範囲（選択中の範囲の統計に使うレイヤー）
    # ------------------------------------------------------------------

    _OD_RANGE_TIP = ('選択中の範囲の統計に使うレイヤー。既定は計画図レイヤー。\n'
                     '測量の区域など、独自作成のポリゴンレイヤーで集計し統計を表示する。\n'
                     'gpkg・shp のレイヤーが選択できる。')

    def _od_fill_range(self):
        """「集計範囲」の選択肢を作り直す。先頭は計画図レイヤー、その下に計画図でない（KEY1 の列の無い）
        gpkg・shp のポリゴンレイヤーを、レイヤーパネルの並びで出す。前に選んでいたものは保つ。"""
        from qgis.core import Qgis
        combo = getattr(self, 'combo_od_range', None)
        if combo is None or sip.isdeleted(combo):
            return
        prev = combo.currentData() or ''
        items = [('計画図レイヤー', '')]
        for layer in self._iter_selectable_layers():
            if not isinstance(layer, QgsVectorLayer) or not layer.isValid():
                continue
            if layer.geometryType() != Qgis.GeometryType.Polygon:
                continue
            src = layer.source().lower()
            if ('.gpkg' not in src and '.shp' not in src) or layer.fields().indexOf('KEY1') >= 0:
                continue
            if layer.name().startswith('fcloud_') or 'fcapital_data_shizuoka' in src:
                continue  # このプラグインが表示したレイヤー
            items.append((layer.name(), layer.id()))
        combo.blockSignals(True)
        combo.clear()
        for text, data in items:
            combo.addItem(text, data)
        i = combo.findData(prev)
        combo.setCurrentIndex(i if i >= 0 else 0)
        combo.blockSignals(False)
        cur = combo.currentData() or ''
        if cur != prev or (cur and getattr(self, '_od_range_watched', None) is None):
            # 前に選んでいたレイヤーが無くなった・パネルを閉じて選択の合図が外れている
            self._od_on_range_changed()

    def _od_range_applies(self):
        """集計範囲が使えるか。集計範囲は、選択中の範囲の統計で小班を選ぶ代わりに、別のレイヤーの地物で
        範囲を選ぶもの。表示中のデータが、選んだ範囲の形で集計する統計（メッシュ・単木ポイント・樹種ポリゴン）を
        出すときだけ使える。小班ごとの集計（小班集計）、統計を出さないデータ（ポリゴン・林相識別図）、
        何も表示していないときは使えない。"""
        if self._od_shown_layer() is None or self._od_is_stand_summary():
            return False
        return self._od_is_grid_layer() or self._od_is_species_polygon()

    def _od_custom_range_layer(self):
        """集計範囲に選んでいる、計画図でないレイヤー。計画図レイヤーを選んでいるとき・集計範囲が使えないときは None。"""
        combo = getattr(self, 'combo_od_range', None)
        if combo is None or sip.isdeleted(combo) or not self._od_range_applies():
            return None
        lid = combo.currentData()
        layer = QgsProject.instance().mapLayer(lid) if lid else None
        try:
            return layer if layer is not None and layer.isValid() else None
        except RuntimeError:
            return None  # 削除済み

    def _od_range_layer(self):
        """選択中の範囲の統計に使うレイヤー（集計範囲に選んだレイヤー、無ければ計画図レイヤー）。"""
        return self._od_custom_range_layer() or self._connected_layer

    def _od_range_word(self):
        """範囲のレイヤーの呼び方（画面の文に使う）。"""
        return '集計範囲' if self._od_custom_range_layer() is not None else '計画図'

    def _od_range_hint(self):
        """範囲の選び方の案内。"""
        custom = self._od_custom_range_layer()
        if custom is not None:
            return f'集計範囲のレイヤー（{custom.name()}）で地物を選ぶと、その範囲の統計を出します'
        return '計画図レイヤーで小班を選択すると、その小班の範囲の統計を出します'

    def _od_on_range_changed(self):
        """集計範囲のレイヤーを切り替えた。選択の合図をつなぎ替え、表の場所を出し直す。"""
        old = getattr(self, '_od_range_watched', None)
        if old is not None:
            try:
                if not sip.isdeleted(old):
                    old.selectionChanged.disconnect(self._od_on_range_selection)
            except (TypeError, RuntimeError):
                pass  # 未接続・削除済みは想定内
        self._od_range_watched = None
        combo = getattr(self, 'combo_od_range', None)
        lid = combo.currentData() if combo is not None and not sip.isdeleted(combo) else None
        layer = QgsProject.instance().mapLayer(lid) if lid else None
        if layer is not None:
            layer.selectionChanged.connect(self._od_on_range_selection)
            self._od_range_watched = layer
        self._od_apply_range_selection_color()
        if self.cloud_tab.currentIndex() == _TAB_INDEX and self._od_shown_layer() is not None:
            self._od_refresh_table()
            self._od_render_left()

    def _od_on_range_selection(self, *_args):
        """集計範囲に選んだレイヤーの選択が変わった（計画図の小班の選択と同じに扱う）。"""
        if self._od_custom_range_layer() is not None:
            self._od_on_plan_selection(from_range=True)

    def _od_update_range_enabled(self):
        """集計範囲が使えないとき（_od_range_applies）は、選べなくする。"""
        combo = getattr(self, 'combo_od_range', None)
        if combo is None or sip.isdeleted(combo):
            return
        combo.setEnabled(self._od_range_applies())
        self._od_apply_range_selection_color()

    def _od_apply_range_selection_color(self):
        """集計範囲に選んだレイヤーの選択の色を、計画図レイヤーと同じ色にする（パネルを開いているあいだだけ）。
        前に変えたレイヤー（選び直した・計画図レイヤーに戻した・小班集計の表示中）は元に戻す。"""
        custom = self._od_custom_range_layer()
        prev = getattr(self, '_od_range_color_id', None)
        if prev and (custom is None or custom.id() != prev):
            self._undo_selection_color(prev)
            self._od_range_color_id = None
        if custom is not None and self.isVisible():
            self._override_selection_color(custom, self._plugin_selection_color())
            self._od_range_color_id = custom.id()

    def _od_restore_range_selection_color(self):
        """集計範囲のレイヤーの選択の色を元に戻す（パネルを隠す・閉じるとき）。"""
        prev = getattr(self, '_od_range_color_id', None)
        if prev:
            self._undo_selection_color(prev)
        self._od_range_color_id = None

    def _od_refresh_table(self):
        """選んだものを表の場所に出す。
        メッシュ・単木ポイント：地図から直接選んだ地物は表に、計画図で選んだ小班はその範囲の統計にする
        （後から選んだほうを出す）。どちらも無ければデータ全体の統計を出す。
        樹種ポリゴン（メッシュの無いデータの、メッシュの代わり）：メッシュと同じ。
        ポリゴン：地図で選んだ地物を表に出す。何も選んでいなければ全件。"""
        layer = self._od_shown_layer()
        self._od_table_fid = None
        self._od_table_mode = None     # 表の場所：'direct'＝直接選んだ地物の表、'plan_stats'＝小班の範囲の統計
        # 選び直したら、前の選択で求めている統計は要らない
        self._od_plan_gen = getattr(self, '_od_plan_gen', 0) + 1
        self._od_cancel_plan_stats()
        self._od_drop_attr()
        if layer is None:
            return
        grid = getattr(self, '_od_layer_is_grid', True)
        if grid:
            plan_sel = self._od_plan_selected_count()
            direct = list(layer.selectedFeatureIds())
            # 両方あれば後から選んだほう（_od_table_source）を出す
            if direct and (not plan_sel or getattr(self, '_od_table_source', None) == 'direct'):
                fids = direct
                self._od_table_mode = 'direct'
            elif plan_sel:
                self._od_show_plan_stats(layer)
                return
            else:
                # 選択が無くなったら、前の選択の範囲の統計を消してから全体の表示に戻す
                # （全体の統計を出せないデータでは、表の場所は空になる）
                self.txt_od_rinso.clear()
                self.stack_od.setCurrentIndex(0)
                self._od_set_status(self._od_range_hint())
                self._od_show_data_stats()  # 何も選んでいないときは、データ全体の統計を出す
                return
        else:
            # ポリゴンは森林簿タブと同じく、地図で選んだ地物だけを表に出す。何も選んでいなければ全件。
            # 樹種ポリゴンは、計画図で小班を選んでいれば（後から選んだほうが小班なら）その範囲の統計を出す
            direct = list(layer.selectedFeatureIds())
            if (getattr(self, '_od_layer_is_species', False) and self._od_plan_selected_count()
                    and not (direct and getattr(self, '_od_table_source', None) == 'direct')):
                self._od_show_species_plan_stats(layer)
                return
            if getattr(self, '_od_layer_is_species', False) and not direct:
                # 樹種ポリゴンはメッシュの代わりなので、何も選んでいなければメッシュと同じくデータ全体の統計を出す
                self.txt_od_rinso.clear()
                self._od_set_status(self._od_range_hint())
                self._od_show_species_data_stats()
                return
            fids = direct or None
            self._od_table_mode = 'direct' if direct else None
        self._od_build_table(layer, fids, self._od_table_mode)

    def _od_build_table(self, layer, fids, mode):
        """表示中のレイヤーの属性の表を作る。fids が None なら全件。
        mode：'direct'＝地図で直接選んだ地物、'plan'＝選んだ小班の中にある地物（統計を出さないデータ）。"""
        self._od_table_mode = mode
        canvas = self.iface.mapCanvas()
        grid = fids is not None
        # 読み込み中は画面が止まるので、先に件数を出して描き直しておく（固まったように見せない）。
        # 描き直しだけにし、操作は受け付けない（読み込みの途中で表を作り直されないように）
        total = len(fids) if grid else layer.featureCount()
        self._od_set_status(f'{layer.name()}を読み込み中…（{total:,} 件）')
        from qgis.PyQt.QtCore import QEventLoop
        from qgis.PyQt.QtWidgets import QApplication
        QApplication.processEvents(QEventLoop.ProcessEventsFlag.ExcludeUserInputEvents)
        # 表に要るのは属性だけなので形状は持たない（大量の地物でも軽くする）。
        # 行を選んだときのハイライトは、その地物の形状だけを別に読む
        cache = QgsVectorLayerCache(layer, 50000, self)
        cache.setCacheGeometry(False)
        model = QgsAttributeTableModel(cache, self)
        if grid:
            model.setRequest(QgsFeatureRequest().setFilterFids(fids))
        model.loadLayer()
        filt = QgsAttributeTableFilterModel(canvas, model, self)
        filt.setFilterMode(QgsAttributeTableFilterModel.FilterMode.ShowAll)
        self.tbl_od.setModel(filt)
        self.stack_od.setCurrentIndex(0)
        # 表だけの選択（QGIS の選択状態は変えない）。部品と一緒に片付けるため、自分で作って持つ
        sel = QItemSelectionModel(filt, self.tbl_od)
        self.tbl_od.setSelectionModel(sel)
        # GPKG の fid は行番号で足りるので出さない
        for col in range(filt.columnCount(QModelIndex())):
            if str(filt.headerData(col, Qt.Orientation.Horizontal,
                                   Qt.ItemDataRole.DisplayRole)).lower() == 'fid':
                self.tbl_od.setColumnHidden(col, True)
        self._od_attr = (cache, model, filt, sel)
        sel.selectionChanged.connect(self._od_on_table_selection)
        if mode == 'direct':
            self._od_set_status(f'地図で選択中の{layer.name()}：{len(fids)} 件')
        elif mode == 'plan':
            self._od_set_status(f'選択中の小班の中にある{layer.name()}：{len(fids)} 件')
        else:
            self._od_set_status(f'{layer.name()}（ポリゴンのため全件）：{layer.featureCount()} 件')

    def _od_on_plan_selection(self, from_range=False):
        """計画図レイヤーの選択が変わった（dock_widget から呼ばれる）。
        from_range=True：集計範囲に選んだレイヤーの選択が変わった（_od_on_range_selection から）。"""
        if getattr(self, '_od_clearing_plan_selection', False):
            return  # 地図で直接選んだときの小班の選択解除（表は呼び出し元で出し直す）
        if self.cloud_tab.currentIndex() != _TAB_INDEX or self._od_shown_layer() is None:
            return
        if not self._od_follows_plan():
            return  # 樹種の無いポリゴンは計画図の選択で絞らない
        if not from_range and self._od_custom_range_layer() is not None:
            return  # 集計範囲に別のレイヤーを選んでいるときは、計画図の選択では出し直さない
        layer = self._od_shown_layer()
        plan = self._od_range_layer()
        try:
            plan_selected = plan is not None and plan.selectedFeatureCount() > 0
        except RuntimeError:
            plan_selected = False  # 計画図レイヤーが削除済み
        if plan_selected:
            self._od_table_source = 'plan'
            if layer.selectedFeatureCount():
                # 小班を選んだら、表示中のレイヤーで直接選んでいた地物の選択は外す。
                # 選択の解除で表が出し直されないよう、その間はレイヤーの選択の合図を受けない
                self._od_clearing_layer_selection = True
                try:
                    layer.removeSelection()
                finally:
                    self._od_clearing_layer_selection = False
        self._clear_selection_highlights()
        self._od_refresh_table()
        self._od_render_left()

    def _od_on_layer_selection(self, selected, deselected, clear_and_select):
        """地図で表示中のレイヤーの選択が変わった。森林簿タブと同じく、地図で選んだ地物を表に出し直し、
        表の行選択とは連動させない（赤いハイライト・位置合わせは、表で行を選んだときだけ行う）。
        メッシュ・単木ポイントは、小班を選んでいても地図で直接選んだ地物を出す（後から選んだほうを出す）。"""
        if getattr(self, '_od_clearing_layer_selection', False):
            return  # 小班を選んだときの選択解除（表は呼び出し元で出し直す）
        layer = self._od_shown_layer()
        self._clear_selection_highlights()
        if layer is None or self.cloud_tab.currentIndex() != _TAB_INDEX:
            return
        self._od_table_fid = None  # 地図で選んだときは表で選んだ地物を解く
        if self._od_follows_plan():
            if layer.selectedFeatureCount():
                self._od_table_source = 'direct'
                # 小班を選んだときにメッシュの選択を外すのと対に、地図で直接選んだら小班の選択を外す。
                # 選択の解除で表が出し直されないよう、その間は計画図の選択の合図を受けない
                plan = self._od_range_layer()
                try:
                    if plan is not None and plan.selectedFeatureCount():
                        self._od_clearing_plan_selection = True
                        try:
                            plan.removeSelection()
                        finally:
                            self._od_clearing_plan_selection = False
                except RuntimeError:
                    pass  # 計画図レイヤーが削除済み
            else:
                self._od_table_source = None
            self._od_refresh_table()
        else:
            # ポリゴンは計画図の選択で絞らないので、小班の選択には触れずに表だけ出し直す
            # （地図で選んだ地物だけ。選択を外したら全件に戻す）
            self._od_refresh_table()
        self._od_render_left(focus_left=True)

    def _od_on_table_selection(self, *_args):
        """表の行の選択が変わった（クリック・Shift/Ctrl+クリック・ドラッグ・十字キー・Ctrl+A）。
        森林簿タブと同じく、選ばれている中で一番上の行の地物を、QGIS の選択状態は変えずに
        赤い枠でハイライトして位置を合わせ、左パネルに出す。"""
        attr = self._od_attr
        if attr is None:
            return
        filt, sel = attr[2], attr[3]
        if not sel.hasSelection():
            # 選択が無くなったらハイライトと左パネルの地物を外す
            self._od_table_fid = None
            self._clear_selection_highlights()
            self._od_render_left()
            return
        # 選ばれた行の一覧（selectedRows）は作らない。Ctrl+A で全行分になり、重くなるため
        top = min(rng.top() for rng in sel.selection())
        fid = filt.rowToId(filt.index(top, 0))
        if fid == self._od_table_fid:
            return  # 一番上の行が変わらない（下の行を足した・外した）ときは地図を動かさない
        self._od_table_fid = fid
        self._od_apply_table_row()

    def _od_apply_table_row(self):
        layer = self._od_shown_layer()
        if layer is None or self._od_table_fid is None or self.cloud_tab.currentIndex() != _TAB_INDEX:
            return
        self._clear_selection_highlights()
        # 表で選んだ地物を赤くハイライトして位置を合わせる。
        # 「画面ロック」「選択時のズームを無効化」がオンならその設定に従う
        f = next(layer.getFeatures(QgsFeatureRequest().setFilterFid(self._od_table_fid)), None)
        if f is not None and f.hasGeometry():
            self._add_selection_highlight(f.geometry(), layer.crs())
            self._zoom_to_selection_highlights()
        self._od_render_left(focus_left=True)

    def _od_remove_display(self):
        """表示中のデータのレイヤーを片付ける（パネルを閉じたとき・プラグイン終了時）。"""
        if not hasattr(self, '_od_attr'):
            return
        old = getattr(self, '_od_range_watched', None)
        if old is not None:
            try:
                if not sip.isdeleted(old):
                    old.selectionChanged.disconnect(self._od_on_range_selection)
            except (TypeError, RuntimeError):
                pass  # 未接続・削除済みは想定内
            self._od_range_watched = None
        self._od_set_attr_layer(None)
        root = QgsProject.instance().layerTreeRoot()
        groups = [g for g in root.findGroups(True) if _is_od_group(g.name())]
        for g in groups:
            self._od_clear_group(g)
            parent = g.parent()
            if parent is not None:
                parent.removeChildNode(g)
        self._od_shown = None
        self.txt_od_rinso.clear()
        self.stack_od.setCurrentIndex(0)
        if groups:
            # 取得中は次の表示まで時間がかかるので、外したレイヤーの絵を地図に残さない
            self._refresh_map_canvas()
