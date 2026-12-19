# 更新日志（Changelog）

**语言：中文 | [English](CHANGELOG.en.md)**

格式参考 [Keep a Changelog](https://keepachangelog.com/zh-CN/1.1.0/)，
版本号遵循 [语义化版本](https://semver.org/lang/zh-CN/)。

## [未发布]

### 修复
- 加权叠加的二阶矩未乘权重导致方差估计偏差（三条路径统一为加权矩 w_mean_var）
- 两遍叠加的局部归一化只作用于第二遍、阈值未按增益 a 缩放；GPU 路径补上局部归一化（1/4 降采样拟合）
- 星点数不足 400 时配准会因 NaN 进 cKDTree 崩溃（稀疏星场），已过滤
- 读取 raw_pattern 自动识别 RGGB/GRBG/GBRG/BGGR；位深按 white_level 缩放；X-Trans 明确报错

### 新增
- 每帧质量报告 `<输出>_frames.csv`（星点数/背景/噪声/锐度/权重/used）
- 合成 CFA 帧测试 tests/test_stacking.py（三条叠加路径 + LN 一致 + GPU 回退 + 稀疏星场），15 项测试全部进 CI
- .github/workflows/release.yml：推 tag 自动构建并发布四个包
- 纯数值函数拆到 src/astro_stack_core.py（22 个函数）
- tetra3 固定到提交 f9fa2eb9a32a5efc529e2d86f0b59f35b1e9028d
### 新增
- 线程数改为按内存自动（0=自动，`--mem-gb` 可指定预算）；新增单元测试与端到端回归（`tests/`，CI 每次跑）
- 修正局部归一化的反变换方向（此前把增益/偏移反着用），修复后 300 帧噪声 −2.3%，改回默认开
- 质量加权叠加（默认开）、逐帧局部归一化（默认关，实验性）、色彩校准（背景中性化）
- 界面支持拖拽文件夹（可选 tkinterdnd2）；进度条分阶段显示并给出剩余时间
- 打包方式改为 onedir，启动更快，LibRaw 的 LGPL 更好满足
- 界面中英双语：GUI 顶部下拉框即时切换，命令行 `--lang zh|en`，选择存入 `settings.json`
- 色噪去除：à trous 小波，仅处理色度通道（`--chroma-denoise`，轻/中/强）
- 亮度降噪：à trous 小波（`--denoise`，轻/中/强）
- 快速重采样开关（`--fast-warp`，双线性，约快 14%）
- JPG 输出的 `--jpg-max` / `--jpg-quality` 参数
- 星点处理并入堆栈流程（`--star-mode reduce|remove` + `--star-strength`）
- 星场识别增加"解法阶梯"（先用视场提示，失败再用更多星组合），提高窄视场成功率

### 变更
- JPG 改为浮点域超采样：先缩放后量化 + ±0.5 LSB 抖动，消除 8bit 色带
- 傻瓜模式预设改用新的色噪算法（中=0.35，高=0.55）

### 修复
- `--bg-poly` / `--bg-protect` 单独给出时不生效（现在任一参数都会触发去背景）
- 类型预设仍使用旧的高斯色度参数，会悄悄覆盖用户的色噪设置
- 星点掩膜覆盖率 >35% 时判定为误检并跳过，避免输出垃圾星点层
- 修复 `_write_stretched` 引用不存在的 `self`（模块级函数）
- 清理无用的残留函数

### 性能
- Background2D + 结构保护：16.4 s → 5.2 s（24MP）
- 去星掩膜：11.9 s → 3.5 s
- Background2D 网格：2.0 s → 0.6 s
- 20 帧端到端：81 s → 58 s（-28%）
- 100 帧单遍叠加：164 s → 153 s

## [1.0.0] — 2026-11

### 新增
- 三种叠加方式：CPU 单遍（在线 κσ）、CPU 两遍（统计后剔除）、GPU（CuPy）
- 亮场 / 暗场 / 平场导入，自动生成主暗场与逐 CFA 通道归一的主平场
- 星点检测 + 三角不变量匹配 + 相似变换配准（平移/旋转/缩放）
- 光污染处理：逐帧去光污染、Background2D（网格 + 结构保护）、多项式、RBF
- 傻瓜模式：自动判断光害等级（low / mid / high）
- 目标识别：内置 Hipparcos 星表盲解，窄视场（4°–8°）与中视场（10°–30°）双库
- 按目标类型优化参数（星团 / 星云 / 星系 / 行星状星云）
- 输出：线性 16bit TIFF、拉伸 16bit TIFF、16bit PNG、预览 JPG、白边成品图
- 命令行（`--cli`）与图形界面双入口，可打包为单文件 exe
