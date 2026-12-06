#!/usr/bin/env python3
"""修复被截断的 EPUB：丢弃残缺条目并重建 ZIP 中央目录。

原理：这类文件正文条目基本完好，只是文件尾部被截断，导致 ZIP 的中央目录
和 EOCD 丢失。脚本顺序读取本地文件头，把校验通过的内容重新写入一个新 ZIP，
由 zipfile 自动生成正确的中央目录。

注意：被截断的最后一个条目无法恢复，默认丢弃；可用 --keep-partial 尽量保留
其中还能解压出的部分（内容不完整，不推荐）。

目录修复：自动清理 OPF/NCX/nav 中指向不存在文件的引用；修复跳转（移除失效锚点、
为重复跳转补充锚点或移除误导性重复项、按 spine 重排）；若整本书没有目录，
则依据 OPF spine 的章节顺序和正文标题生成带锚点的 NCX 目录并注册到 OPF。

仅使用 Python 标准库，不覆盖原文件。

用法:
    python3 repair_epub.py                       # 修复当前目录所有 *.epub
    python3 repair_epub.py a.epub -o fixed       # 指定输出目录
    python3 repair_epub.py a.epub --keep-partial # 保留残缺条目的可解压部分
    python3 repair_epub.py a.epub --no-toc       # 不自动生成 NCX 目录
"""

import argparse
import glob
import html
import os
import posixpath
import re
import struct
import sys
import uuid
import warnings
import xml.etree.ElementTree as ET
from xml.sax.saxutils import escape, quoteattr
import zipfile
import zlib

SIG_LOCAL = b"PK\x03\x04"
SIG_DESC = b"PK\x07\x08"
MIMETYPE = b"application/epub+zip"


def dos_datetime(mtime, mdate):
    """把 DOS 时间/日期字段转成 zipfile 需要的 tuple，非法值做钳制。"""
    year = ((mdate >> 9) & 0x7F) + 1980
    month = (mdate >> 5) & 0x0F
    day = mdate & 0x1F
    hour = (mtime >> 11) & 0x1F
    minute = (mtime >> 5) & 0x3F
    second = (mtime & 0x1F) * 2
    year = min(max(year, 1980), 2107)
    month = min(max(month, 1), 12)
    day = min(max(day, 1), 28)
    hour = min(hour, 23)
    minute = min(minute, 59)
    second = min(second, 59)
    return (year, month, day, hour, minute, second)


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
    """顺序解析本地文件头。返回 (entries, note)，无法继续解析时停止。"""
    entries = []
    off = 0
    note = None
    while off + 30 <= len(data) and data[off:off + 4] == SIG_LOCAL:
        (version, flags, method, mtime, mdate, crc, csz, usz,
         nlen, elen) = struct.unpack_from("<HHHHHIIIHH", data, off + 4)
        name = data[off + 30:off + 30 + nlen].decode("utf-8", "replace")
        dstart = off + 30 + nlen + elen
        present = max(0, len(data) - dstart)
        entry = {
            "name": name, "flags": flags, "method": method,
            "crc": crc, "csz": csz, "usz": usz,
            "mtime": mtime, "mdate": mdate,
            "dstart": dstart, "truncated": present < csz,
            "content": None, "crc_ok": False,
        }
        if flags & 0x08 and csz == 0:
            _, next_off, crc, csz, usz, content, truncated = resolve_descriptor(
                data, dstart, method)
            entry.update(crc=crc, csz=csz, usz=usz, content=content,
                         truncated=truncated,
                         crc_ok=not truncated and zlib.crc32(content) & 0xFFFFFFFF == crc)
            if truncated:
                note = f"最后一个条目 '{name}' 数据被截断（本地头使用数据描述符）"
            entries.append(entry)
            if truncated:
                break
            off = next_off
            continue
        if entry["truncated"]:
            if csz > present:
                note = f"最后一个条目 '{name}' 缺少 {csz - present:,} 字节"
            else:
                note = f"最后一个条目 '{name}' 数据被截断"
            try:
                entry["content"] = zlib.decompress(data[dstart:], -15) if method == 8 else data[dstart:]
            except zlib.error:
                pass
            entries.append(entry)
            break
        blob = data[dstart:dstart + csz]
        try:
            if method == 8:
                entry["content"] = zlib.decompress(blob, -15)
            elif method == 0:
                entry["content"] = blob
            else:
                note = f"不支持的压缩方式 {method}（{name}）"
        except zlib.error:
            note = f"条目 '{name}' 解压失败"
        if entry["content"] is not None:
            entry["crc_ok"] = (zlib.crc32(entry["content"]) & 0xFFFFFFFF == crc)
        entries.append(entry)
        off = dstart + csz
    return entries, note


def recover_partial(data, entry):
    """尽力抢救被截断条目中还能解压出的字节。"""
    blob = data[entry["dstart"]:]
    if entry["method"] == 0:
        return blob or None
    if entry["method"] == 8:
        try:
            out = zlib.decompressobj(-15).decompress(blob)
            return out or None
        except zlib.error:
            return None
    return None


def _localname(tag):
    return tag.rsplit("}", 1)[-1]


def _norm_href(base, href):
    """把 href/src 解析成相对 ZIP 根目录的规范路径。"""
    href = href.split("#", 1)[0].split("?", 1)[0].replace("\\", "/")
    if not href or href.startswith(("http:", "https:", "ftp:", "mailto:", "data:", "//")):
        return None
    return posixpath.normpath(posixpath.join(posixpath.dirname(base), href)).lstrip("./")


def _register_namespaces(text):
    for prefix, uri in re.findall(r'xmlns:([-\w]+)="([^"]+)"', text):
        try:
            ET.register_namespace(prefix, uri)
        except ValueError:
            pass
    match = re.search(r'xmlns="([^"]+)"', text)
    if match:
        ET.register_namespace("", match.group(1))


def _serialize(root):
    return ET.tostring(root, encoding="utf-8", xml_declaration=True)


def patch_metadata(write_list):
    """清理 OPF/NCX/nav 中所有指向不存在文件的引用（不限于被丢弃的条目）。"""
    cleaned = []
    valid = {posixpath.normpath(e["name"]).lstrip("./") for e, _ in write_list}
    for idx, (e, content) in enumerate(write_list):
        name = e["name"]
        low = name.lower()
        is_ncx = low.endswith(".ncx")
        is_nav = (low.endswith((".xhtml", ".html", ".htm"))
                  and "nav" in posixpath.basename(low))
        if not (low.endswith(".opf") or is_ncx or is_nav):
            continue
        try:
            text = content.decode("utf-8-sig")
            _register_namespaces(text)
            root = ET.fromstring(text)
            parents = {child: parent for parent in root.iter() for child in parent}
            removed_ids = set()
            for el in list(root.iter()):
                href = el.get("href") or el.get("src")
                if not href:
                    continue
                target = _norm_href(name, href)
                if target is None or target in valid:
                    continue
                # NCX <content>/nav <a> 要删掉整个 navPoint / li，不能只删空壳
                victim = el
                if is_ncx and _localname(el.tag) == "content":
                    p = parents.get(el)
                    if p is not None and _localname(p.tag) == "navPoint":
                        victim = p
                elif is_nav and _localname(el.tag) == "a":
                    p = parents.get(el)
                    if p is not None and _localname(p.tag) == "li":
                        victim = p
                if victim.get("id"):
                    removed_ids.add(victim.get("id"))
                p = parents.get(victim)
                if p is not None:
                    p.remove(victim)
            if removed_ids:
                for el in list(root.iter()):
                    if el.get("idref") in removed_ids:
                        p = parents.get(el)
                        if p is not None:
                            p.remove(el)
            write_list[idx] = (e, _serialize(root))
            cleaned.append(name)
        except Exception as exc:
            print(f"  [警告] 无法清理元数据 {name}: {exc}")
    return write_list, cleaned


def _plain_text(fragment):
    return re.sub(r"\s+", " ", html.unescape(re.sub(r"<[^>]+>", " ", fragment))).strip()


def _direct(el, local):
    return next((c for c in list(el) if _localname(c.tag) == local), None)


def _text_of(el):
    return "".join(el.itertext()).strip() if el is not None else ""


def _tag_id(opening):
    match = re.search(r'\bid\s*=\s*(["\'])(.*?)\1', opening, re.I)
    return match.group(2) if match else ""


def _has_anchor(content, frag):
    if not frag or content is None:
        return True
    text = content.decode("utf-8", "ignore")
    return bool(re.search(rf'\b(?:id|name)\s*=\s*(["\']){re.escape(frag)}\1', text, re.I))


def _chapter_info(content, fallback, book_title=""):
    """返回 (标题, 现有锚点, 可插入 id 的位置)；位置为开标签 '>' 的字节偏移。"""
    text = content.decode("utf-8", "ignore")
    for tag in ("h1", "h2", "h3", "title"):
        match = re.search(rf"<{tag}[^>]*>(.*?)</{tag}>", text, re.S | re.I)
        if not match:
            continue
        title = _plain_text(match.group(1))
        # Calibre 拆分出的章节常把整本丛书名塞进 <title>，这种不算章节标题
        if title and len(title) <= 40 and title != book_title:
            opening = match.group(0).split(">", 1)[0]
            return title, _tag_id(opening), match.start() + len(opening)
    # 退而求其次：取正文第一段较短的文字（如“版权信息”“楔子”）
    match = re.search(r"<p[^>]*>(.*?)</p>", text, re.S | re.I)
    if match:
        first = _plain_text(match.group(1))
        if first and len(first) <= 24:
            opening = match.group(0).split(">", 1)[0]
            return first, _tag_id(opening), match.start() + len(opening)
    return fallback, "", None


def _assign_anchor(write_list, by_index, target, label, used):
    """在目标章节里按目录标题找一个标题元素，必要时给它加 id 并返回锚点。"""
    idx = by_index.get(target)
    if idx is None or not label or len(label) < 2:
        return ""
    entry, content = write_list[idx]
    if not entry["name"].lower().endswith((".html", ".xhtml", ".htm")):
        return ""
    try:
        text = content.decode("utf-8")
    except UnicodeDecodeError:
        return ""
    for match in re.finditer(r"<(h[1-6]|p|div)([^>]*)>(.*?)</\1>", text, re.S | re.I):
        candidate = _plain_text(match.group(3))
        if not candidate or len(candidate) < 2:
            continue
        if not (candidate == label or candidate in label or label in candidate):
            continue
        opening = match.group(0).split(">", 1)[0]
        frag = _tag_id(opening)
        if frag:
            if frag in used:  # 该标题已被别的目录项占用，继续找下一个
                continue
        else:
            frag = f"epubrepair-{len(used) + 1}"
            pos = match.start() + len(opening)
            content = content[:pos] + f' id="{frag}"'.encode("utf-8") + content[pos:]
            write_list[idx] = (entry, content)
        used.add(frag)
        return frag
    return ""


def _fallback_title(target, index):
    stem = posixpath.splitext(posixpath.basename(target))[0]
    number = re.search(r"(\d+)$", stem)
    return f"第 {int(number.group(1))} 节" if number else (stem or f"第 {index} 节")


def fix_toc_links(write_list):
    """修复已有目录的跳转：失效锚点、重复跳转、目录顺序与 spine 不一致。"""
    by_index = {posixpath.normpath(e["name"]).lstrip("./"): i
                for i, (e, _) in enumerate(write_list)}
    valid = set(by_index)
    rank = {}
    opf_idx = next((i for i, (e, _) in enumerate(write_list)
                    if e["name"].lower().endswith(".opf")), None)
    if opf_idx is not None:
        try:
            text = write_list[opf_idx][1].decode("utf-8-sig")
            _register_namespaces(text)
            root = ET.fromstring(text)
            manifest = next((el for el in root.iter() if _localname(el.tag) == "manifest"), None)
            spine = next((el for el in root.iter() if _localname(el.tag) == "spine"), None)
            if manifest is not None and spine is not None:
                items = {it.get("id"): it.get("href") or ""
                         for it in list(manifest)
                         if _localname(it.tag) == "item" and it.get("id")}
                opf_name = write_list[opf_idx][0]["name"]
                for i, ir in enumerate(list(spine)):
                    if _localname(ir.tag) != "itemref":
                        continue
                    target = _norm_href(opf_name, items.get(ir.get("idref"), ""))
                    if target and target not in rank:
                        rank[target] = i
        except Exception as exc:
            print(f"  [警告] 无法读取 spine 用于目录排序: {exc}")

    stats = {"broken": 0, "added": 0, "dropped": 0, "reordered": 0}
    for idx, (e, content) in enumerate(write_list):
        low = e["name"].lower()
        is_ncx = low.endswith(".ncx")
        is_nav = (low.endswith((".xhtml", ".html", ".htm"))
                  and "nav" in posixpath.basename(low))
        if not (is_ncx or is_nav) or not content:
            continue
        try:
            _register_namespaces(content.decode("utf-8-sig"))
            root = ET.fromstring(content)
        except Exception:
            continue
        changed = False
        parents = {child: parent for parent in root.iter() for child in parent}
        used = {}
        links = []
        for el in root.iter():
            if is_ncx and _localname(el.tag) == "content" and el.get("src"):
                links.append((el, "src"))
            elif is_nav and _localname(el.tag) == "a" and el.get("href"):
                links.append((el, "href"))
        for el, attr in links:
            ref = el.get(attr)
            base = ref.split("#", 1)[0].split("?", 1)[0]
            frag = ref.split("#", 1)[1].split("?", 1)[0] if "#" in ref else ""
            target = _norm_href(e["name"], base)
            if target not in valid:
                continue
            if is_ncx:
                parent = parents.get(el)
                label_el = _direct(parent, "navLabel") if parent is not None else None
                text_parent = label_el if label_el is not None else parent
                label = _text_of(_direct(text_parent, "text")) if text_parent is not None else ""
            else:
                label = "".join(el.itertext()).strip()
            label = _plain_text(label)
            if frag and not _has_anchor(write_list[by_index[target]][1], frag):
                el.set(attr, base)
                frag = ""
                stats["broken"] += 1
                changed = True
            seen = used.setdefault(target, set())
            if frag in seen:
                new_frag = _assign_anchor(write_list, by_index, target, label, seen)
                if new_frag:
                    el.set(attr, base + "#" + new_frag)
                    frag = new_frag
                    stats["added"] += 1
                    changed = True
                else:
                    # 找不到可定位的标题：移除这个会跳到同一位置的重复目录项
                    victim = el
                    ancestor = parents.get(victim)
                    while ancestor is not None:
                        if _localname(victim.tag) in ("navPoint", "li"):
                            break
                        victim = ancestor
                        ancestor = parents.get(victim)
                    p = parents.get(victim)
                    if p is not None:
                        p.remove(victim)
                        stats["dropped"] += 1
                        changed = True
                        continue
            seen.add(frag)

        if rank:
            if is_ncx:
                navmap = next((el for el in root.iter() if _localname(el.tag) == "navMap"), None)
                if navmap is not None:
                    points = [c for c in list(navmap) if _localname(c.tag) == "navPoint"]

                    def point_key(np):
                        content_el = _direct(np, "content")
                        ref = (content_el.get("src") if content_el is not None else "") or ""
                        target = _norm_href(e["name"], ref.split("#", 1)[0].split("?", 1)[0])
                        return rank.get(target, len(rank) + 10 ** 6)

                    ordered = sorted(points, key=point_key)
                    if [id(x) for x in ordered] != [id(x) for x in points]:
                        for np in points:
                            navmap.remove(np)
                        for np in ordered:
                            navmap.append(np)
                        stats["reordered"] += len(points)
                        changed = True
            else:
                for ol in list(root.iter()):
                    if _localname(ol.tag) != "ol":
                        continue
                    items = [c for c in list(ol) if _localname(c.tag) == "li"]

                    def item_key(li):
                        a = next((x for x in li.iter()
                                  if _localname(x.tag) == "a" and x.get("href")), None)
                        target = (_norm_href(e["name"], a.get("href").split("#", 1)[0].split("?", 1)[0])
                                  if a is not None else None)
                        return rank.get(target, len(rank) + 10 ** 6)

                    ordered = sorted(items, key=item_key)
                    if [id(x) for x in ordered] != [id(x) for x in items]:
                        for li in items:
                            ol.remove(li)
                        for li in ordered:
                            ol.append(li)
                        stats["reordered"] += len(items)
                        changed = True
        if changed:
            write_list[idx] = (e, _serialize(root))

    parts = []
    if stats["broken"]:
        parts.append(f"移除失效锚点 {stats['broken']}")
    if stats["added"]:
        parts.append(f"补充定位锚点 {stats['added']}")
    if stats["dropped"]:
        parts.append(f"移除重复目录项 {stats['dropped']}")
    if stats["reordered"]:
        parts.append(f"按阅读顺序重排 {stats['reordered']} 项")
    return write_list, ("；".join(parts) if parts else None)


def ensure_toc(write_list):
    """若没有可用目录，依据 OPF spine 自动生成 NCX 并注册到 OPF。"""
    # 已有非空目录则跳过
    for e, content in write_list:
        low = e["name"].lower()
        if low.endswith(".ncx") and content:
            try:
                root = ET.fromstring(content)
                if any(_localname(el.tag) == "navPoint" for el in root.iter()):
                    return write_list, None
            except ET.ParseError:
                pass
        if low.endswith((".xhtml", ".html")) and "nav" in posixpath.basename(low) and content:
            try:
                root = ET.fromstring(content)
                if any(_localname(el.tag) == "a" and el.get("href") for el in root.iter()):
                    return write_list, None
            except ET.ParseError:
                pass

    opf_idx = next((i for i, (e, _) in enumerate(write_list)
                    if e["name"].lower().endswith(".opf")), None)
    if opf_idx is None:
        return write_list, None
    opf_e, opf_content = write_list[opf_idx]
    try:
        text = opf_content.decode("utf-8-sig")
        _register_namespaces(text)
        root = ET.fromstring(text)
    except Exception as exc:
        print(f"  [警告] 无法读取 OPF 以生成目录: {exc}")
        return write_list, None

    manifest = next((el for el in root.iter() if _localname(el.tag) == "manifest"), None)
    spine = next((el for el in root.iter() if _localname(el.tag) == "spine"), None)
    if manifest is None or spine is None:
        return write_list, None
    items = {it.get("id"): it.get("href") or ""
             for it in list(manifest) if _localname(it.tag) == "item" and it.get("id")}
    valid = {posixpath.normpath(e["name"]).lstrip("./") for e, _ in write_list}
    by_index = {posixpath.normpath(e["name"]).lstrip("./"): i
                for i, (e, _) in enumerate(write_list)}
    by_name = {posixpath.normpath(e["name"]).lstrip("./"): c for e, c in write_list}
    title_match = re.search(r"<dc:title[^>]*>(.*?)</dc:title>", text, re.S | re.I)
    uid_match = re.search(r"<dc:identifier[^>]*>(.*?)</dc:identifier>", text, re.S | re.I)
    book_title = _plain_text(title_match.group(1)) if title_match else os.path.basename(opf_e["name"])
    book_uid = _plain_text(uid_match.group(1)) if uid_match else str(uuid.uuid4())

    chapters = []
    for ir in list(spine):
        if _localname(ir.tag) != "itemref":
            continue
        href = items.get(ir.get("idref"), "")
        target = _norm_href(opf_e["name"], href)
        if target is None or target not in valid:
            continue
        fallback = _fallback_title(target, len(chapters) + 1)
        title, frag, insert_pos = _chapter_info(by_name[target], fallback, book_title)
        if insert_pos is not None and not frag:
            frag = f"epubrepair-{len(chapters) + 1}"
            raw = by_name[target]
            try:
                raw.decode("utf-8")
            except UnicodeDecodeError:
                frag = ""
            else:
                patched = raw[:insert_pos] + f' id="{frag}"'.encode("utf-8") + raw[insert_pos:]
                by_name[target] = patched
                write_list[by_index[target]] = (write_list[by_index[target]][0], patched)
        chapters.append((href, title, frag))
    if not chapters:
        return write_list, None

    lines = [
        '<?xml version="1.0" encoding="utf-8"?>',
        '<!DOCTYPE ncx PUBLIC "-//NISO//DTD ncx 2005-1//EN" '
        '"http://www.daisy.org/z3986/2005/ncx-2005-1.dtd">',
        '<ncx xmlns="http://www.daisy.org/z3986/2005/ncx/" version="2005-1">',
        "  <head>",
        f'    <meta name="dtb:uid" content={quoteattr(book_uid)}/>',
        '    <meta name="dtb:depth" content="1"/>',
        '    <meta name="dtb:totalPageCount" content="0"/>',
        '    <meta name="dtb:maxPageNumber" content="0"/>',
        "  </head>",
        f"  <docTitle><text>{escape(book_title)}</text></docTitle>",
        "  <navMap>",
    ]
    for i, (href, label, frag) in enumerate(chapters, 1):
        src = href + ("#" + frag if frag else "")
        lines.extend([
            f'    <navPoint id="navPoint-{i}" playOrder="{i}">',
            f"      <navLabel><text>{escape(label)}</text></navLabel>",
            f"      <content src={quoteattr(src)}/>",
            "    </navPoint>",
        ])
    lines.extend(["  </navMap>", "</ncx>", ""])
    ncx_bytes = "\n".join(lines).encode("utf-8")

    opf_dir = posixpath.dirname(opf_e["name"])
    ncx_rel = "toc.ncx"
    while _norm_href(opf_e["name"], ncx_rel) in valid:
        ncx_rel = ncx_rel.replace(".ncx", "_new.ncx")
    ncx_name = posixpath.join(opf_dir, ncx_rel) if opf_dir else ncx_rel

    used_ids = {it.get("id") for it in list(manifest) if _localname(it.tag) == "item"}
    ncx_id = "ncx"
    while ncx_id in used_ids:
        ncx_id += "_new"
    # 用带命名空间的 tag，避免序列化时被写成 xmlns="" 的裸元素
    ns = manifest.tag[1:].split("}")[0] if manifest.tag.startswith("{") else ""
    tag = f"{{{ns}}}item" if ns else "item"
    ET.SubElement(manifest, tag, {"id": ncx_id, "href": ncx_rel,
                                  "media-type": "application/x-dtbncx+xml"})
    spine.set("toc", ncx_id)
    write_list[opf_idx] = (opf_e, _serialize(root))
    write_list.append(({
        "name": ncx_name, "method": 8, "flags": 0, "mtime": 0, "mdate": 0,
        "crc": 0, "csz": 0, "usz": 0, "truncated": False,
    }, ncx_bytes))
    return write_list, f"根据 spine 生成目录 {ncx_name}（{len(chapters)} 项）"


def ensure_container(write_list):
    """缺少 META-INF/container.xml 时，根据唯一 OPF 自动补建。"""
    if any(e["name"].lower().endswith("container.xml") for e, _ in write_list):
        return write_list, None
    opf = next((e["name"] for e, _ in write_list
                if e["name"].lower().endswith(".opf")), None)
    if not opf:
        return write_list, None
    xml = "\n".join([
        '<?xml version="1.0" encoding="UTF-8"?>',
        '<container version="1.0" '
        'xmlns="urn:oasis:names:tc:opendocument:xmlns:container">',
        "  <rootfiles>",
        f"    <rootfile full-path={quoteattr(opf)} "
        'media-type="application/oebps-package+xml"/>',
        "  </rootfiles>",
        "</container>",
        "",
    ])
    write_list.append(({
        "name": "META-INF/container.xml", "method": 8, "flags": 0,
        "mtime": 0, "mdate": 0, "crc": 0, "csz": 0, "usz": 0,
        "truncated": False,
    }, xml.encode("utf-8")))
    return write_list, f"补建 META-INF/container.xml（指向 {opf}）"


def repair(path, output_dir, keep_partial=False, patch=True, build_toc=True):
    data = open(path, "rb").read()
    entries, note = parse_entries(data)
    if not entries:
        print(f"[跳过] {os.path.basename(path)}: 没有可解析的 ZIP 条目")
        return False

    if data[:4] != SIG_LOCAL or entries[0]["name"] != "mimetype":
        print(f"[跳过] {os.path.basename(path)}: 不是标准 EPUB（mimetype 缺失）")
        return False

    write_list = []
    dropped = []
    for e in entries:
        if e["truncated"]:
            if keep_partial:
                partial = recover_partial(data, e)
                if partial is not None:
                    write_list.append((e, partial))
                    print(f"  [警告] 保留残缺条目 '{e['name']}' 的部分内容 "
                          f"({len(partial):,}/{e['usz']:,} 字节)")
                else:
                    dropped.append((e["name"], "完全无法解压"))
            else:
                dropped.append((e["name"], "尾部被截断"))
            continue
        if e["content"] is None or not e["crc_ok"]:
            dropped.append((e["name"], "CRC 不符或无法解压"))
            continue
        write_list.append((e, e["content"]))

    if not write_list:
        print(f"[跳过] {os.path.basename(path)}: 没有任何完好的条目可写入")
        return False

    os.makedirs(output_dir, exist_ok=True)
    stem = os.path.splitext(os.path.basename(path))[0]
    out_path = os.path.join(output_dir, stem + "_repaired.epub")
    idx = 1
    while os.path.exists(out_path):
        out_path = os.path.join(output_dir, f"{stem}_repaired_{idx}.epub")
        idx += 1

    # mimetype 必须排在第一且以 STORED 方式写入
    write_list.sort(key=lambda item: 0 if item[0]["name"] == "mimetype" else 1)
    cleaned = []
    jump_fixes = None
    generated = None
    container_fix = None
    if patch:
        write_list, cleaned = patch_metadata(write_list)
        write_list, jump_fixes = fix_toc_links(write_list)
        if build_toc:
            write_list, generated = ensure_toc(write_list)
        write_list, container_fix = ensure_container(write_list)

    with warnings.catch_warnings():
        warnings.simplefilter("ignore", UserWarning)
        with zipfile.ZipFile(out_path, "w") as zf:
            for e, content in write_list:
                zi = zipfile.ZipInfo(e["name"], date_time=dos_datetime(e["mtime"], e["mdate"]))
                if e["name"] == "mimetype":
                    zi.compress_type = zipfile.ZIP_STORED
                else:
                    zi.compress_type = (zipfile.ZIP_DEFLATED if e["method"] == 8
                                        else zipfile.ZIP_STORED)
                if e["name"].endswith("/"):
                    zi.external_attr = (0o40775 << 16) | 0x10
                else:
                    zi.external_attr = 0o100644 << 16
                zf.writestr(zi, content)

    # 验证输出
    with zipfile.ZipFile(out_path) as zf:
        bad = zf.testzip()
        names = zf.namelist()
        first_ok = bool(names) and names[0] == "mimetype"
        mime_ok = first_ok and zf.read("mimetype") == MIMETYPE
        has_container = any(n.endswith("container.xml") for n in names)
        has_toc = ("toc.ncx" in names or any(n.lower().endswith(".ncx") for n in names)
                   or any("nav" in posixpath.basename(n).lower() for n in names))
    ok = bad is None and first_ok and mime_ok and has_container

    print(f"[{'成功' if ok else '失败'}] {os.path.basename(path)}")
    for name in cleaned:
        print(f"  已清理悬空引用: {name}")
    if jump_fixes:
        print(f"  目录跳转修复: {jump_fixes}")
    if generated:
        print(f"  目录修复: {generated}")
    if container_fix:
        print(f"  容器修复: {container_fix}")
    if note:
        print(f"  原文件问题: {note}")
    print(f"  写入 {len(write_list)} 个完好条目，丢弃 {len(dropped)} 个:")
    for name, reason in dropped:
        print(f"    - {name} ({reason})")
    print(f"  输出: {out_path} ({os.path.getsize(out_path):,} 字节)")
    print(f"  验证: testzip={'通过' if bad is None else '失败 ' + str(bad)}  "
          f"mimetype={'正常' if mime_ok else '异常'}  "
          f"container.xml={'存在' if has_container else '缺失'}  "
          f"目录={'存在' if has_toc else '缺失'}")
    return ok


def main():
    parser = argparse.ArgumentParser(description=__doc__,
                                     formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("inputs", nargs="*", help="EPUB 文件（默认当前目录 *.epub）")
    parser.add_argument("-o", "--output-dir", default="repaired", help="输出目录（默认 repaired/）")
    parser.add_argument("--keep-partial", action="store_true",
                        help="保留残缺条目的可解压部分（内容不完整，慎用）")
    parser.add_argument("--no-patch", action="store_true",
                        help="不修改 OPF/NCX/nav（包括清理悬空引用和生成目录）")
    parser.add_argument("--no-toc", action="store_true",
                        help="不修复目录跳转，也不为缺少目录的书自动生成 NCX")
    args = parser.parse_args()
    files = args.inputs or sorted(glob.glob("*.epub"))
    if not files:
        print("没有找到 EPUB 文件")
        return 1
    results = [repair(f, args.output_dir, args.keep_partial,
                      not args.no_patch, not args.no_toc)
               for f in files]
    print("-" * 78)
    print(f"完成: {sum(results)}/{len(results)} 个文件修复成功")
    print("提示: 修复后的书会缺失原文件最后一个章节/图片；完整内容需重新下载。")
    return 0 if all(results) else 2


if __name__ == "__main__":
    sys.exit(main())
