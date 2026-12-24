# video_curation —— 视频清理、去重、合集重剪与合并入库

本包沉淀了媒体库“重复/包含/合集剪辑”清理的通用代码与规则，适用于其他视频库复用。
所有路径都通过命令行参数传入，不写死任何个人目录、卷名或视频标题。

## 一、处理流程

```text
隔离重复视频到 hold 目录（cluster_XXXX/）
        │
        ├─ 人工已审簇（按约定删了 symlink = 库内原片应删）
        │      └─ finalize：导入暂存、继承原片星数/标签、清理
        │
        ├─ 手工合并/重剪输出（簇根目录的视频文件）
        │      └─ manual-import：搬入目标文件夹、合并来源元数据、新建 DB 记录
        │
        └─ 未审簇
               ├─ review：逐帧比对，生成 review JSON
               └─ apply：按 review 执行 keep_lib / replace_lib / import_new / merge_new
```

常用命令（`<...>` 为占位符）：

```bash
# 1) 逐帧比对，生成决策（可先 --clusters=195,196 小范围试跑）
python -m video_curation.review \
  --hold-dir <HOLD_DIR> --db <DB_PATH> \
  --manifest <MANIFEST_JSON> --backup <DELETED_META_JSON> \
  --output <REVIEW_JSON> --cache-dir <CACHE_DIR> --threads 1

# 2) 先 dry-run 检查，再真正执行
python -m video_curation.apply \
  --hold-dir <HOLD_DIR> --target-dir <LIBRARY_FOLDER> --db <DB_PATH> \
  --review <REVIEW_JSON> --result-json <RESULT_JSON> --dry-run
python -m video_curation.apply \
  --hold-dir <HOLD_DIR> --target-dir <LIBRARY_FOLDER> --db <DB_PATH> \
  --review <REVIEW_JSON> --result-json <RESULT_JSON>

# 3) 人工已审簇收尾（默认只生成计划；加 --apply 执行）
python -m video_curation.finalize \
  --hold-dir <HOLD_DIR> --target-dir <LIBRARY_FOLDER> --db <DB_PATH> \
  --manifest <MANIFEST_JSON> --backup <DELETED_META_JSON> \
  --audit <AUDIT_JSON> --trash-source-clusters 22 --apply

# 4) 手工合并/重剪输出入库（可重复 --cluster-output）
python -m video_curation.manual-import \
  --hold-dir <HOLD_DIR> --target-dir <LIBRARY_FOLDER> --db <DB_PATH> \
  --manifest <MANIFEST_JSON> --backup <DELETED_META_JSON> \
  --cluster-output 22=output_name.mp4 --cluster-output 25=other_name.mp4
```

也可用统一入口：`python -m video_curation review|apply|finalize|manual-import ...`。

## 二、目录与数据约定

- `cluster_XXXX/`：一个重复簇。
  - 根目录的 **符号链接** 指向库内保留原片（`LIB`，比对基准）。
  - 子目录中的视频是隔离出来的暂存视频（`H1`、`H2`…）。
  - 根目录下的 **普通视频文件** 视为已手工生成的输出，不参与 `finalize`/`review` 的暂存扫描。
  - `_保留对照.txt` 记录原始对照关系，格式包含 `保留: <库内原片路径>`。
- `manifest.json`：隔离清单，`{"items": [{"cluster": 22, "orig": "...", "moved": "..."}]}`。
- `backup.json`：被隔离/删除记录的原 DB 行元数据列表（含 `file_path`、`title`、`stars`、
  `tags`、`description`、`genre`、`year`、`rating`、`created_at`、`file_created_time` 等）。
- 若没有历史备份元数据，`finalize` 会记录 warning 并用文件名/ffprobe 兜底；
  `manual-import` 需要至少一个与输出同名的基准备份行。

## 三、比对与决策规则

### 1. 逐帧指纹与覆盖率

- 每秒抽 1 帧，缩放为 `48x27` 灰度；缓存键为 `path + size + mtime`。
- 两两计算帧级最小平均像素差（0–255），得到覆盖率矩阵 `cov[i][j]`：
  `i` 中能在 `j` 找到几乎相同帧的帧比例。
- 默认阈值（`CompareConfig`，均可用命令行覆盖）：

| 参数 | 默认值 | 含义 |
|------|--------|------|
| `--threshold` | 28.0 | 两帧视为匹配的最大平均像素差 |
| `--dominance` | 0.88 | `cov[i][j]` 达到此值且 `j` 不短于 `i` → `i` 被 `j` 包含 |
| `--related` | 0.25 | 双向最大覆盖率 ≥ 此值 → 两视频属于同一关联分量 |
| `--min-unique` | 30 秒 | 合并追加片段的最小有效独有秒数 |
| `--gap-merge` | 4 秒 | 独有片段间 ≤ 此值的缝隙自动合并 |
| `--threads` | 1 | 抽帧并行度；磁盘密集/NAS 场景建议保持 1 |

### 2. 包含与质量

- 同内容且时长相近（互相覆盖率 ≥ `dominance`）时，按质量排序保留：
  **分辨率像素数 → 码率 → 文件体积 → 时长**。
- 更长且覆盖短片的版本直接判定为包含关系。
- 关联分量内选 `base`：库内原片若为 maximal 则优先 `base=LIB`；否则选最长/质量最好的。
- 其余 maximal 视频只保留**未被已接受片段覆盖的独有秒区间**；
  总独有长度 ≥ `min_unique` 才追加，否则丢弃。

### 3. 动作语义

| 动作 | 条件 | 结果 |
|------|------|------|
| `keep_lib` | 库内原片已完整覆盖暂存重复 | 保留 LIB，暂存 drop 文件移入废纸篓 |
| `replace_lib` | 暂存版本更完整，或需要合并 LIB + 其他独有片段 | 用新文件/合并文件替换库内原片，**沿用原 DB 行 id、原路径/文件名、原标题与星数**；旧原片移入废纸篓 |
| `import_new` | 暂存视频与库内无关（误报） | 按暂存原名导入目标目录并新建 DB 记录 |
| `merge_new` | 多个暂存视频可合并成新合集 | 合并后按 base 原名导入并新建 DB 记录 |

- 合并采用 `base 全片 + 其余视频独有 runs`，不是盲目 concat，避免重复画面。
- 合并输出统一采用 **某个源文件原名**（库内替换沿用原片名，新导入沿用 base 名），不造“合并”字样。
- 暂存中未保留的文件、被替换的旧原片全部通过 `send2trash` 移入废纸篓，可恢复。

## 四、元数据与星标规则

- **文件名星标**：前导 `!` 编码用户星数：
  - 0 个 `!` → 0/1 星（以 DB `stars` 为准）；
  - 1 个 `!` → 2 星；2 个 `!` → 3 星；3 个 `!` → 4 星；4 个及以上 → 5 星。
  - DB 的 `file_name` 存剥除 `!` 的名称，`file_path` 保留真实文件名；
    按名称匹配/迁移必须用 `basename(file_path)`。
- **星数继承**：库内原片被替换/删除时，原 `stars` 由新视频继承；
  若新文件名按约定需要表示星数，使用 `!` 前缀。
- **标签并集**：替换/合并/导入时，`tags` 取基准原片与所有来源备份标签的并集（去重保序）。
- **缺失字段补齐**：`description` / `genre` / `year` / `rating` 优先保留原片，缺失时依次从来源备份补齐。
- **标题**：替换库内原片时保留原片 `title`；新导入优先用备份 `title`，否则用文件名。
- **时间字段**：统一本地时间字符串 `YYYY-MM-DD HH:MM:SS`（禁止 `CURRENT_TIMESTAMP`/ISO/整数时间戳）。
- **缩略图**：替换/导入后清空 `thumbnail_data`/`thumbnail_path`，由后续刷新封面重新生成。
- **时间字段来源**：`created_at` 取基准备份的 `created_at`；`file_created_time` 取备份值，缺失时用文件 birthtime/ctime；`updated_at` 写操作时刻。

## 五、合并/合集重剪（ffmpeg）

`merge.py` 的 `merge_segments()`：

- 以第一段为画布基准（考虑旋转后的显示宽高与帧率）；
- 每段视频统一滤镜：
  `fps=... , scale=W:H:force_original_aspect_ratio=decrease,
   pad=W:H:(ow-iw)/2:(oh-ih)/2:color=black, setsar=1, format=yuv420p`
  避免异分辨率/异方向/SAR 不同导致 concat 失败；
- 音频统一 `aformat=sample_rates=44100:channel_layouts=stereo`，编码 AAC 128k；
- 输出 `-movflags +faststart`；
- macOS 优先 `h264_videotoolbox -q:v 65`，失败自动回退 `libx264 -preset fast -crf 20`；
- 合并后用 `ffprobe` 验证时长/视频流，再替换或入库。
- 当前实现要求输入视频带音轨；若来源无音轨需先补齐静音轨。

## 六、安全与收尾

- 执行前备份数据库；验证完成后再按“备份只用于本次回滚窗口”的原则清理旧快照，
  但保留审计 JSON/JSONL 等唯一数据记录。
- `apply`/`finalize` 默认删除走废纸篓；建议先 `--dry-run`/不加 `--apply` 审阅计划。
- 完成后验证：
  1. DB `PRAGMA integrity_check`；
  2. 新增/替换记录的文件存在、大小一致、`file_name` 无 `!`、缩略图为空；
  3. 对所有改动文件跑 `ffprobe` 检查音视频流、时长、分辨率；
  4. 检查无残留 `.merge_tmp_*` 临时文件；
  5. 清理帧缓存和临时合并日志。
- 仓库为公开仓库：不要把个人绝对路径、设备名、视频标题、隔离清单等数据文件提交进版本库；
  审计数据放在 gitignore 的本地目录。
