"""OpticStudio (ZOS-API) との通信。C#ブリッジのビルドと起動を受け持つ。"""
import ctypes
import glob
import hashlib
import json
import os
import subprocess
import sys
import time
import winreg

import seq_reader

HERE = os.path.dirname(os.path.abspath(__file__))
SOURCES = [os.path.join(HERE, n) for n in ('zos_bridge.cs', 'zos_lens.cs')]
# 設定とビルド結果の置き場所。exe版は、書き込めない場所に置かれても動くようにユーザーのフォルダーを使う
DATA = os.path.join(os.environ['LOCALAPPDATA'], 'LensViewer') if getattr(sys, 'frozen', False) else HERE
BUILD = os.path.join(DATA, '_build')
NO_WINDOW = 0x08000000


class ZemaxError(Exception):
    pass


def find_opticstudio():
    """OpticStudioのインストール先を返す。環境変数 OPTICSTUDIO_DIR があれば優先する。"""
    candidates = [os.environ.get('OPTICSTUDIO_DIR', '')]
    for sub in (r'SOFTWARE\Microsoft\Windows\CurrentVersion\Uninstall',
                r'SOFTWARE\WOW6432Node\Microsoft\Windows\CurrentVersion\Uninstall'):
        try:
            root = winreg.OpenKey(winreg.HKEY_LOCAL_MACHINE, sub)
        except OSError:
            continue
        with root:
            for i in range(winreg.QueryInfoKey(root)[0]):
                try:
                    with winreg.OpenKey(root, winreg.EnumKey(root, i)) as k:
                        if 'OpticStudio' in winreg.QueryValueEx(k, 'DisplayName')[0]:
                            candidates.append(winreg.QueryValueEx(k, 'InstallLocation')[0])
                except OSError:
                    pass
    for name in ('Ansys Zemax OpticStudio', 'Zemax OpticStudio'):
        candidates.append(os.path.join(os.environ.get('ProgramFiles', r'C:\Program Files'), name))
    for d in candidates:
        if d and os.path.isfile(os.path.join(d, 'ZOSAPI_Interfaces.dll')):
            return os.path.normpath(d)
    raise ZemaxError('OpticStudioが見つかりません。環境変数 OPTICSTUDIO_DIR でインストール先を指定してください。')


def build(zemax_dir):
    """ブリッジをビルドする。ソースとOpticStudioが前回と同じなら既存のexeを使う。"""
    refs = [os.path.join(zemax_dir, n) for n in ('ZOSAPI.dll', 'ZOSAPI_Interfaces.dll')]
    h = hashlib.sha1()
    for s in SOURCES:
        with open(s, 'rb') as f:
            h.update(f.read())
    for r in refs:
        st = os.stat(r)
        h.update(('%s|%d|%d' % (r, st.st_size, st.st_mtime)).encode('utf-8'))
    name = 'zos_bridge_%s.exe' % h.hexdigest()[:12]
    for folder in (HERE, BUILD):        # exe版には、作ったPCのOpticStudio用にビルドしたものを同梱してある
        if os.path.isfile(os.path.join(folder, name)):
            return os.path.join(folder, name)
    exe = os.path.join(BUILD, name)
    os.makedirs(BUILD, exist_ok=True)
    csc = os.path.join(os.environ['WINDIR'], r'Microsoft.NET\Framework64\v4.0.30319\csc.exe')
    if not os.path.isfile(csc):
        raise ZemaxError('.NET Framework 4 の csc.exe が見つかりません: ' + csc)
    cmd = [csc, '/nologo', '/utf8output', '/codepage:65001', '/platform:x64', '/optimize',
           '/r:System.Web.Extensions.dll', '/r:Microsoft.CSharp.dll', '/out:' + exe]
    p = subprocess.run(cmd + ['/r:' + r for r in refs] + SOURCES,
                       stdout=subprocess.PIPE, stderr=subprocess.STDOUT, creationflags=NO_WINDOW)
    if p.returncode:
        raise ZemaxError('ブリッジのビルドに失敗しました。\n' + p.stdout.decode('utf-8', 'replace'))
    return exe


def share_dlls(on):
    """exe版で同梱DLLの検索先を設定・解除する。設定したままだと、起動したOpticStudioにも引き継がれる。"""
    if getattr(sys, 'frozen', False):
        ctypes.windll.kernel32.SetDllDirectoryW(ctypes.c_wchar_p(sys._MEIPASS if on else None))


class Zemax:
    """OpticStudioを1つ起動して保持する。メソッドは応答が返るまで待つ。"""

    def __init__(self):
        zemax_dir = find_opticstudio()
        exe = build(zemax_dir)
        for i in range(20):         # ビルド直後はウイルス対策ソフトの検査で開けないことがある
            share_dlls(False)
            try:
                self.proc = subprocess.Popen([exe, zemax_dir, str(os.getpid())], stdin=subprocess.PIPE,
                                             stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                                             creationflags=NO_WINDOW)
                break
            except PermissionError:
                if i == 19:
                    raise
                time.sleep(0.5)
            finally:
                share_dlls(True)
        self.info = self._read()
        self.catalog, self.serial = None, 1
        self._remove_old_catalogs()

    def _read(self):
        while True:
            line = self.proc.stdout.readline()
            if not line:
                raise ZemaxError('OpticStudioとの接続が切れました。')
            if line.startswith(b'@@'):      # OpticStudio自身の出力行は読み飛ばす
                r = json.loads(line[2:].decode('utf-8'))
                if not r['ok']:
                    raise ZemaxError(r['error'])
                return r

    def _call(self, **q):
        try:
            self.proc.stdin.write((json.dumps(q) + '\n').encode('utf-8'))
            self.proc.stdin.flush()
        except OSError:
            raise ZemaxError('OpticStudioとの接続が切れました。')
        return self._read()['result']

    def load(self, path):
        """レンズを開く。.seq は解釈してOpticStudio上に組み立てる。戻り値: configs, labels, warnings など"""
        path = os.path.abspath(path)
        self._remove_catalog()
        if not path.lower().endswith('.seq'):
            info = self._call(cmd='load', path=path)
            return dict(info, labels=[''] * info['configs'], warnings=[], origins={})
        try:
            lens = seq_reader.read_seq(path)
            catalogs = seq_reader.resolve_glasses(lens, self.info['glass_dir'])
            if lens['private']:     # プライベートガラスは一時カタログで渡し、不要になったら消す
                name = 'LENSVIEWER_%d_%d' % (os.getpid(), self.serial)
                self.serial += 1
                self.catalog = os.path.join(self.info['glass_dir'], name + '.AGF')
                seq_reader.write_catalog(lens, self.catalog)
                catalogs.append(name)
        except seq_reader.SeqError as e:
            raise ZemaxError('CODE Vファイルを読み込めません。\n' + str(e))
        except OSError as e:
            raise ZemaxError('ファイルを読み書きできません: %s' % e)
        del lens['private']
        info = self._call(cmd='build', lens=dict(lens, catalogs=catalogs))
        return dict(info, labels=lens['labels'], warnings=lens['warnings'], origins=lens['origins'])

    def _remove_catalog(self, wait=0):
        """一時カタログを消す。OpticStudioが使用中で消せなければ、最長 wait 秒まで待つ。"""
        end = time.time() + wait
        for ext in ('.AGF', '.BGF') if self.catalog else ():     # BGFはOpticStudioが作るバイナリ版
            while os.path.exists(self.catalog[:-4] + ext):
                try:
                    os.remove(self.catalog[:-4] + ext)
                except OSError:
                    if time.time() > end:
                        break
                    time.sleep(0.3)
        self.catalog = None

    def _remove_old_catalogs(self):
        """異常終了で残った一時カタログ（1日以上前のもの）を消す。"""
        for p in glob.glob(os.path.join(self.info['glass_dir'], 'LENSVIEWER_*.?GF')):
            try:
                if time.time() - os.path.getmtime(p) > 86400:
                    os.remove(p)
            except OSError:
                pass

    def analyze(self, **settings):
        return self._call(cmd='analyze', **settings)

    def close(self):
        """標準入力を閉じるとブリッジがOpticStudioを終了させる。"""
        try:
            self.proc.stdin.close()
            self.proc.wait(30)
        except (OSError, subprocess.TimeoutExpired):
            self.proc.kill()
        self._remove_catalog(wait=20)       # 強制終了した後、OpticStudioが終わるまで約10秒かかる
