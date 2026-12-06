#!/usr/bin/env python3
"""分析 EPUB 文件的完整性，定位微信读书等阅读器打不开的原因。

只读取文件，不修改任何内容。仅使用 Python 标准库。

用法:
    python3 analyze_epub.py                 # 分析当前目录下所有 *.epub
    python3 analyze_epub.py a.epub b.epub   # 分析指定文件
"""

import argparse
import glob
import os
import posixpath
import re
import struct
import sys
import zlib
import xml.etree.ElementTree as ET

SIG_LOCAL = b"PK\x03\x04"   # 本地文件头
SIG_CENTRAL = b"PK\x01\x02"  # 中央目录头
SIG_EOCD = b"PK\x05\x06"     # ZIP 结束记录
SIG_DESC = b"PK\x07\x08"     # 带签名的数据描述符
MIMETYPE = b"application/epub+zip"


def resolve_descriptor(data, dstart, method):
    """解析 flag bit 3 的数据描述符（带签名 16 字节或无签名 12 字节）。

    返回 (数据结束位置, 下一条目起始位置, crc, csz, usz, content, truncated)。
    """
    n = len(data)
    pos = dstart
    while True:
        end = data.find(SIG_LOCAL, pos)
        if end < 0:
            break
        for dlen in (16, 12):
            if end - dlen < dstart:
                continue
            if dlen == 16 and data[end - 16:end - 12] != SIG_DESC:
                continue
            crc, csz, usz = struct.unpack_from("<III", data, end - dlen)
            if csz != end - dlen - dstart:
                continue
            try:
                blob = data[dstart:dstart + csz]
                content = zlib.decompress(blob, -15) if method == 8 else blob
            except zlib.error:
                continue
            if len(content) == usz and zlib.crc32(content) & 0xFFFFFFFF == crc:
                return dstart + csz, end, crc, csz, usz, content, False
        pos = end + 1

    # 没有下一个本地头：最后一个条目，尝试流式解压并读取其后的描述符
    if method == 8:
        decoder = zlib.decompressobj(-15)
        try:
            content = decoder.decompress(data[dstart:])
        except zlib.error:
            content = b""
        used = n - dstart - len(decoder.unused_data)
        rest = decoder.unused_data
        if decoder.eof and len(rest) >= 12:
            crc, csz, usz = struct.unpack_from("<III", rest, 0)
            if csz == used and len(content) == usz and zlib.crc32(content) & 0xFFFFFFFF == crc:
                return dstart + used, n, crc, csz, usz, content, False
        return dstart + used, n, 0, 0, len(content), content, True
    return n, n, 0, 0, n - dstart, data[dstart:], True


def parse_entries(data):
    """按本地文件头顺序解析 ZIP 条目；遇到截断即停止。"""
    entries = []
    off = 0
    note = None
    while off + 30 <= len(data) and data[off:off + 4] == SIG_LOCAL:
        (version, flags, method, mtime, mdate, crc, csz, usz,
         nlen, elen) = struct.unpack_from("<HHHHHIIIHH", data, off + 4)
        name_start = off + 30
        name = data[name_start:name_start + nlen].decode("utf-8", "replace")
        dstart = name_start + nlen + elen
        entry = {
            "name": name, "method": method, "flags": flags,
            "crc": crc, "csz": csz, "usz": usz,
            "offset": off, "dstart": dstart,
            "present": max(0, len(data) - dstart),
            "truncated": False, "content": None,
            "crc_ok": False, "length_ok": False,
        }
        if flags & 0x08 and csz == 0:
            # 本地头里没有大小：从数据描述符读取
            _, next_off, crc, csz, usz, content, truncated = resolve_descriptor(
                data, dstart, method)
            entry.update(crc=crc, csz=csz, usz=usz, content=content,
                         present=csz if not truncated else max(0, len(data) - dstart),
                         truncated=truncated,
                         crc_ok=not truncated and zlib.crc32(content) & 0xFFFFFFFF == crc,
                         length_ok=not truncated and len(content) == usz)
            if truncated:
                note = "最后一个条目数据被截断（本地头使用数据描述符）"
            entries.append(entry)
            if truncated:
                break
            off = next_off
            continue
        truncated = dstart + csz > len(data)
        entry["truncated"] = truncated
        if truncated:
            note = "最后一个条目数据被截断"
            blob = data[dstart:]
            try:
                entry["content"] = zlib.decompress(blob, -15) if method == 8 else blob
            except zlib.error:
                pass
            entries.append(entry)
            break
        blob = data[dstart:dstart + csz]
        try:
            if method == 8:
                content = zlib.decompress(blob, -15)
            elif method == 0:
                content = blob
            else:
                content = None
                entry["unsupported_method"] = method
        except zlib.error as exc:
            content = None
            entry["error"] = str(exc)
        entry["content"] = content
        if content is not None:
            entry["length_ok"] = (len(content) == usz)
            entry["crc_ok"] = (zlib.crc32(content) & 0xFFFFFFFF == crc)
        entries.append(entry)
        off = dstart + csz
    return entries, note


def check_epub_structure(entries):
    """检查 EPUB 容器结构，返回 (问题列表, OPF 路径)。"""
    problems = []
    names = [e["name"] for e in entries]
    if not entries:
        return ["没有任何 ZIP 条目"], None
    first = entries[0]
    if first["name"] != "mimetype":
        problems.append("第一个条目不是 mimetype（违反 EPUB 规范）")
    elif first["method"] != 0 or first["content"] != MIMETYPE:
        problems.append("mimetype 未以 STORED 方式存储或内容不正确")
    if any("encryption" in n.lower() or "drm" in n.lower() for n in names):
        problems.append("包含加密/DRM 相关文件")

    container = next((e for e in entries if e["name"].endswith("container.xml")), None)
    if container is None:
        opfs = [e for e in entries if e["name"].lower().endswith(".opf")]
        if len(opfs) == 1:
            problems.append(f"缺少 META-INF/container.xml（以唯一 OPF 兜底: {opfs[0]['name']}）")
            return problems, opfs[0]["name"]
        problems.append("缺少 META-INF/container.xml")
        return problems, None
    if container["content"] is None:
        problems.append("container.xml 无法解压")
        return problems, None
    try:
        root = ET.fromstring(container["content"])
        ns = {"c": "urn:oasis:names:tc:opendocument:xmlns:container"}
        rf = root.find(".//c:rootfile", ns)
        opf = rf.get("full-path") if rf is not None else None
    except ET.ParseError:
        problems.append("container.xml 解析失败")
        return problems, None
    if not opf:
        problems.append("container.xml 中未找到 OPF 路径")
        return problems, None
    norm = lambda p: p.lstrip("./")
    if norm(opf) not in {norm(n) for n in names}:
        problems.append("OPF 文件缺失: " + opf)
    return problems, opf


def _localname(tag):
    return tag.rsplit("}", 1)[-1]


def _direct_child(el, local):
    return next((c for c in list(el) if _localname(c.tag) == local), None)


def _text_of(el):
    return "".join(el.itertext()).strip() if el is not None else ""


def _resolve(base, ref):
    """把 href/src 解析为相对 ZIP 根目录的规范路径；外部链接返回 None。"""
    if not ref:
        return None
    ref = ref.split("#", 1)[0].split("?", 1)[0].replace("\\", "/")
    if not ref or ref.startswith(("http:", "https:", "mailto:", "data:", " javascript:")):
        return None
    return posixpath.normpath(posixpath.join(posixpath.dirname(base), ref)).lstrip("./")


def _find_entry(entries, name):
    target = posixpath.normpath(name).lstrip("./")
    return next((e for e in entries
                 if posixpath.normpath(e["name"]).lstrip("./") == target), None)


def _fragment(ref):
    """取 href/src 中的 #锚点（不含 #）。"""
    if "#" not in ref:
        return ""
    return ref.split("#", 1)[1].split("?", 1)[0]


def _has_anchor(content, frag):
    """目标文件中是否存在 id/name 为该锚点的元素。"""
    if not frag or content is None:
        return True
    text = content.decode("utf-8", "ignore")
    pattern = rf"\b(?:id|name)\s*=\s*([\"']){re.escape(frag)}\1"
    return bool(re.search(pattern, text, re.I))


def check_toc(entries, opf_path):
    """检测章节目录（NCX / EPUB3 nav）与 spine，返回 (报告行, 问题列表)。"""
    lines, problems = [], []
    if not opf_path:
        return lines, problems
    opf_entry = _find_entry(entries, opf_path)
    if opf_entry is None or opf_entry["content"] is None:
        return lines, problems
    try:
        root = ET.fromstring(opf_entry["content"])
    except ET.ParseError:
        lines.append("  章节目录检测: OPF 解析失败，无法检测目录")
        problems.append("OPF 解析失败，无法检测目录")
        return lines, problems

    manifest = next((el for el in root.iter() if _localname(el.tag) == "manifest"), None)
    spine = next((el for el in root.iter() if _localname(el.tag) == "spine"), None)
    items = {}
    if manifest is not None:
        for it in list(manifest):
            if _localname(it.tag) == "item" and it.get("id"):
                items[it.get("id")] = (it.get("href") or "",
                                       (it.get("properties") or "").split())
    nav_ids = [i for i, (_, props) in items.items() if "nav" in props]

    known = {posixpath.normpath(e["name"]) for e in entries}
    damaged = {posixpath.normpath(e["name"]) for e in entries
               if e["truncated"] or e["content"] is None
               or (e["content"] is not None and not e["crc_ok"])}

    def status(target):
        if not target:
            return None
        if target not in known:
            return "文件不存在"
        if target in damaged:
            return "文件损坏/不完整"
        return None

    # NCX 目录
    toc = []
    for e in entries:
        if not e["name"].lower().endswith(".ncx") or e["content"] is None:
            continue
        try:
            ncx_root = ET.fromstring(e["content"])
        except ET.ParseError:
            continue
        for np in ncx_root.iter():
            if _localname(np.tag) != "navPoint":
                continue
            content = _direct_child(np, "content")
            src = content.get("src") if content is not None else None
            label_el = _direct_child(np, "navLabel")
            text_parent = label_el if label_el is not None else np
            label = _text_of(_direct_child(text_parent, "text")) or _text_of(np)
            toc.append((label, _resolve(e["name"], src), _fragment(src or ""),
                        "NCX", e["name"]))

    # EPUB3 nav 文档
    for nav_id in nav_ids:
        href = items[nav_id][0]
        target = _resolve(opf_path, href)
        nav_entry = _find_entry(entries, target) if target else None
        if nav_entry is None or nav_entry["content"] is None:
            continue
        try:
            nav_root = ET.fromstring(nav_entry["content"])
        except ET.ParseError:
            continue
        for a in nav_root.iter():
            if _localname(a.tag) == "a" and a.get("href"):
                href = a.get("href")
                toc.append((_text_of(a), _resolve(nav_entry["name"], href),
                            _fragment(href), "nav", nav_entry["name"]))

    # spine 阅读顺序
    spine_targets = []
    if spine is not None:
        for ir in list(spine):
            if _localname(ir.tag) != "itemref":
                continue
            href = items.get(ir.get("idref"), ("", []))[0]
            spine_targets.append((ir.get("idref"), _resolve(opf_path, href)))

    lines.append("章节目录检测:")
    if toc:
        ncx_n = sum(1 for t in toc if t[3] == "NCX")
        nav_n = sum(1 for t in toc if t[3] == "nav")
        kinds = " + ".join(k for k, n in (("NCX", ncx_n), ("EPUB3 nav", nav_n)) if n)
        lines.append(f"  目录类型: {kinds}，共 {len(toc)} 项")
        preview = toc[:3] + (["  ..."] if len(toc) > 6 else []) + toc[-3:] if len(toc) > 6 else toc
        for item in preview:
            if isinstance(item, str):
                lines.append("    " + item)
                continue
            label, target, frag, _, _ = item
            suffix = "#" + frag if frag else ""
            lines.append(f"    - {(label or '(无标题)')[:40]:42s} -> {target}{suffix}")
    else:
        lines.append("  目录类型: 未找到 NCX / nav 文档（无章节目录）")
        problems.append("缺少章节目录（NCX/nav）")

    by_name = {posixpath.normpath(e["name"]): e["content"] for e in entries}

    bad_toc = [(t[0], t[1], status(t[1])) for t in toc if status(t[1])]
    if bad_toc:
        lines.append(f"  [警告] {len(bad_toc)} 个目录项指向不存在/损坏的文件:")
        for label, target, why in bad_toc[:10]:
            lines.append(f"    - {(label or '(无标题)')[:40]:42s} -> {target} ({why})")
        problems.append(f"目录中 {len(bad_toc)} 个链接指向不存在/损坏的文件")

    # 跳转校验：#锚点是否存在、是否多项跳到同一位置、目录顺序、章节覆盖度
    bad_anchor = [(t[0], t[1], t[2]) for t in toc
                  if t[2] and status(t[1]) is None
                  and not _has_anchor(by_name.get(t[1]), t[2])]
    # NCX 与 nav 常互为镜像，跨文件比对会产生假阳性，按目录文件分别统计
    sources = {t[4] for t in toc}
    duplicates = []
    for source in sources:
        seen = set()
        for label, target, frag, _, src in toc:
            if src != source:
                continue
            key = (target, frag)
            if key in seen:
                duplicates.append((label, target, frag))
            seen.add(key)
    spine_rank = {t: i for i, (_, t) in enumerate(spine_targets)}
    out_of_order = 0
    for source in sources:
        ranks = [spine_rank[t[1]] for t in toc
                 if t[4] == source and t[1] in spine_rank]
        out_of_order += sum(1 for a, b in zip(ranks, ranks[1:]) if b < a)
    covered = {t[1] for t in toc}
    uncovered = [t for _, t in spine_targets
                 if t and status(t) is None and t not in covered]

    lines.append(f"  跳转校验: 失效锚点 {len(bad_anchor)}，重复跳转 {len(duplicates)}，"
                 f"顺序异常 {out_of_order}，未覆盖章节 {len(uncovered)}")
    if bad_anchor:
        lines.append("  [警告] 目录项指向不存在的锚点:")
        for label, target, frag in bad_anchor[:10]:
            lines.append(f"    - {(label or '(无标题)')[:35]:37s} -> {target}#{frag}")
        if len(bad_anchor) > 10:
            lines.append(f"    ... 另有 {len(bad_anchor) - 10} 个未显示")
        problems.append(f"{len(bad_anchor)} 个目录项锚点不存在")
    if duplicates:
        lines.append(f"  [警告] {len(duplicates)} 个目录项与其他项跳到同一位置（无独立锚点）")
        problems.append(f"{len(duplicates)} 个目录项跳转位置重复")
    if out_of_order:
        lines.append(f"  [警告] {out_of_order} 处目录顺序与 spine 阅读顺序不一致")
        problems.append("目录顺序与 spine 不一致")
    if uncovered:
        lines.append(f"  [警告] {len(uncovered)} 个章节未被目录覆盖")
        problems.append(f"{len(uncovered)} 个章节未被目录覆盖")

    if spine_targets:
        bad_spine = [(i, t, status(t)) for i, t in spine_targets if status(t)]
        lines.append(f"  OPF spine: {len(spine_targets)} 章" +
                     (f"，其中 {len(bad_spine)} 章不可用" if bad_spine else "（阅读顺序正常）"))
        for i, t, why in bad_spine[:10]:
            lines.append(f"    - {i} -> {t} ({why})")
        if len(bad_spine) > 10:
            lines.append(f"    ... 另有 {len(bad_spine) - 10} 个未显示")
        if bad_spine:
            problems.append(f"spine 中 {len(bad_spine)} 章文件缺失/损坏")
    else:
        lines.append("  OPF spine: 未发现阅读顺序定义")

    chapters = [e for e in entries
                if e["name"].lower().endswith((".html", ".xhtml", ".htm"))]
    lines.append(f"  正文文件: {len(chapters)} 个 (.html/.xhtml)")
    return lines, problems


def analyze(path):
    data = open(path, "rb").read()
    basename = os.path.basename(path)
    print("=" * 78)
    print(f"文件: {basename}")
    print(f"大小: {len(data):,} 字节")
    print("-" * 78)

    # ZIP 结构签名统计
    central = data.count(SIG_CENTRAL)
    eocd = data.count(SIG_EOCD)
    locals_found = data.count(SIG_LOCAL)
    print(f"ZIP 签名统计: 本地文件头={locals_found}  中央目录头={central}  EOCD={eocd}")
    if central == 0 or eocd == 0:
        print("  [严重] 中央目录/EOCD 缺失 —— ZIP 索引不存在，标准阅读器无法打开")

    if data[:4] != SIG_LOCAL:
        print("  [严重] 文件头不是 PK\\x03\\x04，不是 ZIP/EPUB")
        print("结论: 无效文件")
        return False

    entries, note = parse_entries(data)
    print(f"解析到本地条目: {len(entries)} 个")
    if note:
        print(f"  提示: {note}")

    truncated = [e for e in entries if e["truncated"]]
    for e in truncated:
        if e["csz"] > e["present"]:
            detail = (f"应有 {e['csz']:,} 字节，实际只有 {e['present']:,} 字节，"
                      f"缺少 {e['csz'] - e['present']:,} 字节")
        else:
            detail = f"本地头未记录大小，已取得 {e['present']:,} 字节，尾部不完整"
        print(f"  [严重] 条目 '{e['name']}' 被截断: {detail}")

    bad_crc = [e for e in entries if e["content"] is not None and not e["crc_ok"]]
    bad_len = [e for e in entries if e["content"] is not None and not e["length_ok"]]
    unreadable = [e for e in entries
                  if e["content"] is None and not e["truncated"]
                  and "unsupported_method" not in e]
    print(f"解压校验: CRC 不符 {len(bad_crc)} 个，长度不符 {len(bad_len)} 个，"
          f"解压失败 {len(unreadable)} 个")
    for e in bad_crc[:5]:
        print(f"    CRC 不符: {e['name']}")
    for e in unreadable[:5]:
        print(f"    解压失败: {e['name']} ({e.get('error', '?')})")

    methods = {e["method"] for e in entries}
    print(f"压缩方式: {sorted(methods)} (0=STORED, 8=DEFLATE)")

    struct_problems, opf = check_epub_structure(entries)
    if struct_problems:
        for p in struct_problems:
            print(f"  [问题] {p}")
    else:
        print(f"EPUB 结构: 正常 (OPF: {opf})")

    toc_lines, toc_problems = check_toc(entries, opf)
    for line in toc_lines:
        print(line)
    for p in toc_problems:
        print(f"  [警告] {p}")

    fatal = []
    if central == 0 or eocd == 0:
        fatal.append("ZIP 中央目录缺失")
    if truncated:
        fatal.append("尾部条目被截断")
    if bad_crc or bad_len or unreadable:
        fatal.append("存在损坏条目")
    fatal.extend(struct_problems)

    if fatal:
        print("结论: 不是有效的 EPUB 文件 —— " + "；".join(fatal))
        print("      微信读书/Apple Books/Calibre 等均无法打开（unzip -t 也会失败）")
    else:
        print("结论: 文件结构完整，可正常打开")
    print()
    return not fatal


def main():
    parser = argparse.ArgumentParser(description=__doc__,
                                     formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("inputs", nargs="*", help="EPUB 文件（默认当前目录 *.epub）")
    args = parser.parse_args()
    files = args.inputs or sorted(glob.glob("*.epub"))
    if not files:
        print("当前目录没有找到 EPUB 文件")
        return 1
    results = [(f, analyze(f)) for f in files]
    print("=" * 78)
    print("汇总:")
    for f, ok in results:
        print(f"  {'完整' if ok else '损坏'}  {os.path.basename(f)}")
    return 0 if all(ok for _, ok in results) else 2


if __name__ == "__main__":
    sys.exit(main())
