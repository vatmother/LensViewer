// ZOS-API ブリッジ
//   標準入力から1行1コマンドのJSONを受け取り、OpticStudioで計算した結果を
//   "@@" で始まる1行のJSONとして標準出力へ返す。レンズファイルは一切保存しない。
//   ビルドは bridge.py が自動で行う（.NET Framework 付属の csc.exe、C# 5）。
using System;
using System.Collections.Generic;
using System.IO;
using System.Linq;
using System.Reflection;
using System.Runtime.CompilerServices;
using System.Text;
using System.Web.Script.Serialization;
using ZOSAPI;
using ZOSAPI.Analysis;
using ZOSAPI.Analysis.Data;
using ZOSAPI.Analysis.Settings;
using ZOSAPI.Analysis.Settings.Aberrations;
using ZOSAPI.Analysis.Settings.Fans;
using ZOSAPI.Analysis.Settings.Mtf;
using ZOSAPI.Editors.LDE;
using ZOSAPI.SystemData;
using ZOSAPI.Tools.RayTrace;

static class Program
{
    static StreamWriter output;
    static readonly JavaScriptSerializer json = new JavaScriptSerializer { MaxJsonLength = int.MaxValue };

    static void Send(object o)
    {
        output.WriteLine("@@" + json.Serialize(o));
        output.Flush();
    }

    static int Main(string[] args)
    {
        output = new StreamWriter(Console.OpenStandardOutput(), new UTF8Encoding(false));
        string dir = args[0];
        AppDomain.CurrentDomain.AssemblyResolve += (s, e) =>
        {
            string p = Path.Combine(dir, new AssemblyName(e.Name).Name + ".dll");
            return File.Exists(p) ? Assembly.LoadFrom(p) : null;
        };
        // GUIが異常終了したら、計算中でも自分を終了する（OpticStudioも連動して終了する）
        var parent = System.Diagnostics.Process.GetProcessById(int.Parse(args[1]));
        new System.Threading.Thread(() => { parent.WaitForExit(); Environment.Exit(2); }) { IsBackground = true }.Start();
        try { return Session.Run(json, Send); }
        catch (Exception ex)
        {
            Send(new { ok = false, fatal = true, error = ex.Message });
            return 1;
        }
    }
}

static partial class Session
{
    static IZOSAPI_Application app;
    static IOpticalSystem sys;

    [MethodImpl(MethodImplOptions.NoInlining)]
    public static int Run(JavaScriptSerializer json, Action<object> send)
    {
        var connection = new ZOSAPI_Connection();
        app = connection.CreateNewApplication();
        if (app == null) throw new Exception("OpticStudioを起動できませんでした。");
        try
        {
            if (!app.IsValidLicenseForAPI)
                throw new Exception("ZOS-APIを使用できるライセンスがありません（状態: " + app.LicenseStatus + "）。");
            sys = app.PrimarySystem;
            send(new { ok = true, license = app.LicenseStatus.ToString(), samples = app.SamplesDir, glass_dir = app.GlassDir });

            var input = new StreamReader(Console.OpenStandardInput(), new UTF8Encoding(false));
            string line;
            while ((line = input.ReadLine()) != null)
            {
                if (line.Trim().Length == 0) continue;
                try
                {
                    var q = json.Deserialize<Dictionary<string, object>>(line);
                    string cmd = (string)q["cmd"];
                    if (cmd == "quit") break;
                    if (cmd == "load" || cmd == "build")
                    {
                        source = q; applied = "";
                        send(new { ok = true, result = Open() });
                    }
                    else if (cmd == "analyze") send(new { ok = true, result = Analyze(q) });
                    else throw new Exception("不明なコマンド: " + cmd);
                }
                catch (Exception ex) { send(new { ok = false, error = ex.Message }); }
            }
        }
        finally { app.CloseApplication(); }
        return 0;
    }

    // ---------------------------------------------------------------- 読み込み
    static Dictionary<string, object> source;   // 最後に開いたレンズ（loadのpath、またはbuildのlens）
    static string applied = "";                 // 視野・波長を変更済みならその内容

    static object Open()
    {
        if ((string)source["cmd"] == "load") Load((string)source["path"]);
        else Build((Dictionary<string, object>)source["lens"]);
        return new { configs = sys.MCE.NumberOfConfigurations, config = sys.MCE.CurrentConfiguration };
    }

    static void Load(string path)
    {
        if (!File.Exists(path)) throw new Exception("ファイルが見つかりません: " + path);
        // OpticStudioは壊れたzmxでも読み込み成功を返し、後の解析で停止するため先に調べる
        if (path.EndsWith(".zmx", StringComparison.OrdinalIgnoreCase) && !File.ReadLines(path).Any(l => l.StartsWith("SURF ")))
            throw new Exception("レンズデータではないか、壊れているファイルです: " + path);
        if (!sys.LoadFile(path, false)) throw new Exception("OpticStudioがファイルを読み込めませんでした: " + path);
        if (sys.Mode != SystemType.Sequential) throw new Exception("シーケンシャルモードのレンズのみ対応しています。");
    }

    // ------------------------------------------------------------------ 解析
    static int Int(Dictionary<string, object> q, string k) { return Convert.ToInt32(q[k]); }

    static object Analyze(Dictionary<string, object> q)
    {
        int cfg = Int(q, "config");
        // 視野・波長の変更はメモリー上のレンズに対して行う。条件が変わったら元のレンズを開き直す
        string want = q.ContainsKey("override") && q["override"] != null
            ? new JavaScriptSerializer().Serialize(q["override"]) + "@" + cfg : "";
        if (want != applied && applied != "") { applied = ""; Open(); }
        if (cfg != sys.MCE.CurrentConfiguration && !sys.MCE.SetCurrentConfiguration(cfg))
            throw new Exception("コンフィグレーション " + cfg + " に切り替えられません。");
        if (want != applied) { applied = want; Override((Dictionary<string, object>)q["override"]); }
        string status = sys.UpdateStatus();

        parts = q.ContainsKey("parts") && q["parts"] != null
            ? new HashSet<string>(((System.Collections.IEnumerable)q["parts"]).Cast<string>()) : null;
        var errors = new Dictionary<string, string>();
        var r = new Dictionary<string, object>();
        r["seconds"] = new Dictionary<string, object>();
        r["system"] = SystemInfo(status);
        bool scanX = ScanX();
        Try(r, errors, "surfaces", () => Surfaces());
        Try(r, errors, "paraxial", () => Paraxial(q));
        Try(r, errors, "rays", () => LayoutRays(Int(q, "layout_rays")));
        Try(r, errors, "spherical", () => Series(sys.Analyses.New_LongitudinalAberration(), null));
        Try(r, errors, "field", () => Series(sys.Analyses.New_FieldCurvatureAndDistortion(), s =>
        {
            var f = (IAS_FieldCurvatureAndDistortion)s;
            f.Wavelength.UseAllWavelengths();
            f.Distortion = (Distortions)Enum.Parse(typeof(Distortions), (string)q["distortion"]);
            f.ScanType = scanX ? FieldScanDirections.Plus_X : FieldScanDirections.Plus_Y;
        }));
        Try(r, errors, "fan", () => Series(sys.Analyses.New_RayFan(), s =>
        {
            var f = (IAS_Fan)s;
            f.Field.UseAllFields();
            f.Wavelength.UseAllWavelengths();
            f.Surface.UseImageSurface();
            f.NumberOfRays = Int(q, "fan_rays");
        }));
        Try(r, errors, "mtf", () => Mtf(q, scanX));
        r["errors"] = errors;
        return r;
    }

    static void Try(Dictionary<string, object> r, Dictionary<string, string> errors, string key, Func<object> f)
    {
        var sw = System.Diagnostics.Stopwatch.StartNew();
        if (parts != null && !parts.Contains(key)) return;
        try { r[key] = f(); }
        catch (Exception ex) { r[key] = null; errors[key] = ex.Message; }
        ((Dictionary<string, object>)r["seconds"])[key] = Math.Round(sw.Elapsed.TotalSeconds, 2);
    }

    static HashSet<string> parts;       // 計算する項目。nullなら全部

    static object SystemInfo(string status)
    {
        double efl, pfno, rfno, pih, mag;
        sys.LDE.GetFirstOrderData(out efl, out pfno, out rfno, out pih, out mag);
        var F = sys.SystemData.Fields;
        var W = sys.SystemData.Wavelengths;
        return new
        {
            name = sys.SystemName,
            file = sys.SystemFile,
            status = status,
            unit = sys.SystemData.Units.LensUnits.ToString(),
            afocal = sys.SystemData.Aperture.AFocalImageSpace,
            efl = efl, pfno = pfno, rfno = rfno, pih = pih, mag = mag,
            field_type = F.GetFieldType().ToString(),
            aiming = sys.SystemData.RayAiming.RayAiming.ToString(),
            vignetting = Enumerable.Range(1, F.NumberOfFields).Select(i => F.GetField(i)).Select(f => new[] { f.VDX, f.VDY, f.VCX, f.VCY }).ToArray(),
            fields = Enumerable.Range(1, F.NumberOfFields).Select(i => new[] { F.GetField(i).X, F.GetField(i).Y }).ToArray(),
            waves = Enumerable.Range(1, W.NumberOfWavelengths).Select(i => W.GetWavelength(i).Wavelength).ToArray(),
            weights = Enumerable.Range(1, W.NumberOfWavelengths).Select(i => W.GetWavelength(i).Weight).ToArray(),
            primary = Primary()
        };
    }

    static int Primary()
    {
        var W = sys.SystemData.Wavelengths;
        for (int i = 1; i <= W.NumberOfWavelengths; i++) if (W.GetWavelength(i).IsPrimary) return i;
        return 1;
    }

    // Y視野がすべて0でX視野だけが定義されているときはX方向へ走査する
    static bool ScanX()
    {
        var F = sys.SystemData.Fields;
        var f = Enumerable.Range(1, F.NumberOfFields).Select(i => F.GetField(i)).ToArray();
        return f.All(a => a.Y == 0) && f.Any(a => a.X != 0);
    }

    static double[][] NormalizedFields()
    {
        var F = sys.SystemData.Fields;
        var f = Enumerable.Range(1, F.NumberOfFields).Select(i => new[] { F.GetField(i).X, F.GetField(i).Y }).ToArray();
        double mx = f.Max(a => Math.Abs(a[0])), my = f.Max(a => Math.Abs(a[1]));
        if (F.Normalization == FieldNormalizationType.Radial) mx = my = f.Max(a => Math.Sqrt(a[0] * a[0] + a[1] * a[1]));
        return f.Select(a => new[] { mx > 0 ? a[0] / mx : 0, my > 0 ? a[1] / my : 0 }).ToArray();
    }

    // ------------------------------------------------------- 面データと断面形状
    static object Surfaces()
    {
        var L = sys.LDE;
        int nw = sys.SystemData.Wavelengths.NumberOfWavelengths, pw = Primary();
        var list = new List<object>();
        for (int i = 0; i < L.NumberOfSurfaces; i++)
        {
            var s = L.GetSurfaceAt(i);
            string glass; double nd, vd, dpgf;
            bool hasGlass = L.GetGlass(i, out glass, out nd, out vd, out dpgf);
            if (!hasGlass && !s.IsObject && s.MaterialCell.Solve == ZOSAPI.Editors.SolveType.MaterialModel)
            {
                var model = s.MaterialCell.GetSolveData()._S_MaterialModel;     // Nd・νdで指定した硝材
                nd = model.IndexNd; vd = model.AbbeVd; hasGlass = true;
            }
            var idx = new double[nw + 1];
            L.GetIndex(i, nw + 1, idx);
            var m = new double[12];
            bool hasMatrix = L.GetGlobalMatrix(i, out m[0], out m[1], out m[2], out m[3], out m[4], out m[5],
                                               out m[6], out m[7], out m[8], out m[9], out m[10], out m[11]);
            double sd = s.SemiDiameter;
            var profile = new List<double[]>();
            const int N = 40;
            if (sd > 0 && sd < 1e8 && !double.IsInfinity(sd))
                for (int k = -N; k <= N; k++)
                {
                    double y = sd * k / N, sag, alt;
                    if (L.GetSag(i, 0, y, out sag, out alt) && !double.IsNaN(sag) && !double.IsInfinity(sag))
                        profile.Add(new[] { y, sag });
                }
            list.Add(new
            {
                no = i, type = s.Type.ToString(), type_name = s.TypeName, comment = s.Comment,
                radius = s.Radius, thickness = s.Thickness, material = s.Material ?? "",
                has_glass = hasGlass, nd = nd, vd = vd, index = idx, primary = pw,
                sd = sd, mech = s.MechanicalSemiDiameter, conic = s.Conic,
                stop = s.IsStop, image = s.IsImage, obj = s.IsObject,
                matrix = hasMatrix ? m : null, profile = profile,
                par = s.Type == SurfaceType.Standard ? new object[0] : Parameters(s)
            });
        }
        return list;
    }

    // 標準面以外の追加パラメーター（非球面係数など）のうち0でないもの
    static object[] Parameters(ILDERow s)
    {
        var a = new List<object>();
        for (int k = 1; k <= 24; k++)
        {
            try
            {
                var c = s.GetSurfaceCell((SurfaceColumn)((int)SurfaceColumn.Par1 + k - 1));
                if (c == null || !c.IsActive) continue;
                double v = c.DataType == ZOSAPI.Editors.CellDataType.Integer ? c.IntegerValue : c.DoubleValue;
                if (v != 0) a.Add(new { name = c.Header, value = v });
            }
            catch (Exception) { /* 文字列など数値でないセルは表示対象外 */ }
        }
        return a.ToArray();
    }

    // ----------------------------------------------------------------- 光線追跡
    // rays: {Hx, Hy, Px, Py}。戻り値: {error, vignette, X, Y, Z, L, M, N}
    static double[][] Trace(int surface, int wave, IList<double[]> rays)
    {
        var res = new double[rays.Count][];
        var tool = sys.Tools.OpenBatchRayTrace();
        if (tool == null) throw new Exception("光線追跡ツールを開けません。");
        try
        {
            var d = tool.CreateNormUnpol(rays.Count, RaysType.Real, surface);
            foreach (var r in rays) d.AddRay(wave, r[0], r[1], r[2], r[3], OPDMode.None);
            tool.RunAndWaitForCompletion();
            d.StartReadingResults();
            int n, err, vig; double x, y, z, l, m, nn, l2, m2, n2, opd, inten;
            for (int k = 0; k < rays.Count; k++)
            {
                if (!d.ReadNextResult(out n, out err, out vig, out x, out y, out z, out l, out m, out nn,
                                      out l2, out m2, out n2, out opd, out inten)) break;
                res[n - 1] = new[] { err, vig, x, y, z, l, m, nn };
            }
        }
        finally { tool.Close(); }
        if (res.Any(a => a == null)) throw new Exception("光線追跡の結果を取得できませんでした。");
        return res;
    }

    static object LayoutRays(int count)
    {
        var rays = new List<double[]>();
        var field = new List<int>();
        var H = NormalizedFields();
        for (int f = 0; f < H.Length; f++)
            for (int k = 0; k < count; k++)
            {
                rays.Add(new[] { H[f][0], H[f][1], 0, count == 1 ? 0 : -1 + 2.0 * k / (count - 1) });
                field.Add(f);
            }
        int pw = Primary();
        var at = new List<double[][]>();
        for (int s = 0; s < sys.LDE.NumberOfSurfaces; s++) at.Add(Trace(s, pw, rays));
        return new { field = field, at = at };
    }

    // ------------------------------------------------------------ 解析ウィンドウ
    static List<object> Series(IA_ a, Action<IAS_> setup)
    {
        try
        {
            if (setup != null) setup(a.GetSettings());
            a.ApplyAndWaitForCompletion();
            IAR_ r = a.GetResults();
            var list = new List<object>();
            for (int i = 0; i < r.NumberOfDataSeries; i++)
            {
                var d = r.GetDataSeries(i);
                int rows = d.YData.Rows, cols = d.YData.Cols;
                double[,] y = d.YData.Data;
                var ys = new double[cols][];
                for (int c = 0; c < cols; c++)
                {
                    ys[c] = new double[rows];
                    for (int k = 0; k < rows; k++) ys[c][k] = y[k, c];
                }
                list.Add(new { desc = d.Description, xlabel = d.XLabel, labels = d.SeriesLabels, x = d.XData.Data, y = ys });
            }
            if (list.Count == 0)
            {
                string msg = r.NumberOfMessages > 0 ? r.GetMessageAt(0).Text : "";
                throw new Exception("解析結果がありません。" + msg);
            }
            return list;
        }
        finally { a.Close(); }
    }

    static object Mtf(Dictionary<string, object> q, bool scanX)
    {
        var fr = ((System.Collections.IEnumerable)q["freqs"]).Cast<object>().Select(Convert.ToDouble).Concat(new double[6]).Take(6).ToArray();
        var series = Series(sys.Analyses.New_FftMtfvsField(), s =>
        {
            var m = (IAS_FftMtfvsField)s;
            m.Wavelength.UseAllWavelengths();
            m.SampleSize = (SampleSizes)Enum.Parse(typeof(SampleSizes), (string)q["sampling"]);
            m.ScanType = scanX ? ScanTypes.Plus_X : ScanTypes.Plus_Y;
            m.RemoveVignetting = q.ContainsKey("remove_vignetting") && (bool)q["remove_vignetting"];
            m.FieldDensity = Int(q, "field_density");
            m.Freq_1 = fr[0]; m.Freq_2 = fr[1]; m.Freq_3 = fr[2];
            m.Freq_4 = fr[3]; m.Freq_5 = fr[4]; m.Freq_6 = fr[5];
        });
        // 視野座標 → 主光線の像高（主波長、軸上主光線の到達点が基準）
        var x = (double[])((dynamic)series[0]).x;
        double max = x[x.Length - 1];
        var rays = new List<double[]> { new double[] { 0, 0, 0, 0 } };
        foreach (double v in x)
        {
            double h = max != 0 ? v / max : 0;
            rays.Add(new[] { scanX ? h : 0, scanX ? 0 : h, 0, 0 });
        }
        var t = Trace(sys.LDE.NumberOfSurfaces - 1, Primary(), rays);
        var height = t.Skip(1).Select(a => a[0] != 0 ? double.NaN
            : Math.Sqrt(Math.Pow(a[2] - t[0][2], 2) + Math.Pow(a[3] - t[0][3], 2))).ToArray();
        return new { series = series, height = height };
    }
}
