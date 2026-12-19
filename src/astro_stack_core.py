# -*- coding: utf-8 -*-
"""深空堆栈工具的纯数值辅助函数（无 GUI / 全局状态依赖）。

从 astro_stack_gui.py 拆出的第一批：内存自适应、帧质量/权重、局部归一化、
色彩平衡、CFA 排列、星点检测、相似变换与匹配、若干图像处理小工具。
"""
import os

import numpy as np
from scipy import ndimage as ndi
from scipy.spatial import cKDTree

def mem_info_gb():
    """返回 (总物理内存, 可用内存) GB；取不到时返回 (0, 0)。"""
    try:
        if os.name == "nt":
            import ctypes

            class MS(ctypes.Structure):
                _fields_ = [("dwLength", ctypes.c_ulong), ("dwMemoryLoad", ctypes.c_ulong),
                            ("ullTotalPhys", ctypes.c_ulonglong), ("ullAvailPhys", ctypes.c_ulonglong),
                            ("ullTotalPageFile", ctypes.c_ulonglong), ("ullAvailPageFile", ctypes.c_ulonglong),
                            ("ullTotalVirtual", ctypes.c_ulonglong), ("ullAvailVirtual", ctypes.c_ulonglong),
                            ("ullAvailExtendedVirtual", ctypes.c_ulonglong)]

            ms = MS()
            ms.dwLength = ctypes.sizeof(MS)
            if ctypes.windll.kernel32.GlobalMemoryStatusEx(ctypes.byref(ms)):
                return ms.ullTotalPhys / 2 ** 30, ms.ullAvailPhys / 2 ** 30
            return 0.0, 0.0
        page = os.sysconf("SC_PAGE_SIZE")
        total = os.sysconf("SC_PHYS_PAGES") * page / 2 ** 30
        avail = os.sysconf("SC_AVPHYS_PAGES") * page / 2 ** 30
        return total, avail
    except Exception:
        return 0.0, 0.0


def thread_memory_gb(w, h):
    """单个叠加线程大致占多少内存：4 个平面的累加器 + 一块解码缓冲。"""
    plane = (w // 2) * (h // 2)
    acc = plane * (4 + 8 + 4)          # sum(float32) + sq(float64) + cnt(float32)
    decode = w * h * 2                 # uint16 原始帧
    warp = plane * 4                   # 重采样临时数组
    return (4 * acc + decode + 2 * warp) / 2 ** 30


def auto_threads(w, h, budget_gb=None, cpu=None, cap=16):
    """按内存预算算线程数；预算不够就往下压，最少 1。"""
    cpu = cpu or (os.cpu_count() or 4)
    if not budget_gb or budget_gb <= 0:
        total, avail = mem_info_gb()
        # 没有可用内存信息时保守取 4 GB，避免小机器被撑爆
        budget_gb = 0.55 * (avail if avail > 0 else 8.0)
    per = thread_memory_gb(w, h)
    if per <= 0:
        return max(1, min(cpu, cap))
    n = int(budget_gb / per)
    return max(1, min(cpu, cap, n))


def frame_quality(lum, n_stars):
    """单帧质量: 返回 dict(n, bg, noise, sharp)。

    bg/noise 取降采样亮度的中位数与 MAD；sharp 用高通能量近似（星点越锐越大）。
    """
    a = np.asarray(lum, np.float32)
    med = float(np.median(a))
    noise = 1.4826 * float(np.median(np.abs(a - med))) + 1e-6
    hp = a - ndi.gaussian_filter(a, 6.0)
    sharp = float(np.std(hp))
    return dict(n=int(n_stars), bg=med, noise=noise, sharp=sharp)


def frame_weights(quals):
    """按质量给每帧一个权重（均值归一）。差的帧降权，好的帧升权。"""
    n = len(quals)
    if n == 0:
        return np.array([], np.float32)
    ns = np.array([max(1, q["n"]) for q in quals], np.float64)
    nz = np.array([max(q["noise"], 1e-3) for q in quals], np.float64)
    sh = np.array([max(q["sharp"], 1e-3) for q in quals], np.float64)
    # 星点多的帧更可信；噪声低的帧更干净；锐度高说明对焦/透明度好
    w = np.sqrt(ns / np.median(ns)) * (np.median(nz) / nz) * np.sqrt(sh / np.median(sh))
    w = np.clip(w, 0.25, 3.0)
    return (w / w.mean()).astype(np.float32)


def w_mean_var(S, Q, C, xp=np):
    """由加权一阶/二阶矩恢复均值与标准差。

    S = Σw·x, Q = Σw·x², C = Σw（Q 必须同样乘权重，否则 var 是错的）。
    xp 可传 cupy，同一套公式在 GPU 上用。
    """
    c = xp.maximum(C, 1.0)
    m = S / c
    var = xp.maximum(Q / c - m.astype(xp.float64) ** 2, 0)
    return m, xp.sqrt(var)


def ln_params(plane, ref_mean, block=64, deg=1, max_gain=0.08, min_change=0.01):
    """拟合 ref ≈ a*plane + b，返回 (a, b)；不值得校正时返回 None。

    只在中部 70% 区域取样——旋转/平移后边缘是 nearest 填充，中位数不可靠，
    拿边缘去拟合会把伪影当亮度差异。增益限制在 1±max_gain。
    """
    h, w = plane.shape
    y0, y1 = int(h * 0.15), int(h * 0.85)
    x0, x1 = int(w * 0.15), int(w * 0.85)
    ny, nx = max(2, (y1 - y0) // block), max(2, (x1 - x0) // block)
    ys = np.linspace(y0, y1 - 1, ny + 1).astype(int)
    xs = np.linspace(x0, x1 - 1, nx + 1).astype(int)
    ps, rs = [], []
    for j in range(ny):
        for i in range(nx):
            blk = plane[ys[j]:ys[j + 1], xs[i]:xs[i + 1]]
            rblk = ref_mean[ys[j]:ys[j + 1], xs[i]:xs[i + 1]]
            if blk.size < 64:
                continue
            ps.append(np.median(blk))
            rs.append(np.median(rblk))
    ps = np.array(ps, np.float64)
    rs = np.array(rs, np.float64)
    if ps.size < 8:
        return None
    ok = np.isfinite(ps) & np.isfinite(rs) & (ps > 0)
    ps, rs = ps[ok], rs[ok]
    if ps.size < 8:
        return None
    hi = np.percentile(rs, 80)          # 只用偏暗的块，避开星云
    keep = rs <= hi
    if keep.sum() >= 8:
        ps, rs = ps[keep], rs[keep]
    A = np.polyfit(ps, rs, min(deg, 1))
    a, b = float(A[0]), float(A[1])
    if not np.isfinite(a) or not np.isfinite(b) or a <= 0:
        return None
    a = float(np.clip(a, 1.0 - max_gain, 1.0 + max_gain))
    ref_med = float(np.median(rs))
    b = float(np.clip(b, -0.03 * ref_med, 0.03 * ref_med))
    if abs(a - 1.0) < min_change and abs(b) < 1.0:
        return None
    return a, b


def ln_correct(plane, ref_mean, block=64, deg=1, max_gain=0.08, min_change=0.01,
               return_gain=False):
    """局部归一化（保守版）：应用 ref ≈ a*plane + b，只做整体增益/偏移校正。

    return_gain=True 时返回 (校正后的平面, a)；a=1 表示没有校正。
    两遍叠加用 a 把噪声阈值换算到校正后的尺度（方差按 a^2 缩放）。
    """
    prm = ln_params(plane, ref_mean, block=block, deg=deg,
                    max_gain=max_gain, min_change=min_change)
    if prm is None:
        return (plane, 1.0) if return_gain else plane
    a, b = prm
    out = (plane * a + b).astype(np.float32)      # ref = a*plane + b
    return (out, a) if return_gain else out


def color_balance(rgb, q=30.0, max_gain=2.0):
    """色彩校准（背景中性化）：把天空背景拉到三通道一致，返回 (rgb, 三通道增益)。

    比乘相机色彩矩阵稳：只用背景分位数，不会产生负值，也不依赖具体机型。
    """
    x = np.asarray(rgb, np.float32)
    sub = x[::4, ::4]
    bg = np.array([np.percentile(sub[:, :, c], q) for c in range(3)], np.float64)
    bg = np.maximum(bg, 1e-3)
    ref = float(np.mean(bg))
    g = np.clip(ref / bg, 1.0 / max_gain, max_gain)
    out = np.clip(x * g.astype(np.float32)[None, None, :], 0, None)
    return out.astype(np.float32), g


def cfa_planes(pattern=None, color_desc="RGBG"):
    """由 rawpy 的 raw_pattern / color_desc 推出叠加用的平面顺序 [R, G1, G2, B]。

    返回 [(oy, ox), ...] 四项，分别对应 R / 两个 G / B 在 2x2 CFA 里的位置。
    没有 pattern 信息时沿用 RGGB。非 2x2 排列（X-Trans 等）抛 ValueError。
    """
    if pattern is None:
        return [(0, 0), (0, 1), (1, 0), (1, 1)]
    pat = np.asarray(pattern)
    if pat.shape != (2, 2):
        raise ValueError("只支持 2x2 Bayer CFA，当前 raw_pattern 形状 %s（X-Trans 等不支持）" % (pat.shape,))
    if isinstance(color_desc, bytes):
        color_desc = color_desc.decode("ascii", "ignore")
    pos = {"R": [], "B": [], "G": []}
    for oy in (0, 1):
        for ox in (0, 1):
            idx = int(pat[oy, ox])
            ch = color_desc[idx] if 0 <= idx < len(color_desc) else "?"
            if ch in pos:
                pos[ch].append((oy, ox))
    if len(pos["R"]) != 1 or len(pos["B"]) != 1 or len(pos["G"]) != 2:
        raise ValueError("无法识别的 CFA 排列: pattern=%r color_desc=%r" % (pat.tolist(), color_desc))
    return [pos["R"][0], pos["G"][0], pos["G"][1], pos["B"][0]]


def binned_luminance(a):
    h, w = a.shape
    h2, w2 = (h // 2) * 2, (w // 2) * 2
    return a[:h2, :w2].reshape(h2 // 2, 2, w2 // 2, 2).mean(axis=(1, 3))


def detect_stars(img, max_stars=400, nsig=5.0, border=24, min_sep=4.0, sat=13000.0, k=3):
    im = img.astype(np.float32, copy=False)
    bg = ndi.gaussian_filter(im, 12.0)
    hp = im - bg
    med = np.median(hp)
    noise = 1.4826 * np.median(np.abs(hp - med)) + 1e-6
    peaks = (hp == ndi.maximum_filter(hp, size=3)) & (hp > med + nsig * noise) & (im < sat)
    peaks[:border, :] = False
    peaks[-border:, :] = False
    peaks[:, :border] = False
    peaks[:, -border:] = False
    lab, ncomp = ndi.label(peaks)
    if ncomp == 0:
        return np.zeros((0, 2), np.float32), np.zeros((0,), np.float32)
    h, w = im.shape
    pos = np.asarray(ndi.center_of_mass(np.where(peaks, hp, 0.0), lab,
                                        np.arange(1, ncomp + 1)), np.float64).reshape(-1, 2)
    ys = np.clip(np.round(pos[:, 0]).astype(int), k, h - k - 1)
    xs = np.clip(np.round(pos[:, 1]).astype(int), k, w - k - 1)
    yy, xx = np.mgrid[-k:k + 1, -k:k + 1]
    yy = yy.ravel()
    xx = xx.ravel()
    patches = np.stack([hp[ys + dy, xs + dx] for dy in range(-k, k + 1) for dx in range(-k, k + 1)], axis=1)
    patches = np.where(patches > 0, patches, 0.0).astype(np.float64)
    flux = patches.sum(axis=1)
    ok = flux > 0
    cy = ys.astype(np.float64)
    cx = xs.astype(np.float64)
    cy[ok] = ys[ok] + (patches[ok] * yy).sum(axis=1) / flux[ok]
    cx[ok] = xs[ok] + (patches[ok] * xx).sum(axis=1) / flux[ok]
    order = np.argsort(-flux)
    acc = []
    cell = max(min_sep, 1.0)
    grid = {}
    for oi in order:
        if flux[oi] <= 0:
            continue
        px, py = float(cx[oi]), float(cy[oi])
        ix, iy = int(px // cell), int(py // cell)
        hit = False
        for gx in (ix - 1, ix, ix + 1):
            for gy in (iy - 1, iy, iy + 1):
                for (qx, qy) in grid.get((gx, gy), ()):
                    if (qx - px) ** 2 + (qy - py) ** 2 < min_sep ** 2:
                        hit = True
                        break
                if hit:
                    break
            if hit:
                break
        if hit:
            continue
        grid.setdefault((ix, iy), []).append((px, py))
        acc.append(int(oi))
        if len(acc) >= max_stars:
            break
    sel = np.asarray(acc, int)
    if len(sel) == 0:
        return np.zeros((0, 2), np.float32), np.zeros((0,), np.float32)
    return np.stack([cx[sel], cy[sel]], 1).astype(np.float32), flux[sel].astype(np.float32)


def umeyama(src, dst):
    src = np.asarray(src, np.float64)
    dst = np.asarray(dst, np.float64)
    n = len(src)
    mu_s = src.mean(0)
    mu_d = dst.mean(0)
    s0 = src - mu_s
    d0 = dst - mu_d
    C = d0.T @ s0 / n
    U, D, Vt = np.linalg.svd(C)
    S = np.eye(2)
    if np.linalg.det(U) * np.linalg.det(Vt) < 0:
        S[1, 1] = -1
    R = U @ S @ Vt
    var_s = (s0 ** 2).sum() / n
    scale = (D * np.diag(S)).sum() / max(var_s, 1e-12)
    t = mu_d - scale * R @ mu_s
    return scale * R, t


def triangle_keys(xy, nbrs=6, min_ratio=1.08, min_unique=1.03):
    n = len(xy)
    if n < 8:
        return np.zeros((0, 2)), np.zeros((0, 3), int)
    tree = cKDTree(xy)
    k = min(nbrs + 1, n)
    _, idx = tree.query(xy, k=k)
    idx = np.atleast_2d(idx)
    tris = set()
    for i in range(n):
        nb = idx[i, 1:]
        for a in range(len(nb)):
            for b in range(a + 1, len(nb)):
                tris.add((i, int(nb[a]), int(nb[b])))
    keys = []
    tri_list = []
    for tri in tris:
        p = xy[list(tri)].astype(np.float64)
        d = np.array([np.linalg.norm(p[0] - p[1]), np.linalg.norm(p[1] - p[2]), np.linalg.norm(p[2] - p[0])])
        sd = np.sort(d)
        if sd[2] / max(sd[1], 1e-9) < min_unique:
            continue
        li = int(np.argmax(d))
        if li == 0:
            q, r, opp = 0, 1, 2
        elif li == 1:
            q, r, opp = 1, 2, 0
        else:
            q, r, opp = 2, 0, 1
        P, Q, R = p[q], p[r], p[opp]
        L = np.linalg.norm(P - Q)
        if L < 1e-6:
            continue
        cross = (Q[0] - P[0]) * (R[1] - P[1]) - (Q[1] - P[1]) * (R[0] - P[0])
        if cross < 0:
            P, Q = Q, P
            q, r = r, q
        a1 = np.linalg.norm(P - R) / L
        a2 = np.linalg.norm(Q - R) / L
        if min(a1, a2) < 1e-3:
            continue
        mx, mn = max(a1, a2), min(a1, a2)
        if mx / mn < min_ratio:
            continue
        keys.append((a1, a2))
        tri_list.append((int(tri[q]), int(tri[r]), int(tri[opp])))
    return np.asarray(keys, np.float64), np.asarray(tri_list, int)


def match_stars(ref_xy, tgt_xy, tol_inv=0.03, max_stars=200, min_inliers=12, ref_keys=None):
    refs = np.asarray(ref_xy[:max_stars], np.float64)
    tgts = np.asarray(tgt_xy[:max_stars], np.float64)
    if len(refs) < 6 or len(tgts) < 6:
        return None
    # 参考帧固定：三角键只算一次（每帧重算会多花约 40% 匹配时间）
    rk, rt = ref_keys if ref_keys is not None else triangle_keys(refs)
    tk, tt = triangle_keys(tgts)
    if len(rk) == 0 or len(tk) == 0:
        return None
    tree = cKDTree(tk)
    kq = min(2, len(tk))
    dist, jj = tree.query(rk, k=kq)
    if kq == 1:
        dist = dist[:, None]
        jj = jj[:, None]
    m = dist < tol_inv
    ii = np.nonzero(m)[0]
    kk = jj[m]
    if len(ii) == 0:
        return None
    src = refs[rt[ii]]
    dst = tgts[tt[kk]]
    asrc = (src[:, 1, 0] - src[:, 0, 0]) + 1j * (src[:, 1, 1] - src[:, 0, 1])
    bsrc = (src[:, 2, 0] - src[:, 0, 0]) + 1j * (src[:, 2, 1] - src[:, 0, 1])
    adst = (dst[:, 1, 0] - dst[:, 0, 0]) + 1j * (dst[:, 1, 1] - dst[:, 0, 1])
    bdst = (dst[:, 2, 0] - dst[:, 0, 0]) + 1j * (dst[:, 2, 1] - dst[:, 0, 1])
    den = np.abs(asrc) ** 2 + np.abs(bsrc) ** 2
    okden = den > 1e-6
    w = np.zeros(len(ii), complex)
    w[okden] = (np.conj(asrc[okden]) * adst[okden] + np.conj(bsrc[okden]) * bdst[okden]) / den[okden]
    cs = src.mean(axis=1)
    cd = dst.mean(axis=1)
    tx = cd[:, 0] - (w.real * cs[:, 0] - w.imag * cs[:, 1])
    ty = cd[:, 1] - (w.imag * cs[:, 0] + w.real * cs[:, 1])
    ang = np.angle(w)
    sc = np.abs(w)
    okc = okden & (sc > 0.9) & (sc < 1.1) & (np.abs(ang) < np.radians(30))
    if okc.sum() < 5:
        return None
    ang, sc, tx, ty, w = ang[okc], sc[okc], tx[okc], ty[okc], w[okc]
    q = np.stack([np.round(ang / np.radians(0.2)), np.round(sc / 0.002),
                  np.round(tx / 10.0), np.round(ty / 10.0)], axis=1).astype(np.int64)
    uq, inv, cnt = np.unique(q, axis=0, return_inverse=True, return_counts=True)
    tgt_tree = cKDTree(tgt_xy)

    def score(M, t, radius=2.0):
        s = np.hypot(M[0, 0], M[1, 0])
        if not (0.9 < s < 1.1):
            return -1, 1e9
        pred = refs @ M.T + t
        d, idx = tgt_tree.query(pred, k=1)
        good = d < radius
        if good.sum() == 0:
            return 0, 1e9
        nin = int(np.unique(idx[good]).size)
        if nin < 3:
            return nin, 1e9
        return nin, float(np.sqrt((d[good] ** 2).mean()))

    best = None
    for b in np.argsort(-cnt)[:15]:
        pick = np.nonzero(inv == b)[0][0]
        ww = w[pick]
        M = np.array([[ww.real, -ww.imag], [ww.imag, ww.real]])
        t = np.array([tx[pick], ty[pick]])
        for _ in range(5):
            nin, resid = score(M, t)
            if nin < min_inliers:
                break
            pred = refs @ M.T + t
            d, idx = tgt_tree.query(pred, k=1)
            good = d < 2.0
            M, t = umeyama(refs[good], tgt_xy[idx[good]])
        nin, resid = score(M, t)
        if nin >= min_inliers and (best is None or nin > best[2]):
            best = (M, t, nin, resid)
    return best


def refine_match(ref_xy, tgt_xy, M, t, radius=8.0, min_in=15, iters=4):
    tree = cKDTree(tgt_xy)
    pred = ref_xy @ M.T + t
    d, idx = tree.query(pred, k=1)
    good = d < radius
    if good.sum() < min_in:
        return None
    for _ in range(iters):
        M, t = umeyama(ref_xy[good], tgt_xy[idx[good]])
        if not (0.995 < np.hypot(M[0, 0], M[1, 0]) < 1.005):
            return None
        pred = ref_xy @ M.T + t
        d, idx = tree.query(pred, k=1)
        good = d < 2.0
        if good.sum() < min_in:
            return None
    return M, t, int(good.sum()), float(np.sqrt((d[good] ** 2).mean()))


def _atrous_blur(a, step):
    """à trous 小波的一层平滑: B3 样条核 [1,4,6,4,1]/16, 按 step 插零膨胀(可分离)."""
    from scipy import ndimage
    k = np.array([1.0, 4.0, 6.0, 4.0, 1.0], np.float64) / 16.0
    if step > 1:
        kk = np.zeros(4 * step + 1, np.float64)
        kk[::step] = k
        k = kk
    out = ndimage.convolve1d(a, k, axis=0, mode="reflect")
    out = ndimage.convolve1d(out, k, axis=1, mode="reflect")
    return out


def _mad_sd(a):
    """用 MAD 估计标准差(抗星点等大值干扰)."""
    m = np.median(a)
    return 1.4826 * float(np.median(np.abs(a - m))) + 1e-6


def _soft_shrink(x, t):
    """软阈值: 只削减小系数(噪声), 大系数(星点/星云边缘)基本不动."""
    if t <= 0:
        return x
    return np.sign(x) * np.maximum(np.abs(x) - t, 0.0)


def _block_percentile(plane, ny, nx, q, mask=None, step=3):
    """把平面切成 ny*nx 块，一次性算每块的 q 分位数（向量化）。

    比逐块 np.percentile 快 5~20 倍：块内按 step 抽样（分位数是稳健统计量，
    1/9 采样几乎不影响结果），全部块合并成一个三维数组一次算完。
    mask 为 True 的像素会被排除（用 nan 屏蔽）。
    """
    hh, ww = plane.shape
    ny = max(1, int(ny))
    nx = max(1, int(nx))
    by = max(1, hh // ny)
    bx = max(1, ww // nx)
    ny2, nx2 = hh // by, ww // bx
    a = plane[:ny2 * by, :nx2 * bx]
    if mask is not None:
        m = mask[:ny2 * by, :nx2 * bx]
        a = np.where(m, np.nan, a)
    b = a.reshape(ny2, by, nx2, bx).transpose(0, 2, 1, 3).reshape(ny2, nx2, by * bx)
    if step and int(step) > 1:
        b = b[:, :, ::int(step)]
    if mask is not None:
        import warnings
        with warnings.catch_warnings():
            warnings.simplefilter("ignore", RuntimeWarning)
            v = np.nanpercentile(b, q, axis=2)
        bad = ~np.isfinite(v)
        if bad.any():
            raw = plane[:ny2 * by, :nx2 * bx].reshape(ny2, by, nx2, bx)
            raw = raw.transpose(0, 2, 1, 3).reshape(ny2, nx2, by * bx)
            if step and int(step) > 1:
                raw = raw[:, :, ::int(step)]
            v = np.where(bad, np.percentile(raw, q, axis=2), v)
    else:
        v = np.percentile(b, q, axis=2)
    # 尺寸不足时补齐到 ny*nx
    if v.shape != (ny, nx):
        out = np.empty((ny, nx), np.float32)
        out[:v.shape[0], :v.shape[1]] = v
        if v.shape[0] < ny:
            out[v.shape[0]:, :] = out[v.shape[0] - 1:v.shape[0], :]
        if v.shape[1] < nx:
            out[:, v.shape[1]:] = out[:, v.shape[1] - 1:v.shape[1]]
        v = out
    return v.astype(np.float32)


def _zoom_smooth(grid, hh, ww, mid=8):
    """把粗网格平滑放大到 (hh, ww)。

    直接 order=3 放大到 24MP 很慢(约 1.3s)；先 order=3 放大到 mid 倍(144x192,
    几乎不花时间)，再 order=1 放大到全尺寸(0.38s)——因为中间结果已经很密，
    双线性插值的误差可以忽略。等效平滑度，快 3 倍。
    """
    from scipy import ndimage
    ny, nx = grid.shape
    if ny * mid >= hh or nx * mid >= ww:
        return ndimage.zoom(grid, (hh / float(ny), ww / float(nx)), order=3)
    big = ndimage.zoom(grid, (ny * mid / float(ny), nx * mid / float(nx)), order=3)
    out = ndimage.zoom(big, (hh / float(big.shape[0]), ww / float(big.shape[1])), order=1)
    return out[:hh, :ww]


def _blur_large(a, sigma, scale=4):
    """大尺度高斯模糊：先在 1/scale 降采样上模糊，再放大回去(误差可忽略)。

    sigma=25 直接在全分辨率做要约 3.2s；降到 1/4 只要 0.4s。
    """
    from scipy import ndimage
    if sigma < scale * 2:
        return ndimage.gaussian_filter(a, sigma)
    small = a[::scale, ::scale]
    small = ndimage.gaussian_filter(small, sigma / float(scale))
    out = ndimage.zoom(small, (a.shape[0] / float(small.shape[0]),
                               a.shape[1] / float(small.shape[1])), order=1)
    return out[:a.shape[0], :a.shape[1]]
