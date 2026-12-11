#!/usr/bin/env bash
# 启停本 worktree 专用的独立 PostgreSQL 18 实例（仅本机开发与测试，trust 认证，只监听 localhost TCP）。
#
# 用法：scripts/dev-pg.sh start|stop|status <port> [dir]
#   dir 默认 ${DEV_PG_ROOT:-$HOME/.zghmvp-pg}/<port>
#   PG_BIN 可指向 PostgreSQL 18 的 bin 目录；未设置时依次尝试 pg_config、Homebrew 与 Debian 默认路径。
#   DEV_PG_MAX_CONNECTIONS 覆盖 max_connections（默认 200）。
#
# 内置本机已知的两个坑：
#   - macOS 上 postmaster 继承非 C 区域设置会报 “postmaster became multithreaded during startup” 退出，
#     所以 initdb 用 --locale=C，启停都在 LC_ALL=C 下执行；
#   - Unix 套接字路径上限 103 字节，深层临时目录（如代理 scratchpad）会超长，所以关闭 Unix 套接字，只走 TCP。
# start / stop 幂等：已在运行时 start 直接报告连接串，未运行时 stop 直接返回成功。
# 归属：只操作本脚本 initdb 出来的数据目录（目录内 zghmvp-dev-pg.owner 记录创建时的端口），不认领其他方式
# 创建的集群，端口参数必须与登记端口一致；连接串只在经 TCP 连上并核对 data_directory 属于本目录后输出，
# 主机写已核验的确切 IP（127.0.0.1 或 [::1]）；127.0.0.1 与 ::1 上任一处有监听却无法核验归属即报错。
set -euo pipefail

readonly REQUIRED_MAJOR=18
readonly CONF_NAME=zghmvp-dev-pg.conf
readonly OWNER_NAME=zghmvp-dev-pg.owner
readonly OWNER_SCHEMA=zghmvp-ai-admin.dev-pg.v1

die() {
  printf 'dev-pg: %s\n' "$*" >&2
  exit 1
}

usage() {
  printf '用法：%s start|stop|status <port> [dir]\n' "$0" >&2
  exit 2
}

find_pg_bin() {
  local candidate
  local -a candidates=()
  if [[ -n "${PG_BIN:-}" ]]; then
    candidates+=("$PG_BIN")
  else
    if command -v pg_config >/dev/null 2>&1; then
      candidates+=("$(pg_config --bindir)")
    fi
    candidates+=(
      /opt/homebrew/opt/postgresql@18/bin
      /usr/local/opt/postgresql@18/bin
      /usr/lib/postgresql/18/bin
    )
  fi
  for candidate in "${candidates[@]}"; do
    [[ -x "$candidate/postgres" && -x "$candidate/pg_ctl" && -x "$candidate/initdb" ]] || continue
    if [[ "$("$candidate/postgres" --version)" =~ \ ([0-9]+)\. ]] && [[ "${BASH_REMATCH[1]}" == "$REQUIRED_MAJOR" ]]; then
      printf '%s\n' "$candidate"
      return 0
    fi
  done
  die "未找到 PostgreSQL ${REQUIRED_MAJOR}（已检查：${candidates[*]}）。macOS 用 brew install postgresql@${REQUIRED_MAJOR} 安装，或用 PG_BIN 指向其 bin 目录。"
}

[[ $# -ge 2 && $# -le 3 ]] || usage
readonly action=$1 port=$2
case "$action" in
  start | stop | status) ;;
  *) usage ;;
esac
# 先按十进制字面量校验再比较，避免前导零被 Bash 算术当作八进制。
if ! [[ "$port" =~ ^[1-9][0-9]{3,4}$ ]] || ((10#$port < 1024 || 10#$port > 65535)); then
  die "端口必须是 1024–65535 之间的十进制整数（不带前导零）：$port"
fi
readonly data_dir=${3:-${DEV_PG_ROOT:-$HOME/.zghmvp-pg}/$port}
readonly max_connections=${DEV_PG_MAX_CONNECTIONS:-200}
[[ "$max_connections" =~ ^[1-9][0-9]*$ ]] || die "DEV_PG_MAX_CONNECTIONS 必须是正整数：$max_connections"
readonly log_file=$data_dir.log
readonly owner_file=$data_dir/$OWNER_NAME

export LC_ALL=C
pg_bin=$(find_pg_bin)
readonly pg_bin

is_running() {
  "$pg_bin/pg_ctl" -D "$data_dir" status >/dev/null 2>&1
}

# 运行中实例的实际端口，取自 postmaster.pid 第 4 行。
running_port() {
  sed -n '4p' "$data_dir/postmaster.pid"
}

# 任何进程（不限于 PostgreSQL）在 localhost 上监听该端口都算占用。
port_taken() {
  (exec 3<>"/dev/tcp/127.0.0.1/$port") 2>/dev/null || (exec 3<>"/dev/tcp/::1/$port") 2>/dev/null
}

has_cluster() {
  [[ -f "$data_dir/PG_VERSION" ]]
}

# 已有集群必须带本脚本写入的归属标记且登记端口与参数一致，否则拒绝做任何修改或启停。
require_owned() {
  local owner_port
  [[ -f "$owner_file" ]] && [[ "$(sed -n '1p' "$owner_file")" == "$OWNER_SCHEMA" ]] ||
    die "$data_dir 不是 scripts/dev-pg.sh 创建的实例（缺少归属标记 $OWNER_NAME），拒绝操作。"
  owner_port=$(sed -n 's/^port=//p' "$owner_file")
  [[ "$owner_port" == "$port" ]] ||
    die "$data_dir 登记的端口是 ${owner_port}，与参数 $port 不一致，拒绝操作。"
  grep -qxF "include_if_exists = '$CONF_NAME'" "$data_dir/postgresql.conf" ||
    die "$data_dir/postgresql.conf 未包含 $CONF_NAME，归属标记与配置不符，拒绝操作。"
  local cluster_major
  cluster_major=$(<"$data_dir/PG_VERSION")
  [[ "$cluster_major" == "$REQUIRED_MAJOR" ]] ||
    die "$data_dir 是 PostgreSQL ${cluster_major} 的数据目录，需要 ${REQUIRED_MAJOR}。"
}

# 运行中的实例必须正监听参数端口，否则报错且不给出连接串。
require_running_port() {
  local actual
  actual=$(running_port)
  [[ "$actual" == "$port" ]] ||
    die "$data_dir 的实例实际监听端口 ${actual}，与参数 $port 不一致，拒绝操作。"
}

init_cluster() {
  if [[ -e "$data_dir" && -n "$(ls -A "$data_dir")" ]]; then
    die "$data_dir 已存在且不是 PostgreSQL 数据目录，拒绝覆盖。"
  fi
  mkdir -p "$data_dir"
  "$pg_bin/initdb" -D "$data_dir" -U postgres --auth=trust -E UTF8 --locale=C >/dev/null
  printf "include_if_exists = '%s'\n" "$CONF_NAME" >>"$data_dir/postgresql.conf"
  printf '%s\nport=%s\n' "$OWNER_SCHEMA" "$port" >"$owner_file"
}

write_conf() {
  cat >"$data_dir/$CONF_NAME" <<EOF
# 由 scripts/dev-pg.sh 生成，每次 start 时重写。
port = $port
listen_addresses = 'localhost'
unix_socket_directories = ''
max_connections = $max_connections
EOF
}

# 只给出能证明属于本数据目录的 TCP 端点：postmaster.pid 里的端口在实例只监听 Unix 套接字时同样存在，
# 端口也可能被别的实例占着（包括只占 127.0.0.1 与 ::1 中的一个）。所以分别经 127.0.0.1 与 ::1 连接并核对
# data_directory：只有“拒绝连接”算该地址无人监听；连到其他集群、或已有监听却无法核验（认证失败、无权读取
# data_directory、超时等）都直接报错。核验通过后记下第一个属于本实例的 IP，连接串直接用它而不用 localhost，
# 避免 localhost 解析到未核验的地址。启动与状态分支各核验一次，输出连接串时沿用这次核验的结果。
verified_host=''
require_tcp_endpoint_owned() {
  local expected addr actual err reason
  expected=$(cd -P "$data_dir" && pwd)
  verified_host=''
  for addr in 127.0.0.1 ::1; do
    err=$(mktemp)
    if actual=$(PGCONNECT_TIMEOUT=5 "$pg_bin/psql" "hostaddr=$addr port=$port user=postgres dbname=postgres" \
      -XAtqc 'SHOW data_directory' 2>"$err"); then
      rm -f "$err"
      actual=$(cd -P "$actual" 2>/dev/null && pwd) || actual="(不可访问的目录 $actual)"
      [[ "$actual" == "$expected" ]] ||
        die "$addr:$port 上的实例数据目录是 ${actual}，不是 ${expected}，不输出连接串。"
      [[ -n "$verified_host" ]] || verified_host=$addr
      continue
    fi
    if grep -q 'Connection refused' "$err"; then
      rm -f "$err"
      continue
    fi
    reason=$(head -n 1 "$err")
    rm -f "$err"
    die "$addr:$port 上有监听但无法核验其归属（${reason}），不输出连接串。"
  done
  [[ -n "$verified_host" ]] ||
    die "127.0.0.1 与 ::1 的端口 $port 上都没有 $data_dir 的实例（可能未监听 TCP），不输出连接串。"
}

# 输出 require_tcp_endpoint_owned 核验过的地址，IPv6 加方括号。
print_url() {
  [[ -n "$verified_host" ]] || die "内部错误：输出连接串前未核验 TCP 端点归属。"
  local host=$verified_host
  [[ "$host" == *:* ]] && host="[$host]"
  printf 'TEST_POSTGRES_ADMIN_URL=postgresql+psycopg://postgres@%s:%s/postgres\n' "$host" "$port"
}

case "$action" in
  start)
    if has_cluster; then
      require_owned
      if is_running; then
        require_running_port
        require_tcp_endpoint_owned
        printf '已在运行：%s（端口 %s）\n' "$data_dir" "$port"
        print_url
        exit 0
      fi
    fi
    port_taken && die "端口 $port 已被其他进程占用，请换一个端口。"
    has_cluster || init_cluster
    write_conf
    "$pg_bin/pg_ctl" -D "$data_dir" -l "$log_file" -w start >/dev/null ||
      die "启动失败，见 $log_file"
    require_running_port
    require_tcp_endpoint_owned
    printf '已启动：%s（端口 %s，日志 %s）\n' "$data_dir" "$port" "$log_file"
    print_url
    ;;
  stop)
    if ! has_cluster; then
      printf '未在运行：%s\n' "$data_dir"
      exit 0
    fi
    require_owned
    if ! is_running; then
      printf '未在运行：%s\n' "$data_dir"
      exit 0
    fi
    require_running_port
    "$pg_bin/pg_ctl" -D "$data_dir" -m fast -w stop >/dev/null
    printf '已停止：%s\n' "$data_dir"
    ;;
  status)
    if has_cluster; then
      require_owned
      if is_running; then
        require_running_port
        require_tcp_endpoint_owned
        printf '运行中：%s（端口 %s）\n' "$data_dir" "$port"
        print_url
        exit 0
      fi
    fi
    printf '未在运行：%s\n' "$data_dir"
    exit 3
    ;;
esac
