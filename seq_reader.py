"""CODE V のシーケンスファイル (.seq) を読み、OpticStudioで組み立てるための辞書にする。

CODE V と同じく上から順に解釈し、同じ面の再定義は後のものを優先する。
形状に影響する未対応の命令は、黙って無視せず SeqError にする。
"""
import math
import os
import re

import numpy as np

INF = 1e10                      # これ以上の肉厚は無限遠とみなす
ORDERS = dict(A=4, B=6, C=8, D=10, E=12, F=14, G=16, H=18, J=20)
FIELDS = {'AN': 'Angle', 'OB': 'ObjectHeight', 'IM': 'ParaxialImageHeight', 'RI': 'RealImageHeight'}
DECENTER = ('XDE', 'YDE', 'ZDE', 'ADE', 'BDE', 'CDE')
# 結像計算に影響しない、または別の方法で反映している命令
IGNORED = set('''RDM LEN TITLE TIT NFO FFO IFO INI DOR UID CCY THC CUC KC AC BC CC DC EC FC GC HC JC SLB GO SET CLS SCC ADC BDC
    CDC XDC YDC ZDC CRA CA DDM AFI WTC GLC GL1C TEM PRE VER OUT END ECH VIE DRA PLO LDM COM LBL MNT DLR DLT DLN DLZ DLF DLA DLB
    DLX DLY DLC TRX TRY POR PSF INC'''.split())
# 形状や光路を変えるため、無視すると誤った結果になる命令
UNSUPPORTED = set('''BEN REV RET GLB CYL GRT GRO GRS HOE HCO HOR HWL DIF XTO YTO TOR AAS ANA RDX CUX KX KY THG GRN NSS ARR LEN2 IDD
    USR UDS AFO INS DEL FRE SPL DOE FRN'''.split())


class SeqError(Exception):
    pass


def _statements(text):
    """コメントを除き、継続行 (&) と複文 (;) を展開したトークン列を返す。"""
    pending = ''
    for no, line in enumerate(text.splitlines(), 1):
        out, quote = '', ''
        for ch in line:             # 引用符の外にある ! 以降はコメント
            if quote:
                quote = '' if ch == quote else quote
            elif ch in '\'"':
                quote = ch
            elif ch == '!':
                break
            out += ch
        pending += ' ' + out.rstrip()
        if pending.endswith('&'):
            pending = pending[:-1]
            continue
        for st in re.findall(r'''(?:'[^']*'|"[^"]*"|[^;'"]|['"])+''', pending):
            tokens = re.findall(r"'[^']*'|\"[^\"]*\"|[^\s'\"]+", st)
            if tokens:
                yield no, tokens
        pending = ''


def _num(t):
    try:
        return float(t.upper().replace('D', 'E'))
    except ValueError:
        return None


class _Reader:
    def __init__(self):
        self.radius_mode = False
        self.surf = {0: self.new(), 1: self.new(), 2: self.new()}
        self.n = 0                  # 像面の番号。SIが現れるまでは最後に定義した面
        self.cur = 0
        self.stop = None
        self.nz = 1
        self.sys = {'DIM': 'M', 'WL': [587.56], 'WTW': None, 'REF': 1, 'TITLE': '', 'labels': {}}
        self.aperture = None        # (種類, 値, ズーム値)
        self.field = {}             # YAN, VUY など: {視野番号: 値またはズーム値}
        self.field_kind = None
        self.private = {}
        self.pwl = None
        self.in_prv = False
        self.pim = False
        self.warnings = []

    @staticmethod
    def new():
        return dict(cv=0.0, THI=0.0, glass='', refl=False, kind='SPH', K=0.0, coef={}, zern={}, nrad=None, norm_k=0.0,
                    semi=None, comment='', origin='', dar=False, dec={k: 0.0 for k in DECENTER})

    # ------------------------------------------------------------ 1文の解釈
    def run(self, text):
        for no, tok in _statements(text):
            try:
                self.statement(tok)
            except SeqError as e:
                raise SeqError('%d行目: %s\n  %s' % (no, e, ' '.join(tok)[:120]))
            except (IndexError, ValueError, TypeError, KeyError):
                raise SeqError('%d行目を解釈できません:\n  %s' % (no, ' '.join(tok)[:120]))

    def surface_no(self, t):
        t = t.upper()
        if t in ('SO', 'S0'):
            return 0
        if t == 'SI':
            return self.n
        if t == 'SS':
            return self.stop
        m = re.match(r'S(\d+)$', t)
        return int(m.group(1)) if m else None

    def statement(self, tok):
        head = tok[0].upper()
        if self.in_prv:
            return self.private_glass(head, tok)
        if head == 'PRV':
            self.in_prv = True
            return None
        if head == 'S' or self.surface_no(head) is not None:
            return self.surface(head, tok[1:])
        if head == 'ZOO':
            if len(tok) == 2 and _num(tok[1]) is not None:
                self.nz = int(_num(tok[1]))
                return None
            if len(tok) < 3:
                return None
            return self.command(tok[1].upper(), tok[2:], zoomed=True)
        return self.command(head, tok[1:])

    def private_glass(self, head, tok):
        if head == 'END':
            self.in_prv = False
        elif head == 'PWL':
            self.pwl = [_num(t) / 1000 for t in tok[1:]]
        elif tok[0][0] in '\'"':
            n = [_num(t) for t in tok[1:]]
            if not self.pwl or len(n) != len(self.pwl) or None in n:
                raise SeqError('プライベートガラスは PWL（波長と屈折率の表）形式のみ対応しています。')
            self.private[tok[0].strip('\'"').upper()] = (self.pwl, n)
        else:
            raise SeqError('プライベートガラスの命令 %s には対応していません。' % head)

    def surface(self, head, a):
        """S / Sk / SO / SI 曲率半径 肉厚 硝材"""
        if head == 'S':
            k = self.cur + 1
            self.surf[k] = self.new()
            self.n = max(self.n, k)
        elif head == 'SI':
            k = self.n if self.surf.get('image') else self.cur + 1
            if not self.surf.get('image'):
                self.surf[k] = self.new()
                self.surf['image'] = True
                self.n = k
        else:
            k = self.surface_no(head)
            if k > self.n:
                if k != self.n + 1 or self.surf.get('image'):
                    raise SeqError('面 S%d はまだ定義されていません。' % k)
                self.surf[k] = self.new()
                self.n = k
        self.cur = k
        s = self.surf[k]
        if a:
            v = _num(a[0])
            s['cv'] = (1 / v if v else 0.0) if self.radius_mode else v
            if len(a) > 1:
                s['THI'] = _num(a[1])
            for g in a[2:]:
                self.glass(s, g)

    def glass(self, s, g):
        g = g.strip('\'"').upper()
        if g == 'REFL':
            s['refl'] = True
        elif g == 'REFR':
            s['refl'] = False
        else:
            old, s['glass'] = s['glass'], '' if g == 'AIR' else g
            # カタログ硝材が後からプライベートガラスで上書きされたときは、元の名前を残す
            if g in self.private:
                s['origin'] = s['origin'] if old in self.private else old
            else:
                s['origin'] = ''

    def zoom(self, vals):
        """ズーム値。個数が足りないときは最後の値を繰り返す（CODE Vの規則）。"""
        v = [_num(t) for t in vals]
        if None in v or not v:
            raise ValueError
        v = (v + [v[-1]] * self.nz)[:self.nz]
        return v[0] if len(set(v)) == 1 else v

    def put(self, d, key, vals, z, zoomed):
        if z:                       # Zk 指定: そのポジションだけを変える
            old = d.get(key, 0.0)
            old = list(old) if isinstance(old, list) else [old] * self.nz
            old[z - 1] = _num(vals[0])
            d[key] = old
        else:
            d[key] = self.zoom(vals) if zoomed else _num(vals[0])

    def command(self, c, a, zoomed=False):
        s, k, f, z = self.surf[self.cur], self.cur, None, None
        rest = []
        for t in a:
            u = t.upper()
            n = self.surface_no(u)
            if n is not None:
                if n not in self.surf:
                    raise SeqError('面 %s はまだ定義されていません。' % u)
                k, s = n, self.surf[n]
            elif re.match(r'F\d+$', u):
                f = int(u[1:])
            elif re.match(r'Z\d+$', u):
                z = int(u[1:])
            elif re.match(r'S\d+\.\.\w+$', u):
                raise SeqError('面の範囲指定 (%s) には対応していません。' % t)
            else:
                rest.append(t)
        a = rest

        if c == 'RDM':
            self.radius_mode = not a or a[0].upper() not in ('N', 'NO')
        elif c in ('TIT', 'TITLE'):
            if z:
                self.sys['labels'][z] = a[0].strip('\'"')
            elif a and not self.sys['TITLE']:
                self.sys['TITLE'] = a[0].strip('\'"')
        elif c == 'SLB':
            s['comment'] = a[0].strip('\'"')
        elif c == 'DIM':
            self.sys['DIM'] = a[0].upper()[0]
        elif c in ('EPD', 'FNO', 'NA', 'NAO'):
            d = {}
            if z and self.aperture and self.aperture[0] == c:
                d['v'] = self.aperture[1]
            self.put(d, 'v', a, z, zoomed)
            self.aperture = (c, d['v'])
        elif c in ('WL', 'WTW', 'REF'):
            if zoomed or z:
                raise SeqError('波長設定のズームには対応していません。')
            v = [_num(t) for t in a]
            if not re.match(r'W\d', a[0].upper()):
                self.sys[c] = int(v[0]) if c == 'REF' else v
        elif re.match(r'[XY](AN|OB|IM|RI)$', c) or re.match(r'V[UL][XY]$', c) or c == 'WTF':
            if c[0] in 'XY':
                if self.field_kind != c[1:]:
                    self.field = {q: v for q, v in self.field.items() if q[0] not in 'XY'}
                self.field_kind = c[1:]
            d = self.field.setdefault(c, {})
            if f:
                self.put(d, f, a, z, zoomed)
            elif zoomed:
                raise SeqError('視野のズームは視野番号 (F1 など) が必要です。')
            else:
                self.field[c] = {i + 1: _num(t) for i, t in enumerate(a)}
        elif c in ('THI', 'CUY', 'RDY'):
            if c == 'THI':
                self.put(s, 'THI', a, z, zoomed)
            else:
                if zoomed or z:
                    raise SeqError('曲率のズームには対応していません。')
                v = _num(a[0])
                s['cv'] = v if c == 'CUY' else (1 / v if v else 0.0)
        elif c == 'GLA' or c == 'RMD':
            if zoomed or z:
                raise SeqError('硝材のズームには対応していません。')
            self.glass(s, a[0] if a else 'AIR')
        elif c == 'STO':
            self.stop = k
        elif c in ('SPH', 'CON', 'ASP'):
            s['kind'] = c
        elif c == 'SPS':
            if a[0].upper() != 'ZFR':
                raise SeqError('特殊面 SPS %s には対応していません（対応: ZFR）。' % a[0])
            s['kind'] = 'ZFR'
        elif c == 'SCO':
            self.special(s, a, zoomed or z)
        elif c == 'K' or c in ORDERS or c == 'I':
            if zoomed or z:
                raise SeqError('非球面係数のズームには対応していません。')
            if c == 'I':
                raise SeqError('命令 I には対応していません。')
            if c == 'K':
                s['K'] = _num(a[0])
            else:
                s['coef'][ORDERS[c]] = _num(a[0])
        elif c in DECENTER:
            self.put(s['dec'], c, a, z, zoomed)
        elif c == 'DAR':
            s['dar'] = True
        elif c == 'CIR':
            v = _num(a[0]) if a else None
            if v is None:
                if a and a[0].upper() in ('OBS', 'HOL'):
                    self.warnings.append('S%d の CIR %s は反映していません。' % (k, a[0].upper()))
            else:
                s['semi'] = v
        elif c in ('REX', 'REY', 'ELX', 'ELY', 'ADX', 'ADY'):
            self.warnings.append('S%d の開口 %s は反映していません。' % (k, c))
        elif c == 'PIM':
            self.pim = not a or a[0].upper() not in ('N', 'NO')
        elif c in UNSUPPORTED:
            raise SeqError('命令 %s には対応していません（無視すると形状が変わるため読み込みを中止しました）。' % c)
        elif c not in IGNORED and '命令 %s を無視しました。' % c not in self.warnings:
            self.warnings.append('命令 %s を無視しました。' % c)

    def special(self, s, a, zoomed):
        key, v = a[0].upper(), _num(a[1])
        if zoomed:
            raise SeqError('SCO のズームには対応していません。')
        m = re.match(r'ZF(\d+)$', key)
        if m:
            s['zern'][int(m.group(1))] = v
        elif key == 'C2':
            s['nrad'] = v
        elif key in ('C1', 'K'):
            s['norm_k'] = v
        elif v:
            raise SeqError('SCO %s には対応していません。' % key)

    # ------------------------------------------------------------- まとめ
    def per_zoom(self, v):
        return list(v) if isinstance(v, list) else [v] * self.nz

    def finish(self):
        n = self.n
        if not self.surf.get('image') or n < 2:
            raise SeqError('面データ（SO / S / SI）が見つかりません。CODE Vのレンズではない可能性があります。')
        if self.stop is None:
            raise SeqError('絞り (STO) が指定されていません。')
        if self.aperture is None:
            raise SeqError('明るさ (EPD / FNO / NA / NAO) が指定されていません。')
        S = [self.surf[i] for i in range(n + 1)]
        thi = [self.per_zoom(s['THI']) for s in S]
        thi[n - 1] = [a + b for a, b in zip(thi[n - 1], thi[n])]      # 像面のTHIはデフォーカス
        out = []
        for i, s in enumerate(S):
            dec = {k: self.per_zoom(v) for k, v in s['dec'].items()}
            if any(dec['ZDE']):     # Z方向の偏心は前後の肉厚に振り替える
                thi[i - 1] = [a + b for a, b in zip(thi[i - 1], dec['ZDE'])]
                if s['dar']:
                    thi[i] = [a - b for a, b in zip(thi[i], dec['ZDE'])]
            kind, k = s['kind'], s['K'] if s['kind'] in ('CON', 'ASP') else 0.0
            if kind == 'ZFR':
                k = s['norm_k']
                if any(s['zern'].values()) and not s['nrad']:
                    raise SeqError('S%d のZernike面に規格化半径 (SCO C2) がありません。' % i)
            out.append(dict(
                cv=s['cv'], conic=k, glass=s['glass'], mirror=s['refl'], comment=s['comment'], stop=i == self.stop,
                semi=s['semi'] if 0 < i < n else None, dar=s['dar'],
                coef={str(o): v for o, v in s['coef'].items() if v} if kind == 'ASP' else {},
                zern={str(o): v for o, v in s['zern'].items() if v} if kind == 'ZFR' else {}, nrad=s['nrad'] or 1.0,
                dec=[dec['XDE'], dec['YDE'], [-v for v in dec['ADE']], [-v for v in dec['BDE']], dec['CDE']]))
        for o, t in zip(out, thi):
            o['thickness'] = [min(v, INF) for v in t]

        kind = self.field_kind or 'AN'
        nf = max([max(d) for q, d in self.field.items() if q[0] in 'XY' and d] or [1])
        get = lambda q, i: self.per_zoom(self.field.get(q, {}).get(i, 0.0))
        fields = []
        for i in range(1, nf + 1):
            ux, lx, uy, ly = (get(q, i) for q in ('VUX', 'VLX', 'VUY', 'VLY'))
            fields.append(dict(
                x=get('X' + kind, i), y=get('Y' + kind, i), weight=self.field.get('WTF', {}).get(i, 1.0),
                vdx=[(b - a) / 2 for a, b in zip(ux, lx)], vcx=[(b + a) / 2 for a, b in zip(ux, lx)],
                vdy=[(b - a) / 2 for a, b in zip(uy, ly)], vcy=[(b + a) / 2 for a, b in zip(uy, ly)]))
        name, val = self.aperture
        val = self.per_zoom(val)
        # CODE VのFNO/NAは使用状態（有限距離なら実際の共役）での値
        ap = {'EPD': ('EntrancePupilDiameter', val), 'FNO': ('ParaxialWorkingFNum', val), 'NAO': ('ObjectSpaceNA', val),
              'NA': ('ParaxialWorkingFNum', [1 / (2 * math.tan(math.asin(v))) for v in val] if name == 'NA' else [])}[name]
        w = [v / 1000 for v in self.sys['WL']]
        ww = self.sys['WTW'] or [1.0] * len(w)
        used = sorted({s['glass'] for s in out if s['glass']} & set(self.private))
        for g in used:
            lo, hi = min(self.private[g][0]), max(self.private[g][0])
            far = [v for v in w if v < lo - 0.001 or v > hi + 0.001]
            if far and max(self.private[g][1]) - min(self.private[g][1]) > 1e-7:
                self.warnings.append('屈折率データの範囲外（%.0f〜%.0f nm）の波長 %s nm は外挿値です: %s' % (
                    lo * 1000, hi * 1000, ', '.join('%.1f' % (v * 1000) for v in far), g))
        return dict(title=self.sys['TITLE'], unit={'M': 'Millimeters', 'C': 'Centimeters', 'I': 'Inches'}[self.sys['DIM']],
                    configs=self.nz, labels=[self.sys['labels'].get(i + 1, '') for i in range(self.nz)],
                    aperture_type=ap[0], aperture=ap[1], field_type=FIELDS[kind], fields=fields,
                    waves=w, weights=(ww + [1.0] * len(w))[:len(w)], primary=self.sys['REF'], surfaces=out, pim=self.pim,
                    origins={str(i): s['origin'] for i, s in enumerate(S) if s['origin']},
                    private={g: self.private[g] for g in used}, warnings=merge(self.warnings))


def merge(warnings):
    """「…: 硝材名」で終わる同じ内容の警告を1つにまとめる。"""
    d = {}
    for w in warnings:
        head, sep, tail = w.rpartition(': ')
        d.setdefault(head if sep else w, []).append(tail if sep else '')
    return [h + (': ' + ', '.join(t[:3]) + (' ほか%d件' % (len(t) - 3) if len(t) > 3 else '') if t[0] else '') for h, t in d.items()]


def read_seq(path):
    with open(path, 'rb') as f:
        raw = f.read()
    try:
        text = raw.decode('utf-8-sig')
    except UnicodeDecodeError:
        text = raw.decode('cp932', 'replace')
    r = _Reader()
    r.run(text)
    return r.finish()


# ------------------------------------------------------------------ 硝材
def _catalog_names(glass_dir, cache={}):
    """{カタログ名: {ハイフンなしの名前: 正式名}}"""
    for f in os.listdir(glass_dir):
        name, ext = os.path.splitext(f)
        path = os.path.join(glass_dir, f)
        if ext.lower() != '.agf' or name.startswith('LENSVIEWER_') or path in cache:
            continue
        with open(path, 'rb') as h:
            raw = h.read()
        text = raw.decode('utf-16') if raw[:2] in (b'\xff\xfe', b'\xfe\xff') else raw.decode('latin-1')
        cache[path] = (name.upper(), {g.upper().replace('-', ''): g for g in re.findall(r'^NM (\S+)', text, re.M)})
    return dict(cache.values())


def resolve_glasses(lens, glass_dir):
    """CODE Vの硝材名をOpticStudioの名前へ直し、使うカタログの一覧を返す。見つからなければSeqError。"""
    cats = _catalog_names(glass_dir)
    order = ['SCHOTT', 'OHARA', 'HOYA', 'SUMITA', 'CDGM', 'HIKARI', 'NIKON-HIKARI', 'NHG', 'CORNING', 'INFRARED', 'MISC']
    used, missing = [], []
    for i, s in enumerate(lens['surfaces']):
        g = s['glass']
        s['model'] = None
        if not g or g in lens['private']:
            continue
        m = re.match(r'(\d{3})(\d*)\.(\d{2})(\d*)$', g)           # 517642 / 516800.641700 形式
        if m:
            s['model'] = [1 + float('0.' + m.group(1) + m.group(2)), float(m.group(3) + '.' + (m.group(4) or '0'))]
            continue
        name, _, maker = g.partition('_')
        key = name.replace('-', '')
        for c in ([c for c in cats if maker and c.startswith(maker[:5])] if maker else order):
            if key in cats.get(c, {}):
                s['glass'] = cats[c][key]
                used += [] if c in used else [c]
                break
        else:
            missing.append('S%d %s' % (i, g))
    if missing:
        raise SeqError('OpticStudioの硝材カタログに見つからない硝材があります: ' + ', '.join(missing))
    return used


def fit_index(waves, n):
    """波長(µm)と屈折率の表を Schott の式 n² = a0 + a1λ² + a2λ⁻² + a3λ⁻⁴ + a4λ⁻⁶ + a5λ⁻⁸ に当てはめる。"""
    w, y = np.array(waves), np.array(n) ** 2
    if np.ptp(y) < 1e-12:
        return [float(y[0])] + [0.0] * 5, 0.0
    m = min(len(w), 6)
    power = [0, -2, 2, -4, -6, -8][:m]
    slot = [0, 2, 1, 3, 4, 5][:m]
    M = np.array([w ** p for p in power]).T
    scale = np.abs(M).max(axis=0)
    a = np.linalg.lstsq(M / scale, y, rcond=None)[0] / scale
    c = [0.0] * 6
    for i, v in zip(slot, a):
        c[i] = float(v)
    return c, float(np.abs(np.sqrt(M @ a) - np.array(n)).max())


def index_at(c, w):
    return math.sqrt(c[0] + c[1] * w ** 2 + c[2] * w ** -2 + c[3] * w ** -4 + c[4] * w ** -6 + c[5] * w ** -8)


def write_catalog(lens, path):
    """プライベートガラスをOpticStudioの硝材カタログ (AGF) として書き出す。"""
    out = ['CC LensViewer temporary catalog']
    for g, (w, n) in lens['private'].items():
        c, err = fit_index(w, n)
        if err > 2e-6:
            lens['warnings'].append('%s の屈折率の当てはめ誤差は最大 %.1e です。' % (g, err))
        nd, nF, nC = (index_at(c, v) for v in (0.5875618, 0.4861327, 0.6562725))
        vd = (nd - 1) / (nF - nC) if nF - nC > 1e-9 else 0.0
        out += ['NM %s 1 0 %.10f %.6f 0 0 0' % (g, nd, vd), 'ED 0 0 0 0 0 0',
                'CD ' + ' '.join('%.15E' % v for v in c + [0.0] * 4), 'TD 0 0 0 0 0 0 20',
                'OD -1 -1 -1 -1 -1 -1', 'LD 0.2 5.0']
    with open(path, 'w', encoding='ascii', newline='\r\n') as f:
        f.write('\n'.join(out) + '\n')
