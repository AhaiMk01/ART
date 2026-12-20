# RGB LED 全亮与三拍配对采集

第一阶段收集同一张底片的全亮、红灯、绿灯和蓝灯四次曝光，以及可以复用的平场、暗场和片基。三拍提供比较参照。第一轮建议选一卷，拍下片基、一张灰阶或透射色卡，以及 3–6 张覆盖正常曝光、近片基暗部、致密区和明显染料密度差异的真实底片。保留一张纹理丰富的底片用于配准和重复测量。[G1、G4 路线图](../cineon26-pipeline-gaps.md) · [现有 ART 工作流](../../../tools/art-mcp/skills/film-negative/reference.md#capture-sources-and-rgb-led-capture)

## 现场拍摄

1. 固定相机、镜头、焦距、焦点、光圈、ISO、翻拍倍率、片夹、扩散板和灯板，关闭自动曝光和防抖。遮掉室内光与漏光，等灯板预热稳定。为组合分配唯一的 `setup_id`。记录灯板、控制器、固件与驱动值或档位、相机与镜头、RAW 配方和片卷。改变任何会影响线性读数或像素位置的设置时，建立新基准并补齐同设置参考帧。
2. 试拍 **全亮 → 红 → 绿 → 蓝**，为四种灯态分别固定快门与驱动设置，整卷复用。用裸灯板确认每个参与测量的相机通道未裁切，看片基和最致密区的读数是否有余量。三拍的红、绿、蓝可各用不同快门。同一灯态下，用作透射率分母的裸灯读数（`icc.measurements`、`merge.bare_levels`）需与底片同快门，或按快门比换算并记录。只用于空间平场的裸灯可以用不裁切的较短快门：`flat_field.py` 按平场自身的中位数归一化，不使用暗场时接受与底片不同的快门。曝光过短出现 PWM 条带时调整驱动或快门后重试，并重新拍参考。将拍摄次序、时间、灯态和原始文件名写入现场记录。EXIF 快门和相邻文件编号只能辅助复核。
3. 第一组拍裸灯板四次，作为 ICC 解混、三拍标量和 G1 增益图的来源。独立再曝光一组，用于留出验证。建议在本次拍摄结束前再拍一组检查漂移。保持扩散板、片夹及有效视野相同，取出底片并保证有效取样区域无遮挡。G4 的留出裸灯还可复用作 G1 的均匀验证帧，前提是满足相同几何和线性导出条件。可额外拍两灯组合检查光响应相加，因为全亮的中心定标本身不能检验可加性。
4. 保持遮光和曝光设置，关灯拍匹配的暗场。每个不同快门至少一张，能重复时拍两张或更多，记录每张覆盖的设置。暗场可用于判断黑电平处理后剩余的背景或漏光，并与致密底片读数比较。记录镜头遮挡、灯板关闭和画面内不透光区分别对应何种测量。ICC 的输入 JSON 仅接收裸灯读数，灯灭诊断不写成 `dark` 键。
5. 拍同卷已冲洗未曝光片基（选无边码、无齿孔的区域）、灰阶或色卡，以及真实底片。每个物理目标按相同次序拍四张，四次曝光之间始终保持片夹与底片不动。灰阶或色卡记录材质或色块的参考和留出编号。暗部建议包含中心和边缘处的可辨纹理，并保留画面框外的片基作为锚点。
6. 给代表性底片拍一组重复曝光，仍使用原设置，结束时核对裸灯重拍和首组。保留移位、裁切、错灯、快门变化和缺帧的记录。对可疑组原位再拍整组，保留原组作为复核证据。

**RGB AIR 的首轮设置。** 用 A7M3 的未压缩 RAW、ISO 100、手动对焦和固定镜头位置。AIR 全亮使用记录中的 `64/100/7`。三次单灯拍摄分别关闭另两盏，逐一确认控制器确实实现对应灯态并记录实测档位。按裸灯裁切和致密底片信号重新选择四种快门。历史 5500 K 配方服务于 DCP/LUT 色卡流程，ART 的解混测量和合并仍使用下文的单位白平衡配方。沿用 SoftLoaf 透射色卡时保留实际卡片方向与 A1–D6 的映射，避免在原始坐标的平场前先旋转或水平翻转。历史底片曾包含齿孔与相邻画幅，标出正式比较所用的画面框。降低翻拍架改变放大倍率时，重新拍所有参考。[RGB AIR 盘点与补拍表](evidence-inventory-zh.md#rgb-air-校准素材)

## 填写样本清单

复制 [JSON 模板](rgb-led-pairs.template.json) 到本地采集目录，路径以该目录为根。每次曝光在 `files` 下建立一条以捕获 ID 为键的记录。各组的 `shots` 四键填入捕获 ID，暗场组的键表示所匹配的曝光设置，实际灯态全部为 `off`。重复帧使用新的捕获 ID 和组 ID，填写 `repeat_of`。RAW 或相机文件改名时保留原始文件名。以下字段展示一条记录的形状。

```json
{
  "raw_path": "raw/example.ARW",
  "original_filename": null,
  "linear_tiff_path": null,
  "captured_at": null,
  "sequence": null,
  "led_mode": "red",
  "shutter_s": null,
  "sha256": null,
  "notes": null
}
```

- 用 `physical_target_id` 标识卷内的物理片帧、色卡或裸灯，对照文件、现场切灯记录与画面。灰阶、色卡和真实底片的组同时记录用来评估的留出区域。
- 中心和四角区域用 `[x,y,size]`，单位为像素，`x,y` 为方框中心。片基、暗部和留出区域的条目另记 `group_id`、`spot`（同格式）和用途。以未裁切的 ART 帧为基准，记录方向。合并后若有平移或裁切，记录到参考坐标的映射。
- 缺少证据的值保持 `null`。组的 `review` 可标记为 `pending`、`verified`、`incomplete` 或 `ambiguous`，在组中加 `notes` 记录依据。只有能独立确认每张灯态、片帧和对应参考的组才标为 `verified`。
- `icc.measurements` 与 `merge.bare_levels` 来自 `bare-fit` 的中心。前者每盏灯写完整的相机 RGB 三元组，后者按 `merge.channels` 从红、绿、蓝三条测量分别取一个分量。裸灯与正式三拍若采用不同的校正处理，应从与三拍一致的裸灯配方重测分母。

## ART 采样及命令

在 ART 仓库根目录运行下面的 PowerShell 命令。`$job` 指向本地采集目录，`$raw`、`$recipe` 和 `$linearTiff` 是本次曝光的原图、固定配方和工作输出路径。将 `$center` 和四个角落变量设为 `x,y,size` 字符串。若要用独立的 ART 工作状态，将 `ART_AXI_HOME` 指向本地工作目录。若 ART-cli 不在默认搜索位置，在 `art-axi` 的子命令前加 `--art-dir`。

固定 RAW 配方把输入及输出配置设为 `(none)`、白平衡设为 `CustomMult` 和 `1;1;1`、高光重建关闭、Film Negative 和污点去除禁用。固定黑白电平处理、RAW 预曝光、去马赛克和色差设置，禁用裁切、几何和自动亮度。第一批保留无 RAW 平场的线性基线。若另测 RAW 平场，三拍使用对应 LED 的裸灯平场，关闭 `FlatFieldAutoClipControl`，并记录已有平场以避免 G1 重复校正。

```powershell
$axi = 'tools/art-mcp/.venv/Scripts/art-axi.exe'
$python = 'tools/art-mcp/.venv/Scripts/python.exe'
$led = 'tools/art-mcp/skills/film-negative/scripts/rgb_led_capture.py'
& $axi open --profile $recipe $raw
& $axi inspect --frame $raw
& $axi sample $raw --stage source --space input --spot $center --spot $topLeft --spot $topRight --spot $bottomLeft --spot $bottomRight
& $axi export $raw --format tiff --intent scene_linear --bit-depth 32 --out $linearTiff
```

**单拍全亮。** 从同配方的裸灯 ART `source/input` 中心读数填写 `icc.measurements`，上限单位为 65535，`setup` 填 `setup_id`。脚本的 `all_on` 字段可省略，本协议填写实测全亮值以设定裸灯透射率为 1。按脚本接受的键单独写出测量 JSON，再运行 `icc`。采集清单留在本地，输出报告保留脚本生成的文件 URI。

```powershell
$m = Get-Content -Raw (Join-Path $job 'rgb-led-pairs.json') | ConvertFrom-Json
$measurements = Join-Path $job $m.icc.measurements_path
New-Item -ItemType Directory -Force (Split-Path -Parent $measurements) | Out-Null
$body = $m.icc.measurements | ConvertTo-Json -Depth 8
[IO.File]::WriteAllText($measurements, $body)
& $python $led icc $measurements --working $m.icc.working --out (Join-Path $job $m.icc.profile_path) --json (Join-Path $job $m.icc.report_path)
```

在全亮底片的工作配方上应用报告的 `set` 值。用报告原样给出的 `file:///` URI、`Rec2020` 和 `ColorSpace=1`。在同一个各波段读数明显高于零的区域核对 `source/working` RGB 是否等于报告的 `matrix` 乘 `source/input` RGB。在本地工作配方重开后再验证。比较裸灯中心与四角的通道比与各波段衰减，并用独立裸灯重复的波动判断空间差异。

**三拍。** 按灯态导出三张 RGB 交错布局的 32 位浮点线性 TIFF，确保尺寸和方向相同。填好以下命令使用的三条 `linear_tiff_path` 及 `merge.bare_levels`。首次先测位移，确认五窗口支持一致的平移后，才在新的输出路径加 `--align` 重跑。人工覆盖可用 `--red-shift=DY,DX`、`--blue-shift=DY,DX`，与 `--align` 互斥。低纹理、旋转或非刚性变化时记录失败或重拍。全亮与三拍成品的几何比较需另作核对。

```powershell
$run = $m.merge.runs[0]
$group = $m.groups | Where-Object group_id -eq $run.group_id
$r = Join-Path $job $m.files.($group.shots.red).linear_tiff_path
$g = Join-Path $job $m.files.($group.shots.green).linear_tiff_path
$b = Join-Path $job $m.files.($group.shots.blue).linear_tiff_path
& $python $led merge --r $r --g $g --b $b --channels ($m.merge.channels -join ',') --bare ($m.merge.bare_levels -join ',') --unit $m.merge.unit --setup $m.session.setup_id --window $m.merge.window_px --out (Join-Path $job $run.out_path) --json (Join-Path $job $run.report_path)
```

若只有相对强度参考，去掉 `--bare` 并在报告注明归一化缺失。对三拍 TIFF 应用报告的 `set`，使用 `ColorSpace=0`、`InputGamma=1` 和 `source/input` 采样。两条路线按现有 Workflow A 工作，密度和颜色矩阵均为单位矩阵。将对应的 `basis` 保存在各自报告里。保留输入、版本、配方、报告和失败帧，供第三阶段重放并比较留出色块或中性物、四角偏差、噪声、配准和失败率。

## G1 线性 TIFF 交接

- 先按各灯态的原始像素坐标导出参考帧、留出均匀帧、底片与匹配暗场，三拍在各自通道处理空间平场后再配准合并。另记白光或扫描仪输入的线性导出设置、方向、几何、黑电平和已有阴影校正。导出的 TIFF 需能追溯至独立曝光或扫描；保存校正前的 TIFF。
- 先用用于建图的一组参考帧确定固定归一化区域。对独立均匀帧，在同一 ROI 比较校正前后各通道从中心到四角的相对密度差，报告无效、饱和或低于暗场有效信号的区域。全亮平场只提供全亮信号的空间归一化，额外用独立分色参考检查解混后的残留。
- 在真实底片相同位置对照校正前后片基锚点、所选近黑细节和跨帧偏移，使用同一基线配方并分别记录采样与拟合结果。以重复测量的波动作为参考，保留源、参考、均匀留出帧与处理报告的对应关系。
