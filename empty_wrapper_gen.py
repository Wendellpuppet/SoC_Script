#!/usr/bin/env python3
# -*- coding: utf-8 -*-

import re
import sys
from pathlib import Path
from typing import List, Dict, Set, Tuple, Optional


def remove_comments(text: str) -> str:
    """删除 // 和 /* */ 注释"""
    text = re.sub(r'/\*.*?\*/', '', text, flags=re.S)
    text = re.sub(r'//.*', '', text)
    return text


def split_top_level_commas(text: str) -> List[str]:
    """按顶层逗号切分，避免 [](){} 内部逗号误切"""
    items = []
    buf = []
    depth_sq = 0
    depth_rd = 0
    depth_cu = 0

    for ch in text:
        if ch == '[':
            depth_sq += 1
        elif ch == ']':
            depth_sq -= 1
        elif ch == '(':
            depth_rd += 1
        elif ch == ')':
            depth_rd -= 1
        elif ch == '{':
            depth_cu += 1
        elif ch == '}':
            depth_cu -= 1

        if ch == ',' and depth_sq == 0 and depth_rd == 0 and depth_cu == 0:
            item = ''.join(buf).strip()
            if item:
                items.append(item)
            buf = []
        else:
            buf.append(ch)

    tail = ''.join(buf).strip()
    if tail:
        items.append(tail)

    return items


def normalize_spaces(s: str) -> str:
    return re.sub(r'\s+', ' ', s).strip()


def calc_width_from_range(width_text: str) -> Tuple[Optional[int], Optional[str]]:
    """
    根据 [msb:lsb] 计算位宽
    返回:
      (数字宽度, None)                 例如 [7:0] -> (8, None)
      (None, 表达式字符串)             例如 [WIDTH-1:0] -> (None, "(WIDTH)")
    """
    m = re.match(r'\[\s*(.*?)\s*:\s*(.*?)\s*\]$', width_text.strip())
    if not m:
        return None, None

    msb = m.group(1).strip()
    lsb = m.group(2).strip()

    # 先尝试常数位宽
    if re.fullmatch(r'-?\d+', msb) and re.fullmatch(r'-?\d+', lsb):
        msb_i = int(msb)
        lsb_i = int(lsb)
        return abs(msb_i - lsb_i) + 1, None

    # 常见参数形式：WIDTH-1:0 -> WIDTH
    m2 = re.fullmatch(r'([A-Za-z_]\w*)\s*-\s*1', msb)
    if m2 and lsb == '0':
        return None, "({})".format(m2.group(1))

    # 其他表达式，尽量保留成 (msb)-(lsb)+1
    return None, "(({})-({})+1)".format(msb, lsb)


def zero_value_from_width(width_text: Optional[str]) -> str:
    """根据位宽文本生成 0 赋值"""
    if not width_text:
        return "1'b0"

    width_num, width_expr = calc_width_from_range(width_text)
    if width_num is not None:
        return "{{{}{}}}".format(width_num, "{1'b0}")
    if width_expr is not None:
        return "{{{}{}}}".format(width_expr, "{1'b0}")

    return "1'b0"


def detect_existing_assign_targets(rtl_text: str) -> Set[str]:
    """检测已有 assign 左值"""
    text = remove_comments(rtl_text)
    pattern = re.compile(r'\bassign\s+([A-Za-z_]\w*)\s*=')
    return set(pattern.findall(text))


def detect_procedural_assignment_targets(rtl_text: str) -> Set[str]:
    """
    粗略检测 always/initial 过程赋值左值
    只做简单文本匹配，不是完整 parser
    """
    text = remove_comments(rtl_text)
    targets = set()

    # 抓 always / initial 块
    block_pattern = re.compile(
        r'\b(always(?:_comb|_ff|_latch)?|initial)\b.*?\bbegin\b(.*?)\bend\b',
        flags=re.S
    )

    for m in block_pattern.finditer(text):
        body = m.group(2)
        # 匹配 a = / a <=
        for lhs in re.findall(r'\b([A-Za-z_]\w*)\b\s*(?:<=|=)', body):
            targets.add(lhs)

    return targets


def parse_ansi_outputs(rtl_text: str) -> List[Dict[str, Optional[str]]]:
    """
    解析 ANSI 风格 module 端口中的 output
    """
    text = remove_comments(rtl_text)

    m = re.search(
        r'\bmodule\b\s+([A-Za-z_]\w*)\s*(?:#\s*\(.*?\)\s*)?\((.*?)\)\s*;',
        text,
        flags=re.S
    )
    if not m:
        return []

    port_block = m.group(2)
    items = split_top_level_commas(port_block)
    outputs = []

    current_prefix = None

    for raw in items:
        s = normalize_spaces(raw)
        if not s:
            continue

        if re.match(r'^output\b', s):
            current_prefix = s
        elif current_prefix and not re.match(r'^(input|output|inout)\b', s):
            current_prefix = current_prefix + ", " + s
            s = current_prefix
        else:
            current_prefix = None

        if not re.match(r'^output\b', s):
            continue

        decl = re.sub(r'^output\b', '', s, count=1).strip()
        decl = re.sub(r'\b(reg|wire|logic|signed|unsigned)\b', '', decl)
        decl = normalize_spaces(decl)

        width_match = re.search(r'\[[^\]]+\]', decl)
        width_text = width_match.group(0) if width_match else None

        decl_wo_width = re.sub(r'\[[^\]]+\]', '', decl).strip()
        names = [x.strip() for x in decl_wo_width.split(',')]

        for name in names:
            if not name:
                continue
            name = name.split('=')[0].strip()
            if re.fullmatch(r'[A-Za-z_]\w*', name):
                outputs.append({
                    "name": name,
                    "width_text": width_text,
                })

    return outputs


def parse_nonansi_outputs(rtl_text: str) -> List[Dict[str, Optional[str]]]:
    """
    解析老式非 ANSI 写法:
      module xx(a, b, c);
      output a;
      output [7:0] b, c;
    """
    text = remove_comments(rtl_text)

    # 先确认确实有 module 声明
    m = re.search(
        r'\bmodule\b\s+([A-Za-z_]\w*)\s*(?:#\s*\(.*?\)\s*)?\((.*?)\)\s*;',
        text,
        flags=re.S
    )
    if not m:
        return []

    # 抓 module 头后到 endmodule 前的 body
    m_body = re.search(
        r'\bmodule\b\s+[A-Za-z_]\w*\s*(?:#\s*\(.*?\)\s*)?\(.*?\)\s*;(.*?)(\bendmodule\b)',
        text,
        flags=re.S
    )
    if not m_body:
        return []

    body = m_body.group(1)
    outputs = []

    # 匹配 output 声明语句，以分号结束
    output_decl_pattern = re.compile(r'\boutput\b\s+(.*?);', flags=re.S)

    for m_decl in output_decl_pattern.finditer(body):
        decl = normalize_spaces(m_decl.group(1))

        decl = re.sub(r'\b(reg|wire|logic|signed|unsigned)\b', '', decl)
        decl = normalize_spaces(decl)

        width_match = re.search(r'\[[^\]]+\]', decl)
        width_text = width_match.group(0) if width_match else None

        decl_wo_width = re.sub(r'\[[^\]]+\]', '', decl).strip()
        names = [x.strip() for x in decl_wo_width.split(',')]

        for name in names:
            if not name:
                continue
            name = name.split('=')[0].strip()
            if re.fullmatch(r'[A-Za-z_]\w*', name):
                outputs.append({
                    "name": name,
                    "width_text": width_text,
                })

    return outputs


def parse_all_outputs(rtl_text: str) -> List[Dict[str, Optional[str]]]:
    """
    同时支持 ANSI / 非 ANSI
    优先解析 ANSI；如果没解析到，再尝试非 ANSI
    """
    ansi_outputs = parse_ansi_outputs(rtl_text)
    nonansi_outputs = parse_nonansi_outputs(rtl_text)

    merged = []
    seen = set()

    for item in ansi_outputs + nonansi_outputs:
        if item["name"] not in seen:
            seen.add(item["name"])
            merged.append(item)

    return merged


def gen_assign_lines(
    outputs: List[Dict[str, Optional[str]]],
    existing_targets: Set[str],
    procedural_targets: Set[str]
) -> List[str]:
    """
    只给未被 assign / always 驱动的 output 生成默认 0 赋值
    """
    if not outputs:
        return []

    max_len = max(len(x["name"]) for x in outputs)
    lines = []

    for item in outputs:
        name = item["name"]

        if name in existing_targets:
            continue
        if name in procedural_targets:
            continue

        zero_value = zero_value_from_width(item["width_text"])
        lines.append("assign {name:<{w}} = {value};".format(
            name=name,
            w=max_len,
            value=zero_value
        ))

    return lines


def insert_before_endmodule(rtl_text: str, assign_lines: List[str]) -> str:
    if not assign_lines:
        return rtl_text

    block = "\n// auto-generated default output assigns\n" + "\n".join(assign_lines) + "\n"

    m = re.search(r'\bendmodule\b', rtl_text)
    if not m:
        raise ValueError("未找到 endmodule。")

    idx = m.start()
    return rtl_text[:idx] + block + "\n" + rtl_text[idx:]


def process_rtl_text(rtl_text: str) -> str:
    outputs = parse_all_outputs(rtl_text)
    existing_targets = detect_existing_assign_targets(rtl_text)
    procedural_targets = detect_procedural_assignment_targets(rtl_text)
    assign_lines = gen_assign_lines(outputs, existing_targets, procedural_targets)
    return insert_before_endmodule(rtl_text, assign_lines)


def gen_output_path(rtl_path: Path) -> Path:
    """
    生成 xxx_empty_wrapper.sv
    如果已经是 *_empty_wrapper，则避免重复追加
    """
    stem = rtl_path.stem

    if stem.endswith("_empty_wrapper"):
        new_stem = stem
    else:
        new_stem = stem + "_empty_wrapper"

    return rtl_path.with_name(new_stem + rtl_path.suffix)


def main() -> None:
    if len(sys.argv) < 2:
        print("用法: python3 insert_output_zero_assign.py <rtl_file> [--inplace]")
        sys.exit(1)

    rtl_path = Path(sys.argv[1])
    inplace = "--inplace" in sys.argv[2:]

    if not rtl_path.exists():
        print("错误: 文件不存在: {}".format(rtl_path))
        sys.exit(1)

    rtl_text = rtl_path.read_text(encoding="utf-8")
    new_text = process_rtl_text(rtl_text)

    if inplace:
        rtl_path.write_text(new_text, encoding="utf-8")
        print("已直接修改文件: {}".format(rtl_path))
    else:
        new_path = gen_output_path(rtl_path)
        new_path.write_text(new_text, encoding="utf-8")
        print("已生成新文件: {}".format(new_path))


if __name__ == "__main__":
    main()