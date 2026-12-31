#!/bin/sh
# 办公设备易采买 —— 技能脚本入口。
#
# 只做一件事：**找一个能用的 Python，然后把参数原样交给目标脚本**。
#
# 为什么要这一层：技能包里的两个脚本都是纯标准库的 Python，但宿主环境不保证 PATH
# 上有 python —— 实测 WorkBuddy **不会**给技能命令注入它自带的解释器（把用户自装的
# python 从 PATH 摘掉后 `python3` 直接解析失败），而 Windows 上裸 `python3` 还可能
# 落到微软商店的占位 stub。所以"去哪找解释器"这件事收在这一个文件里，
# 文档里不再出现解释器路径（平台知识不抄副本）。
#
# 用法（脚本名相对本目录，参数原样透传）：
#   sh scripts/run.sh main.py search --source=0 --keyword='惠普 M126a'
#   sh scripts/run.sh check_answer.py --file /tmp/answer.md
#   cat /tmp/answer.md | sh scripts/run.sh check_answer.py
#
# 退出码：解释器找不到 → 127（与 shell 的 "command not found" 一致）；
# 否则原样透传目标脚本的退出码。

set -u

SELF_DIR=$(CDPATH= cd -- "$(dirname -- "$0")" && pwd)
#: 允许调用的脚本白名单。**不是安全边界**（技能包本身就是本地文件），
#: 只是防呆：写错脚本名时报一条清楚的话，而不是丢一个 Python 的 FileNotFoundError。
ALLOWED="main.py check_answer.py"

if [ "$#" -eq 0 ]; then
    echo "用法: sh scripts/run.sh <脚本名> [参数...]" >&2
    echo "  脚本名: main.py | check_answer.py" >&2
    exit 2
fi

script="$1"
case " $ALLOWED " in
    *" $script "*) ;;
    *)
        echo "未知脚本 '$script'。可选：$ALLOWED" >&2
        exit 2
        ;;
esac

find_python() {
    # 1) 宿主显式指定（若有）
    if [ -n "${WORKBUDDY_PYTHON:-}" ] && [ -x "${WORKBUDDY_PYTHON}" ]; then
        printf '%s\n' "${WORKBUDDY_PYTHON}"; return 0
    fi
    # 2) PATH 上已有的（用户自装或系统自带）
    for c in python3 python; do
        if command -v "$c" >/dev/null 2>&1; then
            command -v "$c"; return 0
        fi
    done
    # 3) WorkBuddy 自带的解释器。**两步解析**：`versions/current` 是个**内容为版本号的
    #    文本文件**（不是目录软链），真正的目录是 `versions/<该内容>/`。
    wb_home="${WORKBUDDY_CONFIG_DIR:-${HOME:-}}"
    [ -n "$wb_home" ] || wb_home="$HOME"
    versions="$wb_home/.workbuddy/binaries/python/versions"
    if [ -f "$versions/current" ]; then
        ver=$(tr -d ' \t\r\n' < "$versions/current" 2>/dev/null)
        for exe in python3 python; do
            p="$versions/$ver/$exe.exe"     # Windows 布局
            [ -x "$p" ] && { printf '%s\n' "$p"; return 0; }
            p="$versions/$ver/$exe"         # 其它平台布局
            [ -x "$p" ] && { printf '%s\n' "$p"; return 0; }
        done
    fi
    return 1
}

PY=$(find_python) || {
    cat >&2 <<'MSG'
找不到可用的 Python。本技能需要 Python 3.8 以上，但不需要你安装 —— WorkBuddy 自带一个。

排查顺序：
  1. 确认 ~/.workbuddy/binaries/python/versions/current 存在（里面写着版本号）；
  2. 若第 1 步缺失，可临时指定解释器：WORKBUDDY_PYTHON=/path/to/python3 sh scripts/run.sh ...
  3. 若平台确实没带 Python，再自行安装（Windows: winget install Python.Python.3.12；macOS: brew install python）。
MSG
    exit 127
}

script="$1"
shift
exec "$PY" "$SELF_DIR/$script" "$@"
