#!/bin/sh
# Run explicitly with sh inside Termux; no Android system shebang is required.
set -eu
server=http://124.221.221.10:8765
case ${1:-} in
    http://*|https://*) server=${1%/}; shift ;;
esac
full_upgrade=0
if [ "${1:-}" = "--full-upgrade" ]; then
    full_upgrade=1
    shift
fi
if [ "$#" -ne 0 ]; then
    echo "Usage: sh install-termux.sh [SERVER] [--full-upgrade]" >&2
    exit 2
fi
if [ -z "${PREFIX:-}" ] || ! command -v pkg >/dev/null 2>&1; then
    echo "Run this installer inside Termux." >&2
    exit 1
fi
yellow=''
green=''
reset=''
if [ -t 1 ] && [ -z "${NO_COLOR+x}" ] && [ "${TERM:-}" != dumb ]; then
    yellow=$(printf '\033[33m')
    green=$(printf '\033[32m')
    reset=$(printf '\033[0m')
fi
find_python() {
    for candidate in "${PYTHON:-python3}" python; do
        if command -v "$candidate" >/dev/null 2>&1 &&
            "$candidate" -c 'import sys; raise SystemExit(sys.version_info < (3, 10))' >/dev/null 2>&1; then
            python_bin=$candidate
            return 0
        fi
    done
    return 1
}

check_curl() {
    if ! curl --version >/dev/null; then
        echo 'curl is not usable. Run apt update && apt full-upgrade, then retry curl --version.' >&2
        return 1
    fi
}

packages=''
if ! find_python; then
    packages='python'
fi
if ! command -v curl >/dev/null 2>&1; then
    packages="${packages}${packages:+ }curl"
elif [ "$full_upgrade" -eq 0 ]; then
    check_curl
fi
if [ -n "$packages" ] || [ "$full_upgrade" -eq 1 ]; then
    if [ "$full_upgrade" -eq 1 ]; then
        printf '%s已请求 --full-upgrade，将完整升级 Termux 软件包，速度可能较慢。%s\n' "$yellow" "$reset"
    else
        printf '%s缺少 MiniAgent 运行环境；将更新 Termux 软件包索引并完整升级已有软件包，速度可能较慢。%s\n' "$yellow" "$reset"
    fi
    # Avoid partial upgrades and pkg mirror checks that need a working curl.
    export DEBIAN_FRONTEND=noninteractive
    # Resume interrupted configuration and keep existing conffiles without prompts.
    dpkg --force-confold --configure --pending </dev/null
    apt update -y </dev/null
    apt full-upgrade -y -o Dpkg::Options::=--force-confold </dev/null
    if [ -n "$packages" ]; then
        # Intentional word splitting: this list only contains fixed package names above.
        apt install -y -o Dpkg::Options::=--force-confold $packages </dev/null
    fi
    if ! find_python; then
        echo 'MiniAgent requires Python 3.10 or newer.' >&2
        exit 1
    fi
    check_curl
else
    printf '%s已具备 Python 3.10+ 和 curl，跳过 apt 更新与系统升级。%s\n' "$green" "$reset"
fi
printf '%s正在检查并安装 MiniAgent 更新；用户配置和项目会话会保留。%s\n' "$yellow" "$reset"
temporary=$(mktemp)
trap 'rm -f "$temporary"' 0
trap 'exit 1' HUP INT TERM
curl -fsSL --connect-timeout 10 --max-time 15 "$server/install.sh" -o "$temporary"
PYTHON="$python_bin" sh "$temporary" "$server" --add-to-path
printf '%s安装完毕！重启终端后，输入 miniagent 即可使用。%s\n' "$green" "$reset"
echo 'Clipboard (optional): install the termux-api package and the Termux:API Android app from the same source as Termux.'
