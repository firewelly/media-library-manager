# 方案书：JAV 刮削 → 入库流程整合（消除 JavDB 二次抓取）

> 状态：**方案 A 已实施**（2026-10-30：JavSP 侧 sidecar 写出 + media 侧导入升级均完成；B1 未实施）。日期：2026-10-30
> 涉及项目：`~/bin/JavSP_mac2`（刮削整理）、`~/bin/media`（tk 媒体库 GUI + 数据库）

---

## 1. 背景与问题定位

### 1.1 当前工作流（四步）

| 步骤 | 执行者 | 做什么 | JavDB 页面访问 |
|------|--------|--------|----------------|
| ① 刮削整理 | JavSP_mac2（`run.sh` → `javsp.__main__.entry()`） | 扫描下载目录，按番号抓取元数据，改名并移入 `/Volumes/BLACK/JAV/{actress}/{num} {title}/`，写 `movie.nfo` + `poster.jpg` + `fanart.jpg` | **第 1 次**（搜索页 + 详情页，Playwright 直连 javdb582.com，`javsp/web/javdb.py:23,162`） |
| ② 归库 | 人工/自动 | 整理好的文件夹整体放入对应演员文件夹（JavSP 的 `output_folder_pattern` 已直接落到库内，部分情况手动调整） | — |
| ③ 快速同步数据库 | media tk GUI「扫描媒体文件」（`media_library.py:1579 scan_media` → `add_video_to_db_optimized`） | 遍历活跃库文件夹，按 file_path 建/更 `videos` 行（只有文件信息，无 JavDB 元数据） | — |
| ④ JavDB 信息获取 | media tk GUI「批量JavDB更新」（`javdb_information_updater.py`）或单条「获取JAVDB信息」（`media_library.py:9319`） | 对缺信息的视频逐番号抓取，写 `javdb_info` / `javdb_tags` / `actors` / `video_actors` | **第 2 次**（`fetch_video_info_with_fallback`，`javdb_information_updater.py:101`） |

**问题：每个视频的 JavDB 详情页被打开两次。** ①里 JavSP 已经拿到完整数据，但落盘时只写出了 Kodi 兼容的 NFO 子集；④里 media 侧又从头抓一遍。

### 1.2 为什么 JavSP 明明抓过却还要二次抓

JavSP 的爬虫选择是 `normal: [javdb]`（`JavSP_mac2/config.yml:45`）——普通影片**唯一数据源就是 JavDB**，抓取后 `MovieInfo` 对象里字段齐全（url、时长、评分、原始标签、演员、磁力、预览图……）。但这些信息在写 NFO 时被大量丢弃：

- `javsp/nfo.py:write_nfo()` 只写 Kodi 规范字段：title / rating / plot / runtime / uniqueid / genre / tag / set / director / premiered / studio / trailer / actor(name,thumb)；
- **丢失**：JavDB 详情页 URL、原始 JavDB 标签（genre 归一化前的值）、磁力链接、封面 URL、发行商、预览图、**演员的 JavDB 个人页链接**。

其中「演员 profile 链接」是致命缺口：media 侧批量更新器判断"是否已抓过"的谓词是——

```sql
-- javdb_information_updater.py:383-391
j.id IS NULL
OR NOT EXISTS (SELECT 1 FROM video_actors va JOIN actors a ...
               WHERE a.profile_url LIKE '%javdb.com%')
```

即：**没有 `javdb_info` 行，或演员没有 javdb.com 个人页链接，就会再次抓取**。现有 NFO 导入（`media_library.py:4062 auto_import_nfo_for_video`）建演员时只写 name、不写 profile_url，所以 NFO 导入过的视频依然会被更新器重新抓一遍——这正是第 2 次页面访问无法省掉的直接原因。

---

## 2. 字段盘点：一次抓取的数据够不够入库

JavSP 抓取后 `MovieInfo`（`javsp/datatype.py:16-54`）与 media 库目标字段的对照：

| media 库目标 | javdb_crawler_single（第2次抓取）提供 | JavSP MovieInfo 提供 | 现有 NFO 写出 | 结论 |
|---|---|---|---|---|
| `javdb_info.javdb_code` | video_id | `dvdid` | `uniqueid[type=num]` | ✅ |
| `javdb_info.javdb_url` | detail_url | `url`（已归一为 javdb.com，`javdb.py:271`） | ✗ | **需补：JSON** |
| `javdb_info.javdb_title` | title（含番号） | `title`（不含番号；NFO title_pattern 为 `{num} {title}`） | title | ✅（两种格式库里已并存） |
| `javdb_info.release_date` | release_date | `publish_date` | premiered | ✅ |
| `javdb_info.duration` | duration | `duration` | runtime | ✅（同为分钟数字串） |
| `javdb_info.studio` | studio（片商） | `producer`（片商，`javdb.py:242`） | studio | ✅ |
| `javdb_info.series` | ✗（crawler 没抓） | `serial` | set/name | **需补：JSON**（顺带补齐 crawler 都没有的字段） |
| `javdb_info.score` | **5 分制**数值（库内实测 3.45/4.23…） | `score`（**10 分制**字符串，javdb.py:107 乘 2 得来） | rating（10 分制） | ✅ 但**必须 ÷2 换算** |
| `javdb_info.cover_url` | cover_image_url | `cover` | ✗ | **需补：JSON** |
| `javdb_info.cover_image_data` | 下载的图 BLOB | ✗（但 poster.jpg 已落盘） | ✗ | 现有导入已读 poster.jpg（`media_library.py:4131`） |
| `javdb_info.magnet_links` | 磁力串 JSON 数组 | `magnet`（数组，`javdb.py:280`） | ✗ | **需补：JSON** |
| `javdb_tags`/`javdb_info_tags` | tags（類別原始标签） | `genre`（原始 javdb 标签）；`genre_norm`（CSV 译文） | genre=genre_norm+自定义 | **原始标签需补：JSON** |
| `actors.profile_url` | actors[{name, link}] | ✗ **只有名字**（`parse_actress` 丢弃 href） | actor/name | **JavSP 需小改：抓演员链接** |
| `videos.title/description/year/genre/rating/thumbnail` | 部分 | ✓ | ✓（+fanart/poster） | ✅ 现有导入已处理 |

**结论：除"演员个人页链接"需要 JavSP 爬虫做一处小增强外，其余全部数据在刮削时已经拿到手，只是没有序列化落盘。** 一次抓取足以支撑完整入库，二次抓取在数据上完全可省。

---

## 3. 方案 A：JavSP 落盘 sidecar JSON + media NFO 导入升级

> 思路：刮削时把全量数据写进视频文件夹里一个可选的 JSON 文件（NFO 之外的 sidecar）；media 的 NFO 导入发现该 JSON 时一并导入。两个项目各自改一处，架构不变。

### 3.1 JavSP_mac2 侧改动（2 个点）

**(1) 演员链接抓取增强**（`javsp/web/javdb.py`）
- `parse_actress()`（javdb.py:113）当前只返回名字列表。新增并行收集 `a[@href]` 中的 `/actors/<uid>` 链接；
- `MovieInfo` 增加字段 `actress_links = None`（`[{"name": ..., "link": "..."}]`），`parse_data()`（javdb.py:267）赋值；
- 链接统一归一为 `https://javdb.com/actors/<uid>`（JavSP 侧已有 `permanent_url` 归一惯例，javdb.py:271）。
- 兼容旧版页面（♀/♂ 分支）时链接同样可取（链接就在被遍历的 `<a>` 上）。

**(2) sidecar JSON 写出**（`javsp/__main__.py`；JavSP 侧详细需求已单独成文：`../JavSP_mac2/javdb_sidecar_json_plan.md`）
- 触发门槛：**仅当 JavDB 爬虫成功时才写**（`parallel_crawler` 返回的 `all_info` 只保留成功爬虫键，判 `'javdb' in all_info`；其他源成功而 javdb 失败 → 不写，media 走原网页补抓回退）；
- 内容为 **javdb 爬虫实例的保真数据**（多源合并前；当前 `normal: [javdb]` 配置下即最终数据）；
- 文件名与 NFO 同名：`movie.json`（跟随 `nfo.basename_pattern`，把 `.nfo` 换成 `.json`）；
  - 内容建议（带版本号，向后兼容预留）：

```json
{
  "_schema": "javsp-sidecar/1",
  "scraped_at": "2026-10-30 12:34:56",
  "source_base_url": "https://javdb582.com",
  "info": {
    "dvdid": "ABP-123", "cid": null, "url": "https://javdb.com/v/xxxxx",
    "title": "…", "ori_title": null,
    "cover": "https://…", "big_cover": null,
    "genre": ["巨乳", "单体作品"], "genre_id": ["tag1", "tag2"], "genre_norm": ["巨乳", "单人作品"],
    "score": "8.36", "serial": "…", "actress": ["…"], "actress_links": [{"name": "…", "link": "https://javdb.com/actors/xxxx"}],
    "director": "…", "duration": "150", "producer": "…", "publisher": "…",
    "uncensored": false, "publish_date": "2024-05-02",
    "magnet": ["magnet:?xt=urn:btih:…", "…"],
    "preview_pics": ["…"], "preview_video": "…", "plot": null
  },
  "files": {"nfo": "movie.nfo", "poster": "poster.jpg", "fanart": "fanart.jpg"}
}
```

  - `info` 直接 `vars(movie.info)` 序列化（现字段全部 JSON 安全）；
  - 增加 config 开关（`crawler` 或 `summarizer` 下，如 `save_sidecar_json: true`，默认 true），关掉即回旧行为；
  - 写出失败只告警，不中断整理主流程。

**不改 NFO 本身**——保持 Kodi/Jellyfin 兼容，JSON 只服务于 media 导入，职责分离。

### 3.2 media 侧改动（1 个核心点 + 收尾）

**(1) 导入函数升级**（`media_library.py auto_import_nfo_for_video`，建议把 JSON 解析抽到独立模块如 `nfo_sidecar_import.py`，避免 1.27 万行文件继续膨胀）：
- 查找 JSON：`movie.json` → `<视频基名>.json` → 目录内含 `_schema: javsp-sidecar/*` 的唯一 json（与现有 NFO 查找顺序 4086-4109 对称）；
- 有 JSON 时字段以 JSON 为准（更新鲜、更全），NFO 兜底；无 JSON 时行为与现在完全一致；
- `javdb_info` upsert 增补列：`javdb_url`、`duration`、`series`、`cover_url`、`local_cover_path`（= poster.jpg）、`magnet_links`（JSON 数组序列化，格式与现库一致：`["magnet:?xt=…", …]`）；
- **评分刻度换算：`score` 列写 `float(json.score)/2`（5 分制，与现库一致）；原始 10 分制字符串写入 `rating` 列**（该列现为全 NULL，正好利用，保留换算痕迹）；
- **演员写入顺序调整：先按 `profile_url` 精确匹配**（复用 `javdb_information_updater.py:579` 的同款逻辑与 `normalize_to_main_javdb`），再走现有 name → name_traditional → name_common → aliases 链；新建演员时带上 profile_url。这一步是整个方案的核心——它让更新器的"已抓过"谓词生效；
- `javdb_tags`：写 JSON 的 `info.genre`（JavDB 原始标签，与网页抓取来源一致）；`videos.genre` 继续用 NFO 的 genre_norm（译文），两者职责与现在网页抓取流程相同。

**(2) 无需改的部分：**
- **批量更新器 `javdb_information_updater.py` 零改动**——JSON 导入写全 `javdb_info` + 演员 profile_url 后，其选择谓词自然跳过这些视频；
- 批量入口「批量导入NFO信息」（`media_library.py:11377`）零改动即获得 JSON 能力（它内部走 `auto_import_nfo_for_video`）；
- GUI 不加新控件（可选：菜单文案「导入NFO文件」→「导入NFO/JSON」）。

### 3.3 边界与降级

| 场景 | 行为 |
|---|---|
| 旧目录（无 JSON） | 走现有 NFO 导入，之后仍会被更新器抓一次——与今天完全相同，无损 |
| JavSP 刮削时 JavDB 失败、换源成功（如 fc2 列表 `[javdb, fc2, avsox…]`） | **不产生 JSON**（门槛规则：仅 javdb 爬虫成功才写）→ 更新器谓词不满足 → 自动补抓一次。**降级路径天然成立** |
| 多分集（-CD1/CD2 同目录） | 一个文件夹一份 NFO/JSON，导入逻辑现成支持 |
| JavSP 中途失败/重跑 | JSON 与 NFO 同生命周期重写，幂等 |
| 磁力格式差异 | JavSP `magnet` 与 crawler 输出同为纯磁力串数组（dn 前缀 `[javdb.com]` JavSP 已剥离，javdb.py:280），无结构冲突 |

---

## 4. 方案 B：tk 内「刮削 + 导入」二合一

> 思路：media tk GUI 新增一个编排功能，把"JavSP 刮削 → 扫描入库 → 元数据导入 → 补抓收尾"串成一键流程。分两个子方案评估。

### 4.1 B1：编排式二合一（推荐形态）

新增菜单「JAV 刮削导入（JavSP 一键）」，向导式流程：

```
[选下载目录]（默认 JavSP config 的 input_directory）
   │
   ▼
① 子进程调用 JavSP（macOS: run.sh；Windows: 打包 exe）
   Popen + 实时 tail 日志到进度窗口，可取消
   │
   ▼
② 增量扫描：只对新增的 <num> * 文件夹跑 add_video_to_db_optimized
   （复用 scan_media 的单文件逻辑，避免全库扫描）
   │
   ▼
③ 对新增视频执行 auto_import_nfo_for_video（方案 A 升级版，含 JSON）
   │
   ▼
④ 收尾：对仍缺 JavDB 信息的视频触发既有批量更新器
   （无 JSON 的旧视频 / 刮削换源失败的视频在这里被补抓）
   │
   ▼
⑤ 汇总报告：新增/导入/补抓/失败清单
```

实现要点：
- **②的增量识别**：JavSP 整理前记录库目录快照（或解析其 filemove 日志），整理后 diff 出新增文件夹；简单可靠的做法是"按文件 mtime > 向导启动时间"过滤；
- **①的子进程管理**：`run.sh` 已封装代理拉起、解释器探测（run.sh:12-15），GUI 直接 `subprocess.Popen(["bash", run_sh])`；注意 media GUI 同时面向 Windows（`build_windows_complete.py`），需要平台分支——macOS 走 run.sh，Windows 走 JavSP 的打包产物（需确认其 Windows 打包可用性，见 §7 风险）；
- **③④复用**：③就是方案 A 的导入函数；④就是现有批量更新入口。B1 不新造任何抓取/入库逻辑，只是编排；
- **中断恢复**：JavSP 半途崩溃 → 重跑向导幂等（JavSP 对已整理文件跳过；扫描按 file_path 去重；导入按 upsert 幂等）；
- **PySide 版联动**：`gui_adapter.py:373` 把 `import_nfo` 等方法代理给 Qt 版界面，新增方法需同步登记该白名单（若 PySide 版仍要维护）。

### 4.2 B2：深度集成（把 JavSP 爬虫/整理移植进 media 进程）——不推荐

- 需要移植的不只是抓取：海报裁剪（图像识别）、fanart/封面下载、命名规则、genre 映射表（`data/genre_javdb.csv`）、番号识别（`avid.py`）都与 `javsp.__main__` 流程耦合，工作量 ≥1 周且此后**两处流水线并行维护**；
- 先例教训：`javdb_system/javsp_integration.py` 曾试图引入 `javsp_crawler_manager`，但该模块在两个仓里都不存在（导入失败即静默降级打印警告），说明轻量移植路线已经走过一次且没有走通；
- 收益相对 B1 无本质差别（B1 同样只抓一次）。

---

## 5. 两方案对比评估

| 维度 | A：sidecar JSON + 导入升级 | B1：tk 编排二合一 | B2：深度集成 |
|---|---|---|---|
| 消除二次抓取 | ✅ 常规路径省一次 | ✅ 常规路径省一次 | ✅ |
| 使用体验 | 仍是"先 JavSP、后 GUI"两步 | ✅ 一键到底 | ✅ |
| 改动面 | 小：JavSP 2 处、media 1 个导入函数 | 中：A 之上加编排层 + 新进度 UI | 大：移植整条整理流水线 |
| 架构耦合 | 低：JSON schema 是唯一契约，两项目保持独立 | 中：GUI 编排跨项目子进程 | 高：代码级合并 |
| 失败降级 | 优：无 JSON 自动回退现流程 | 优（继承 A）+ 子进程中断可重跑 | 差：集成缺陷影响主库功能 |
| 工作量估算 | JavSP 0.5–1 天；media 0.5–1 天 | 1–2 天（**必须先做 A**） | ≥1 周 |
| 风险 | 低 | 中（跨平台、子进程管理、日志流） | 高 |

**关键架构结论：B1 包含 A。** 二合一流程里"导入"这一步要避免重复抓取，唯一途径还是"JavSP 把数据落盘 + 导入侧识别"——即方案 A 的全部内容。没有 A 的 B1 只是按钮壳子，点完之后更新器照样二次抓。

---

## 6. 推荐路线

1. **先做 A（必做，独立成立）**：做完即收益——日常手动两步流程里第 ④ 步对新视频不再发生；
2. **A 稳定运行后，按需叠加 B1（体验升级）**：编排层薄、复用度高，随时可加；
3. **B2 放弃**。

---

## 7. 风险与注意事项

| # | 风险/约定 | 处理 |
|---|---|---|
| 1 | **评分刻度**：JavSP 10 分制 vs 现库 `score` 5 分制 | 导入时 ÷2；原始值存 `rating` 列；方案书评审时重点确认 |
| 2 | **演员重名/别名**：JavSP `normalize_actress_name` 可能统一成别名导致按名匹配失败 | 导入按 profile_url 优先匹配（本方案核心），名称匹配仅兜底 |
| 3 | **JSON schema 漂移**：两个项目独立演进 | `_schema` 版本号 + media 侧未知版本告警；`info` 字段全部 optional |
| 4 | **JavSP 上游同步冲突**：本仓已是私有分叉（javdb580 补丁、Playwright 化），改动集中在独立函数 `write_sidecar_json` 与 `parse_actress`，冲突面可控 | 写出逻辑独立成函数 |
| 5 | **隐私**：`movie.json` 含番号/片名/JavDB 链接 | 库文件在 NAS 卷不进 git；**样例 JSON 与测试产物严禁提交**（仓库隐私清理约定）；`config.example.py` 若加开关记得同步示例值 |
| 6 | **时间字段约定**：新写入沿用 `datetime('now','localtime')` 本地文本；JSON 的 `scraped_at` 用 `YYYY-MM-DD HH:MM:SS` | 与全库时间治理约定一致 |
| 7 | **B1 跨平台**：run.sh 仅 macOS | B1 实施前先确认 JavSP Windows 打包（`JavSP.spec`/`build_windows_complete.py`）现状；不确认则 B1 限 macOS |
| 8 | **media_library.py 体量**（1.27 万行） | JSON 解析/导入新逻辑放独立模块，GUI 只做调用 |

---

## 8. 验收清单（实施时逐条勾验）

**方案 A – JavSP 侧**
- [ ] 刮削一部新片，目录中出现 `movie.json`，字段齐全（重点：`url`、`duration`、`genre` 原始标签、`magnet`、`actress_links[].link` 为 `https://javdb.com/actors/…`）
- [ ] `save_sidecar_json: false` 时行为与旧版完全一致
- [ ] NFO 内容与旧版逐字节一致（NFO 不受影响）

**方案 A – media 侧**
- [ ] 选中该视频执行批量导入NFO → `javdb_info` 的 `javdb_url/duration/score/cover_url/magnet_links/series` 均有值；`score` 为 5 分制、`rating` 为原 10 分制
- [ ] `javdb_tags` 含 JavDB 原始标签；`actors.profile_url` 为 javdb.com 链接
- [ ] 对同库再跑「批量JavDB更新」：已导入视频**不出现在待更新列表**（谓词 `javdb_information_updater.py:383` 生效）
- [ ] 无 JSON 的旧目录：走原 NFO 导入，之后仍会被更新器补抓（回退路径验证）

**方案 B1（如实施）**
- [ ] 一键流程四阶段日志可见、可取消；半途中断后重跑收敛到一致状态
- [ ] 收尾阶段只对无 JSON 视频触发网络抓取（日志可证）
