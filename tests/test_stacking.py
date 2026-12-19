# -*- coding: utf-8 -*-
"""合成 CFA 帧端到端测试：三条叠加路径（单遍 / 两遍 / GPU(假 cupy)）。

不依赖任何真实 RAW。做法：
  1. 用 numpy 生成 RGGB CFA「亮场」帧（星点 + 噪声），monkeypatch G.decode 返回它们；
  2. 真的调用 Pipeline.run()，在 _demosaic 处截获叠加后的 4 个平面；
  3. 与“按权重的期望均值/方差”逐像素比对。

这批测试正是为 P0 的三处缺陷写的：权重化的二阶矩、两遍叠加的 LN 尺度、
GPU 路径的 LN 与回退。
"""
import os
import shutil
import sys
import tempfile
import types

import numpy as np

HERE = os.path.dirname(os.path.abspath(__file__))
SRC = os.path.join(os.path.dirname(HERE), "src")
if SRC not in sys.path:
    sys.path.insert(0, SRC)

import astro_stack_gui as G  # noqa: E402


# --------------------------------------------------------------------- 合成数据
def make_frames(n=8, h=256, w=320, seed=0, gains=None, star_amp=2200.0, noise=5.0):
    """生成 n 帧相同的星场（RGGB CFA），可选每帧整体增益不同（给 LN 用）。"""
    rng = np.random.default_rng(seed)
    k = 36
    xs = rng.uniform(26, w - 26, k)
    ys = rng.uniform(26, h - 26, k)
    amps = rng.uniform(0.45, 1.0, k) * star_amp
    yy, xx = np.mgrid[0:h, 0:w].astype(np.float32)
    base = np.full((h, w), 200.0, np.float32)
    for (x, y, a) in zip(xs, ys, amps):
        base += a * np.exp(-((xx - x) ** 2 + (yy - y) ** 2) / (2 * 1.4 ** 2)).astype(np.float32)
    frames = []
    for i in range(n):
        g = 1.0 if gains is None else float(gains[i % len(gains)])
        sig = noise if np.isscalar(noise) else float(noise[i % len(noise)])
        lum = base * g + rng.normal(0.0, sig, base.shape).astype(np.float32)
        cfa = np.empty((h, w), np.float32)
        cfa[0::2, 0::2] = lum[0::2, 0::2] * 1.00
        cfa[0::2, 1::2] = lum[0::2, 1::2] * 1.03
        cfa[1::2, 0::2] = lum[1::2, 0::2] * 0.99
        cfa[1::2, 1::2] = lum[1::2, 1::2] * 0.95
        frames.append(np.clip(cfa, 0, 65535).astype(np.uint16))
    return frames


def make_opts(tmp, stack_mode, **kw):
    o = types.SimpleNamespace()
    o.light_dir = os.path.join(tmp, "lights")
    o.dark_dir = None
    o.flat_dir = None
    o.out_path = os.path.join(tmp, "out.tif")
    o.kappa = kw.get("kappa", 3.0)
    o.threads = kw.get("threads", 2)
    o.crop = False
    o.identify = False
    o.manual_object = None
    o.preview_sat = 1.0
    o.out_kind = "linear"
    o.stretch_sat = 1.18
    o.flatten = False
    o.lp_remove = False
    o.lp_mode = "sub"
    o.lp_level = "manual"
    o.type_opt = False
    o.warp_order = 1
    o.local_norm = kw.get("local_norm", False)
    o.frame_weight = kw.get("frame_weight", True)
    o.color_cal = False
    o.denoise = 0
    o.denoise_scales = 4
    o.jpg_max = 400
    o.jpg_quality = 85
    o.star_mode = "off"
    o.star_strength = 0.85
    o.rbf = 0.0
    o.bg2d = False
    o.bg2d_q = 40.0
    o.bg_protect = False
    o.bg_poly = 0
    o.chroma_nr = 0.0
    o.chroma_denoise_level = 0.0
    o.chroma_scales = 3
    o.stack_mode = stack_mode
    o.wb_out = False
    o.mem_gb = 0.0
    o.png_preview = False
    return o


def run_case(frames, stack_mode, weights=None, cpu_override=None, **kw):
    """跑一次 Pipeline.run()，返回 (captured_stack4pl, logs, pipe)。"""
    tmp = tempfile.mkdtemp(prefix="stackbl_")
    try:
        os.makedirs(os.path.join(tmp, "lights"), exist_ok=True)
        paths = []
        for i in range(len(frames)):
            p = os.path.join(tmp, "lights", "light_%04d.arw" % i)
            with open(p, "wb") as fh:
                fh.write(b"x")
            paths.append(p)
        paths.sort()
        table = {os.path.basename(p): fr for p, fr in zip(paths, frames)}

        def fake_decode(path):
            h, w = frames[0].shape
            return table[os.path.basename(str(path))].copy(), dict(
                wb=np.array([1.0, 1.0, 1.0, 1.0]), crop=(0, 0, h, w), rgb_cam=None)

        saved = {}
        orig_decode = G.decode
        orig_frame_weights = G.frame_weights
        orig_dem = G.Pipeline._demosaic
        cap = {}

        def cap_dem(self, st):
            cap["st"] = np.array(st)
            return orig_dem(self, st)

        G.decode = fake_decode
        if weights is not None:
            w_arr = np.asarray(weights, np.float32)
            G.frame_weights = lambda qs: w_arr.copy()
        G.Pipeline._demosaic = cap_dem
        logs = []
        try:
            o = make_opts(tmp, stack_mode, **kw)
            pipe = G.Pipeline(o, log=logs.append)
            pipe.run()
        finally:
            G.decode = orig_decode
            G.frame_weights = orig_frame_weights
            G.Pipeline._demosaic = orig_dem
        csvp = os.path.join(tmp, "out_frames.csv")
        if os.path.exists(csvp):
            with open(csvp, "r", encoding="utf-8-sig") as fh:
                cap["csv"] = fh.read()
        pipe.test_csv = cap.get("csv", "")
        return cap["st"], logs, pipe
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


class _FakeCuda:
    class Device:
        def __init__(self, i):
            pass

        def use(self):
            pass


def fake_cupy():
    """一个够用的 cupy 门面：全部转给 numpy。"""
    m = types.SimpleNamespace()
    for name in ("zeros", "maximum", "sqrt", "abs", "where", "floor", "clip",
                 "asarray", "mgrid", "float32", "float64", "int32", "ones"):
        setattr(m, name, getattr(np, name))
    m.asnumpy = np.asarray
    m.cuda = _FakeCuda
    return m


class _in_fake_cupy:
    def __enter__(self):
        self._had = "cupy" in sys.modules
        self._old = sys.modules.get("cupy")
        sys.modules["cupy"] = fake_cupy()

    def __exit__(self, *a):
        if self._had:
            sys.modules["cupy"] = self._old
        else:
            sys.modules.pop("cupy", None)


# --------------------------------------------------------------------- 测试
def test_weighted_moments_formula():
    x = np.array([100.0, 104.0, 108.0, 112.0, 300.0], np.float64)
    w = np.array([0.25, 1.0, 1.0, 2.0, 0.5], np.float64)
    S = float(np.sum(w * x))
    Q = float(np.sum(w * x * x))
    C = float(np.sum(w))
    m, sd = G.w_mean_var(np.float64(S), np.float64(Q), np.float64(C))
    assert abs(m - np.average(x, weights=w)) < 1e-9
    assert abs(sd - np.sqrt(np.average((x - m) ** 2, weights=w))) < 1e-9
    # 旧写法（二阶矩不乘权重）在同样数据上明显偏差，说明这个测试能抓到那个 bug
    bad = np.sqrt(Q * 0 + np.sum(x * x) / C - m ** 2)
    assert abs(bad - sd) > 1.0
    return "加权均值/方差公式与 numpy 一致（旧写法偏差 %.1f）" % abs(bad - sd)


def test_weighted_mean_all_paths():
    n = 8
    frames = make_frames(n=n, seed=3, noise=(3.0, 9.0, 5.0, 12.0))
    w = np.array([0.25, 0.5, 1.0, 1.5, 2.0, 2.5, 3.0, 1.0], np.float32)
    w = w / w.mean()
    h, ww = frames[0].shape
    exp = np.zeros((4, h // 2, ww // 2), np.float64)
    for i, f in enumerate(frames):
        ff = f.astype(np.float64)
        exp[0] += w[i] * ff[0::2, 0::2]
        exp[1] += w[i] * ff[0::2, 1::2]
        exp[2] += w[i] * ff[1::2, 0::2]
        exp[3] += w[i] * ff[1::2, 1::2]
    exp = (exp / w.sum()).astype(np.float32)

    res = {}
    for mode, ctx in (("onepass", None), ("twopass", None), ("gpu", _in_fake_cupy())):
        if ctx is None:
            st, logs, _ = run_case(frames, mode, weights=w, kappa=1e9, threads=1)
        else:
            with ctx:
                st, logs, _ = run_case(frames, mode, weights=w, kappa=1e9, threads=1)
        dd = np.abs(st.astype(np.float64) - exp)
        # 少数星点峰值受亚像素插值影响（~1-3 ADU），看平均差更有意义
        mean_diff = float(dd.mean())
        res[mode] = mean_diff
        assert mean_diff < 0.2, "%s 加权均值平均差 %.3f ADU" % (mode, mean_diff)
        assert float(np.percentile(dd, 99)) < 2.0, "%s 99%% 分位 %.2f ADU" % (mode, float(np.percentile(dd, 99)))
    return "三种路径与加权期望一致，平均差 " + ", ".join("%s %.3f ADU" % (k, v) for k, v in res.items())


def test_ln_twopass_and_gpu_consistent():
    n = 8
    gains = [0.96, 1.01, 0.985, 1.03, 0.97, 1.02, 1.045, 0.99]
    frames = make_frames(n=n, seed=11, gains=gains, noise=4.0, h=768, w=560)
    ref, _, _ = run_case(frames, "onepass", weights=None, local_norm=False, kappa=3.0, threads=1)
    one, logs1, _ = run_case(frames, "onepass", weights=None, local_norm=True, kappa=3.0, threads=1)
    two, logs2, _ = run_case(frames, "twopass", weights=None, local_norm=True, kappa=3.0, threads=1)
    with _in_fake_cupy():
        gpu, logs3, _ = run_case(frames, "gpu", weights=None, local_norm=True, kappa=3.0, threads=1)

    def rel(a, b):
        return float(np.mean(np.abs(a.astype(np.float64) - b.astype(np.float64)))) / float(np.mean(ref))

    # LN 打开后三种路径互相之间应当很接近（差异远小于 LN 本身造成的变化）
    d12 = rel(one, two)
    d13 = rel(one, gpu)
    assert d12 < 0.02, "onepass vs twopass 相对差 %.4f" % d12
    assert d13 < 0.02, "onepass vs gpu 相对差 %.4f" % d13
    # 且 LN 确实起作用（与关闭 LN 有可见差异）
    assert rel(one, ref) > 1e-4, "LN 似乎没有生效（与关闭时无差别）"
    return "LN 三路径一致：onepass-vs-twopass %.4f, onepass-vs-gpu %.4f；LN 效应 %.4f" % (
        d12, d13, rel(one, ref))


def test_gpu_unavailable_falls_back_to_cpu():
    frames = make_frames(n=6, seed=5)
    old = sys.modules.get("cupy")
    sys.modules["cupy"] = None            # import cupy -> ModuleNotFoundError
    try:
        st, logs, pipe = run_case(frames, "gpu", weights=None, kappa=3.0, threads=1)
    finally:
        if old is None:
            sys.modules.pop("cupy", None)
        else:
            sys.modules["cupy"] = old
    assert any("回退 CPU" in m or "回退CPU" in m for m in logs), logs[-8:]
    assert st.shape == (4, frames[0].shape[0] // 2, frames[0].shape[1] // 2)
    return "GPU 不可用时正确回退到 CPU 单遍"


def test_sparse_starfield_registration():
    """星点少于 200 颗时尾部 NaN 不能喂给 cKDTree（合成帧只有 ~36 颗星）。"""
    frames = make_frames(n=6, seed=7)
    st, logs, pipe = run_case(frames, "onepass", weights=None, kappa=3.0, threads=1)
    okline = [m for m in logs if "配准完成" in m]
    assert okline and "6/6" in okline[0], okline
    return "稀疏星场（~36 颗）配准 6/6 帧"



def test_quality_report_csv():
    frames = make_frames(n=6, seed=9)
    st, logs, pipe = run_case(frames, "onepass", weights=None, kappa=3.0, threads=1)
    txt = getattr(pipe, "test_csv", "")
    lines = [ln for ln in txt.strip().splitlines() if ln]
    assert len(lines) == 1 + len(frames), "应有表头 + %d 行，实际 %d" % (len(frames), len(lines))
    head = lines[0]
    for col in ("frame", "file", "stars", "bg_median", "noise", "sharpness", "weight", "used"):
        assert col in head, "缺列 " + col
    assert any("每帧质量报告" in m for m in logs)
    return "CSV 表头 + %d 帧（%d 列）" % (len(frames), len(head.split(",")))

TESTS = [v for k, v in sorted(globals().items()) if k.startswith("test_")]
