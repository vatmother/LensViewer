# exe版のビルド設定。build_exe.bat から使う
import fnmatch
import os
import sys

sys.path.insert(0, SPECPATH)
import bridge

# 通信用プログラムは、起動時にビルドしなくてよいように同梱する
BRIDGE = bridge.build(bridge.find_opticstudio())
a = Analysis(
    ['lens_viewer.py'],
    datas=[('zos_bridge.cs', '.'), ('zos_lens.cs', '.'), (BRIDGE, '.'), ('README.md', '.'), ('glass_catalogs', 'glass_catalogs')],
    excludes=['tkinter', '_tkinter', 'IPython', 'scipy', 'pandas', 'jedi', 'zmq', 'tornado', 'jinja2', 'sphinx', 'docutils', 'notebook',
              'psutil', 'PyQt5.QtWebEngineWidgets', 'PyQt5.QtQml', 'PyQt5.QtQuick'])
# Anacondaでは、numpyが使わないMKLまで約600MB入るので除く（このnumpyはOpenBLASを使う）
UNUSED = ['mkl_*.dll', 'svml_dispmd.dll', 'libmmd*.dll', 'libifcore*.dll', 'libifport*.dll', 'libirngmd.dll', 'libiomp5md.dll']
used = lambda toc: [b for b in toc if not any(fnmatch.fnmatch(os.path.basename(b[0]).lower(), u) for u in UNUSED)]
a.binaries, a.datas = used(a.binaries), used(a.datas)      # Anacondaのnumpyの分はデータ側に入る
exe = EXE(PYZ(a.pure), a.scripts, exclude_binaries=True, name='LensViewer', console=False)
COLLECT(exe, a.binaries, a.datas, name='LensViewer')
