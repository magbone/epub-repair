# EPUB Repair / EPUB 修复工具

> 诊断并修复「打不开」的 EPUB：ZIP 中央目录丢失、文件尾部被截断、目录链接失效。
> Diagnose and repair unreadable EPUBs: missing ZIP central directory, truncated file tails, and broken TOC links.

---

## 中文

### 背景

EPUB 本质上是 ZIP 包。有些渠道下载的文件在传输结束时被截断：文件头、正文条目都还在，但位于文件末尾的 **中央目录（Central Directory）和 EOCD** 丢失了，最后一个条目也只写入了一部分。

阅读器（包括微信读书、Apple Books、Calibre）依赖中央目录枚举文件，因此会在 ZIP 解析阶段直接失败——`unzip -t` 同样会报 `End-of-central-directory signature not found`。

本仓库提供两个纯 Python 标准库脚本：**先诊断，再修复**。

支持两类被截断的 ZIP：普通ZIP，以及本地文件头用 `PK\x07\x08`（或无签名的 12 字节）**数据描述符**记录大小的 EPUB（部分 Calibre/阅读器导出的书）。若书里缺少 `META-INF/container.xml`，修复时也会按唯一的 OPF 自动补建。

### 文件

| 文件 | 作用 |
|---|---|
| `analyze_epub.py` | 只读分析，定位文件打不开的具体原因 |
| `repair_epub.py` | 重建 ZIP 中央目录，清理目录引用，必要时生成 NCX 目录 |

### 分析脚本

```bash
python3 analyze_epub.py                  # 分析当前目录所有 *.epub
python3 analyze_epub.py a.epub b.epub    # 分析指定文件
```

检测内容：

- ZIP 签名统计（本地文件头 / 中央目录 / EOCD）
- 逐条目解压、长度与 CRC32 校验，定位被截断的条目及缺失字节数
- EPUB 容器结构：`mimetype`、`container.xml`、OPF、加密/DRM 文件
- 章节目录：NCX 与 EPUB3 nav 条目数、章节标题、指向不存在/损坏文件的链接
- **目录跳转校验**：`#锚点` 是否存在于目标正文、是否有多项跳转重复、目录顺序与 spine 是否一致、章节是否被目录覆盖
- OPF spine 阅读顺序检查、正文文件统计
- 结论：能否被标准阅读器打开

### 修复脚本

```bash
python3 repair_epub.py                        # 修复当前目录所有 *.epub，输出到 repaired/
python3 repair_epub.py book.epub -o fixed     # 指定输出目录
python3 repair_epub.py book.epub --keep-partial
python3 repair_epub.py book.epub --no-toc
python3 repair_epub.py book.epub --no-patch
```

修复流程：

1. 顺序读取本地文件头，解压并校验每个条目；
2. 丢弃被截断/损坏的条目，重新打包，由 `zipfile` 生成正确的中央目录；
3. `mimetype` 按 EPUB 规范以 STORED 方式写入且排在第一位；
4. 从数据描述符（含无签名格式）读取条目大小；缺少 `META-INF/container.xml` 时按唯一 OPF 自动补建；
5. 清理 OPF / NCX / nav 中所有指向不存在文件的引用；
6. **修复目录跳转**：移除目标文件中不存在的 `#锚点`；对跳到同一位置的重复目录项，能按标题在正文中定位的就补上锚点，否则移除该误导性目录项；按 spine 顺序重排目录项；
7. 若全书没有可用目录，则按 spine 顺序与正文标题自动生成带锚点的 `toc.ncx`，并写入 OPF 的 manifest 与 `spine toc`；
8. 用 `testzip()`、mimetype、container.xml 和目录存在性做输出验证。

原文件不会被覆盖，输出文件名带 `_repaired` 后缀。

可选参数：

| 参数 | 说明 |
|---|---|
| `-o, --output-dir DIR` | 输出目录，默认 `repaired/` |
| `--keep-partial` | 保留残缺条目中还能解压出的部分（内容不完整，慎用） |
| `--no-toc` | 不修复目录跳转，也不为缺少目录的书自动生成 NCX |
| `--no-patch` | 完全不修改 OPF / NCX / nav |

### 注意事项

- 被截断的数据**无法凭空恢复**：修复后的书会缺失末尾章节或图片，想要完整内容请重新下载。
- 有些文件在截断前就已经存在缺失章节（表现为 OPF spine 引用了不存在的条目），分析脚本会列出这些章节，修复脚本会清理其引用。
- 仅依赖 Python 3 标准库，无需安装第三方依赖；支持 macOS / Linux / Windows。
- 仓库不包含任何 `.epub` 文件（见 `.gitignore`）。

---

## English

### Background

An EPUB is a ZIP archive. Some downloads are cut off before completion: the headers and most entries are still present, but the **Central Directory and EOCD** at the end of the file are gone, and the last entry is only partially written.

Readers (WeChat Reading, Apple Books, Calibre, etc.) enumerate files through the central directory, so they fail at the ZIP parsing stage — `unzip -t` reports `End-of-central-directory signature not found` as well.

This repository provides two dependency-free Python scripts: **diagnose first, repair second**. It handles both plain ZIPs and files whose local headers store sizes in a data descriptor (signed or unsigned), and recreates a missing `META-INF/container.xml` from the sole OPF when needed.

### Files

| File | Purpose |
|---|---|
| `analyze_epub.py` | Read-only analysis; pinpoint why an EPUB cannot be opened |
| `repair_epub.py` | Rebuild the ZIP central directory, fix TOC references, generate a TOC when missing |

### Analyzer

```bash
python3 analyze_epub.py                  # analyze every *.epub in the current directory
python3 analyze_epub.py a.epub b.epub    # analyze specific files
```

It reports:

- ZIP signature counts (local headers / central directory / EOCD)
- Per-entry decompression, size and CRC32 checks, including the exact number of missing bytes in a truncated entry
- EPUB container structure: `mimetype`, `container.xml`, OPF, encryption/DRM files
- Table of contents: NCX and EPUB3 nav entries, chapter titles, and links to missing/damaged files
- **Jump validation**: whether `#anchors` exist in the target document, duplicate jump targets, TOC order vs. spine, and chapters not covered by the TOC
- OPF spine reading order and chapter file counts
- A verdict on whether standard readers can open the file

### Repair script

```bash
python3 repair_epub.py                        # repair all *.epub; write to repaired/
python3 repair_epub.py book.epub -o fixed     # choose an output directory
python3 repair_epub.py book.epub --keep-partial
python3 repair_epub.py book.epub --no-toc
python3 repair_epub.py book.epub --no-patch
```

What it does:

1. Walk local file headers in order, decompress and verify each entry;
2. Drop truncated/corrupt entries and repackage so `zipfile` writes a valid central directory;
3. Store `mimetype` first and uncompressed, as required by the EPUB spec;
4. Read sizes from data descriptors (including unsigned 12-byte ones) and recreate `META-INF/container.xml` from the sole OPF when it is missing;
5. Remove every dangling reference from OPF / NCX / nav documents;
6. **Fix TOC jumps**: drop stale `#anchors`; for entries jumping to the same place, add a matching anchor in the target chapter when possible, otherwise remove the misleading duplicate entry; reorder entries to match the spine;
7. If no usable TOC exists, generate `toc.ncx` with heading anchors from the spine and register it in the OPF manifest and `spine toc`;
8. Verify the result with `testzip()`, mimetype, `container.xml`, and TOC presence checks.

Original files are never overwritten; output files get a `_repaired` suffix.

Options:

| Option | Description |
|---|---|
| `-o, --output-dir DIR` | Output directory (default: `repaired/`) |
| `--keep-partial` | Keep whatever can be decompressed from the truncated entry (incomplete; use with care) |
| `--no-toc` | Do not fix TOC jumps or generate an NCX for books without a TOC |
| `--no-patch` | Do not modify OPF / NCX / nav at all |

### Caveats

- Truncated data cannot be reconstructed: the repaired book will still lack its final chapter or image. Re-download for a complete copy.
- Some files are already incomplete before truncation (spine items pointing to files that were never downloaded); the analyzer lists them and the repair script removes their references.
- Python 3 standard library only; works on macOS, Linux and Windows.
- No `.epub` files are committed to this repository (see `.gitignore`).
