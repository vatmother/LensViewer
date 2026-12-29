"""OpticStudioの計算結果 (bridge.Zemax.analyze の戻り値) を図にする。

各 draw_* は Figure と結果とスケール辞書を受け取り、Figureを描き直す。
スケール辞書のキーは auto_scales() が返すものと同じ。
"""
import math

import matplotlib
import numpy as np
from matplotlib.path import Path
from matplotlib.ticker import MaxNLocator

from glass import OLD, STATUS

matplotlib.rcParams['font.family'] = ['Meiryo', 'Yu Gothic', 'MS Gothic', 'sans-serif']
matplotlib.rcParams['font.size'] = 9
matplotlib.rcParams['axes.unicode_minus'] = False
matplotlib.rcParams['svg.fonttype'] = 'none'
matplotlib.rcParams['pdf.fonttype'] = 42

INK, SUB, GRID, GLASS = '#191919', '#666666', '#e3e3e3', '#e8f0f8'
SERIES = ['#257de0', '#f47230', '#00b894', '#f2a600', '#ee7fac', '#008a17', '#6a4ce2', '#ec4647']
# 群の塗り色（淡色）。光線の色と混同しないよう、図中に群名も書く
GROUPS = ['#cfc6f7', '#fbe0a3', '#f8c9dc', '#b5ead9', '#bcd9f7', '#fbcdb0', '#b9e0bf', '#f7bcbc']
# 波長は短い順に並べ、色と線種の両方で区別する
WAVE_COLORS = {1: ['#257de0'], 2: ['#257de0', '#f47230'], 3: ['#257de0', '#00b894', '#f47230']}
WAVE_SPECTRAL = ['#6a4ce2', '#257de0', '#00b894', '#008a17', '#f2a600', '#f47230', '#ec4647', '#ee7fac']
DASHES = [(0, (5, 2)), (0, (1.5, 1.5)), (0, (6, 2, 1.5, 2)), (0, (6, 2, 1.5, 2, 1.5, 2)), (0, (3, 1)), (0, (9, 3)), (0, (1, 3))]
LINES = {0.4047: 'h', 0.4358: 'g', 0.4861: 'F', 0.5461: 'e', 0.5876: 'd', 0.5893: 'D', 0.6563: 'C'}
UNITS = {'Millimeters': 'mm', 'Centimeters': 'cm', 'Inches': 'inch', 'Meters': 'm'}


# ---------------------------------------------------------------------- 共通
TO_MM = {'Millimeters': 1.0, 'Centimeters': 10.0, 'Inches': 25.4, 'Meters': 1000.0}


def unit(r):
    return UNITS.get(r['system']['unit'], r['system']['unit'])


def wave_name(w):
    for k, v in LINES.items():
        if abs(k - w) < 0.0002:
            return '%s線 %.1f nm' % (v, w * 1000)
    return '%.1f nm' % (w * 1000)


def wave_styles(r):
    """波長ごとの (色, 線種)。主波長は必ず実線。"""
    waves, primary = r['system']['waves'], r['system']['primary'] - 1
    colors = WAVE_COLORS.get(len(waves), WAVE_SPECTRAL)
    rank = {i: k for k, i in enumerate(sorted(range(len(waves)), key=lambda i: waves[i]))}
    others = [i for i in range(len(waves)) if i != primary]
    return [(colors[rank[i] % len(colors)], '-' if i == primary else DASHES[others.index(i) % len(DASHES)])
            for i in range(len(waves))]


def field_name(r, i):
    x, y = r['system']['fields'][i]
    u = '°' if 'Angle' in r['system']['field_type'] else ' ' + unit(r)
    return '(%.4g, %.4g)%s' % (x, y, u) if x and y else '%.4g%s' % (x or y, u)


def arr(v):
    return np.array(v, dtype=float)


def nice(v):
    """v以上の切りのよい値 (1, 1.5, 2, 2.5, 3, 4, 5, 6, 8 × 10^n)"""
    if not v or not math.isfinite(v):
        return 1.0
    e = 10.0 ** math.floor(math.log10(v))
    for m in (1, 1.5, 2, 2.5, 3, 4, 5, 6, 8, 10):
        if m * e >= v * (1 - 1e-9):
            return float('%.6g' % (m * e))
    return v


def peak(arrays):
    vals = [np.nanmax(np.abs(a)) for a in arrays if np.isfinite(a).any()]
    return max(vals) if vals else 0.0


def style(ax):
    for s in ('top', 'right'):
        ax.spines[s].set_visible(False)
    for s in ('left', 'bottom'):
        ax.spines[s].set_color(SUB)
        ax.spines[s].set_linewidth(0.8)
    ax.tick_params(colors=SUB, labelcolor=INK, width=0.8, length=3)
    ax.grid(True, color=GRID, linewidth=0.6)
    ax.set_axisbelow(True)


def margins(fig, left, right, top, bottom, **kw):
    """余白をインチで指定する。画面の大きさが変わったら fig.refit() で合わせ直す。"""
    def refit():
        w, h = fig.get_size_inches()
        if w > left + right + 0.5 and h > top + bottom + 0.5:
            fig.subplots_adjust(left=left / w, right=1 - right / w, top=1 - top / h, bottom=bottom / h, **kw)
    fig.refit = refit
    refit()


def columns(fig, n, inch):
    """凡例の列数。1項目の幅を inch として、図の幅に収まる範囲で決める。"""
    return max(1, min(n, int(fig.get_figwidth() / inch)))


def blank(fig, text):
    """図の代わりに文章だけを出す。"""
    fig.clear()
    fig.refit, fig.hover, fig.pick = (lambda: None), [], None
    fig.text(0.5, 0.5, text, ha='center', va='center', color=INK, wrap=True)


def message(fig, r, key, title):
    """データがないときは理由を表示して True を返す。"""
    fig.clear()
    fig.refit = lambda: None
    if r.get(key):
        return False
    text = '%sを計算できませんでした。\n%s' % (title, r['errors'][key]) if key in r['errors'] else '%sを計算しています…' % title
    fig.text(0.5, 0.5, text, ha='center', va='center', color=INK, wrap=True)
    return True


# ------------------------------------------------------------------ 断面図の形状
def to_global(m, x, y, z):
    """面のローカル座標からグローバル (Z, Y) へ"""
    return (m[6] * x + m[7] * y + m[8] * z + m[11], m[3] * x + m[4] * y + m[5] * z + m[10])


def outline(s, radius):
    """有効径内は面形状、その外側 radius までは平坦とした断面 (Z, Y)"""
    p = arr(s['profile'])
    p = p[np.isfinite(p).all(axis=1)]       # 面形状を計算できない高さは除く
    y, z = p[:, 0], p[:, 1]
    if radius > y[-1] * (1 + 1e-9):
        y = np.concatenate([[-radius], y, [radius]])
        z = np.concatenate([[z[0]], z, [z[-1]]])
    return to_global(s['matrix'], 0.0, y, z)


def usable(s):
    return s['matrix'] is not None and not s['obj'] and np.isfinite(arr(s['profile'] or [[np.nan] * 2])).all(axis=1).sum() > 1


def is_glass(s):
    return bool(s['material']) and s['material'].upper() != 'MIRROR'


def layout_parts(r, drop_vignetted=True):
    """断面図の部品。glass: (前面の番号, Z, Y) の閉曲線, surfaces: (種類, Z, Y), rays: (視野番号, Z, Y)"""
    S = r['surfaces'] or []
    glass, lines, rays = [], [], []
    for a, b in zip(S, S[1:]):
        if is_glass(a) and usable(a) and usable(b):
            # 機械半径はZernike面などで無限大になることがある
            rad = max(v for s in (a, b) for v in (s['mech'], s['sd']) if math.isfinite(v) and v < 1e8)
            za, ya = outline(a, rad)
            zb, yb = outline(b, rad)
            glass.append((a['no'], np.concatenate([za, zb[::-1], za[:1]]), np.concatenate([ya, yb[::-1], ya[:1]])))
    for s in S:
        if not usable(s):
            continue
        kind = 'stop' if s['stop'] else 'image' if s['image'] else 'mirror' if s['material'].upper() == 'MIRROR' else None
        if kind:
            lines.append((kind,) + tuple(outline(s, s['sd'])))
    if r.get('rays') and len(S) > 1:
        at = [arr(a) for a in r['rays']['at']]
        idx = [i for i in range(1, len(S)) if S[i]['matrix'] is not None]
        zs = [S[i]['matrix'][11] for i in idx]
        lead = 0.12 * (max(zs) - min(zs))
        for k, f in enumerate(r['rays']['field']):
            if drop_vignetted and (at[-1][k][0] or at[-1][k][1]):
                continue
            z, y = [], []
            for i in idx:
                e, _, x0, y0, z0 = at[i][k][:5]
                if e:
                    break
                gz, gy = to_global(S[i]['matrix'], x0, y0, z0)
                z.append(gz)
                y.append(gy)
            if len(z) < 2:
                continue
            m, n = at[0][k][6], at[0][k][7]     # 物体空間の光線方向
            t = lead if not math.isfinite(S[0]['thickness']) else min(lead, abs(S[0]['thickness']))
            if n:
                z.insert(0, z[0] - t)
                y.insert(0, y[0] - t * m / n)
            rays.append((f, arr(z), arr(y)))
    return glass, lines, rays


def short(f):
    return '∞' if abs(f) >= 1e9 else '%.5g' % f


def element_name(r, e):
    return 'L%d' % (1 + [q['s1'] for q in r['paraxial']['elements']].index(e['s1']))


def element_text(r, e):
    """断面図でカーソルを合わせたレンズの説明"""
    s, u = r['surfaces'][e['s1']], unit(r)
    origin = r.get('origins', {}).get(str(e['s1']))
    t = ['%s（G%d、面 %d–%d）' % (element_name(r, e), e['group'] + 1, e['s1'], e['s2']),
         '焦点距離: %s %s' % (short(e['f']), u), '硝材: %s' % s['material'] + ('（元の硝材: %s）' % origin if origin else '')]
    t.append('Nd %.5f / νd %.2f' % (s['nd'], s['vd']) if s['has_glass'] else '主波長の屈折率 %.5f' % s['index'][s['primary'] - 1])
    for c in r['paraxial']['cemented']:
        if c['s1'] <= e['s1'] < c['s2']:
            t.append('接合（面 %d–%d）の焦点距離: %s %s' % (c['s1'], c['s2'], short(c['f']), u))
    if s['comment']:
        t.append('備考: %s' % s['comment'])
    return '\n'.join(t)


# ------------------------------------------------------------------- 自動スケール
def auto_scales(r):
    s = {}
    glass, lines, rays = layout_parts(r)
    pts = [(z, y) for _, z, y in glass] + [(z, y) for _, z, y in lines] + [(z, y) for _, z, y in rays]
    if pts:
        z = np.concatenate([p[0] for p in pts])
        y = np.concatenate([p[1] for p in pts])
        pad = 0.03 * (z.max() - z.min())
        s.update(z_min=z.min() - pad, z_max=z.max() + pad, y_max=1.25 * np.abs(y).max())
    height = 0.0
    lon = []
    if r.get('spherical'):
        # 偏心があると縦収差は瞳の中心付近で発散するので、スケールの決定には使わない
        q = r['spherical'][0]
        lon += [arr(c)[arr(q['x']) >= 0.15] for c in q['y']]
    if r.get('field'):
        lon += [arr(c) for q in r['field'] for c in q['y'][:2]]
        s['dist'] = nice(peak([arr(q['y'][4]) for q in r['field']]))
        height = peak([arr(q['y'][2]) for q in r['field']])
    if lon:
        s['sa'] = s['ast'] = nice(peak(lon))
    if r.get('mtf'):
        height = max(height, peak([arr(r['mtf']['height'])]))
    if height:
        s['lon_h'] = s['mtf_h'] = float('%.6g' % height)
    if r.get('fan'):
        s['fan'] = nice(peak([arr(c) for q in r['fan'] for c in q['y']]))
    s.update(mtf_min=0.0, mtf_max=1.0)
    used = [g for g in used_glasses(r) if g['vd'] < 150]
    s.update(vd_min=min([15.0] + [math.floor(g['vd'] - 2) for g in used]), vd_max=max([100.0] + [math.ceil(g['vd'] + 2) for g in used]),
             nd_min=min([1.4] + [math.floor(g['nd'] * 20 - 0.4) / 20 for g in used]),
             nd_max=max([2.15] + [math.ceil(g['nd'] * 20 + 0.4) / 20 for g in used]))
    return s


# ---------------------------------------------------------------------- 各図
def layout_on(ax, r, drop_vignetted=True, focal=True):
    """ax にレンズと光線を描く。focal=False なら群の焦点距離を書かない。戻り値: 描いた視野の番号, 光線"""
    glass, lines, rays = layout_parts(r, drop_vignetted)
    shown = []
    for f, z, y in rays:
        ax.plot(z, y, color=SERIES[f % len(SERIES)], lw=0.7, zorder=3)
        if f not in shown:
            shown.append(f)
    p = r.get('paraxial') or {'elements': [], 'groups': []}
    owner = {e['s1']: e for e in p['elements']}
    extent = {}
    for no, z, y in glass:
        e = owner.get(no)
        ax.fill(z, y, facecolor=GROUPS[e['group'] % len(GROUPS)] if e else GLASS, edgecolor='none', zorder=1)
        ax.plot(z, y, color=INK, lw=1.0, zorder=4)
        if e:
            ax.figure.hover.append((Path(np.column_stack([z, y])), element_text(r, e), ax))
            a = extent.setdefault(e['group'], [z.min(), z.max(), y.max()])
            extent[e['group']] = [min(a[0], z.min()), max(a[1], z.max()), max(a[2], y.max())]
    order = {g: i for i, g in enumerate(sorted({e['group'] for e in p['elements']}))}
    for g, (z0, z1, top) in extent.items():
        ax.annotate('G%d' % (g + 1) + ('\nf ' + short(p['groups'][order[g]]['f']) if focal else ''), ((z0 + z1) / 2, top), xytext=(0, 5),
                    textcoords='offset points', ha='center', va='bottom', color=INK, fontsize=8, zorder=6, annotation_clip=True)
    for kind, z, y in lines:
        if kind == 'stop':          # 絞りは開口の外側に短い線で示す
            tick = 0.25 * abs(y[-1] - y[0]) / 2
            for a, b in ((-1, -2), (0, 1)):
                sgn = np.sign(y[a] - y[b])
                ax.plot([z[a], z[a]], [y[a], y[a] + sgn * tick], color=INK, lw=2.2, zorder=5)
        else:
            ax.plot(z, y, color=INK, lw=1.8 if kind == 'mirror' else 1.0, zorder=4)
    return shown, rays


def draw_layout(fig, r, sc, drop_vignetted=True):
    if message(fig, r, 'surfaces', 'レンズ断面図'):
        return
    ax = fig.add_axes([0.02, 0.08, 0.96, 0.82])
    fig.hover = []                  # カーソル位置の判定用 (領域, 説明, 座標軸)
    shown, rays = layout_on(ax, r, drop_vignetted)
    # 横縦等倍を保ち、指定範囲がすべて入るように表示する
    ax.set_aspect('equal', adjustable='datalim')

    def refit():
        # matplotlibの等倍調整は図の中身で縮尺が変わるので、同じ範囲・同じ大きさなら同じ縮尺になるよう自分で決める
        w, h = fig.get_size_inches() * ax.get_position().size
        per = max((sc['z_max'] - sc['z_min']) / w, 2 * sc['y_max'] / h)     # 1インチあたりの長さ
        mid = (sc['z_min'] + sc['z_max']) / 2
        ax.set_xlim(mid - w * per / 2, mid + w * per / 2)
        ax.set_ylim(-h * per / 2, h * per / 2)
    fig.refit = refit
    refit()
    ax.axis('off')
    ax.axhline(0, color=SUB, lw=0.5, dashes=(12, 3, 2, 3), zorder=0)
    # スケールバー
    span = sc['z_max'] - sc['z_min']
    bar = nice(span / 8)
    tr = matplotlib.transforms.blended_transform_factory(ax.transData, fig.transFigure)
    x0 = sc['z_min'] + 0.02 * span
    ax.plot([x0, x0 + bar], [0.05, 0.05], transform=tr, color=INK, lw=2, clip_on=False, solid_capstyle='butt')
    ax.text(x0 + bar + 0.01 * span, 0.05, '%g %s' % (bar, unit(r)), transform=tr, va='center', color=INK)
    if shown:
        key = [matplotlib.lines.Line2D([], [], color=SERIES[f % len(SERIES)], lw=1.8, label=field_name(r, f)) for f in shown]
        fig.legend(handles=key, loc='upper center', ncol=columns(fig, len(shown), 0.95), frameon=False, fontsize=8,
                   columnspacing=1.2)
    if not rays:
        fig.text(0.5, 0.95, '表示できる光線がありません', ha='center', color=SUB)


def draw_longitudinal(fig, r, sc, all_waves=False, brief=False):
    """brief なら、狭い場所でも重ならないように見出しの「（主波長）」を省く。"""
    if message(fig, r, 'field' if r.get('spherical') else 'spherical', '縦収差図'):
        return
    u, styles, pw = unit(r), wave_styles(r), r['system']['primary'] - 1
    a1, a2, a3 = fig.subplots(1, 3)
    for ax in (a1, a2, a3):
        style(ax)
        ax.axvline(0, color=SUB, lw=0.8)
    for ax, s in ((a1, sc['sa']), (a2, sc['ast']), (a3, sc['dist'])):   # 目盛りはスケール端と0
        ax.set_xticks([-s, -s / 2, 0, s / 2, s])
        ax.set_xticklabels(['%g' % -s, '', '0', '', '%g' % s])
    q = r['spherical'][0]
    for i, c in enumerate(q['y']):
        a1.plot(arr(c), arr(q['x']), color=styles[i][0], ls=styles[i][1], lw=1.6, label=wave_name(r['system']['waves'][i]))
    a1.set(title='球面収差', xlabel=u, ylabel='瞳の相対高さ', xlim=(-sc['sa'], sc['sa']), ylim=(0, 1))
    for i, q in enumerate(r['field']):
        h = np.abs(arr(q['y'][2]))
        color = styles[i][0]
        if all_waves or i == pw:
            a2.plot(arr(q['y'][1]), h, color=color, ls='-', lw=1.6)
            a2.plot(arr(q['y'][0]), h, color=color, ls='--', lw=1.6)
        if i == pw:
            a3.plot(arr(q['y'][4]), h, color=color, ls='-', lw=1.6)
    key = a1.get_lines()[1:] + [matplotlib.lines.Line2D([], [], color=INK, ls=l, lw=1.6, label=t)
                                for l, t in (('-', '非点収差 S（サジタル）'), ('--', '非点収差 M（メリジオナル）'))]
    n = columns(fig, len(key), 1.9)
    fig.legend(handles=key, loc='lower center', ncol=n, frameon=False, fontsize=8)
    a2.set(title='非点収差' + ('' if all_waves or brief else '（主波長）'), xlabel=u, ylabel='像高 (%s)' % u,
           xlim=(-sc['ast'], sc['ast']), ylim=(0, sc['lon_h']))
    a3.set(title='歪曲収差' + ('' if brief else '（主波長）'), xlabel='%', ylabel='像高 (%s)' % u, xlim=(-sc['dist'], sc['dist']), ylim=(0, sc['lon_h']))
    margins(fig, 0.6, 0.2, 0.35, max(1.15, 0.55 + 0.18 * math.ceil(len(key) / n)), wspace=0.45)


def draw_fan(fig, r, sc):
    if message(fig, r, 'fan', '横収差図'):
        return
    styles, waves = wave_styles(r), r['system']['waves']
    n, names = len(r['fan']) // 2, []
    axes = fig.subplots(n, 2, sharex=True, sharey=True, squeeze=False)
    for f in range(n):
        row = n - 1 - f                 # 軸上を最下段、最大視野を最上段に置く
        for c in range(2):
            ax, q = axes[row][c], r['fan'][2 * f + c]
            style(ax)
            ax.axhline(0, color=SUB, lw=0.8)
            ax.axvline(0, color=SUB, lw=0.8)
            for i, y in enumerate(q['y']):
                ax.plot(arr(q['x']), arr(y), color=styles[i][0], ls=styles[i][1], lw=1.4, label=wave_name(waves[i]))
            if row == 0:
                ax.set_title('メリジオナル' if c == 0 else 'サジタル')
            if row == n - 1:
                ax.set_xlabel('瞳の相対座標')
        name = axes[row][0].set_ylabel('')
        names.append((name, field_name(r, f)))
    axes[0][0].set_xlim(-1, 1)
    axes[0][0].set_xticks([-1, -0.5, 0, 0.5, 1])
    for ax in axes[-1]:
        ax.set_xticklabels(['-1', '', '0', '', '1'])
    axes[0][0].set_ylim(-sc['fan'], sc['fan'])
    axes[0][0].yaxis.set_major_locator(MaxNLocator(4, symmetric=True))
    h, l = axes[0][0].get_legend_handles_labels()
    ncol = columns(fig, len(l), 1.35)
    fig.legend(h, l, loc='lower center', ncol=ncol, frameon=False, fontsize=8)
    bottom = max(0.85, 0.5 + 0.17 * math.ceil(len(l) / ncol))
    margins(fig, 0.85, 0.2, 0.4, bottom, wspace=0.12, hspace=0.18)
    fit = fig.refit

    def refit():
        fit()
        low = (fig.get_figheight() - 0.4 - bottom) / n < 0.95       # 1段が低いときは、隣の段に重ならないように短く書く
        for t, name in names:
            t.set_text(name + '\nµm' if low else '視野 %s\nµm' % name)
            t.set_fontsize(7.5 if low else 9)
    fig.refit = refit
    refit()


def draw_mtf(fig, r, sc, freqs, order=None):
    """order は色を割り当てる空間周波数の順番（省略時は freqs）。"""
    if message(fig, r, 'mtf', '像高 vs MTF'):
        return
    ax = fig.add_subplot(111)
    style(ax)
    h = arr(r['mtf']['height'])
    handles = []
    for i, (q, fr) in enumerate(zip(r['mtf']['series'], freqs)):
        c = SERIES[(order.index(fr) if order else i) % len(SERIES)]
        ax.plot(h, arr(q['y'][1]), color=c, ls='-', lw=1.8)
        ax.plot(h, arr(q['y'][0]), color=c, ls='--', lw=1.8)
        handles.append(matplotlib.lines.Line2D([], [], color=c, lw=1.8, label='%g 本/mm' % fr))
    handles += [matplotlib.lines.Line2D([], [], color=INK, ls=l, lw=1.6, label=t) for l, t in (('-', 'S（サジタル）'), ('--', 'M（メリジオナル）'))]
    ax.set(xlabel='像高 (%s)' % unit(r), ylabel='MTF', xlim=(0, sc['mtf_h']), ylim=(sc['mtf_min'], sc['mtf_max']))
    ax.set_title('像高 vs MTF（回折MTF、全波長）')
    fig.legend(handles=handles, loc='lower center', ncol=columns(fig, len(handles), 1.2), frameon=False, fontsize=8)
    margins(fig, 0.6, 0.25, 0.4, 1.0)


# --------------------------------------------------------------- ガラスマップ
MAKER_MARKS = ['o', 's', '^', 'D', 'v', 'P', 'X']


def used_glasses(r):
    """使用硝材。各要素: 硝材, nd, νd, レンズ (玉のデータ)。νdのない硝材は除く。"""
    S = r['surfaces'] or []
    out = []
    for e in (r.get('paraxial') or {'elements': []})['elements']:
        s = S[e['s1']] if e['s1'] < len(S) else None
        if s and s['has_glass'] and s['nd'] > 1 and s['vd'] > 0:
            name = r.get('origins', {}).get(str(e['s1'])) or s['material']
            out.append(dict(name=name.partition('_')[0], nd=s['nd'], vd=s['vd'], e=e))
    return out


def draw_glass_map(fig, r, sc, catalogs, obsolete=False):
    """硝材カタログの点を灰色で、使用硝材を断面図と同じ群の色で描く。catalogs: {メーカー: (記号の番号, [Glass])}"""
    if message(fig, r, 'surfaces', 'ガラスマップ'):
        return
    ax = fig.add_subplot(111)
    style(ax)
    line = lambda **k: matplotlib.lines.Line2D([], [], ls='none', **k)
    handles, points = [], []            # points: カーソル判定用 (νd, nd, 説明)
    for maker, (mark, glasses) in catalogs.items():
        glasses = [g for g in glasses if obsolete or g.status not in OLD]
        look = dict(marker=MAKER_MARKS[mark], ms=3.6, mfc='#c4c4c4', mec='#8a8a8a', mew=0.5)
        ax.plot([g.vd for g in glasses], [g.nd for g in glasses], ls='none', zorder=2, **look)
        handles.append(line(label='%s（%d種）' % (maker, len(glasses)), **look))
        points += [(g.vd, g.nd, '%s（%s、%s）\nNd %.5f / νd %.2f' % (g.name, maker, STATUS.get(g.status, '—'), g.nd, g.vd))
                   for g in glasses]

    # ほぼ同じ位置の硝材は1つの印にまとめ、群が違えば同心円にする
    spots = []
    for g in used_glasses(r):
        for s in spots:
            if abs(s[0]['nd'] - g['nd']) < 0.003 and abs(s[0]['vd'] - g['vd']) < 0.4:
                s.append(g)
                break
        else:
            spots.append([g])
    labels = []
    for s in spots:
        x, y = np.mean([g['vd'] for g in s]), np.mean([g['nd'] for g in s])
        groups = sorted({g['e']['group'] for g in s})
        for i, k in enumerate(groups):
            ax.plot([x], [y], marker='o', ms=max(4, 11 + 4 * (len(groups) - 1) - 4 * i), mfc=GROUPS[k % len(GROUPS)], mec=INK,
                    mew=1.1, ls='none', zorder=5 + i * 0.01)
        names = {}
        for g in s:
            names.setdefault(g['name'], []).append(element_name(r, g['e']))
        labels.append((x, y, '\n'.join('%s  %s' % (n, ','.join(v)) for n, v in names.items())))
        points.append((x, y, '\n\n'.join(element_text(r, g['e']) for g in s)))
    for k in sorted({g['e']['group'] for s in spots for g in s}):
        handles.append(line(marker='o', ms=8, mfc=GROUPS[k % len(GROUPS)], mec=INK, mew=1.0, label='G%d' % (k + 1)))

    ax.set(xlabel='アッベ数 νd', ylabel='屈折率 nd', xlim=(sc['vd_max'], sc['vd_min']), ylim=(sc['nd_min'], sc['nd_max']))
    fig.legend(handles=handles, loc='lower center', ncol=columns(fig, len(handles), 1.15), frameon=False, fontsize=8)
    margins(fig, 0.65, 0.2, 0.15, 0.9)
    notes = [ax.annotate(t, (x, y), xytext=(0, 0), textcoords='offset points', fontsize=8, color=INK, ha='center', va='center',
                         zorder=7, linespacing=1.1, bbox=dict(boxstyle='square,pad=0.1', fc='white', ec='none', alpha=0.8),
                         arrowprops=dict(arrowstyle='-', color=SUB, lw=0.6, shrinkA=0, shrinkB=5)) for x, y, t in labels]
    fit = fig.refit

    def refit():
        fit()
        place_labels(fig, ax, notes)
    fig.refit = refit
    refit()

    def pick(px, py):
        """画面座標から7ピクセル以内で最も近い硝材の説明。使用硝材（後ろの要素）を優先する。"""
        if not points:
            return None
        d = np.hypot(*(ax.transData.transform(arr([p[:2] for p in points])) - (px, py)).T)
        n = len(points) - len(spots)
        if len(spots) and d[n:].min() < 8:
            return points[n + int(d[n:].argmin())][2]
        return points[int(d.argmin())][2] if d.min() < 7 else None
    fig.pick = pick


def place_labels(fig, ax, notes):
    """重なりが最も少ない位置へ、上から順にラベルを置く。"""
    if not notes:
        return
    scale = 72.0 / fig.dpi
    at = ax.transData.transform([n.xy for n in notes])
    area = ax.bbox
    boxes = [(x - 8, y - 8, x + 8, y + 8) for x, y in at]       # 印の上にも置かない
    renderer = fig.canvas.get_renderer()
    for i in sorted(range(len(notes)), key=lambda i: -at[i][1]):
        t = matplotlib.text.Text.get_window_extent(notes[i], renderer)
        w, h = t.width / 2 + 2, t.height / 2 + 2
        best = None
        for gap in (10, 20, 32, 46, 62, 80, 100, 125, 150):
            for a in np.arange(0, 360, 22.5):
                c, s = math.cos(math.radians(a)), math.sin(math.radians(a))
                x, y = at[i][0] + c * (gap + w), at[i][1] + s * (gap + h)
                b = (x - w, y - h, x + w, y + h)
                cost = gap * 2.0 + sum(max(0, min(b[2], q[2]) - max(b[0], q[0])) * max(0, min(b[3], q[3]) - max(b[1], q[1]))
                                       for q in boxes) * 3
                cost += 1e3 * (max(0, area.x0 - b[0]) + max(0, b[2] - area.x1) + max(0, area.y0 - b[1]) + max(0, b[3] - area.y1))
                if best is None or cost < best[0]:
                    best = (cost, x, y, b)
        notes[i].set_position(((best[1] - at[i][0]) * scale, (best[2] - at[i][1]) * scale))
        boxes.append(best[3])


# --------------------------------------------------------------------- RDN表
def rdn_table(r, digits=4):
    """(見出し, 行, 非球面などの追加係数の行)"""
    def num(v):
        return '∞' if not math.isfinite(v) or abs(v) >= 1e10 else '%.*f' % (digits, v)
    head = ['面', 'R (%s)' % unit(r), 'D (%s)' % unit(r), 'Nd', 'νd', '硝材', '有効半径', 'コーニック', '備考']
    rows, extra = [], []
    for s in r['surfaces'] or []:
        name = '物面' if s['obj'] else '像面' if s['image'] else str(s['no'])
        nd = vd = ''
        if is_glass(s):
            nd = '%.5f' % s['nd'] if s['has_glass'] else '%.5f*' % s['index'][s['primary'] - 1]
            vd = '%.2f' % s['vd'] if s['has_glass'] else ''
        note = ['絞り'] if s['stop'] else []
        note += [s['type_name']] if s['type'] != 'Standard' else []
        note += [s['comment']] if s['comment'] else []
        rows.append([name, num(s['radius']), '' if s['image'] else num(s['thickness']), nd, vd, s['material'],
                     num(s['sd']), '%g' % s['conic'] if s['conic'] else '', ' / '.join(note)])
        extra += [[name, p['name'], '%.8g' % p['value']] for p in s['par']]
    return head, rows, extra


def group_colors(r):
    """RDN表の行の色。{面の名前: 断面図の群と同じ色}。群の最初の面から最後の面までを塗る。"""
    p, out = r.get('paraxial'), {}
    if p:
        for g, q in zip(sorted({e['group'] for e in p['elements']}), p['groups']):
            out.update({str(n): GROUPS[g % len(GROUPS)] for n in range(q['s1'], q['s2'] + 1)})
    return out


# ------------------------------------------------------------------- 近軸量の表
def summary(r):
    """サブGUI上部に出す1行の要約"""
    s, p, u = r['system'], r.get('paraxial'), unit(r)
    t = ['f = %.3f %s' % (s['efl'], u), 'F/%.3f' % s['pfno']]
    if p:
        t += [a % (v, u) if '%s' in a else a % v for a, v in (
            ('2ω = %.2f°', 2 * p['omega']), ('像高 %.3f %s', p['height']), ('全長 %.3f %s', p['total']), ('BF %.3f %s', p['bf']))
            if math.isfinite(v)]
    return '　'.join(t)


def paraxial_table(results, names):
    """光学系全体の近軸量。results は {ズーム番号: 結果}、列がズームポジション。"""
    r0 = next(iter(results.values()))
    u, base = unit(r0), TO_MM.get(r0['system']['unit'], 1.0)
    num = lambda v: '–' if v != v else '∞' if abs(v) >= 1e9 else '%.4f' % v
    rows = [('焦点距離 (%s)' % u, lambda s, p: s['efl']), ('Fナンバー（近軸、使用状態）', lambda s, p: s['pfno']),
            ('Fナンバー（実光線）', lambda s, p: s['rfno']), ('半画角 ω (°)', lambda s, p: p['omega']),
            ('全画角 2ω (°)', lambda s, p: 2 * p['omega']), ('最大像高（実光線） (%s)' % u, lambda s, p: p['height']),
            ('近軸像高 (%s)' % u, lambda s, p: s['pih']),
            ('物体距離（第1面から） (%s)' % u, lambda s, p: p['distance']), ('近軸倍率', lambda s, p: s['mag']),
            ('レンズ全長（第1レンズ〜像面） (%s)' % u, lambda s, p: p['total']),
            ('バックフォーカス（最終レンズ〜像面） (%s)' % u, lambda s, p: p['bf']),
            ('入射瞳径 (%s)' % u, lambda s, p: p['enpd']), ('入射瞳位置（第1面から） (%s)' % u, lambda s, p: p['enpp']),
            ('射出瞳径 (%s)' % u, lambda s, p: p['expd']), ('射出瞳位置（像面から） (%s)' % u, lambda s, p: p['expp'])]
    out = []
    for label, f in rows:
        row = [label]
        for c in sorted(names):
            r = results.get(c)
            try:
                k = TO_MM.get(r['system']['unit'], 1.0) / base if r and label.endswith('(%s)' % u) else 1.0
                row.append(num(k * f(r['system'], r.get('paraxial'))) if r else '…')
            except TypeError:       # 近軸量の計算に失敗したとき
                row.append('–')
        out.append(row)
    return ['項目'] + [names[c] for c in sorted(names)], out


def lens_table(r):
    """群・接合・単玉の焦点距離"""
    head, p = ['レンズ', '面', '焦点距離 (%s)' % unit(r), '硝材 / 構成'], r.get('paraxial')
    if not p:
        return head, []
    rows = []
    for i, g in enumerate(sorted({e['group'] for e in p['elements']})):
        q = p['groups'][i]
        rows.append(['G%d（群）' % (g + 1), '%d–%d' % (q['s1'], q['s2']), short(q['f']), '%d枚' % q['count']])
        for e in p['elements']:
            if e['group'] != g:
                continue
            for c in p['cemented']:
                if c['s1'] == e['s1']:
                    rows.append(['　接合', '%d–%d' % (c['s1'], c['s2']), short(c['f']), ''])
            rows.append(['　' + element_name(r, e), '%d–%d' % (e['s1'], e['s2']), short(e['f']), r['surfaces'][e['s1']]['material']])
    return head, rows


# --------------------------------------------------------- ズーム/フォーカス軌道
# 群の線の色。塗り色 GROUPS と同じ色相の濃い色
GROUP_LINES = ['#6a4ce2', '#f2a600', '#ee7fac', '#00b894', '#257de0', '#f47230', '#008a17', '#ec4647']


def object_distance(r):
    d = abs(r['paraxial']['distance'])
    return d if d < 1e9 else math.inf


def group_places(r):
    """像面を0とした、各群の (前端, 後端) の面頂点のZ座標"""
    z = image_z(r)
    return arr([[r['surfaces'][g[k]]['matrix'][11] - z for k in ('s1', 's2')] for g in r['paraxial']['groups']])


def distance_text(r):
    d = object_distance(r)
    return '∞' if d == math.inf else '%.5g %s' % (d, unit(r))


def find_tracks(results, names):
    """全ポジションの結果から、ズーム軌道とフォーカス軌道を取り出す。

    物体距離が遠い側にそろったものをズームポジション、それより近いものを、群の配置が最も近い
    ズームポジションからフォーカスしたものとみなす。読み取れないときは理由の文章を返す。"""
    C = sorted(results)
    if len(C) < 2:
        return 'ズームやフォーカスのポジションが\n1つだけなので、軌道はありません。'
    for c in C:
        for k in ('surfaces', 'paraxial'):
            if not results[c].get(k):
                return 'ポジション %s を計算できなかったため、軌道を描けません。\n%s' % (names[c], results[c]['errors'].get(k, ''))
    place = {c: group_places(results[c]) for c in C}
    if not place[C[0]].size or len({p.shape for p in place.values()}) > 1:
        return 'レンズ群の構成を読み取れないため、軌道を描けません。'
    d = {c: object_distance(results[c]) for c in C}
    far = max(d.values())
    base = [c for c in C if d[c] >= far / 1.5]
    if far < math.inf and min(d[c] for c in base) < far * 0.995:
        # 有限距離だけのとき、焦点距離がほとんど変わらなければ、ズームではなくフォーカス
        f = [abs(results[c]['system']['efl']) for c in base]
        if max(f) < 1.15 * min(f):
            base = [max(C, key=lambda c: d[c])]
    rest = [c for c in C if c not in base]
    near = {c: min(base, key=lambda b: np.abs(place[c] - place[b]).sum()) for c in rest}
    if len(rest) % len(base) == 0 and len({list(near.values()).count(b) for b in base}) > 1:
        # 配置では均等に分かれないので、並び順で対応させる（無限遠が先にまとまっているか、交互か）
        block = C[:len(base)] == base
        near = {c: base[i % len(base)] if block else max([b for b in base if b < c] or base[:1]) for i, c in enumerate(rest)}
    own = {b: [b] + sorted((c for c in rest if near[c] == b), key=lambda c: -d[c]) for b in base}

    out = []

    def add(kind, label, configs):
        z = arr([place[c] for c in configs])
        stop = [next((s['matrix'][11] - image_z(results[c]) for s in results[c]['surfaces'] if s['stop'] and s['matrix']), math.nan)
                for c in configs]
        efl = arr([abs(results[c]['system']['efl']) for c in configs])
        value = arr([1 / d[c] for c in configs]) if kind == 'focus' else np.log(efl) if np.isfinite(efl).all() and (efl > 0).all() else None
        rows = [distance_text(results[c]) if kind == 'focus' else 'f %.4g' % results[c]['system']['efl'] for c in configs]
        out.append(dict(kind=kind, label=label, configs=configs, z=z, stop=arr(stop), value=value,
                        rows=rows, names=[names[c] for c in configs], results=[results[c] for c in configs]))
    if len(base) > 1:
        for k in range(max(len(v) for v in own.values())):
            level = [own[b][k] for b in base if len(own[b]) > k]
            if len(level) == len(base):
                t = sorted({distance_text(results[c]) for c in level})
                add('zoom', 'ズーム軌道' + ('（物体距離 %s）' % (t[0] if len(t) == 1 else '遠側' if not k else '至近' if max(len(v) for v in own.values()) == 2 else '至近側 %d' % k) if rest else ''), level)
    for b in base:
        if len(own[b]) > 1:
            add('focus', 'フォーカス軌道' + ('（ズーム %s）' % names[b] if len(base) > 1 else ''), own[b])
    if len(base) > 1 and rest:
        add('all', '全ポジション（番号順）', C)
    return out


def track_scales(t):
    """軌道図の自動スケール。trk_h は上に描く断面図の高さで、画面には出さない。"""
    low = min(t['z'].min(), np.nanmin(np.append(t['stop'], 0.0)))
    glass = layout_parts(dict(t['results'][0], rays=None))[0]
    return dict(trk_min=1.06 * low, trk_max=max(t['z'].max(), 0.0) - 0.05 * low, trk_move=nice(1.05 * peak([t['z'] - t['z'][0]])),
                trk_h=1.05 * peak([y for _, _, y in glass]))


def draw_track(fig, t, sc, move=False, even=True, current=None):
    """群の移動の軌跡。t は find_tracks の要素か、描けない理由の文章。

    move なら横軸を最初のポジションからの移動量に、そうでなければ像面からの位置にして上に断面図を付ける。
    even なら縦軸を等間隔に、そうでなければ焦点距離（対数）や物体距離（逆数）に比例させる。
    断面図は、入れると軌道が小さくなりすぎる大きさの図では省く。"""
    if isinstance(t, str):
        blank(fig, t)
        return
    fig.clear()
    fig.hover, fig.pick = [], None
    r, u, n = t['results'][0], unit(t['results'][0]), len(t['configs'])
    y, v = np.arange(n, dtype=float), t['value']
    if not even and t['kind'] != 'all' and v is not None and np.ptp(v) > 1e-6 * np.abs(v).max():
        y = (v - v[0]) / (np.ptp(v) * (1 if v[-1] >= v[0] else -1)) * (n - 1)
    shift = t['z'] - t['z'][0]
    x = shift[:, :, 0] if move else t['z'].mean(axis=2)
    low, high = (-sc['trk_move'], sc['trk_move']) if move else (sc['trk_min'], sc['trk_max'])
    ax = fig.add_subplot(111)
    style(ax)
    ax.axvline(0, color=SUB, lw=1.0 if move else 1.6, zorder=2)
    handles, points = [], []
    for g in range(x.shape[1]):
        c, total = GROUP_LINES[g % len(GROUP_LINES)], shift[-1, g, 0]
        look = dict(marker='o', ms=11, mfc=GROUPS[g % len(GROUPS)], mec=INK, mew=0.8)
        ax.plot(x[:, g], y, color=c, lw=2, zorder=4, **look)
        handles.append(matplotlib.lines.Line2D([], [], color=c, lw=2, label='G%d  %s' % (g + 1, '固定' if np.abs(shift[:, g]).max() < 5e-5 else '%+.3f' % total),
                                               **dict(look, ms=7)))
        for i in range(n):
            text = 'G%d — %s（%s）\n像面から前端まで %.4f %s\n%s からの移動量 %+.4f %s' % (
                g + 1, t['names'][i], t['rows'][i], -t['z'][i, g, 0], u, t['names'][0], shift[i, g, 0], u)
            if g + 1 < x.shape[1]:
                text += '\nG%d との間隔 %.4f %s' % (g + 2, t['z'][i, g + 1, 0] - t['z'][i, g, 1], u)
            points.append((x[i, g], y[i], text))
    for i in range(n):                      # 群の番号。印が重なるところは、まとめて上に書く
        order, near = np.argsort(x[i], kind='stable'), 0.045 * (high - low)
        for q in np.split(order, np.where(np.diff(x[i][order]) > near)[0] + 1):
            ax.annotate(','.join(str(g + 1) for g in sorted(q)), (x[i][q].mean(), y[i]), xytext=(0, 0 if len(q) == 1 else 7), textcoords='offset points',
                        ha='center', va='center' if len(q) == 1 else 'bottom', fontsize=7, color=INK, zorder=5, annotation_clip=True)
    if np.isfinite(t['stop']).all():
        ax.plot(t['stop'] - (t['stop'][0] if move else 0), y, color=INK, lw=1.0, ls=(0, (2, 2)), zorder=3)
        handles.append(matplotlib.lines.Line2D([], [], color=INK, lw=1.0, ls=(0, (2, 2)), label='絞り'))
    if current in t['configs']:             # 表示中のポジション
        ax.axhline(y[t['configs'].index(current)], color='#dbe7f5', lw=9, zorder=0)
    ax.set_ylim(y.max() + 0.35 * (n - 1) / max(2, n - 1), y.min() - 0.35 * (n - 1) / max(2, n - 1))
    ax.set_xlabel('移動量 (%s、＋は像側)' % u if move else '像面からの位置 (%s)' % u)
    ax.xaxis.set_major_locator(MaxNLocator(7))
    top = None if move else fig.add_axes([0.1, 0.6, 0.8, 0.3])
    if top:
        layout_on(top, dict(r, rays=None), focal=False)
        top.axhline(0, color=SUB, lw=0.5, dashes=(12, 3, 2, 3), zorder=0)
        top.axis('off')
        top.patch.set_visible(False)
    title = fig.text(0.5, 0.995, t['label'], ha='center', va='top', color=INK, fontsize=9)
    note = fig.text(0.5, 0, 'G の右の数値: %s → %s の移動量 (%s)' % (t['names'][0], t['names'][-1], u), ha='center', va='bottom', color=SUB, fontsize=8)

    def refit():
        w, h = fig.get_size_inches()
        # 裏のタブにある間に描くと幅が違うので、凡例の列数もここで決める
        ncol = columns(fig, len(handles), 1.2)
        rows = math.ceil(len(handles) / ncol)
        del fig.legends[:]
        fig.legend(handles=handles, loc='lower center', ncol=ncol, frameon=False, fontsize=8, columnspacing=1.2)
        left, right, bottom, head = 1.0, 0.25, 0.85 + 0.19 * rows, 0.3
        W, H = w - left - right, h - bottom - head
        if W < 0.5 or H < 0.5:
            return
        a, b, section = low, high, 0.0
        if top:
            # 断面図は縦横等倍。高さが足りなければ、指定範囲を含むように横の範囲を広げる
            label = 0.25
            per = max((b - a) / W, 2 * sc['trk_h'] / max(0.2, 0.5 * H - label))
            show = (b - a) / per > 2.2      # 軌道に使える幅 (インチ)
            top.set_visible(show)
            title.set_text(t['label'] + ('　上の断面図: %s' % t['names'][0] if show else ''))
        if top and show:
            mid, half = (a + b) / 2, per * W / 2
            a, b, section = mid - half, mid + half, 2 * sc['trk_h'] / per
            z = image_z(r)
            top.set_position([left / w, 1 - (head + label + section) / h, W / w, section / h])
            top.set_xlim(a + z, b + z)
            top.set_ylim(-sc['trk_h'], sc['trk_h'])
            section += label
        ax.set_position([left / w, bottom / h, W / w, (H - section) / h])
        ax.set_xlim(a, b)
        note.set_y((0.19 * rows + 0.12) / h)
        # 縦軸の名前は、重なるほど近いものを省く
        ticks, last, size = [], None, (H - section) * abs(1 / np.ptp(ax.get_ylim()))
        for i in np.argsort(y, kind='stable'):
            if last is None or (y[i] - last) * size > 0.32:
                ticks.append(i)
                last = y[i]
        ax.set_yticks([y[i] for i in ticks])
        ax.set_yticklabels([(t['names'][i] if len(t['names'][i]) < 13 else t['names'][i][:12] + '…') + '\n' + t['rows'][i] for i in ticks], fontsize=8)
    fig.refit = refit
    refit()

    def pick(px, py):
        q = np.hypot(*(ax.transData.transform(arr([p[:2] for p in points])) - (px, py)).T)
        return points[int(q.argmin())][2] if q.min() < 9 else None
    fig.pick = pick


def track_table(t):
    """軌道の数値。位置は像面を0とした各群の前端。"""
    u, n = unit(t['results'][0]), t['z'].shape[1]
    head = ['ポジション', '焦点距離 (%s)' % u, '物体距離 (%s)' % u] + ['G%d 位置 (%s)' % (g + 1, u) for g in range(n)] + [
        'G%d 移動量 (%s)' % (g + 1, u) for g in range(n)] + ['G%d–G%d 間隔 (%s)' % (g + 1, g + 2, u) for g in range(n - 1)]
    rows = []
    for i, (z, r) in enumerate(zip(t['z'], t['results'])):
        v = list(z[:, 0]) + list(z[:, 0] - t['z'][0][:, 0]) + list(z[1:, 0] - z[:-1, 1])
        rows.append([t['names'][i], '%.4f' % r['system']['efl'], short(object_distance(r))] + ['%.5f' % (round(a, 5) + 0.0) for a in v])
    return head, rows


# ------------------------------------------------------------------- レンズの比較
LENGTHS = ('z_min', 'z_max', 'y_max', 'sa', 'ast', 'lon_h', 'mtf_h', 'trk_min', 'trk_max', 'trk_move', 'trk_h')   # 長さの単位を持つスケール


def image_z(r):
    """像面のZ座標"""
    return next((s['matrix'][11] for s in r['surfaces'] or [] if s['image'] and s['matrix']), 0.0)


def convert(r, sc, back=False):
    """長さを mm、Z座標を像面基準にしたスケール。back=True ならその逆変換。"""
    k, z, out = TO_MM.get(r['system']['unit'], 1.0), image_z(r), dict(sc)
    for key in LENGTHS:
        if key in sc:
            shift = z if key in ('z_min', 'z_max') else 0.0
            out[key] = sc[key] / k + shift if back else (sc[key] - shift) * k
    return out


def common_scales(results, sc, manual, base, extra):
    """比べるレンズでそろえたスケールを、レンズごとの単位と座標で返す。

    manual のキーは指定値 sc（レンズ base の単位と座標）を使い、ほかは全レンズが入る範囲にする。
    extra はレンズごとの、結果 r だけでは決まらない自動スケール（軌道図）。"""
    out, seen = convert(base, sc), {}
    for r, more in zip(results, extra):
        for key, v in convert(r, dict(auto_scales(r), **more)).items():
            seen.setdefault(key, []).append(v)
    for key, v in seen.items():
        if key not in manual:
            out[key] = min(v) if key.endswith('_min') else max(v) * (1.12 if key == 'y_max' else 1.0)      # 断面図は群名と凡例の間を空ける
    return [convert(r, out, back=True) for r in results]
