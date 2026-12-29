"""PowerPointへの出力。PowerPoint本体を操作するため、PowerPointのあるPCでだけ使える。"""
import os

NEW = '新規プレゼンテーション'
TEMPLATES = ('.potx', '.potm', '.pot', '.thmx')
TITLE, BODY = (1, 5), 2     # ppPlaceholderTitle, ppPlaceholderVerticalTitle / ppPlaceholderBody
FOOTERS = (13, 14, 15, 16)  # スライド番号、ヘッダー、フッター、日付
PLACEHOLDER = 14            # msoPlaceholder
CENTER, MIDDLE = 2, 3       # ppAlignCenter, msoAnchorMiddle


class PptError(Exception):
    pass


def _named(app):
    """[(名前, 資料)]。外部からの操作を許可していない資料は飛ばす。"""
    out = []
    for p in app.Presentations:
        try:
            out.append((p.FullName, p))
        except Exception:
            pass
    return out


def opened():
    """開いている資料の一覧。PowerPointが起動していなければ空（起動はしない）。"""
    try:
        import win32com.client
        return [n for n, _ in _named(win32com.client.GetActiveObject('PowerPoint.Application'))]
    except Exception:           # 未起動、未導入、応答待ちなど。一覧に出せないだけなので続ける
        return []


def template_folder():
    """PowerPointの「個人用テンプレートの既定の場所」。未設定なら、既定の名前のフォルダーを探す。"""
    found = []
    try:
        import winreg
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, r'Software\Microsoft\Office\16.0\PowerPoint\Options') as k:
            found.append(os.path.expandvars(winreg.QueryValueEx(k, 'PersonalTemplates')[0]))
    except OSError:
        pass
    docs = os.path.join(os.path.expanduser('~'), 'Documents')
    found += [os.path.join(docs, n) for n in ('Office のカスタム テンプレート', 'Custom Office Templates')]
    return next((os.path.normpath(f) for f in found if f and os.path.isdir(f)), '')


def templates():
    """個人用テンプレートのパスの一覧。"""
    folder = template_folder()
    try:
        return [os.path.join(folder, n) for n in sorted(os.listdir(folder)) if n.lower().endswith(TEMPLATES) and not n.startswith('~$')] if folder else []
    except OSError:
        return []


def _new(app, template, keep):
    """新しい資料。template があれば、その複製から作る（元のファイルは変えない）。"""
    if not template:
        return app.Presentations.Add()
    if not os.path.isfile(template):
        raise PptError('テンプレートが見つかりません: %s' % template)
    if template.lower().endswith('.thmx'):
        pres = app.Presentations.Add()
        try:
            pres.ApplyTemplate(template)
        except Exception as e:
            pres.Saved = True
            pres.Close()
            raise PptError('テンプレートを適用できません: %s\n%s' % (template, e))
        return pres
    security = app.AutomationSecurity
    app.AutomationSecurity = 3          # テンプレートのマクロは実行しない
    try:
        pres = app.Presentations.Open(template, True, True)         # 読み取り専用、無題の複製として開く
    except Exception as e:
        raise PptError('テンプレートを開けません: %s\n%s' % (template, e))
    finally:
        app.AutomationSecurity = security
    if not keep:
        for i in range(pres.Slides.Count, 0, -1):
            pres.Slides(i).Delete()
        for i in range(pres.SectionProperties.Count, 0, -1):
            pres.SectionProperties.Delete(i, False)
    return pres


def open_target(target, template='', keep=False):
    """target は NEW、開いている資料の名前、またはファイルのパス。template と keep（元のスライドを残す）は NEW のときだけ使う。"""
    try:
        import win32com.client
        app = win32com.client.Dispatch('PowerPoint.Application')
        app.Visible = True
    except Exception as e:
        raise PptError('PowerPointを起動できません。\n%s' % e)
    if target == NEW:
        return _new(app, template, keep)
    for name, p in _named(app):
        if os.path.normcase(name) == os.path.normcase(target):
            return p
    if not os.path.isfile(target):
        raise PptError('出力先が見つかりません: %s' % target)
    return app.Presentations.Open(target)


def _kinds(shapes):
    return [s.PlaceholderFormat.Type for s in shapes if s.Type == PLACEHOLDER]


def _layout(master, last):
    """タイトルのほかに入力欄がいちばん少ないレイアウト（ふつうは「タイトルのみ」）。同じなら直前のスライドと同じもの。"""
    def score(c):
        kinds = _kinds(c.Shapes)
        return not any(k in TITLE for k in kinds), sum(k not in TITLE + FOOTERS for k in kinds), c.Name != last
    return min(master.CustomLayouts, key=score)


def _body(master, layout, W, H):
    """飾りやロゴのあるデザインなら、グラフを置く範囲 (左, 上, 右, 下)。なければ None（スライドを広く使う）。"""
    marks = [s for s in layout.Shapes if s.Type != PLACEHOLDER]
    if layout.DisplayMasterShapes:
        marks += [s for s in master.Shapes if s.Type != PLACEHOLDER]
    if not marks:
        return None
    for s in master.Shapes:
        if s.Type == PLACEHOLDER and s.PlaceholderFormat.Type == BODY:
            return s.Left, s.Top, s.Left + s.Width, s.Top + s.Height
    # マスターに本文欄がないので、端にある帯やロゴを避ける
    x0, y0, x1, y1 = W * 0.03, H * 0.03, W * 0.97, H * 0.97
    for s in marks:
        a, b, c, d = s.Left, s.Top, s.Left + s.Width, s.Top + s.Height
        if not s.Visible:
            continue
        if b >= H * 0.6:
            y1 = min(y1, b - 4)
        elif d <= H * 0.3:
            y0 = max(y0, d + 4)
        elif a >= W * 0.7:
            x1 = min(x1, a - 4)
        elif c <= W * 0.3:
            x0 = max(x0, c + 4)
    return x0, y0, x1, y1


class Page:
    """末尾に加えた、タイトルとグラフのスライド1枚。途中で失敗したら、作りかけのスライドは消す。"""

    def __init__(self, pres, title):
        self.W, self.H = pres.PageSetup.SlideWidth, pres.PageSetup.SlideHeight
        n = pres.Slides.Count
        master = pres.Slides(n).Design.SlideMaster if n else pres.SlideMaster       # 直前のスライドのデザインに合わせる
        layout = _layout(master, pres.Slides(n).CustomLayout.Name if n else '')
        self.body = _body(master, layout, self.W, self.H)
        self.slide = pres.Slides.AddSlide(n + 1, layout)
        self.left, self.width = self.W * 0.03, self.W * 0.94
        self.title = title

    def __enter__(self):
        try:
            self.top, bottom = self.H * 0.03, self.H * 0.97
            for i in range(self.slide.Shapes.Count, 0, -1):         # 使わない入力欄は残さない
                s = self.slide.Shapes(i)
                if s.Type == PLACEHOLDER and s.PlaceholderFormat.Type not in TITLE + FOOTERS:
                    s.Delete()
            if not self.slide.Shapes.HasTitle:
                self.text(self.title, self.left, self.H * 0.02, self.width, self.H * 0.09, 24)
                self.top = self.H * 0.11
            else:
                s = self.slide.Shapes.Title
                s.TextFrame.TextRange.Text = self.title
            if self.body:           # タイトルはデザインの位置のまま、グラフは本文の範囲に置く
                x0, self.top, x1, bottom = self.body
                self.left, self.width = x0, x1 - x0
                if self.slide.Shapes.HasTitle:
                    self._fit(s, x1)
                    a, b, c, d = s.Left, s.Top, s.Left + s.Width, s.Top + s.Height
                    if a < x1 and c > x0 and b < bottom and d > self.top:       # 重なるときは、広く残る側を使う
                        if bottom - d >= b - self.top:
                            self.top = d
                        else:
                            bottom = b
            elif self.slide.Shapes.HasTitle:
                if s.Top + s.Height > self.H * 0.15:    # タイトル欄が大きいテンプレートでは、グラフの場所を空けるため小さくする
                    s.Left, s.Top, s.Width, s.Height = self.left, self.H * 0.02, self.width, self.H * 0.09
                    s.TextFrame.TextRange.Font.Size = 24
                self.top = s.Top + s.Height
            self.height = bottom - self.top
        except Exception:
            self.slide.Delete()
            raise
        return self

    @staticmethod
    def _fit(s, right):
        """長いタイトルが欄からはみ出すときは、右へ広げ、それでも入らなければ文字を小さくする。"""
        text, h = s.TextFrame.TextRange, s.Height
        if text.BoundHeight <= h:
            return
        if s.Left + s.Width < right:
            s.Width = right - s.Left
            text.ParagraphFormat.Alignment = 1
        while text.BoundHeight > h and text.Font.Size > 12:
            text.Font.Size -= 2
        s.Height = h

    def __exit__(self, kind, *_):
        if kind:
            self.slide.Delete()

    def text(self, text, x, y, w, h, size, bold=False):
        s = self.slide.Shapes.AddTextbox(1, x, y, w, h)
        f = s.TextFrame
        f.AutoSize, f.WordWrap = 0, True
        f.MarginLeft = f.MarginRight = f.MarginTop = f.MarginBottom = 2
        f.VerticalAnchor = MIDDLE
        f.TextRange.Text = text
        f.TextRange.Font.Size, f.TextRange.Font.Bold = size, bold
        f.TextRange.ParagraphFormat.Alignment = CENTER
        s.Left, s.Top, s.Width, s.Height = x, y, w, h

    def picture(self, path, x, y, w, h, alt):
        self.slide.Shapes.AddPicture(path, 0, -1, x, y, w, h).AlternativeText = alt

    def table(self, head, rows):
        """PowerPoint上で編集できる表。1列目は左寄せ、ほかは右寄せ。"""
        n, m = len(rows) + 1, len(head)
        first = 0.36 if m > 2 else 0.5
        size = max(6, min(11, int((self.height * 0.97 / n - 3) / 1.25)))        # 行の高さに収まる文字
        shape = self.slide.Shapes.AddTable(n, m, self.left, self.top, self.width, self.height)
        t = shape.Table
        for j in range(m):
            t.Columns(j + 1).Width = self.width * (first if j == 0 else (1 - first) / (m - 1))
        for i, row in enumerate([head] + rows):
            for j, v in enumerate(row):
                f = t.Cell(i + 1, j + 1).Shape.TextFrame
                f.MarginTop = f.MarginBottom = 1
                f.VerticalAnchor = MIDDLE
                f.TextRange.Text = v
                f.TextRange.Font.Size = min(9, size) if i == 0 and m > 4 else size
                f.TextRange.ParagraphFormat.Alignment = 1 if j == 0 else CENTER if i == 0 else 3
        for i in range(n):
            t.Rows(i + 1).Height = self.height * 0.97 / n
