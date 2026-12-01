#!/bin/bash
# handle_l2.sh — unified L2 VM lifecycle manager (start / shutdown / boot / delete)
#
# Usage:
#   handle_l2.sh --start    [N|IP]    create + boot + wait SSH-ready   (default instance 0)
#   handle_l2.sh --shutdown [N|IP]    graceful guest poweroff, VM stays "Created" (rebootable)
#   handle_l2.sh --boot     [N|IP]    boot an existing Created VM (after --shutdown)
#   handle_l2.sh --pause    [N|IP]    pause a Running VM (snapshot prerequisite)
#   handle_l2.sh --resume   [N|IP]    resume a Paused VM (continue from pause point)
#   handle_l2.sh --delete   [N|IP]    destroy VM + VMM + tap (no args = delete ALL)
#   handle_l2.sh --status   [N|IP]    show VM state
#
# Target: <N|IP> is instance number (0,1,2... -> 192.168.249.(N+2)) or explicit IP in 192.168.249.0/24
# Machine-readable output:
#   SUCCESS: <l2_ip> | SHUTDOWN: <l2_ip> | BOOTED: <l2_ip> | DELETED: <name> | state=<State>
#   FAILED: <reason>
set -e

CMD=${1:-}
if [ -z "$CMD" ]; then
    sed -n '2,13p' "$0" | sed 's/^# \{0,1\}//'
    exit 1
fi
[ "${CMD#--}" != "$CMD" ] || { echo "FAILED: invalid_argument (use --start/--shutdown/--boot/--pause/--resume/--delete/--status)"; exit 1; }
ARG=${2:-0}
[ "$CMD" = "--delete" ] && ARG=${2:-}   # --delete with no arg = delete ALL

# ── resolve target -> L2_IP / TAP / N ──────────────────────
if [[ "$ARG" =~ ^[0-9]+\.[0-9]+\.[0-9]+\.[0-9]+$ ]]; then
    L2_IP=$ARG
    S3=${L2_IP##*.}
    [ "$S3" -ge 1 ] && [ "$S3" -le 254 ] || { echo "FAILED: ip_last_octet_out_of_range"; exit 1; }
    case "$L2_IP" in 192.168.249.*) ;; *) echo "FAILED: ip_not_in_192.168.249.0/24"; exit 1;; esac
    TAP=tap$((S3-2)); N=$((S3-2))
else
    N=$ARG
    # --delete allows no-arg (N empty -> delete all instances)
    if [ "$CMD" != "--delete" ] || [ -n "$N" ]; then
        [ "$N" -ge 0 ] && [ "$N" -le 252 ] 2>/dev/null || { echo "FAILED: invalid_argument (use instance N or IP)"; exit 1; }
    fi
    L2_IP=192.168.249.$((N+2)); TAP=tap$N
fi
[ -n "${L2_IP:-}" ] || L2_IP=192.168.249.2

API_SOCK=/tmp/ch-$N.sock
VMM=${VMM:-/home/cube/cube-hypervisor}

API() { curl -s --unix-socket "$API_SOCK" "http://localhost/api/v1/$1"; }
api_state() { API vm.info | python3 -c "import sys,json; print(json.load(sys.stdin)['state'])" 2>/dev/null; }
wait_ssh() {  # wait SSH ready on $L2_IP, max 60s
    for i in $(seq 1 60); do
        ssh -o BatchMode=yes -o ConnectTimeout=2 -o StrictHostKeyChecking=no "root@$L2_IP" true 2>/dev/null && return 0
        sleep 1
    done
    return 1
}

# ===== Firecracker actions (new; original functions unchanged) =====
FIRECRACKER_DIR=${FIRECRACKER_DIR:-/root/fc}
FIRECRACKER_BIN=${FIRECRACKER_BIN:-$FIRECRACKER_DIR/fcbin}
FC_KERNEL=${FIRECRACKER_KERNEL:-/root/l2-kernel/arch/arm64/boot/Image}
FC_INITRD=${FIRECRACKER_INITRD:-$FIRECRACKER_DIR/ir8.cpio.gz}
FC_DRIVE=${FIRECRACKER_DRIVE:-/root/tools.img}

fc_resolve() {
  local a="$1"
  if [[ "$a" =~ ^192\.168\.249\.([0-9]+)$ ]]; then echo $(( BASH_REMATCH[1] - 2 ))
  elif [[ "$a" =~ ^[0-9]+$ ]]; then echo "$a"
  else echo ""; fi
}

fc_prep_net() {
  local n=$1
  ip link show br-l2 >/dev/null 2>&1 || { ip link add br-l2 type bridge; ip addr add 192.168.249.1/24 dev br-l2; ip link set br-l2 up; }
  ip neigh flush dev br-l2 2>/dev/null || true
  ip link del tap$n 2>/dev/null || true
  ip tuntap add tap$n mode tap && ip link set tap$n master br-l2 && ip link set tap$n up
}

fc_write_cfg() {
  local n=$1 ip=$2
  python3 - "$n" "$ip" "$FC_KERNEL" "$FC_INITRD" "$FC_DRIVE" > "$FIRECRACKER_DIR/vm-$n.json" <<'PY'
import json,sys
n,ip,kernel,initrd,drive=sys.argv[1:6]
cfg={"boot-source":{"kernel_image_path":kernel,"initrd_path":initrd,
     "boot_args":"console=ttyS0 keep_bootcon panic=1 rdinit=/init l2ip=%s"%ip},
     "drives":[{"drive_id":"tools%s"%n,"path_on_host":drive,"is_root_device":False,"is_read_only":True}],
     "machine-config":{"vcpu_count":2,"mem_size_mib":4096,"smt":False},
     "network-interfaces":[{"iface_id":"eth0","guest_mac":"52:54:00:12:34:%02x"%int(n),"host_dev_name":"tap%s"%n}]}
json.dump(cfg,sys.stdout)
PY
}

fc_kill_one() {
  local n=$1
  if [ -f $FIRECRACKER_DIR/firecracker-$n.pid ]; then
    kill -9 $(cat $FIRECRACKER_DIR/firecracker-$n.pid) 2>/dev/null || true
    for i in $(seq 1 20); do kill -0 $(cat $FIRECRACKER_DIR/firecracker-$n.pid) 2>/dev/null || break; sleep 0.2; done
  fi
  rm -f $FIRECRACKER_DIR/firecracker-$n.sock $FIRECRACKER_DIR/firecracker-$n.pid $FIRECRACKER_DIR/firecracker-$n.state $FIRECRACKER_DIR/firecracker-$n-run.sh
  ip link del tap$n 2>/dev/null || true
}

fc_ensure_kvm_pvm() {
  insmod /root/pvm/arch/arm64/kvm/kvm-pvm.ko 2>/dev/null || true
  lsmod | grep -q kvm_pvm
}

fc_start_one() {
  local n=$1 ip="192.168.249.$(( $1 + 2 ))" sock=$FIRECRACKER_DIR/firecracker-$n.sock cfg=$FIRECRACKER_DIR/vm-$n.json run=$FIRECRACKER_DIR/firecracker-$n-run.sh log=$FIRECRACKER_DIR/firecracker-$n.log
  L2_IP=$ip
  fc_prep_net $n; fc_write_cfg $n $ip
  [ -f $FIRECRACKER_DIR/firecracker-$n.pid ] && kill -9 $(cat $FIRECRACKER_DIR/firecracker-$n.pid) 2>/dev/null || true
  pkill -9 -f "api-sock $sock" 2>/dev/null || true
  rm -f $sock $FIRECRACKER_DIR/firecracker-$n.pid $FIRECRACKER_DIR/firecracker-$n.state
  printf '#!/bin/sh\nexec %s --api-sock %s --config-file %s\n' "$FIRECRACKER_BIN" "$sock" "$cfg" > $run
  chmod +x $run
  nohup sh $run > $log 2>&1 < /dev/null &
  echo $! > $FIRECRACKER_DIR/firecracker-$n.pid
  wait_ssh
}

firecracker_start() {
  local n; n=$(fc_resolve "$1"); n=${n:-0}
  fc_ensure_kvm_pvm || { echo "FAILED: kvm_pvm_module"; return 1; }
  fc_start_one $n || { echo "FAILED: boot_timeout"; return 1; }
  echo "SUCCESS: $L2_IP"
}

firecracker_delete() {
  local n; n=$(fc_resolve "$1"); [ -z "$n" ] && { echo "FAILED: invalid_argument"; return 1; }
  fc_kill_one $n; echo "DELETED: firecracker$n"
}

firecracker_status() {
  local n; n=$(fc_resolve "$1"); n=${n:-0}
  if [ -f $FIRECRACKER_DIR/firecracker-$n.pid ] && kill -0 $(cat $FIRECRACKER_DIR/firecracker-$n.pid) 2>/dev/null; then
    echo "state=Running"
  else
    echo "state=absent"
  fi
}

# ── --delete (supports no-arg = all) ───────────────────────
if [ "$CMD" = "--delete" ]; then
    if [ -z "$N" ]; then
        FOUND=0
        for sock in /tmp/ch-*.sock; do
            [ -e "$sock" ] || break
            X=$(basename "$sock" .sock); X=${X#ch-}
            bash "$0" --delete "$X" && FOUND=1
        done
        for tap in $(ls /sys/class/net 2>/dev/null | grep -E '^tap[0-9]+$' || true); do
            ip link del "$tap" 2>/dev/null || true
        done
        echo "DELETED: all"; exit 0
    fi
    if [ -S "$API_SOCK" ]; then
        pkill -9 -f "api-socket $API_SOCK" 2>/dev/null || true
        rm -f "$API_SOCK" "/tmp/vmcfg-$N.json" "/tmp/ch-$N-stdout.log" 2>/dev/null || true
        echo "DELETED: $N"
    fi
    ip link del "$TAP" 2>/dev/null || true
    exit 0
fi

# ── all other commands need a concrete N ──────────────────
case "$CMD" in
--status)
    if [ -S "$API_SOCK" ]; then
        echo "state=$(api_state)"
    else
        echo "state=absent"
    fi
    ;;

--shutdown)
    [ -S "$API_SOCK" ] || { echo "FAILED: vm_not_running"; exit 1; }
    ST=$(api_state)
    if [ "$ST" = "Created" ]; then
        echo "SHUTDOWN: $L2_IP (state=Created, already off)"
        exit 0
    fi
    # note: state flips to Created only AFTER guest finishes poweroff (a few seconds)
    if curl -sf --unix-socket "$API_SOCK" -X PUT http://localhost/api/v1/vm.shutdown >/dev/null 2>&1; then
        ST=""
        for i in $(seq 1 30); do
            ST=$(api_state) || true
            [ "$ST" = "Created" ] && break
            sleep 1
        done
        echo "SHUTDOWN: $L2_IP (state=${ST:-unknown})"
        [ "$ST" = "Created" ] || { echo "FAILED: shutdown_timeout (state=$ST)"; exit 1; }
    else
        echo "FAILED: shutdown_api"; exit 1
    fi
    ;;

--boot)
    [ -S "$API_SOCK" ] || { echo "FAILED: no_vmm (use --start)"; exit 1; }
    ST=$(api_state)
    if [ "$ST" = "Running" ]; then
        echo "BOOTED: $L2_IP (state=Running, already running)"
        exit 0
    fi
    [ "$ST" = "Created" ] || { echo "FAILED: vm_state=$ST (need Created, use --start for fresh VM)"; exit 1; }
    curl -sf --unix-socket "$API_SOCK" -X PUT http://localhost/api/v1/vm.boot || { echo "FAILED: boot_api"; exit 1; }
    wait_ssh && echo "BOOTED: $L2_IP" || { echo "FAILED: ssh_not_ready"; exit 1; }
    ;;

--pause)
    [ -S "$API_SOCK" ] || { echo "FAILED: no_vmm (use --start)"; exit 1; }
    ST=$(api_state)
    [ "$ST" = "Running" ] || { echo "FAILED: vm_state=$ST (need Running)"; exit 1; }
    curl -sf --unix-socket "$API_SOCK" -X PUT http://localhost/api/v1/vm.pause || { echo "FAILED: pause_api"; exit 1; }
    echo "PAUSED: $L2_IP"
    ;;

--resume)
    [ -S "$API_SOCK" ] || { echo "FAILED: no_vmm (use --start)"; exit 1; }
    ST=$(api_state)
    if [ "$ST" = "Running" ]; then
        echo "RESUMED: $L2_IP (state=Running, already running)"
        exit 0
    fi
    [ "$ST" = "Paused" ] || { echo "FAILED: vm_state=$ST (need Paused)"; exit 1; }
    curl -sf --unix-socket "$API_SOCK" -X PUT http://localhost/api/v1/vm.resume || { echo "FAILED: resume_api"; exit 1; }
    wait_ssh && echo "RESUMED: $L2_IP" || { echo "FAILED: ssh_not_ready"; exit 1; }
    ;;

--start)
    # kvm-pvm module (lost on L1 reboot — reload if missing)
    insmod /root/pvm/arch/arm64/kvm/kvm-pvm.ko 2>/dev/null || true
    lsmod | grep -q kvm_pvm || { echo "FAILED: kvm_pvm_module"; exit 1; }

    # bridge + per-instance tap
    if ! ip link show br-l2 >/dev/null 2>&1; then
        ip link add br-l2 type bridge
        ip addr add 192.168.249.1/24 dev br-l2
        ip link set br-l2 up
    fi
    ip link del "$TAP" 2>/dev/null || true
    ip neigh flush dev br-l2 2>/dev/null || true
    ip tuntap add "$TAP" mode tap
    ip link set "$TAP" master br-l2
    ip link set "$TAP" up

    # VMM (kill stale first, poll until socket answers)
    pkill -9 -f "api-socket $API_SOCK" 2>/dev/null || true
    rm -f "$API_SOCK"
    setsid "$VMM" --api-socket "$API_SOCK" > /tmp/ch-$N-stdout.log 2>&1 &
    VMM_READY=""
    for i in $(seq 1 60); do
        curl -s -o /dev/null --unix-socket "$API_SOCK" http://localhost/api/v1/vm.info && { VMM_READY=1; break; }
        sleep 0.5
    done
    [ -n "$VMM_READY" ] || { echo "FAILED: vmm_start (see /tmp/ch-$N-stdout.log)"; exit 1; }

    # per-instance vmcfg (inject IP via cmdline, unique MAC)
    VMTMP=/tmp/vmcfg-$N.json
    python3 - "$TAP" "$L2_IP" <<'PYEOF' > "$VMTMP"
import json, sys, os
tap, l2ip = sys.argv[1], sys.argv[2]
cfg = json.load(open("/home/vmcfg.json"))
cfg["payload"]["cmdline"] += f" ip={l2ip}"
cfg["net"][0]["tap"] = tap
cfg["net"][0]["mac"] = "52:54:00:" + ":".join(f"{int(x):02x}" for x in l2ip.split(".")[1:])
# numa/cpu 绑定（cloud-hypervisor 原生 cpus.affinity + memory.zones；env 不设=不绑=现状）
aff = os.environ.get("L2_CPU_AFFINITY")        # 形如 "0:0;1:1"  vcpu:hostcpu(对)；多 hostcpu 用逗号
if aff:
    cfg.setdefault("cpus", {})["affinity"] = [
        {"vcpu": int(p.split(":")[0]),
         "host_cpus": [int(x) for x in p.split(":")[1].split(",")]}
        for p in aff.split(";") if ":" in p]
mnode = os.environ.get("L2_MEM_HOST_NODE")     # "0"  把全部内存绑到这个 host numa node
if mnode not in (None, ""):
    mem = cfg.setdefault("memory", {})
    mem["zones"] = [{"id": "zone0", "size": mem["size"], "host_numa_node": int(mnode)}]
    mem["size"] = 0
json.dump(cfg, sys.stdout)
PYEOF

    # create + boot + wait Running
    curl -sf --unix-socket "$API_SOCK" -X PUT \
      http://localhost/api/v1/vm.create \
      -H 'Content-Type: application/json' -d @"$VMTMP" || { echo "FAILED: vm_create"; exit 1; }
    curl -sf --unix-socket "$API_SOCK" -X PUT http://localhost/api/v1/vm.boot || { echo "FAILED: vm_boot"; exit 1; }
    STATE=""
    for i in $(seq 1 30); do
        STATE=$(api_state) || true
        [ "$STATE" = "Running" ] && break
        sleep 1
    done
    [ "$STATE" = "Running" ] || { echo "FAILED: vm_state=${STATE:-unknown}"; exit 1; }

    # console pty (for manual debug)
    PTY=$(API vm.info | python3 -c "import sys,json; print(json.load(sys.stdin)['config']['serial']['file'])")
    chmod 620 "$PTY" 2>/dev/null || true

    wait_ssh && echo "SUCCESS: $L2_IP" || { echo "FAILED: ssh_not_ready (console: screen $PTY)"; exit 1; }
    ;;

--firecracker-start)
    set +e; firecracker_start "$ARG"; exit $? ;;
--firecracker-delete)
    set +e; firecracker_delete "$ARG"; exit $? ;;
--firecracker-status)
    set +e; firecracker_status "$ARG"; exit $? ;;
*) echo "FAILED: unknown_command"; exit 1 ;;
esac
