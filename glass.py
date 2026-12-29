"""メーカー配布の硝材カタログ (AGF) を読む。ガラスマップの背景の点に使う。"""
import collections
import os

# (表示名, AGFのファイル名)
MAKERS = [('HOYA', 'HOYA'), ('OHARA', 'OHARA'), ('SCHOTT', 'SCHOTT'), ('住田光学', 'SUMITA'), ('光ガラス', 'NIKON-HIKARI'),
          ('CDGM', 'CDGM'), ('NHG', 'NHG')]
# ここに置いたAGFを、OpticStudio付属のものより優先する（メーカーのサイトで公開されている新しい版など）
OWN = os.path.join(os.path.dirname(os.path.abspath(__file__)), 'glass_catalogs')
STATUS = {0: '標準', 1: '推奨', 2: '廃止', 3: '特殊', 4: 'メルト', 5: '最新カタログに掲載なし'}
OLD = (2, 5)      # 「旧硝材も表示」のときだけ出す状態
Glass = collections.namedtuple('Glass', 'name nd vd status')


def read_agf(path):
    with open(path, 'rb') as f:
        raw = f.read()
    text = raw.decode('utf-16') if raw[:2] in (b'\xff\xfe', b'\xfe\xff') else raw.decode('latin-1')
    out = []
    for line in text.splitlines():
        t = line.split()
        if t[:1] != ['NM']:
            continue
        try:                # NM 名前 分散式 MIL番号 nd νd 除外 状態 …
            g = Glass(t[1], float(t[4]), float(t[5]), int(float(t[7])) if len(t) > 7 else 0)
        except (IndexError, ValueError):
            continue
        if g.nd > 1 and g.vd > 0:
            out.append(g)
    return out


def load(glass_dir):
    """{表示名: [Glass, …]}。見つからないカタログは含めない。"""
    names = sorted(((label, n) for label, n in MAKERS), key=lambda m: -len(m[1]))
    files, bundled = {}, {}
    for folder in (glass_dir, OWN):
        for f in sorted(os.listdir(folder)) if os.path.isdir(folder) else ():
            base, ext = os.path.splitext(f.upper())
            if ext != '.AGF':
                continue
            # 自分で置いたファイルは、日付などが付いていてもメーカー名で始まればよい（HOYA20260707.agf など）
            label = next((l for l, n in names if (base.startswith(n) if folder == OWN else base == n)), None)
            if label:
                files[label] = os.path.join(folder, f)
                if folder != OWN:
                    bundled[label] = files[label]
    out = collections.OrderedDict((label, read_agf(files[label])) for label, _ in MAKERS if label in files)
    for label, path in bundled.items():
        if files[label] != path:        # 新しい版から消えた硝材は、付属版のデータで補う
            known = {g.name.upper().replace('-', '') for g in out[label]}
            out[label] += [g if g.status == 2 else g._replace(status=5) for g in read_agf(path)
                           if g.name.upper().replace('-', '') not in known]
    return out
