// ZOS-API ブリッジのうち、レンズの組み立て（CODE V）、視野・波長の変更、近軸量の計算
using System;
using System.Collections;
using System.Collections.Generic;
using System.Linq;
using ZOSAPI;
using ZOSAPI.Editors;
using ZOSAPI.Editors.LDE;
using ZOSAPI.Editors.MCE;
using ZOSAPI.Editors.MFE;
using ZOSAPI.SystemData;

static partial class Session
{
    static double D(object o) { return Convert.ToDouble(o); }
    static double[] Ds(object o) { return ((IEnumerable)o).Cast<object>().Select(D).ToArray(); }
    static T En<T>(object o) { return (T)Enum.Parse(typeof(T), (string)o); }
    static bool Varies(double[] v) { return v.Any(a => a != v[0]); }

    // ------------------------------------------------- seq_reader.py の結果を組み立てる
    static void Build(Dictionary<string, object> lens)
    {
        sys.New(false);
        var mode = sys.UpdateMode;
        sys.UpdateMode = LensUpdateMode.None;       // 1項目ごとの再計算を止め、最後にまとめて行う
        try { BuildLens(lens); }
        finally { sys.UpdateMode = mode; }
        sys.UpdateStatus();
    }

    static void BuildLens(Dictionary<string, object> lens)
    {
        if (sys.Mode != SystemType.Sequential) sys.MakeSequential();
        var data = sys.SystemData;
        data.TitleNotes.Title = (string)lens["title"];
        data.Units.LensUnits = En<ZemaxSystemUnits>(lens["unit"]);

        app.UpdateFileLists();
        foreach (string c in (IEnumerable)lens["catalogs"])
            if (!data.MaterialCatalogs.IsCatalogInUse(c) && !data.MaterialCatalogs.AddCatalog(c))
                throw new Exception("硝材カタログ " + c + " を使用できません。");

        SetWaves(Ds(lens["waves"]), Ds(lens["weights"]), Int(lens, "primary"));

        // 面
        var L = sys.LDE;
        var S = ((IEnumerable)lens["surfaces"]).Cast<Dictionary<string, object>>().ToArray();
        while (L.NumberOfSurfaces < S.Length) L.InsertNewSurfaceAt(1);
        for (int i = 0; i < S.Length; i++)
        {
            var s = S[i];
            var row = L.GetSurfaceAt(i);
            var coef = (Dictionary<string, object>)s["coef"];
            var zern = (Dictionary<string, object>)s["zern"];
            if (coef.Count > 0)
            {
                bool high = coef.Keys.Any(k => int.Parse(k) > 16);
                if (!row.ChangeType(row.GetSurfaceTypeSettings(high ? SurfaceType.ExtendedAsphere : SurfaceType.EvenAspheric)))
                    throw new Exception("S" + i + " を非球面に変更できません。");
                if (high)
                {
                    var a = (ISurfaceExtendedAsphere)row.SurfaceData;
                    a.NumberOfTerms = coef.Keys.Max(k => int.Parse(k)) / 2;
                    a.NormRadius = 1;
                    foreach (var k in coef) a.SetCoeff_P_NthEvenPower(int.Parse(k.Key), D(k.Value));     // 引数は次数
                }
                else
                    foreach (var k in coef) row.GetSurfaceCell(EvenTerm(int.Parse(k.Key))).DoubleValue = D(k.Value);
            }
            if (zern.Count > 0)
            {
                if (!row.ChangeType(row.GetSurfaceTypeSettings(SurfaceType.ZernikeFringeSag)))
                    throw new Exception("S" + i + " をZernike面に変更できません。");
                var z = (ISurfaceZernikeFringeSag)row.SurfaceData;
                z.NumberOfTerms = zern.Keys.Max(k => int.Parse(k));
                z.NormRadius = D(s["nrad"]);
                foreach (var k in zern) z.SetNthZernikeCoefficient(int.Parse(k.Key), D(k.Value));
            }
            double c = D(s["cv"]);
            row.Radius = c == 0 ? double.PositiveInfinity : 1 / c;
            row.Conic = D(s["conic"]);
            row.Comment = (string)s["comment"];
            if ((bool)s["stop"]) row.TypeData.IsStop = true;
            double t = Ds(s["thickness"])[0];
            if (i < S.Length - 1) row.Thickness = i == 0 && t >= 1e10 ? double.PositiveInfinity : t;
            if ((bool)s["mirror"]) row.Material = "MIRROR";
            else if (s["model"] != null)
            {
                var sol = row.MaterialCell.CreateSolveType(SolveType.MaterialModel);
                var nv = Ds(s["model"]);
                sol._S_MaterialModel.IndexNd = nv[0];
                sol._S_MaterialModel.AbbeVd = nv[1];
                row.MaterialCell.SetSolveData(sol);
            }
            else if ((string)s["glass"] != "") row.Material = (string)s["glass"];
            if (s["semi"] != null) row.SemiDiameter = D(s["semi"]);
            var dec = ((IEnumerable)s["dec"]).Cast<object>().Select(Ds).ToArray();     // X, Y, α, β, γ
            if (dec.Any(v => v.Any(a => a != 0)))
            {
                var td = row.TiltDecenterData;
                td.BeforeSurfaceOrder = TiltDecenterOrderType.Decenter_Tilt;
                td.BeforeSurfaceDecenterX = dec[0][0]; td.BeforeSurfaceDecenterY = dec[1][0];
                td.BeforeSurfaceTiltX = dec[2][0]; td.BeforeSurfaceTiltY = dec[3][0]; td.BeforeSurfaceTiltZ = dec[4][0];
                if ((bool)s["dar"]) td.SetAfterSurfaceModeReverseThis();
            }
        }

        // 明るさと視野
        data.Aperture.ApertureType = En<ZemaxApertureType>(lens["aperture_type"]);
        data.Aperture.ApertureValue = Ds(lens["aperture"])[0];
        var fields = ((IEnumerable)lens["fields"]).Cast<Dictionary<string, object>>().ToArray();
        SetFields(En<FieldType>(lens["field_type"]), fields.Select(f => new[] { Ds(f["x"])[0], Ds(f["y"])[0], D(f["weight"]) }).ToArray());
        for (int i = 0; i < fields.Length; i++)
        {
            var f = data.Fields.GetField(i + 1);
            f.VDX = Ds(fields[i]["vdx"])[0]; f.VDY = Ds(fields[i]["vdy"])[0];
            f.VCX = Ds(fields[i]["vcx"])[0]; f.VCY = Ds(fields[i]["vcy"])[0];
        }
        // CODE Vの口径食係数は近軸入射瞳が基準なので、光線エイミングは使わない
        data.RayAiming.RayAiming = RayAimingMethod.Off;

        // ズーム
        int nz = Int(lens, "configs");
        while (sys.MCE.NumberOfConfigurations < nz) sys.MCE.AddConfiguration(false);
        firstOperand = true;
        if (nz > 1)
        {
            Zoom(MultiConfigOperandType.APER, 0, Ds(lens["aperture"]));
            var types = new[] { MultiConfigOperandType.CBDX, MultiConfigOperandType.CBDY, MultiConfigOperandType.CBTX,
                                MultiConfigOperandType.CBTY, MultiConfigOperandType.CBTZ };
            for (int i = 0; i < S.Length - 1; i++)
            {
                Zoom(MultiConfigOperandType.THIC, i, Ds(S[i]["thickness"]));
                var dec = ((IEnumerable)S[i]["dec"]).Cast<object>().Select(Ds).ToArray();
                for (int k = 0; k < 5; k++) Zoom(types[k], i, dec[k]);
            }
            for (int i = 0; i < fields.Length; i++)     // MCEの視野番号は0始まり
            {
                Zoom(MultiConfigOperandType.XFIE, i, Ds(fields[i]["x"]));
                Zoom(MultiConfigOperandType.YFIE, i, Ds(fields[i]["y"]));
                Zoom(MultiConfigOperandType.FVDX, i, Ds(fields[i]["vdx"]));
                Zoom(MultiConfigOperandType.FVDY, i, Ds(fields[i]["vdy"]));
                Zoom(MultiConfigOperandType.FVCX, i, Ds(fields[i]["vcx"]));
                Zoom(MultiConfigOperandType.FVCY, i, Ds(fields[i]["vcy"]));
            }
            sys.MCE.SetCurrentConfiguration(1);
        }
        if ((bool)lens["pim"])      // 近軸像面までの距離のソルブ
        {
            var cell = L.GetSurfaceAt(S.Length - 2).ThicknessCell;
            var sol = cell.CreateSolveType(SolveType.MarginalRayHeight);
            cell.SetSolveData(sol);
        }
        // 硝材が正しく割り当てられたか確かめる
        for (int i = 0; i < S.Length; i++)
        {
            string g = (string)S[i]["glass"], now = L.GetSurfaceAt(i).Material ?? "";
            if (g != "" && S[i]["model"] == null && !(bool)S[i]["mirror"] && !g.Equals(now, StringComparison.OrdinalIgnoreCase))
                throw new Exception("S" + i + " の硝材 " + g + " を設定できませんでした。");
        }
    }

    static bool firstOperand;

    static void Zoom(MultiConfigOperandType type, int target, double[] v)
    {
        if (!Varies(v)) return;
        var M = sys.MCE;
        var row = firstOperand && M.NumberOfOperands > 0 ? M.GetOperandAt(1) : M.AddOperand();
        firstOperand = false;
        if (!row.ChangeType(type)) throw new Exception("ズームの項目 " + type + " を設定できません。");
        if (type != MultiConfigOperandType.APER) row.Param1 = target;
        for (int c = 1; c <= v.Length; c++) row.GetOperandCell(c).DoubleValue = v[c - 1];
    }

    // ------------------------------------------------------------- 視野と波長
    static void SetWaves(double[] w, double[] weight, int primary)
    {
        var W = sys.SystemData.Wavelengths;
        while (W.NumberOfWavelengths > w.Length) W.RemoveWavelength(W.NumberOfWavelengths);
        for (int i = 0; i < w.Length; i++)
            if (i < W.NumberOfWavelengths) { W.GetWavelength(i + 1).Wavelength = w[i]; W.GetWavelength(i + 1).Weight = weight[i]; }
            else W.AddWavelength(w[i], weight[i]);
        W.GetWavelength(primary).MakePrimary();
    }

    static void SetFields(FieldType type, double[][] f)     // f: {X, Y, 重み}
    {
        var F = sys.SystemData.Fields;
        while (F.NumberOfFields > 1) F.RemoveField(F.NumberOfFields);
        F.ClearVignetting();
        F.SetFieldType(type);
        for (int i = 0; i < f.Length; i++)
            if (i == 0) { var a = F.GetField(1); a.X = f[0][0]; a.Y = f[0][1]; a.Weight = f[0][2]; }
            else F.AddField(f[i][0], f[i][1], f[i][2]);
    }

    static void RemoveOperands(params string[] types)
    {
        var M = sys.MCE;
        for (int i = M.NumberOfOperands; i >= 1; i--)
            if (types.Contains(M.GetOperandAt(i).Type.ToString()))
            {
                // 最後の1行は削除できないので無効にする
                if (M.NumberOfOperands > 1) M.RemoveOperandAt(i);
                else M.GetOperandAt(i).ChangeType(MultiConfigOperandType.MOFF);
            }
    }

    // 各視野の主光線の像高
    static double[] ChiefHeights()
    {
        var rays = new List<double[]> { new double[] { 0, 0, 0, 0 } };
        rays.AddRange(NormalizedFields().Select(h => new[] { h[0], h[1], 0, 0 }));
        var t = Trace(sys.LDE.NumberOfSurfaces - 1, Primary(), rays);
        return t.Skip(1).Select(a => a[0] != 0 ? double.NaN
            : Math.Sqrt(Math.Pow(a[2] - t[0][2], 2) + Math.Pow(a[3] - t[0][3], 2))).ToArray();
    }

    static void Override(Dictionary<string, object> o)
    {
        if (o["aiming"] != null) sys.SystemData.RayAiming.RayAiming = En<RayAimingMethod>(o["aiming"]);
        var w = o["waves"] as Dictionary<string, object>;
        if (w != null)
        {
            RemoveOperands("WAVE", "WLWT", "PRWV");
            SetWaves(Ds(w["values"]), Ds(w["weights"]), Int(w, "primary"));
        }
        var fo = o["fields"] as Dictionary<string, object>;
        if (fo == null) return;

        // 元の口径食係数を像高の関数とみなし、新しい視野へ補間して引き継ぐ
        var F = sys.SystemData.Fields;
        var old = Enumerable.Range(1, F.NumberOfFields).Select(i => F.GetField(i))
            .Select(f => new[] { f.VDX, f.VDY, f.VCX, f.VCY, f.VAN }).ToArray();
        bool vignetted = old.Any(v => v.Any(a => Math.Abs(a) > 1e-9));
        double[] h0 = vignetted ? ChiefHeights() : null;
        RemoveOperands("XFIE", "YFIE", "FLTP", "FLWT", "FVDX", "FVDY", "FVCX", "FVCY", "FVAN");
        SetFields(En<FieldType>(fo["type"]), Ds(fo["values"]).Select(y => new[] { 0, y, 1.0 }).ToArray());
        if (!vignetted) return;
        double[] h1 = ChiefHeights();
        var order = Enumerable.Range(0, h0.Length).Where(i => !double.IsNaN(h0[i])).OrderBy(i => h0[i]).ToArray();
        if (order.Length == 0) return;
        for (int i = 0; i < h1.Length; i++)
        {
            if (double.IsNaN(h1[i])) continue;
            int hi = Array.FindIndex(order, k => h0[k] >= h1[i]);
            int b = hi < 0 ? order.Last() : order[hi], a = hi <= 0 ? b : order[hi - 1];    // 範囲外は端の値
            double t = h0[b] - h0[a] > 1e-12 ? (h1[i] - h0[a]) / (h0[b] - h0[a]) : 0;
            var v = old[a].Zip(old[b], (p, q) => p + (q - p) * t).ToArray();
            var f = F.GetField(i + 1);
            f.VDX = v[0]; f.VDY = v[1]; f.VCX = v[2]; f.VCY = v[3]; f.VAN = v[4];
        }
    }

    // ---------------------------------------------------------------- 近軸量
    static double Efl(int s1, int s2) { return sys.MFE.GetOperandValue(MeritOperandType.EFLY, s1, s2, 0, 0, 0, 0, 0, 0); }

    static bool Glass(int i)
    {
        string m = sys.LDE.GetSurfaceAt(i).Material;
        return !string.IsNullOrEmpty(m) && m.ToUpperInvariant() != "MIRROR";
    }

    // 群の境界（この面の後ろで分ける）。ズームで変化する空気間隔、なければ絞りの位置
    static List<int> AutoBreaks(out string how)
    {
        int first = 1, last = sys.LDE.NumberOfSurfaces - 2;
        while (first <= last && !Glass(first)) first++;
        while (last >= first && !Glass(last)) last--;
        var b = new List<int>();
        var M = sys.MCE;
        for (int i = 1; i <= M.NumberOfOperands; i++)
        {
            var row = M.GetOperandAt(i);
            if (row.Type != MultiConfigOperandType.THIC || row.Param1 <= first || row.Param1 >= last || Glass(row.Param1)) continue;
            var v = Enumerable.Range(1, M.NumberOfConfigurations).Select(c => row.GetOperandCell(c).DoubleValue).ToArray();
            if (v.Any(a => Math.Abs(a - v[0]) > 1e-9)) b.Add(row.Param1);
        }
        how = "ズーム間隔";
        if (b.Count == 0)
        {
            how = "絞り";
            int s = sys.LDE.StopSurface - 1;
            if (s >= first && s < last && !Glass(s)) b.Add(s);
        }
        return b.Distinct().OrderBy(a => a).ToList();
    }

    static object Paraxial(Dictionary<string, object> q)
    {
        var L = sys.LDE;
        int n = L.NumberOfSurfaces, pw = Primary(), nw = sys.SystemData.Wavelengths.NumberOfWavelengths;
        string how = "指定";
        List<int> breaks;
        if (q.ContainsKey("group_breaks") && q["group_breaks"] != null)
        {
            breaks = ((IEnumerable)q["group_breaks"]).Cast<object>().Select(Convert.ToInt32).Distinct().OrderBy(a => a).ToList();
            foreach (int b in breaks)
                if (b < 1 || b > n - 2 || Glass(b)) throw new Exception("群の区切り " + b + " はレンズの後ろの空気間隔の面番号にしてください。");
        }
        else breaks = AutoBreaks(out how);

        var elements = new List<object>();
        var range = new SortedDictionary<int, int[]>();     // 群番号 → {最初の面, 最後の面, 枚数}
        var cemented = new List<object>();
        int start = -1;
        for (int i = 1; i < n - 1; i++)
        {
            if (!Glass(i)) continue;
            var idx = new double[nw + 1];
            L.GetIndex(i, nw + 1, idx);
            double N = idx[pw - 1], c1 = Curvature(i), c2 = Curvature(i + 1), d = L.GetSurfaceAt(i).Thickness;
            double power = (N - 1) * (c1 - c2 + (N - 1) * d * c1 * c2 / N);     // 空気中での単玉の屈折力
            int g = breaks.Count(b => i > b);
            elements.Add(new { s1 = i, s2 = i + 1, f = Math.Abs(power) < 1e-12 ? double.PositiveInfinity : 1 / power, group = g });
            if (!range.ContainsKey(g)) range[g] = new[] { i, i + 1, 0 };
            range[g][1] = i + 1; range[g][2]++;
            if (start < 0) start = i;
            if (!Glass(i + 1))
            {
                if (i > start) cemented.Add(new { s1 = start, s2 = i + 1, f = Finite(Efl(start, i + 1)) });
                start = -1;
            }
        }
        var groups = range.Values.Select(r => new { s1 = r[0], s2 = r[1], count = r[2], f = Finite(Efl(r[0], r[1])) }).ToArray();

        ZemaxApertureType at; ZOSAPI.Editors.LDE.PupilApodizationType pt;
        double av, enpd, enpp, expd, expp, af;
        L.GetPupil(out at, out av, out enpd, out enpp, out expd, out expp, out pt, out af);
        double total = double.NaN, bf = double.NaN;
        if (range.Count > 0)
        {
            total = Sum(range.Values.First()[0], n - 1);
            bf = Sum(range.Values.Last()[1], n - 1);
        }
        // 画角: 最大視野の主光線が物体空間で光軸となす角
        var H = NormalizedFields();
        var far = H.OrderByDescending(h => h[0] * h[0] + h[1] * h[1]).First();
        var ray = Trace(0, pw, new List<double[]> { new[] { far[0], far[1], 0, 0 } })[0];
        double omega = ray[0] != 0 ? double.NaN : Math.Acos(Math.Min(1, Math.Abs(ray[7]))) * 180 / Math.PI;
        var heights = ChiefHeights();
        return new
        {
            breaks = breaks, breaks_from = how, elements = elements, cemented = cemented, groups = groups,
            enpd = enpd, enpp = enpp, expd = expd, expp = expp, total = total, bf = bf, omega = omega,
            height = heights.Any(h => !double.IsNaN(h)) ? heights.Where(h => !double.IsNaN(h)).Max() : double.NaN,
            distance = L.GetSurfaceAt(0).Thickness
        };
    }

    static double Finite(double f) { return Math.Abs(f) < 1e-12 || Math.Abs(f) > 1e9 ? double.PositiveInfinity : f; }

    static double Sum(int from, int to)
    {
        double t = 0;
        for (int i = from; i < to; i++) t += sys.LDE.GetSurfaceAt(i).Thickness;
        return t;
    }

    static double Curvature(int i)      // 頂点曲率（偶数次非球面の2次項を含む）
    {
        var s = sys.LDE.GetSurfaceAt(i);
        double c = double.IsInfinity(s.Radius) || s.Radius == 0 ? 0 : 1 / s.Radius;
        return s.Type == SurfaceType.EvenAspheric ? c + 2 * s.GetSurfaceCell(EvenTerm(2)).DoubleValue : c;
    }

    // 偶数次非球面の係数の列。Par1が2次、Par2が4次、…、Par8が16次
    static SurfaceColumn EvenTerm(int order) { return En<SurfaceColumn>("Par" + order / 2); }
}
