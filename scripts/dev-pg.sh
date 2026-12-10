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
set -euo pipefail

readonly REQUIRED_MAJOR=18
readonly CONF_NAME=zghmvp-dev-pg.conf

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
if ! [[ "$port" =~ ^[0-9]+$ ]] || ((port < 1024 || port > 65535)); then
  die "端口必须是 1024–65535 之间的整数：$port"
fi
readonly data_dir=${3:-${DEV_PG_ROOT:-$HOME/.zghmvp-pg}/$port}
readonly max_connections=${DEV_PG_MAX_CONNECTIONS:-200}
[[ "$max_connections" =~ ^[0-9]+$ ]] || die "DEV_PG_MAX_CONNECTIONS 必须是整数：$max_connections"
readonly log_file=$data_dir.log
readonly admin_url="postgresql+psycopg://postgres@localhost:${port}/postgres"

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

init_cluster() {
  if [[ -e "$data_dir" && -n "$(ls -A "$data_dir")" ]]; then
    die "$data_dir 已存在且不是 PostgreSQL 数据目录，拒绝覆盖。"
  fi
  mkdir -p "$data_dir"
  "$pg_bin/initdb" -D "$data_dir" -U postgres --auth=trust -E UTF8 --locale=C >/dev/null
  printf "include_if_exists = '%s'\n" "$CONF_NAME" >>"$data_dir/postgresql.conf"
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

print_url() {
  printf 'TEST_POSTGRES_ADMIN_URL=%s\n' "$admin_url"
}

case "$action" in
  start)
    if [[ -f "$data_dir/PG_VERSION" ]]; then
      cluster_major=$(<"$data_dir/PG_VERSION")
      [[ "$cluster_major" == "$REQUIRED_MAJOR" ]] || die "$data_dir 是 PostgreSQL ${cluster_major} 的数据目录，需要 ${REQUIRED_MAJOR}。"
      if is_running; then
        [[ "$(running_port)" == "$port" ]] || die "$data_dir 的实例已在端口 $(running_port) 上运行，与请求的 $port 不一致。"
        printf '已在运行：%s（端口 %s）\n' "$data_dir" "$port"
        print_url
        exit 0
      fi
    fi
    port_taken && die "端口 $port 已被其他进程占用，请换一个端口。"
    [[ -f "$data_dir/PG_VERSION" ]] || init_cluster
    write_conf
    "$pg_bin/pg_ctl" -D "$data_dir" -l "$log_file" -w start >/dev/null ||
      die "启动失败，见 $log_file"
    printf '已启动：%s（端口 %s，日志 %s）\n' "$data_dir" "$port" "$log_file"
    print_url
    ;;
  stop)
    if [[ ! -f "$data_dir/PG_VERSION" ]] || ! is_running; then
      printf '未在运行：%s\n' "$data_dir"
      exit 0
    fi
    "$pg_bin/pg_ctl" -D "$data_dir" -m fast -w stop >/dev/null
    printf '已停止：%s\n' "$data_dir"
    ;;
  status)
    if [[ -f "$data_dir/PG_VERSION" ]] && is_running; then
      printf '运行中：%s（端口 %s）\n' "$data_dir" "$(running_port)"
      print_url
    else
      printf '未在运行：%s\n' "$data_dir"
      exit 3
    fi
    ;;
  *)
    usage
    ;;
esac
