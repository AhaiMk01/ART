# 彩色负片自动/半自动参数估计：文献启发与候选改进方案

> 整理日期：2026-12-19  
> 对照基线：
> - ART 物理 NamiColor 引擎（`src/engine/filmnegativeproc.cc`）与 Stage 3 光谱印片投影（`src/engine/ipprintprojection.cc`）
> - 无色卡整卷拟合（`tools/art-mcp/skills/film-negative/scripts/pooled_fit.py`）与有色卡标定（`scripts/calibrate_film.py`）
> - RGB LED 分波段采光脚本（`scripts/rgb_led_capture.py`）
> - 竞品逆向参照：`%LOCALAPPDATA%/Programs/ColorHead/ColorHead-负片转换分析.md`

---

## 0. 背景与参照系总结

### 0.1 我们在文献谱系中的位置
既有调研表明，密度空间「整卷共享通道斜率、逐帧独立偏移」($D_c = k_c D_G + o_{cf}$) 在同行评议论文中近乎空白，但在冲印机专利中已有清晰演进谱系：

1. **第一代（全图极值/灰世界 + 静态欠校正）**：Evans 积分到灰（LATD）、Dailey US 3944362（固定约 30% 欠校正对抗 Subject Failure）、Fuji US 5475493（单帧各通道最大/最小密度重合）、Fuji US 5223892（整卷均值共用一套参数）。
   - **ColorHead v1.7.1 的 `estimate_film_parameters` 落在此层**：裁边 10% 后取逐通道 1%/50%/99% 分位数，默认 `hybrid` 模式将每通道范围向三通道均值回拉 50%、中心向中位数回拉 50%（静态 0.5 欠校正），整卷 Roll Analysis 共享同一组 `D_min/D_max`。无高饱和像素过滤、无动态可靠度收缩、无噪声方差与不确定度。
2. **第二代（整卷灰候选汇集 + 动态可靠度收缩）**：Fuji US 6665434 / US 6701007（去高饱和像素 + 区域生长找灰候选，整卷汇集后以 G 为基准拟合 $D_g = \alpha_{rg} D_r + \beta_{rg}$，并随帧数和样本数动态收紧斜率容差）、Noritsu US 7616808（整卷直方图拉伸 + 可靠度混合）、Heidelberger US 6888964（密度点云主轴灰线）。
3. **当前 ART 路线（大模型视觉材质识别 + 物理双矩阵/H&D + 稳健整卷统计 + 解耦光谱印片）**：
   - 用多模态视觉识别真实中性材质替代统计灰像素启发式（避开 Subject Failure 与负片密度域循环依赖）；
   - 通过 `pooled_fit.py` 实现整卷公共斜率、逐帧偏移、整帧 Bootstrap 与非线性告警；
   - 将负片反演到**无界场景线性 RGB**，与第三阶段 `[Print Projection]`（AgX 中性 DRT 或光谱印片 3D LUT）彻底解耦。

### 0.2 当前系统的核心未解痛点
结合实卷测试，当前无色卡流程（Workflow A）的主要瓶颈集中在 5 处：
1. **斜率样本稀缺**：纯风景/低键/偏色场景缺乏跨亮暗的真实中性材质，导致整卷斜率无法自定，被迫回退先验。
2. **近片基趾部残差**：采样中段灰轴高度线性（$\pm 5\text{ mD}$），但贴近片基的前 `~0.03–0.15 D_G` 存在趾部非线性（暗部 R+30–40 mD、B+55–80 mD 偏品红）；引擎已有 `HDCurveR/G/B`，但无色卡流程尚无法利用。
3. **无色卡染料串扰**：RGB LED 已实现波段分离，但 `Matrix` 仍保持单位阵，缺乏零色卡的一阶物理串扰矩阵先验。
4. **统计诊断与退化检测缺口**：`pooled_fit.py` 尚未落地 EIV 回归稀释检查、帧间斜率齐性检验（老化/混卷检测）、高杠杆暗端点保护与后置混合光审计。
5. **逐帧偏移的过校正与噪声**：`o_cf` 将 R、B 对称收缩，未利用光源偏移沿黑体色温轴定向分布的物理结构。

---

## 1. 核心候选方案（按预期收益与落地可行性排序）

### 候选 1：Color Lines / 同材质明暗梯度（`uniform_surface`）扩充斜率证据 — ✅ 已实现并完成实卷验证

- **优先级**：P0（已合入 `pooled_fit.py`、`test_pooled_fit.py`、`SKILL.md`、`reference.md`）
- **实卷验证结论（2026-12-19，逐卷记录保留在本地）**：
  - **纯单一光源 + 同法向平面的几何/距离衰减表现极佳**：
    - 平墙、天花板、平坦路面等表面单独测得的斜率与各卷 `material` 斜率相近，跨度约 `0.16–0.23 D_G`；不同片种的 $k_B$ 差异也能由此独立看出。
  - **实测发现并量化了两类必须严禁的物理陷阱**（源于 $\hat{k}_c = k_c^{\text{true}} + \Delta_{\text{light}} / \Delta D_G$，窄跨度会放大微小环境光色差）：
    1. **户外曲面朝上吃天空、朝下吃绿草/枯叶反射**（跨度 `0.11–0.18 D_G`）：`k_B` 系统性虚高约 `+0.19~+0.21`（`1.215–1.236`）；
    2. **晴天阳光 vs 蓝天阴影**：`k_B` 系统性虚低约 `-0.27~-0.36`（`0.878–0.913`），且室内多光源环境同样偏低。
  - **实验室真值验证（`Nikon5000ED-Ultramax ColorChecker` `CC-2..CC+2`，`verified_linear`）**：
    - 6 个标准中性灰块在不同曝光档位下的线性斜率本身随密度段变化（`EV -2`: `k_B=1.100`，`EV 0/+1`: `k_B=0.982–0.987`，5 档池化 `k_R=0.807, k_B=1.023`；单灰块局部 `k_B` 从 Black 的 `1.192` 弯到 Neutral 5 的 `0.889` 再到 White 的 `1.024`），说明线性模型本身只是弯曲 H&D 轴的区间近似；
    - 18 个有色色块在零反光实验室条件下：`01 Dark Skin` 误差仅 `+0.004/+0.000`，而饱和色块因三通道落在 H&D 曲线不同位置 + 染料串扰，`k_B` 偏离高达 `-0.18~-0.28`（蓝/青/品红）至 `+0.14~+0.25`（红/橙/黄/绿）。
  - **落地规范**：严格限定 `uniform_surface` 为**平坦、同法向、近中性/极低饱和哑光表面**在**单一光源**下的几何/距离衰减（排除明显有色表面、镜面反光、户外朝上对天/朝下对草地曲面、阳光 vs 蓝天阴影、多光源室内）；保持 `SPAN = 0.3 D_G` 门控不放宽；并在 `pooled_fit.py` 中新增 `slope by basis`（`material` vs `uniform_surface`）交叉核对，当两者各自至少有 `1` 帧 informative 且差值 `> 0.08` 时立即告警（已于 `EpsonV700-Pro160NS` 反光木桌案例验证生效）。
- **文献依据**：
  - Shafer (1985) 双向反射模型（Dichromatic Reflection Model, DRM）
  - Omer & Werman (CVPR 2004), *Color Lines: Image Specific Color Representation*
  - Lin et al. (CVPR 2004), *Radiometric Calibration from a Single Image*
  - Kodak **US 6574365**（Weldy, 2003：对齐高通空间标准差，消去直流色偏）
- **核心机制与数学形式**：
  对同一块**均匀哑光材质**（不要求是中性灰，如混凝土、米白墙、石膏、木板、沙地），在**同一漫射光源**下取不同受光强度的两点 $A, B$（无镜面高光，且非“阳光直射 vs 蓝天阴影”的异光源）：
  $$E_c(A) = \alpha \cdot E_c(B) \implies \Delta \log_{10} E_R = \Delta \log_{10} E_G = \Delta \log_{10} E_B = \log_{10} \alpha$$
  在负片线性密度段 $D_c = \gamma_c \log_{10} E_c + C_c$ 内：
  $$\Delta D_R = \frac{\gamma_R}{\gamma_G} \Delta D_G = k_R \Delta D_G, \qquad \Delta D_B = \frac{\gamma_B}{\gamma_G} \Delta D_G = k_B \Delta D_G$$
  - 其截距受物体固有色偏移 $\gamma_c \log_{10}(\rho_c/\rho_G)$ 影响，**不提供帧中性偏移 $o_{cf}$ 信息**；
  - 但其**同物体内部斜率**理论上与中性轴斜率 $k_c$ 完全一致。
- **与现有代码的接口**：
  - `pooled_fit.py` 的 `fit_channel` 已经是固定效应（within-group demeaning）模型。
  - 在 `picks.json` 中增加 `basis: "uniform_surface"`（同一物体至少 2 个不同亮度方块，共享 `object_id`）：
    - 在拟合 $k_c$ 时，每个 `(frame, object_id)` 拥有独立的组内去均值截距 $o_{c,\text{obj}}$，贡献分子/分母 $\sum w \Delta x \Delta y$ 与 $\sum w \Delta x^2$；
    - 在估计帧中性偏移 $o_{cf}$ 时，完全排除 `uniform_surface` 行（只用 `material` / 弱权重 `uncertain`）。
- **物理边界与风险**：
  - **高饱和度串扰**：高饱和材质因次级吸收会使有效局部斜率偏离中性轴（Ishii CIC11），因此仅允许低～中饱和均匀表面（混凝土、灰岩、米墙、浅木等——恰好是目前被排除出 `material` 的大量常见物体）。
  - **异光源阴影风险**：阳光直射面与蓝天照明阴影面不是同一光源，视觉选点规则须严格限定为同一漫射光/几何衰减（阴天、室内、曲面渐变、距光源远近变化）。
- **验证实验**：
  - 在一卷中性跨度不足和一卷已有可靠斜率的底片上补采低饱和均匀材质的亮暗对，验证加入 `uniform_surface` 后对 $k_R, k_B$ 误差与 Bootstrap 区间宽度的改善。

---

### 候选 2：低维曲线先验（EMoR / Kodak 趾部 / 闭式软趾部）生成 `HDCurveR/G/B` — ✅ 已实现并完成实测验证

- **优先级**：P1（已合入 `pooled_fit.py`、`calibrate_film.py`、`test_pooled_fit.py`、`test_film_solvers.py`、`SKILL.md`、`reference.md`）
- **实现与 DiVERE 实测结论（2026-12-19）**：
  - **统一 1 参数软趾公式**：以实测片基密度 $D_{\text{base},c}$ 为下渐近线，
    $$h_{\text{soft},c}(D) = h_{\text{raw},c}(D) + \frac{1}{P \ln 10}\ln\!\left(-\operatorname{expm1}\!\left(-P \ln 10\,[h_{\text{raw},c}(D) - h_{\text{raw},c}(D_{\text{base},c})]\right)\right)$$
    默认锐度 $P = 2.5$（趾宽约 `0.10 D`，强制 `BlackMode=open_linear` 避免双重减黑；中亮调 $D > D_{\text{base}} + 0.75\text{ D}$ 误差 `< 0.002 dex`）。
  - **`pooled_fit.py --base R,G,B --soft-toe [P]`**：生成每通道 14 节点严格单调 PCHIP `HDCurveR/G/B`（含位于 `D_base` 的有界斜率锚点，将片基下方颗粒外推斜率封顶在 `<= 12 dex/D ≈ 0.40 EV / 0.01 D`），将线性斜率、帧偏移与 `s` 曝光补偿直接烘焙进曲线（`NamiColorGain=0;0;0`, `NamiColorShift=0;0;0`），并用真实 PCHIP 计算 `base_anchor_check` 与暗部中性偏移告警。
  - **`calibrate_film.py --base / --base-density + --soft-toe [P]`**：**原样保留全部已拟合色卡节点**，仅在最暗色卡节点下方以 $C^0$ 精确拼接最多 6 个物理间距受限（`>= 0.012 D`）的软趾尾段节点与 `D_base` 有界斜率锚点，既修复暖色室内暗部外推蓝偏，又不扭曲色卡支撑区间。
  - **实测数据（`Nikon5000ED-Ultramax` 色卡 `CC-2..CC+2` + 6 张极端场景）**：
    - 色卡交叉验证（`calibrate_film.py --val-brackets=-1,1` 正式 CLI 评估）CIE $\Delta E_{2000}$ 保持零退化（原色卡拟合节点完全不变，基线 vs 软趾均为 `median 2.38`, `chromatic 2.27`, `max 5.57`，`.arp` 往返误差 `0.00e+00`；注：独立消融脚本 `ablate_cal_color.py` 因中位中性增益与官方最小二乘对齐略有差异，同条件彩色中位读作 `2.28`）。
    - 暖色暗部残差大幅收敛（`--stage converted` Rec.2020 `log2(R/G), log2(B/G)` EV）：`室内广告 ck_black`（`ΔD_G=+0.06, ΔD_B=+0.01`）由标定外推 `(-0.19, +1.43) EV` 收敛至 `(-0.06, +0.53) EV`、生产 CLI 线性软趾由 `(-0.52, +0.58) EV` 收敛至 `(-0.29, -0.15) EV`；`大光比 floor_dark`（`+0.12 G, +0.04 B`）由标定 `(-0.11, +0.98) EV` 收敛至 `(-0.07, +0.37) EV`、线性由 `(-0.37, +0.45) EV` 收敛至 `(-0.27, -0.09) EV`。
- **文献依据**：
  - Grossberg & Nayar (TPAMI 2004), *DoRF / EMoR*（真实胶片与相机响应曲线位于极低维 PCA 子空间）
  - Kodak **US 6097471**（将 `D_min` 平移至固定锚点后单独施加 1D 趾部 gamma LUT）
  - Mitsunaga & Nayar (CVPR 1999)（无约束高阶多项式在无数据区间易振荡，须强先验约束）
  - Richards (1959) 广义逻辑斯蒂 / 软拐点（softplus）H&D 曲线模型
- **核心机制与数学形式**：
  已知中段采样区灰轴线性度极好（$\pm 5\text{ mD}$），只需在贴近片基处平滑过渡到实测 $D_{\text{base},c}$。采用 1 参数软趾部模型：
  $$D_c(h) = D_{\text{base},c} + \gamma_c s_c \log_{10}\!\left(1 + 10^{(h - h_{0,c})/s_c}\right)$$
  其性质：
  - $h \gg h_{0,c}$ 时严格渐近于直线 $D_{\text{base},c} + \gamma_c (h - h_{0,c})$（与 `pooled_fit.py` 中段拟合无缝衔接）；
  - $h \to -\infty$ 时严格渐近于实测片基 $D_{\text{base},c}$；
  - 反函数解析闭式且严格单调：
    $$h_c(D) = h_{0,c} + s_c \log_{10}\!\left(10^{(D - D_{\text{base},c})/(\gamma_c s_c)} - 1\right)$$
  - 可直接采样为严格递增的 `(d_i, h_i)` 节点对，写入 ART 现成的 `HDCurveR/G/B`（Fritsch-Carlson PCHIP），引擎无需任何 C++ 改动。
- **参数确定方式（避免随意阈值）**：
  - 路线 2a（数据驱动）：在包含真实片基（rebate）且经过 `FlatField` 的卷上，用中段拟合直线 + 实测 `--base` + 极暗端中性阴影点（若存在）拟合每通道膝部宽度 $s_c$（或单参数约束）；
  - 路线 2b（物理先验）：从已知 C-41 胶片 datasheet（Portra/Ektar/UltraMax/Pro Image）提取 H&D 趾部形状的 1 维 EMoR/软趾部先验，锚定到本卷实测 `--base` 与中段斜率。
- **物理边界与风险**：
  - 必须先做 `FlatField` 去除背光暗角（否则片基密度读偏 10+ mD 会把趾部锚歪，见 `near-base-toe-residual.md`）；
  - 无真实片基样本时严禁启用（不能用画面最暗 0.5% 像素假装片基）。
- **验证实验**：
  - 在含真实片基与空白平场帧的底片上对比纯线性 `luminance_black` vs 软趾部 `HDCurveR/G/B` 的暗部残差（mD）与盲测观感。

---

### 候选 3：无色卡窄带 RGB LED 物理染料解耦先验 $M_D$（⚠️ 降级/暂缓）

- **优先级**：P3（暂缓 — 复核既有实测 `mask-crosstalk-sim.md` 表明无色罩偶联剂实测数据的纯光谱模拟 $M_D$ 会严重过矫正饱和度 `1.5–2×` 与色相；须等待真实 RGB LED 翻拍卷与色卡实测后再评估）
- **文献依据**：
  - Giorgio Trumpy & Barbara Flueckiger（Scan2Screen / 历史胶片窄带 LED 多光谱扫描与解析染料密度反演）
  - R.R. Donnelley **US 5149960**（宽带滤光片破坏密度线性；窄带条件下 Beer-Lambert 3×3 解耦近似严格成立）
  - Ishii (IS&T/SID CIC11, 2003)（对角斜率仅保灰；准确还原饱和色至少需 3×3 密度矩阵）
- **核心机制**：
  - 在窄带 RGB LED（三曝光合并或单帧 3×3 预对数分离）下，每个通道近似采样单个窄波段 $\lambda_R, \lambda_G, \lambda_B$。
  - 利用公开的典型 C-41 染料归一化吸收光谱模板 $A_C(\lambda), A_M(\lambda), A_Y(\lambda)$（同印片阶段 `data/print_stocks/` 的光谱数据管理规范），在 LED 标称中心波长与半宽（FWHM）上积分构建 $3\times 3$ 积分吸收矩阵 $S$，取其逆并归一化对角线（或行约束）得到一阶物理先验矩阵 $M_D^{(0)} \propto S^{-1}$。
  - 交给现有 `pooled_fit.py --matrix` 重新拟合中性斜率与偏移，并用画面中保留的彩色材质验证饱和色改善。
- **物理边界与风险**：
  - 不同胶片（如 Ektar vs Portra vs Vision3）染料光谱有差异，且老片褪色会改变染料比，故只能作为**一阶物理先验**而非精确色卡标定；
  - 需先在实拍 RGB LED 卷上验证，并在 `MatrixBasis` 中记录 RGB LED 分离信息（当前 `reference.md` 已注明自定义密度矩阵尚未绑定 RGB LED 分离基）。
- **验证实验**：
  - 先用已有 ColorChecker 扫描件与合成窄带光谱对比：单位阵 vs Status M 参考阵 vs 窄带染料光谱先验阵的 $\Delta E_{2000}$ 改善幅度。

---

### 候选 4：补齐 `pooled_fit.py` 的 4 项统计稳健性与审计诊断

- **优先级**：P1（工程量小、无副作用、提升可靠性与可解释性）
- **文献依据**：
  - York et al. (2004, *Am. J. Phys.* 72(3):367–375) & Fuller (1987) 测量误差回归与稀释比
  - Rousseeuw & Leroy (1987) 高杠杆离群点与 Mallows 权重
  - BlueNeg (ICCV 2025) 通道异质退化对整卷共享假设的破坏
  - Qian et al. (CVPR 2019), *On Finding Gray Pixels*（Grayness Index）与 MSGP (arXiv:1803.08326)
- **4 项具体增量**：
  1. **组内回归稀释（Reliability Ratio）检查与可选 York EIV 更新**：
     - `pooled_fit.py` 已用有效方差 $v_i = \text{Cov}_{cc} + k^2 \text{Cov}_{GG} - 2k\text{Cov}_{cG} + \sigma_{\text{model}}^2$ 加权，但斜率估计仍为 WLS。组内去均值会消去帧间 $D_G$ 方差，放大稀释效应。
     - 增加每通道组内可靠度比估计 $\hat\kappa = \frac{\text{Var}_{\text{within}}(D_G) - \overline{\text{Var}(\epsilon_{D_G})}}{\text{Var}_{\text{within}}(D_G)}$：若 $\hat\kappa < 0.98$ 则告警并启用 York 切向迭代（或 Deming 修正）。
  2. **MSWD（约化卡方）与帧间斜率齐性诊断（抓褪色/混卷）**：
     - 输出加权约化卡方 $\text{MSWD} = \frac{1}{\text{dof}} \sum \frac{r_i^2}{v_i}$，快速区分“观测噪声解释得了的散布（$\approx 1$）”与“未建模的伪中性/非线性（$\gg 1$）”。
     - 对每个跨度足够的帧计算单帧斜率 $k_{c,f}$ 及其与整卷 $k_c$ 的标准化偏离，捕获 BlueNeg 式局部通道退化或异种胶片混入同一目录。
  3. **暗端高杠杆点保护（DFBETAS / Mallows 杠杆封顶）**：
     - 当前 Huber 权重只看学生化残差，无法阻止极暗端伪中性点通过高杠杆“拉偏回归线并掩盖自身残差”。
     - 输出高杠杆点的斜率影响度 $\text{DFBETAS}_i$，对单点杠杆 $h_i$ 过高的暗端点标红复核，并评估是否引入温和的 Mallows 杠杆权重。
  4. **后置 Grayness Index（GI）混合光 / 遗漏审计器（独立于前端选点）**：
     - 不恢复前端 `suggest_neutrals`；改为在**初版正片**上可选运行无训练的 GI（对数残差局部对比度）+ Mean-Shift 聚类：
       - 若主灰簇呈**双峰**，告警该帧存在混合光照（如室内灯 + 窗外日光）；
       - 若 GI 主灰簇隐含的帧光源与 `pooled_fit.py` 的 $o_{cf}$ 显著分歧，提醒 Agent 复核是否存在选点偏差或被忽略的大面积中性区。

---

### 候选 5：帧偏移 $o_{cf}$ 的物理方向分解（色温轴 vs 绿–品红轴）

- **优先级**：P2（提升弱中性帧的色偏稳定性与现场光策略灵活度）
- **文献依据**：
  - Kodak **US 3697174**（红黄光源判别器与通道差异欠校正）
  - Agfa **US 4192605**（R/G 透射比判别人工光/日光 + 欠校正因子 $\alpha$）
  - Fuji **US 6665434**（`alternative-light` 程度 $\alpha$）
  - 项目实测记录：`agent-replaces-calibration.md`（1–2σ 单帧偏移多为噪声；暖光并非总希望完全中和）与 `roll-shared-per-frame-ae.md`（整卷色偏 + 逐帧 AE 构想）
- **核心机制与数学形式**：
  将相对光组均值的每帧二维密度偏移 $(\Delta o_R, \Delta o_B)$ 正交分解为：
  - **色温轴（温/冷光源方向）**：$u = (\Delta o_R - \Delta o_B) / \sqrt{2}$（大致对应普朗克黑体/日光色温变化，R 增 B 减）
  - **绿–品红轴（Tint 方向）**：$v = (\Delta o_R + \Delta o_B) / \sqrt{2}$（在非荧光灯自然场景下物理方差极小）
  分别估计两个方向的组间真实方差 $\tau_u^2, \tau_v^2$ 并做各向异性经验贝叶斯收缩：
  - **绿–品红轴**自然收缩更紧，显著抑制弱证据帧出现恼人的随机泛绿/泛品红漂移；
  - **色温轴**保留对真实暖光/冷阴影的敏感度，同时让 `--keep-light` 或“部分保留暖调氛围（如按比例保留 $u$ 轴偏移）”有清晰的物理语义，而非对 R、B 做盲目平均。
- **验证实验**：
  - 在实卷上对比当前各向同性 $\tau^2$ 收缩 vs `(u, v)` 各向异性收缩的留一帧残差及与用户偏好的吻合度。

---

## 2. 来自 ColorHead 逆向分析的轻量工程/交互借鉴（非核心反演）

以下 3 项来自 `ColorHead-负片转换分析.md`，不改变我们的物理反演原则，但适合作为 GUI 交互或辅助工具参考：

| 借鉴点 | ColorHead 做法 | 我们的潜在落点 |
|---|---|---|
| **等亮度滤色平衡约束** | `LUMA_CMY = (0.3937, 0.1424, 0.4639)` 先将三色增益按亮度归一化，调偏色时画面主观明暗不跳动 | 给 ART GUI 的 `[Print Projection]` `lights_rgb` 增加“保持亮度”联动选项（或辅助滑块），改善人手调印片滤色手感 |
| **密度域几何平均色度微调** | `geo * (c / geo)^factor`（对数域相对三通道均值做线性缩放），严格保灰、无负通道 | 若需在印片或显示前提供极简、保灰且不出负值的可选色度微调，此公式比 HSL/RGB 矩阵更干净 |
| **`hybrid` 分位数粗预览** | 裁边 10% + 1%/50%/99% 分位数，range 向均值拉 50%、center 向中位数拉 50% | **绝不用于正式反演**；仅适合作为 GUI/选点前的“一键临时粗看正片”辅助视图（帮用户看清构图、裁边和寻找中性材质），比朴素逐通道 1%–99% 拉伸稳健得多 |

---

## 3. 明确排除 / 降优先级的文献方向

1. **纯全图分位数/灰世界自动主反演（含 ColorHead `hybrid`、Fuji US 5475493 脉络）**：
   - 无法区分场景固有色/低键氛围与胶片/光源色偏（Subject Failure），且 1% 分位数直接落入最不稳定的暗端/片基趾部区，违背我们的物理可审计目标。
2. **单图盲边缘/高阶统计估计响应曲线（Lin CVPR 2004 / Farid 双相干等）**：
   - 依赖干净锐利边缘，胶片颗粒、染料串扰与镜头色差会严重破坏边缘线性假设，稳定性远不如“视觉材质 + 实测片基 + 低维物理先验”。
3. **端到端黑盒神经网络反相（CycleGAN 等）**：
   - 无法提供无界场景线性中间域、整卷跨帧一致性和物理误差归因；仅在 BlueNeg 类**严重不可逆化学褪色修复**场景有独立研究价值，不作为常规主引擎。

---

## 4. 建议验证路线图（低成本离线优先）

所有验证均可先在本地的离线 JSON/实测卷上用纯 Python 脚本完成，验证通过后再决定是否合入 `pooled_fit.py` / `SKILL.md`（保持最小 ART C++ 改动原则）：

1. **第一批（纯脚本离线回测，0 引擎改动）**：
   - 候选 4（Reliability Ratio / York EIV + MSWD + 帧间斜率齐性 + DFBETAS）→ 直接在现有各卷的 `picks.json` 上跑回测；
   - 候选 5（色温轴 $u$ vs 绿品轴 $v$ 各向异性收缩）→ 在实卷上对比现行收缩结果。
2. **第二批（需少量补采点/实测片基验证）**：
   - 候选 1（`uniform_surface` 同材质明暗梯度）→ 在实卷（补采混凝土/墙面/木面）上做留出交叉验证；
   - 候选 2（片基软趾部 `HDCurveR/G/B`）→ 在含片基与空白平场帧的底片上对比暗部残差与人眼渲染。
3. **第三批（等待实拍 RGB LED 卷）**：
   - 候选 3（窄带 LED + 典型 C-41 染料光谱一阶 $M_D$ 先验）→ 配合首批真实 RGB LED 翻拍卷与单色 LED 参照帧联合验证；
   - 候选 4.4（后置 GI 混合光审计器）→ 在含混合光源的实测帧（如室内外混光）上检验双峰检测的误报/漏报率。

---

## 5. 已有拟合算法补充调研（2026-12-22）

以下均读过原文或项目文档的相关段落，除非注明“仅摘要”。

### 5.1 与 `pooled_fit.py` 最接近的

| 来源 | 做法 | 与现行算法的差别 |
|---|---|---|
| Fuji [US 6665434](https://patents.google.com/patent/US6665434B1/en)、[US 6701007](https://patents.google.com/patent/US6701007B1/en) | 整卷汇集灰候选像素，按离“亮点–暗点轴”的距离降权，用加权最小二乘拟合灰轴。斜率限制在允许范围内，帧数或候选越少范围越窄 | 每帧只用落在**本帧密度范围内**的汇集点拟合，承认整卷灰轴是弯的；窄范围的作用等同于我们的斜率先验。没有逐帧截距，也没有误差估计 |
| Fuji [EP 0773470](https://patents.google.com/patent/EP0773470B1/en)、[US 6160634](https://patents.google.com/patent/US6160634A/en) | 按一个通道的密度分级，取另一通道的均值，再求两者关系（前者可用回归直线，后者累计多幅图像得到灰平衡曲线） | 需要大量像素，不辨材质 |
| Heidelberger [US 6888964](https://patents.google.com/patent/US6888964B2/en) | 单帧所有像素密度的主轴（PCA）当作灰线 | 等于总体最小二乘；假定画面平均为灰 |
| Noritsu [US 7616808](https://patents.google.com/patent/US7616808B2/en) | 整卷直方图相对拉伸，再按重合面积、帧数、帧间相似度给可靠度并混合 | 不需要灰点，但受画面内容影响 |
| [NegPy](https://github.com/marcinz606/NegPy/blob/main/docs/PIPELINE.md)（GPL-3.0） | 每帧测暗、中、亮三段灰轴，按置信度加权中位数合并成整卷轴；中间调向本帧移动，权重 `1 − σ²噪声/σ²偏移`；按偏移和扫描顺序自动分光线组 | 向整卷轴收缩，全卷一个权重，不按帧的误差区分；我们不让其他帧影响本帧偏移（见 5.3）。灰点靠低饱和像素统计，不辨材质 |

### 5.2 可借用的其他领域模型

- **照片集颜色一致**：[Park 等，CVPR 2016](https://openaccess.thecvf.com/content_cvpr_2016/html/Park_Efficient_and_Robust_CVPR_2016_paper.html) 用同一物体在多张照片中的对应点，`log I_ij = γ_i log c_i + γ_i log a_j`，稳健低秩分解（L1）。[Mo 等，CVPR 2017](https://openaccess.thecvf.com/content_cvpr_2017/papers/Mo_Radiometric_Calibration_for_CVPR_2017_paper.pdf) 用同图内反射率之比消去白平衡和曝光。[Owens 等，2011](https://www2.eecs.berkeley.edu/Pubs/TechRpts/2011/EECS-2011-23.html) 用跨图对应点联合求反射率和各图光源。[HaCohen 等，SIGGRAPH 2013](https://pages.cs.huji.ac.il/danix-lab/cglab/projects/color-consistency)（仅摘要）在照片图上做二次优化。
- **收缩**：[ComBat，Johnson 等 2007](https://www.bu.edu/jlab/wp-assets/ComBat/Abstract.html)（仅摘要）是同形式的批次偏移经验贝叶斯。[Chung 等 2013](https://link.springer.com/doi/10.1007/s11336-013-9328-2)（仅摘要）专治组间方差估成 0：加 gamma(2, →0) 惩罚，无须另设下限。
- **自变量带误差**：York 2004，[Kelly 2007（LINMIX）](https://arxiv.org/abs/0705.2774)（仅摘要）。见候选 4。

### 5.3 对本项目的推论（未实现）

**候选 6：分段灰轴。** 仿 US 6665434，只用本帧密度范围内的整卷证据求斜率。需要每段都有足够的亮暗跨度，现有选点多半不够。

**不采用：跨帧同一物体。** 物体 j 出现在 f1、f2 两帧时，

$$o_{c,f_1}-o_{c,f_2}=\Delta D_c-k_c\,\Delta D_G$$

物体不必中性，但只能得到两帧偏移之差。它不普遍适用：

- 一卷里常常每帧场景都不同，没有可对应的物体。照片集论文的前提是多张照片拍同一场景。
- 重复物体多出现在同一地点、同一光线下，新增信息少。
- 光线不同的帧最需要联系，但物体的受光方向和环境反射也随之改变，差值不再只反映整帧光源。

**不采用：帧间收缩（光线组均值、ComBat、相邻帧）。** 一卷中各帧共有的只有底片和翻拍条件，光线没有已知关系。按光线组收缩的旧做法已移除：有中性物的帧用自己的偏移和误差，没有的帧用直射阳光帧测得的阳光偏移，并注明没有本帧证据。候选 5 依赖组间方差，前提随之失效；其色温与绿–品红方向的分解仍可用于描述偏移。

**不采用：由画面判断色温来估计偏移。** 盲测中，按判断的色温换算偏移，误差大于全卷用一个常数。视觉用于找中性物、认出直射阳光的帧，以及提醒暖光灯和混合光。

**不采用：全图像素统计取灰（PCA、直方图、低饱和像素）。** 理由见第 3 节第 1 条。神经网络方向未找到同行评议的彩负反演方法；[BlueNeg](https://openaccess.thecvf.com/content/ICCV2025/html/Liu_BlueNeg_A_35mm_Negative_Film_Dataset_for_Restoring_Channel-Heterogeneous_Deterioration_ICCV_2025_paper.html) 针对褪色修复。
