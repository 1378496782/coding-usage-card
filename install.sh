#!/bin/bash
# coding-usage-card 的一键安装
#
#   bash install.sh              交互式，一路回车就是只装菜单栏图标和图表页
#   bash install.sh --feishu     连飞书签名卡一起装（需要飞书自建应用的凭证）
#   bash install.sh --uninstall  卸掉本脚本装的东西（.venv、.env、logs 不动；控制台的登录态会删掉）
#
# 不想被提问加 --yes；目录不想自动探测，用 --dir、--plugin-dir 指定。
# 重复运行是安全的，等于按仓库当前的内容把插件脚本和服务配置更新一遍。

set -u

PORT=8787
PLUGIN_NAME=ai-usage.5m.sh  # 5m 是 SwiftBar 的刷新间隔，5 分钟
LABELS="com.$(whoami).coding-usage-card"
AGENTS="$HOME/Library/LaunchAgents"

say()  { printf '\033[1m==>\033[0m %s\n' "$*"; }
note() { printf '     %s\n' "$*"; }
die()  { printf '\033[31m错误：\033[0m %s\n' "$*" >&2; exit 1; }
xml() { printf '%s' "$1" | sed 's/&/\&amp;/g; s/</\&lt;/g; s/>/\&gt;/g'; }
# 放进生成的 bash 脚本的双引号里时，这四个字符要转义
bash_quote() { printf '%s' "$1" | sed 's/[\\"$`]/\\&/g'; }

# ask "问题" Y 或 N：回答放进 ANSWER（yes / no）。带 --yes 时直接取默认值
ask() {
  local reply
  if [ "$ASSUME_YES" = yes ]; then
    ANSWER=no
    [ "$2" = Y ] && ANSWER=yes
    return
  fi
  if [ "$2" = Y ]; then read -r -p "$1 [Y/n] " reply || reply=""
  else read -r -p "$1 [y/N] " reply || reply=""; fi
  reply="${reply:-$2}"
  case "$reply" in [Yy]*) ANSWER=yes ;; *) ANSWER=no ;; esac
}

# 写好一份 launchd 配置并登记启动。用法：register <名字> <入口脚本> <日志文件名>
register() {
  local label="$LABELS.$1" plist="$AGENTS/$LABELS.$1.plist"
  mkdir -p "$AGENTS"
  cat > "$plist" <<PLIST
<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0">
<dict>
  <key>Label</key><string>$label</string>
  <key>ProgramArguments</key>
  <array>
    <string>$(xml "$PY")</string>
    <string>$(xml "$DIR/$2")</string>
  </array>
  <key>RunAtLoad</key><true/>
  <key>KeepAlive</key><true/>
  <key>StandardOutPath</key><string>$(xml "$DIR/logs/$3")</string>
  <key>StandardErrorPath</key><string>$(xml "$DIR/logs/$3")</string>
</dict>
</plist>
PLIST
  launchctl bootout "gui/$UID/$label" >/dev/null 2>&1  # 之前登记过就先注销
  launchctl bootstrap "gui/$UID" "$plist" 2>/dev/null \
    || { sleep 2; launchctl bootstrap "gui/$UID" "$plist" || die "登记 $label 失败"; }
  note "已登记并启动 ${label}（日志在 logs/${3}）"
}

DIR="" PLUGIN_DIR="" WITH_FEISHU=ask ASSUME_YES=no MODE=install
while [ $# -gt 0 ]; do
  case "$1" in
    --dir) [ $# -ge 2 ] || die "--dir 后面要跟目录"; DIR="$2"; shift 2 ;;
    --plugin-dir) [ $# -ge 2 ] || die "--plugin-dir 后面要跟目录"; PLUGIN_DIR="$2"; shift 2 ;;
    --feishu) WITH_FEISHU=yes; shift ;;
    --uninstall) MODE=uninstall; shift ;;
    -y|--yes) ASSUME_YES=yes; shift ;;
    -h|--help) sed -n '3,8p' "$0" | sed 's/^# \{0,1\}//'; exit 0 ;;
    *) die "不认识的参数：${1}（--help 看用法）" ;;
  esac
done

[ "$(uname -s)" = Darwin ] || die "只支持 macOS"

if [ -z "$DIR" ]; then
  DIR=$(cd "$(dirname "$0")" && pwd -P) || die "找不到脚本所在的目录"
fi
[ -f "$DIR/server.py" ] || die "$DIR 里没有 server.py，--dir 要指向仓库目录"

if [ -z "$PLUGIN_DIR" ]; then
  PLUGIN_DIR=$(defaults read com.ameba.SwiftBar PluginDirectory 2>/dev/null || true)
fi

if [ "$MODE" = uninstall ]; then
  say "卸载"
  for name in feishu server; do
    launchctl bootout "gui/$UID/$LABELS.$name" 2>/dev/null && note "已停掉并注销 $LABELS.$name"
    if [ -f "$AGENTS/$LABELS.$name.plist" ]; then
      rm -f "$AGENTS/$LABELS.$name.plist" && note "已删 $AGENTS/$LABELS.$name.plist"
    fi
  done
  # 控制台的登录态在管理接口那里代表本人的一切权限，卸了就不该留着
  if [ -f "$DIR/.cache/gateway-session.json" ]; then
    rm -f "$DIR/.cache/gateway-session.json" && note "已删控制台的登录态 .cache/gateway-session.json"
  fi
  if [ -n "$PLUGIN_DIR" ] && [ -f "$PLUGIN_DIR/$PLUGIN_NAME" ]; then
    rm -f "$PLUGIN_DIR/$PLUGIN_NAME" && note "已删 $PLUGIN_DIR/$PLUGIN_NAME"
    open -g "swiftbar://refreshallplugins" 2>/dev/null
  fi
  say "卸载完成。.venv、.env、logs 和仓库本身都没动，不要了就自己删。"
  exit 0
fi

say "检查 Python"
command -v python3 >/dev/null 2>&1 || die "没找到 python3。装一个 3.9 或更新的，比如 brew install python"
python3 -c 'import sys; sys.exit(0 if sys.version_info >= (3, 9) else 1)' 2>/dev/null \
  || die "需要 Python 3.9 或更新，现在是 $(python3 -V 2>&1)"
if [ ! -x "$DIR/.venv/bin/python" ]; then
  say "建虚拟环境 .venv"
  python3 -m venv "$DIR/.venv" || die "建虚拟环境失败"
fi
PY="$DIR/.venv/bin/python"
mkdir -p "$DIR/logs"

if [ "$WITH_FEISHU" = ask ]; then
  if [ "$ASSUME_YES" = yes ]; then
    WITH_FEISHU=no
    [ -f "$DIR/.env" ] && WITH_FEISHU=yes
  else
    default=N
    [ -f "$DIR/.env" ] && default=Y
    ask "要不要连飞书签名卡一起装？需要飞书自建应用的凭证" "$default"
    WITH_FEISHU=$ANSWER
  fi
fi
if [ "$WITH_FEISHU" = yes ]; then
  say "装飞书 SDK"
  "$PY" -m pip install -q -r "$DIR/requirements.txt" \
    || die "装依赖失败。国内网络可以先执行 export PIP_INDEX_URL=https://pypi.tuna.tsinghua.edu.cn/simple 再试"
  if [ ! -f "$DIR/.env" ]; then
    cp "$DIR/.env.example" "$DIR/.env"
    note "已生成 .env，把里面两项填成你自己应用的凭证"
  fi
fi

# 早期手工登记的服务用的是别的名字，占着同一个端口。换成这次登记的
for old in $(launchctl list 2>/dev/null | awk '/glm-usage-server|glm-feishu-preview/ {print $3}'); do
  ask "检测到旧版的服务 ${old}，停掉并换成这次登记的吗？" Y
  [ "$ANSWER" = yes ] || continue
  launchctl bootout "gui/$UID/$old" 2>/dev/null
  if [ -f "$AGENTS/$old.plist" ]; then
    mkdir -p "$DIR/logs/old-plists"
    mv "$AGENTS/$old.plist" "$DIR/logs/old-plists/" && note "已停掉 ${old}，它的配置文件挪到了 logs/old-plists/"
  fi
done
sleep 1
# 端口被别的程序占着就到此为止；被自己之前登记的服务占着不算
if [ -n "$(lsof -nP -iTCP:$PORT -sTCP:LISTEN 2>/dev/null)" ] \
   && ! launchctl print "gui/$UID/$LABELS.server" >/dev/null 2>&1; then
  die "端口 $PORT 已经被别的程序占着。先把它停掉再运行本脚本"
fi

say "登记图表服务（只监听本机，给菜单栏图标提供图表页）"
register server server.py server.log

if [ "$WITH_FEISHU" = yes ]; then
  if grep -Eq '^LARK_APP_ID=.+' "$DIR/.env" 2>/dev/null && grep -Eq '^LARK_APP_SECRET=.+' "$DIR/.env"; then
    say "登记签名卡服务（和飞书之间的长连接）"
    register feishu feishu_link_preview.py preview.log
  else
    note ".env 里还没填 LARK_APP_ID 和 LARK_APP_SECRET，签名卡服务先不登记。填好后重新运行本脚本"
  fi
fi

say "菜单栏图标"
if [ -z "$PLUGIN_DIR" ] && [ "$ASSUME_YES" = no ]; then
  if [ ! -d /Applications/SwiftBar.app ]; then
    ask "菜单栏图标需要 SwiftBar，没检测到。用 Homebrew 装一个吗？没有 Homebrew 请选 n" Y
    if [ "$ANSWER" = yes ]; then
      command -v brew >/dev/null 2>&1 || die "没找到 Homebrew。装好 SwiftBar 后重新运行本脚本"
      brew install --cask swiftbar || die "装 SwiftBar 失败"
    fi
  fi
  if [ -z "$PLUGIN_DIR" ]; then
    note "SwiftBar 用哪个目录放插件？在它的设置里能看到。先打开 SwiftBar 选一个目录，把路径贴在这里；直接回车就先不装图标"
    read -r -p "插件目录: " PLUGIN_DIR || PLUGIN_DIR=""
  fi
fi
if [ -n "$PLUGIN_DIR" ]; then
  mkdir -p "$PLUGIN_DIR" || die "建不了插件目录 $PLUGIN_DIR"
  plugin="$PLUGIN_DIR/$PLUGIN_NAME"
  generated=$(mktemp) || die "建临时文件失败"
  cat > "$generated" <<PLUGIN
#!/bin/bash
# coding-usage-card 的菜单栏图标：内容在仓库的 menubar.py 里，文件名里的 5m 是每 5 分钟刷新
# 这个文件由 install.sh 生成，要改就改 install.sh 再重新运行
DIR="$(bash_quote "$DIR")"
exec "\$DIR/.venv/bin/python" -B "\$DIR/menubar.py"
PLUGIN
  chmod 755 "$generated"  # mktemp 建出来的文件默认只有本人可读
  if [ -f "$plugin" ] && cmp -s "$plugin" "$generated"; then
    note "插件脚本没变：$plugin"
    rm -f "$generated"
  else
    mv "$generated" "$plugin"
    note "已写入插件脚本 $plugin"
  fi
  chmod 755 "$plugin"
  open -g "swiftbar://refreshallplugins" 2>/dev/null && note "已让 SwiftBar 立即刷新"
else
  note "没装菜单栏图标。图表页仍然可以用浏览器打开 http://127.0.0.1:$PORT/chart"
fi

say "检查"
sleep 2
if curl -s -o /dev/null --max-time 5 "http://127.0.0.1:$PORT/chart"; then
  note "图表页能打开：http://127.0.0.1:$PORT/chart"
else
  note "图表页还没响应。看 logs/server.log，过几秒再试"
fi
if [ "$WITH_FEISHU" = yes ] && launchctl print "gui/$UID/$LABELS.feishu" >/dev/null 2>&1; then
  note "签名卡服务已启动，连上飞书后 logs/preview.log 里会出现 connected"
fi

say "装好了"
[ -n "$PLUGIN_DIR" ] && note "在 SwiftBar 的设置里勾上 Launch at Login，重启后图标才会自己出现"
[ "$WITH_FEISHU" = yes ] && note "签名卡还要在飞书开放平台开通「链接预览」事件，并把链接放进签名，见 README"
