#!/bin/bash
# ============================================================================
# rt_eth_eee_off__关闭EEE.sh — 关掉有线口的 EEE（Energy Efficient Ethernet）
# ============================================================================
# 为什么要做：Pi4 的 bcmgenet 在 EEE enabled 状态下会自发性 Link Down / Up。
# 测量期间掉链的后果是双份的：
#   ① down/up 会往被测核插一批中断，污染正在采集的尾部；
#   ② 断链时间点之后的 SSH 取数失败，整轮数据作废（2026-12-08 就有 14 格报废）。
#
# 2026-12-08 实测：`ethtool --set-eee eth0 eee off` 之后 3 分钟 operstate 全程 up、
# `dmesg | grep -c "Link is Down"` 停止增长。但这个设置**不持久**：重启回到 enabled。
# 所以 install 模式装一个 oneshot systemd unit，开机自动执行。
#
# 用法：
#   bash rt_eth_eee_off__关闭EEE.sh show       # 打印当前 EEE 状态
#   bash rt_eth_eee_off__关闭EEE.sh apply      # 关掉（测量脚本每轮都会调，幂等）
#   bash rt_eth_eee_off__关闭EEE.sh install    # 装开机自启（需 root，只需执行一次）
#   bash rt_eth_eee_off__关闭EEE.sh uninstall  # 卸载开机自启
#
# 环境：IFACE=eth0   UNIT=kfusion-eee-off.service
# ============================================================================
set -uo pipefail

IFACE="${IFACE:-eth0}"
UNIT="${UNIT:-kfusion-eee-off.service}"
ACTION="${1:-show}"
UNIT_PATH="/etc/systemd/system/$UNIT"
ETHTOOL="$(command -v ethtool 2>/dev/null || true)"
[ -n "$ETHTOOL" ] || ETHTOOL="/usr/sbin/ethtool"

warn() { echo "⚠️ $*" >&2; }

has_eee() {
    [ -x "$ETHTOOL" ] || return 1
    "$ETHTOOL" --show-eee "$IFACE" >/dev/null 2>&1
}

case "$ACTION" in
show)
    if has_eee; then
        "$ETHTOOL" --show-eee "$IFACE" 2>&1 | sed -n '1,4p'
    else
        echo "（$IFACE 不支持 EEE 查询或缺 ethtool）"
    fi
    ;;

apply)
    # 失败不返回非零：EEE 只是"降低掉链概率"，不该让测量跑不起来
    if ! has_eee; then
        warn "$IFACE 不支持 EEE（或缺 ethtool），跳过"
        exit 0
    fi
    state="$("$ETHTOOL" --show-eee "$IFACE" 2>/dev/null | sed -n 's/^EEE status: *//p')"
    case "$state" in
    disabled*)
        echo "   ✅ EEE 已是 disabled（$IFACE）"
        ;;
    *)
        if "$ETHTOOL" --set-eee "$IFACE" eee off >/dev/null 2>&1; then
            echo "   ✅ EEE 关闭成功（$IFACE，原状态：${state:-未知}）"
        else
            warn "EEE 关闭失败（$IFACE，当前 ${state:-未知}）"
        fi
        ;;
    esac
    ;;

install)
    if [ "$(id -u)" -ne 0 ]; then
        warn "install 需要 root"
        exit 1
    fi
    if ! has_eee; then
        warn "$IFACE 不支持 EEE（或缺 ethtool），不安装"
        exit 0
    fi
    # 2026-12-12 修正：原来 After=network-pre.target 太早——那时 bcmgenet 还没枚举出
    # eth0，ethtool 报 "netlink error: No such device"，unit 变成 failed，重启后 EEE
    # 依旧是 enabled。改成等网络就绪 + 带重试的短循环（驱动 probe 有延迟）。
    cat >"$UNIT_PATH" <<EOF
[Unit]
Description=K-Fusion: disable EEE on $IFACE (bcmgenet link flap)
After=network.target
Wants=network.target

[Service]
Type=oneshot
RemainAfterExit=yes
# 最多等 30 s 让 $IFACE 出现（bcmgenet probe 有延迟），失败才真返回非零
ExecStart=/bin/sh -c 'for i in \$(seq 1 30); do if \$0 --set-eee $IFACE eee off 2>/dev/null; then exit 0; fi; sleep 1; done; echo "EEE off failed after 30s" >&2; exit 1' $ETHTOOL

[Install]
WantedBy=multi-user.target
EOF
    systemctl daemon-reload
    systemctl enable --now "$UNIT" >/dev/null 2>&1 || {
        warn "enable $UNIT 失败"; exit 1; }
    echo "   ✅ 已安装 $UNIT_PATH（开机自动关 EEE，现在也已生效）"
    ;;

uninstall)
    if [ "$(id -u)" -ne 0 ]; then
        warn "uninstall 需要 root"
        exit 1
    fi
    systemctl disable --now "$UNIT" >/dev/null 2>&1 || true
    rm -f "$UNIT_PATH"
    systemctl daemon-reload 2>/dev/null || true
    echo "   ✅ 已卸载 $UNIT（EEE 状态不做恢复：重启后回到驱动默认）"
    ;;

*)
    echo "用法: $0 {show|apply|install|uninstall}" >&2
    exit 2
    ;;
esac
