"""pvm 模块基类：承载嵌套虚拟化（L1 虚机内启动 L2 虚机）测试的公共能力。

pvm 下的用例类继承 PvmBaseCase 后可直接使用：
    - self.node / self.nodes / self.resource / self.customParam（fixture 注入）
    - self.console_exec(cmd, timeout)      在 L1 console 内执行命令
    - self.l2_ssh_exec(cmd)                通过 ssh 到 L2 执行命令（需先启动 L2）

约定（与框架其他 basecase 一致）：
    - inject fixture 定义在 basecase 模块内，conftest.py 只做 import 导出
"""
import os
import re
import tempfile
import time
from typing import Any, Dict, Iterable, List, Tuple

import paramiko
import pytest

from libs.core.base import TestCase
from libs.modules.ubsvirt.common.node_manager import get_new_sshconnect


class PvmBaseCase(TestCase):
    """pvm 测试基类。

    子类约定：
        - setup_method 中初始化各自状态，但 console 连接请用 self.l1_connect()
          或 self.enter_l1_vm() 建立（结果存 self.vm_ssh）
        - teardown_method 中如已启动 L2，调用 self.destroy_l2_vm() 兜底清理
    """

    # ===== L1 环境（子类可按环境覆盖）=====
    L1_VM_NAME: str = "pvm-test"     # 一层虚机名称
    L1_HOSTNAME: str = "pvm-test"    # 一层虚机内 hostname（用于确认命令确实跑在 L1 里）
    L1_USER: str = "root"           # 一层虚机 console 登录用户
    L1_PASSWORD: str = "huawei"     # 一层虚机 console 登录密码

    # ===== L1 console 交互 =====

    # L1 环境探测命令：读内核提供的 hostname，不依赖任何外部命令
    # （L1 精简环境可能没有 hostname 命令，rc=127 会被误判为未登录）
    PROBE_CMD = "cat /proc/sys/kernel/hostname"

    # ===== L1 辅助脚本自动补齐 =====
    # 本地 resource/pvm/ 下的脚本，登录 L1 后缺失则自动上传到 L1_SCRIPT_DIR
    L1_SCRIPTS: Tuple[str, ...] = ("handle_l2.sh", "handle_l2_snap.sh")
    L1_SCRIPT_DIR: str = "/home"  # 脚本在 L1 内的存放目录

    def _probe_l1_logged_in(self) -> bool:
        """探测 console 是否已附着到 L1 且处于登录状态。

        不用 true 探测：true 在宿主机 shell 上同样 rc=0，当 virsh console
        未附着成功（如上一会话未断开）时会误判"已登录"，后续命令全部
        打在宿主机上。改读 /proc/sys/kernel/hostname：输出含 L1_HOSTNAME
        仅在 L1 内成立，可区分"宿主机 shell"和"L1 登录 shell"两种 rc=0
        场景；在 login: 提示下探测串被当作用户名吞掉，收不到标记（rc=-1）。
        """
        rc, out = self.console_exec(self.PROBE_CMD, timeout=15)
        return rc == 0 and self.L1_HOSTNAME in (out or '')

    def _ensure_l1_scripts(self) -> None:
        """确保 L1 的 L1_SCRIPT_DIR 下存在 handle_l2.sh / handle_l2_snap.sh。

        缺哪个补哪个：本地 resource/pvm/<脚本> 借宿主机 paramiko transport
        开 direct-tcpip 通道，测试机直连 L1 sshd（root/huawei）走 SFTP 写入，
        并设置执行位。virsh console 是交互通道传不了文件，故走 SSH 跳板；
        脚本在 Windows 侧维护，上传前统一转 LF 行尾，避免 bash 报 '\\r' 错。
        """
        missing = [f for f in self.L1_SCRIPTS
                   if self.console_exec(f'test -f {self.L1_SCRIPT_DIR}/{f}')[0] != 0]
        if not missing:
            self.logInfo(f"L1 {self.L1_SCRIPT_DIR} 下脚本齐全，跳过上传")
            return

        # L1 的 IP：console 内取全局作用域 IPv4（handle_l2.sh 依赖 ip 命令，必存在）
        rc, out = self.console_exec('ip -4 -o addr show scope global')
        m = re.search(r'inet (\d+\.\d+\.\d+\.\d+)', out or '')
        self.assertTrue(m, f"无法从 L1 console 获取 L1 IP，输出: {(out or '')[-300:]}")
        l1_ip = m.group(1)

        # 跳板用 self.vm_ssh 的 transport：它是登录成功后的活跃连接。
        # 不能用 self.node —— fixture 注入的 node 从未 login，transport 为 None
        transport = getattr(self.vm_ssh, 'transport', None)
        self.assertTrue(transport is not None and transport.is_active(),
                        "宿主机 SSH transport 不可用，无法建立到 L1 的跳板通道")
        chan = transport.open_channel('direct-tcpip', (l1_ip, 22), ('127.0.0.1', 0))
        client = paramiko.SSHClient()
        client.set_missing_host_key_policy(paramiko.AutoAddPolicy())
        try:
            client.connect(l1_ip, username=self.L1_USER, password=self.L1_PASSWORD,
                           sock=chan, look_for_keys=False, allow_agent=False,
                           timeout=15)
            sftp = client.open_sftp()
            project_root = os.path.abspath(__file__).split('libs')[0]
            for fname in missing:
                with open(os.path.join(project_root, 'resource', 'pvm', fname), 'rb') as f:
                    data = f.read().replace(b'\r\n', b'\n')
                tmp = tempfile.NamedTemporaryFile(delete=False, suffix='.sh')
                tmp.write(data)
                tmp.close()
                dst = f'{self.L1_SCRIPT_DIR}/{fname}'
                sftp.put(tmp.name, dst)
                sftp.chmod(dst, 0o755)
                os.unlink(tmp.name)
                self.logInfo(f"{fname} 已上传至 L1({l1_ip}):{dst}")
            sftp.close()
        finally:
            client.close()

        # 上传后复检，仍缺则报错（脚本缺失用例必然无法执行）
        still_missing = [f for f in self.L1_SCRIPTS
                         if self.console_exec(f'test -f {self.L1_SCRIPT_DIR}/{f}')[0] != 0]
        self.assertFalse(still_missing, f"L1 脚本上传后仍缺失: {still_missing}")

    def enter_l1_vm(self) -> None:
        """通过 virsh console 登录一层虚机（账号密码见类常量）。

        不使用 client.enter_vm，因其密码硬编码为框架默认值。
        成功后 self.vm_ssh 持有 L1 的交互式 console 连接。

        是否已登录不用回显文本判断（console 提示符可能被 TCP 分片截断，
        如尾部只剩 "[root@xx ~" 无 #，导致误判为未登录），而是用
        _probe_l1_logged_in 命令探测。
        """
        self.vm_ssh = get_new_sshconnect(self.node)
        # --force：强制接管 console（踢掉上个用例残留的会话），否则会报
        # "Active console session exists" 而附着失败
        self.vm_ssh.run({'command': [f'virsh console --force {self.L1_VM_NAME}'],
                         'timeout': 60, 'waitstr': 'Escape character',
                         'returnCode': False})
        # 回车唤醒 console（本次回显形态不作任何判定）
        self.vm_ssh.run({'command': ['\r'], 'timeout': 30, 'waitstr': r'login:|[>#]',
                         'returnCode': False, 'raise_exception_if_timeout': False})

        if self._probe_l1_logged_in():
            self.logInfo(f"{self.L1_VM_NAME} console 已处于登录状态，跳过登录")
            self._ensure_l1_scripts()
            return

        # 未登录或仍停留在宿主机 shell（virsh console 未附着成功，
        # 典型原因：上一次 console 会话未断开）。逐次重试：先重新附着
        # console，再 Ctrl+C + 回车复位到 login: 走正常登录
        for attempt in range(3):
            rc, out = self.console_exec(self.PROBE_CMD, timeout=15)
            if rc == 0 and self.L1_HOSTNAME not in (out or ''):
                self.logWarn(f"当前仍在宿主机 shell（hostname={out.strip()}），"
                             f"重新附着 {self.L1_VM_NAME} console")
                self.vm_ssh.run({'command': [f'virsh console --force {self.L1_VM_NAME}'],
                                 'timeout': 60, 'waitstr': 'Escape character',
                                 'returnCode': False, 'raise_exception_if_timeout': False})
                self.vm_ssh.send('\r', timeout=10)

            self.vm_ssh.send('\x03', timeout=10)
            self.vm_ssh.run({'command': ['\r'], 'timeout': 30, 'waitstr': r'login:',
                             'returnCode': False, 'raise_exception_if_timeout': False})
            self.vm_ssh.run({'command': [self.L1_USER], 'waitstr': 'Password',
                             'timeout': 30, 'returnCode': False})
            res = self.vm_ssh.run({'command': [self.L1_PASSWORD],
                                   'waitstr': r'[>#]|Login incorrect', 'timeout': 60,
                                   'returnCode': False})
            out = (res.get('stdout') or '') + (res.get('stderr') or '')
            if 'Login incorrect' not in out:
                if self._probe_l1_logged_in():
                    self._ensure_l1_scripts()
                    return
                self.logWarn(f"{self.L1_VM_NAME} 第{attempt + 1}次登录后命令探测未通过，重试")
            else:
                self.logWarn(f"{self.L1_VM_NAME} 第{attempt + 1}次 console 登录失败，重试")
        raise RuntimeError(
            f"{self.L1_VM_NAME} console 登录失败（密码错误或无回显，"
            f"或 virsh console 被其他会话占用）")

    def release_l1_console(self) -> None:
        """释放 L1 console 会话，供 teardown 调用。

        virsh console 是域级互斥资源：libvirt 只允许一个 console 客户端。
        若用例结束时不释放（既不退出 virsh console 也不断开 SSH），
        下一个用例的 enter_l1_vm 会报 "Active console session exists"
        而无法附着。处理：Ctrl+]（\x1d）退出 virsh console 回到宿主机
        shell，用 hostname 探测确认已退出（未退出补发一次 Ctrl+]），
        再关闭 SSH 连接。任一步失败仅告警，不影响 teardown 其余清理；
        即使未退干净，enter_l1_vm 的 virsh console --force 也会强制接管。
        """
        if not self.vm_ssh:
            return
        try:
            for _ in range(2):
                self.vm_ssh.send('\x1d', timeout=10)
                self.vm_ssh.send('\r', timeout=10)
                res = self.vm_ssh.run({'command': [self.PROBE_CMD],
                                       'timeout': 10, 'returnCode': False,
                                       'raise_exception_if_timeout': False})
                out = (res.get('stdout') or '')
                if self.L1_HOSTNAME not in out:
                    break  # 输出不含 L1 hostname，说明已回到宿主机 shell
                self.logWarn(f"{self.L1_VM_NAME} console 未退出，补发 Ctrl+]")
            if self.vm_ssh.channel:
                self.vm_ssh.close()
                self.logInfo(f"{self.L1_VM_NAME} console 会话已释放")
        except Exception as e:  # noqa: BLE001 teardown 兜底不抛异常
            self.logWarn(f"释放 {self.L1_VM_NAME} console 时异常（忽略）: {e}")
        finally:
            self.vm_ssh = None

    def console_exec(self, cmd: str, timeout: int = 120) -> Tuple[int, str]:
        """在 L1 console 内执行命令并同步等待结束，返回 (rc, output)。

        直接使用 send()/recv() 而非框架 run()：run() 会把默认提示符
        字符类 [#|>] OR 进 waitstr（见 node_adapter.run:
        cmd_item[1] + '|' + default_waitstr），console 回显延迟不定，
        残留缓冲里的 # 或 > 会随机提前命中，导致"一会成功一会失败"。
        recv() 只等 CMDEXEC_DONE_\\d+ 标记，残留回显无影响，
        因此也无需排水。发送回显里 CMDEXEC'_'DONE 带引号不命中标记。
        """
        self.vm_ssh.clear_channel = True
        if not self.vm_ssh.send(f"{cmd}; echo CMDEXEC'_'DONE_$?", timeout=30):
            return -1, f"发送命令失败: {cmd}"

        out, is_match, _ = self.vm_ssh.recv(r'CMDEXEC_DONE_\d+', timeout=timeout)
        out = out or ''
        m = re.search(r'CMDEXEC_DONE_(\d+)', out)
        return (int(m.group(1)) if m else -1), out

    # ===== L2 生命周期（统一由 handle_l2.sh 管理）=====
    L2_HANDLE_SCRIPT: str = "/home/handle_l2.sh"  # L2 生命周期管理脚本
    L2_VMM: str = "/home/cube/cube-hypervisor"   # cube-hypervisor 可执行路径
    L2_KERNEL: str = "/home/Image"                # L2 内核镜像（需提前在环境准备时放到此目录）
    L2_ROOTFS: str = "/home/rootfs.cpio.gz"       # L2 根文件系统镜像（需提前在环境准备时放到此目录）

    def _handle_l2(self, action: str, instance: str = None,
                   timeout: int = 300) -> Tuple[int, str]:
        """执行 handle_l2.sh <action> [N|IP]，返回 (rc, output)。

        action: --start / --shutdown / --boot / --pause / --resume / --delete / --status
        instance 不传 = 对 --delete 表示删除全部，其他 action 默认实例 0。
        脚本机器可读回显：SUCCESS/SHUTDOWN/BOOTED/PAUSED/RESUMED/DELETED: xxx | FAILED: <reason>
        """
        arg = '' if instance is None else f' {instance}'
        return self.console_exec(f'bash {self.L2_HANDLE_SCRIPT} {action}{arg}', timeout)

    def _assert_handle_ok(self, rc: int, out: str, action: str,
                          expect_tag: str, timeout_used: bool = False) -> None:
        """校验 handle_l2.sh 执行结果：rc=0 且含预期成功标记、无 FAILED。"""
        self.assertNotEqual(rc, -1,
                            f"{action} 未捕获到脚本结束标记（超时），输出: {out[-500:]}")
        self.assertNotIn('Permission denied', out, f"{action} 执行被拒绝（权限不足）")
        self.assertNotIn('No such file', out, f"脚本不存在: {self.L2_HANDLE_SCRIPT}")
        self.assertNotIn('FAILED:', out, f"{action} 失败（rc={rc}），输出: {out[-500:]}")
        self.assertEqual(rc, 0, f"{action} 执行失败（rc={rc}），输出: {out[-500:]}")
        self.assertIn(expect_tag, out,
                      f"{action} 未报告 {expect_tag}，输出: {out[-500:]}")

    def start_l2_vm(self, instance: str, timeout: int = 180) -> str:
        """handle_l2.sh --start：创建 + 开机 + 等待 SSH 就绪，返回 L2 IP。

        Args:
            instance: 实例号 N（"0","1"...，IP=192.168.249.(N+2)）或显式 IP（192.168.249.0/24）
            timeout:  脚本执行超时（秒）
        """
        rc, out = self._handle_l2('--start', instance, timeout)
        self._assert_handle_ok(rc, out, '--start', 'SUCCESS:')
        m = re.search(r'SUCCESS: (\d+\.\d+\.\d+\.\d+)', out)
        self.l2_ip = m.group(1) if m else None
        self.l2_started = True
        if getattr(self, 'l2_vms', None) is None:
            self.l2_vms = {}
        self.l2_vms[instance] = self.l2_ip
        self.logInfo(f"L2 已就绪（--start {instance}），IP: {self.l2_ip}")
        return self.l2_ip

    def start_l2_vm_pinned(self, instance: str, cpu_affinity: str,
                           mem_host_node: str, timeout: int = 180) -> str:
        """启动绑定 numa 的 L2 VM（cloud-hypervisor 原生 cpus.affinity + memory.zones）。

        不用 numactl/taskset（部分 L1 镜像未装），改用 VmConfig 原生字段，通过 env 注入
        到 handle_l2.sh 的 vmcfg 生成逻辑：
            L2_CPU_AFFINITY  -> cfg["cpus"]["affinity"]   绑 vCPU 到 host CPU
            L2_MEM_HOST_NODE -> cfg["memory"]["zones"]   把全部内存绑到某 host numa node
        两个 env 都不设时等价于普通 start_l2_vm。

        Args:
            instance:       实例号 N（IP=192.168.249.(N+2)）
            cpu_affinity:   "vcpu:hostcpu;..."，如 "0:0;1:1"（多 hostcpu 用逗号 "0:0,1"）
                            cloud-hypervisor 跑在 L1，hostcpu 填 L1 的 vCPU 号(0..31)
            mem_host_node:  绑内存到哪个 host numa node（L1 单 numa 时只能填 "0"）
            timeout:        脚本执行超时（秒）
        """
        env = (f"L2_CPU_AFFINITY='{cpu_affinity}' "
               f"L2_MEM_HOST_NODE='{mem_host_node}'")
        rc, out = self.console_exec(
            f'{env} bash {self.L2_HANDLE_SCRIPT} --start {instance}', timeout)
        self._assert_handle_ok(rc, out, '--start(pinned)', 'SUCCESS:')
        m = re.search(r'SUCCESS: (\d+\.\d+\.\d+\.\d+)', out)
        self.l2_ip = m.group(1) if m else None
        self.l2_started = True
        if getattr(self, 'l2_vms', None) is None:
            self.l2_vms = {}
        self.l2_vms[instance] = self.l2_ip
        self.logInfo(f"L2 已就绪（绑numa: cpu={cpu_affinity}, memnode={mem_host_node}），"
                     f"IP: {self.l2_ip}")
        return self.l2_ip

    def start_l2_vm_overspec(self, instance: str, memory: str = "8G",
                             timeout: int = 120) -> str:
        """以原始 cube-hypervisor CLI 方式启动一个指定内存规格的 L2 VM（超规格场景）。

        与 start_l2_vm（走 handle_l2.sh + /home/vmcfg.json，内存固定）不同：
        直接用 CLI 参数指定 --memory 等，便于创建内存超规格 VM。tap/桥/socket/MAC
        准备复刻 handle_l2.sh --start 的逻辑，按实例号区分；cube-hypervisor 带 CLI
        全量配置启动时 VM 直接 boot，无需 vm.create/vm.boot API。销毁仍可走
        destroy_l2_vm（socket/tap 命名与 handle_l2.sh 一致）。

        Args:
            instance: 实例号 N（IP=192.168.249.(N+2)、tap{N}、/tmp/ch-{N}.sock）
            memory:   内存规格，如 "8G"
            timeout:   等 SSH 就绪的超时（秒）
        """
        n = int(instance)
        l2_ip = f"192.168.249.{n + 2}"
        tap = f"tap{instance}"
        api_sock = f"/tmp/ch-{instance}.sock"
        mac = "52:54:00:" + ":".join(f"{int(x):02x}" for x in l2_ip.split(".")[1:])

        # bridge（幂等）+ per-instance tap，复刻 handle_l2.sh --start 的网络准备
        rc, out = self.console_exec(
            f'ip link show br-l2 >/dev/null 2>&1 || '
            f'{{ ip link add br-l2 type bridge; '
            f'ip addr add 192.168.249.1/24 dev br-l2; ip link set br-l2 up; }}; '
            f'ip link del {tap} 2>/dev/null || true; '
            f'ip tuntap add {tap} mode tap; '
            f'ip link set {tap} master br-l2; '
            f'ip link set {tap} up')
        self.assertEqual(rc, 0, f"超规格 VM 准备 tap/{tap} 失败: {out[-300:]}")

        # 清理残留 VMM，按 note 用 CLI 全量配置启动（--memory 显式指定）
        self.console_exec(
            f'pkill -9 -f "api-socket {api_sock}" 2>/dev/null; rm -f {api_sock}',
            timeout=15)
        rc, out = self.console_exec(
            f'( setsid {self.L2_VMM} --api-socket {api_sock} '
            f'--cpus boot=2 --memory size={memory} '
            f'--kernel {self.L2_KERNEL} --initramfs {self.L2_ROOTFS} '
            f'--cmdline "console=ttyAMA0 root=/dev/ram0 rdinit=/sbin/init '
            f'rodata=off ip={l2_ip}" '
            f'--serial pty --console off '
            f'--net "tap={tap},mac={mac},num_queues=2,queue_size=256" '
            f'> /tmp/ch-{instance}-stdout.log 2>&1 & )')
        self.assertEqual(rc, 0, f"超规格 VM 启动 cube-hypervisor 失败: {out[-300:]}")

        # 等 SSH 就绪（RDY=$? 避开 console 回显里字面值的干扰）
        ready = False
        deadline = time.time() + timeout
        while time.time() < deadline:
            _, out = self.console_exec(
                f'ssh -o BatchMode=yes -o ConnectTimeout=2 -o StrictHostKeyChecking=no '
                f'-o UserKnownHostsFile=/dev/null root@{l2_ip} true 2>/dev/null; '
                f'echo RDY=$?', timeout=20)
            m = re.search(r'RDY=(\d+)', out or '')
            if m and m.group(1) == '0':
                ready = True
                break
            time.sleep(2)
        self.assertTrue(ready,
                        f"超规格 VM({l2_ip}, {memory}) SSH 未就绪，"
                        f"详见 /tmp/ch-{instance}-stdout.log")

        self.l2_ip = l2_ip
        self.l2_started = True
        if getattr(self, 'l2_vms', None) is None:
            self.l2_vms = {}
        self.l2_vms[instance] = l2_ip
        self.logInfo(f"超规格 L2 已就绪（instance={instance}, memory={memory}），IP: {l2_ip}")
        return l2_ip

    def shutdown_l2_vm(self, instance: str, timeout: int = 120) -> str:
        """handle_l2.sh --shutdown：优雅关机，VM 保持 Created 状态（可再 --boot）。"""
        rc, out = self._handle_l2('--shutdown', instance, timeout)
        self._assert_handle_ok(rc, out, '--shutdown', 'SHUTDOWN:')
        m = re.search(r'SHUTDOWN: (\d+\.\d+\.\d+\.\d+)', out)
        self.logInfo(f"L2 已优雅关机（--shutdown）: {m.group(1) if m else out.strip()}")
        return m.group(1) if m else None

    def boot_l2_vm(self, instance: str, timeout: int = 300) -> str:
        """handle_l2.sh --boot：开机已 shutdown 的 Created 虚机，等待 SSH 就绪。"""
        rc, out = self._handle_l2('--boot', instance, timeout)
        self._assert_handle_ok(rc, out, '--boot', 'BOOTED:')
        m = re.search(r'BOOTED: (\d+\.\d+\.\d+\.\d+)', out)
        self.l2_started = True
        self.logInfo(f"L2 已开机（--boot）: {m.group(1) if m else out.strip()}")
        return m.group(1) if m else None

    def pause_l2_vm(self, instance: str, timeout: int = 120) -> None:
        """handle_l2.sh --pause：暂停 Running 虚机（快照前置动作）。"""
        rc, out = self._handle_l2('--pause', instance, timeout)
        self._assert_handle_ok(rc, out, '--pause', 'PAUSED:')
        self.logInfo(f"L2 已暂停（--pause {instance}）")

    def resume_l2_vm(self, instance: str, timeout: int = 120) -> None:
        """handle_l2.sh --resume：恢复 Paused 虚机继续运行。

        handle_l2_snap.sh 快照动作会把 VM 置为 Paused 且不自动恢复；
        暂停状态下 L2 无法响应 SSH，也无法被 --shutdown 优雅删除。
        """
        rc, out = self._handle_l2('--resume', instance, timeout)
        self._assert_handle_ok(rc, out, '--resume', 'RESUMED:')
        self.logInfo(f"L2 已恢复运行（--resume {instance}）")

    def l2_status(self, instance: str) -> str:
        """handle_l2.sh --status：返回 VM 状态字符串（Running/Created/absent 等）。"""
        rc, out = self._handle_l2('--status', instance, 60)
        m = re.search(r'state=(\S+)', out)
        state = m.group(1) if m else 'unknown'
        self.logInfo(f"L2 实例 {instance} 状态: {state}")
        return state

    def destroy_l2_vm(self, instance: str = None, timeout: int = 120) -> None:
        """handle_l2.sh --delete：销毁 VM + VMM + tap。

        instance 不传 = 删除全部实例（脚本无参语义）；
        传实例号 N 或 IP = 只删对应实例。
        脚本失败时兜底按实例 socket 强杀 VMM。
        """
        rc, out = self._handle_l2('--delete', instance, timeout)
        if rc != 0:
            if instance is None:
                # 兜底：脚本失败时强杀全部 VMM（本就要求删全部）
                self.logWarn(f"--delete 全部实例失败（rc={rc}），兜底 pkill 全部 VMM")
                self.console_exec("pkill -9 -f 'api-socket /tmp/ch-'", timeout=15)
            else:
                # 兜底：脚本缺失/执行失败时按实例 socket 强杀本实例 VMM
                name = self._instance_sock_name(str(instance))
                self.logWarn(f"--delete {instance} 失败（rc={rc}），兜底 pkill 实例 {name} 的 VMM")
                self.console_exec(f'pkill -9 -f "api-socket /tmp/ch-{name}.sock"',
                                  timeout=15)
            return
        self.assertNotIn('FAILED:', out, f"--delete 失败，输出: {out[-500:]}")
        self.assertIn('DELETED:', out, f"--delete 未报告 DELETED，输出: {out[-500:]}")
        self.logInfo(f"L2 已删除（--delete {instance if instance is not None else 'all'}）")

    def l2_ssh_exec(self, cmd: str, timeout: int = 60,
                    instance: str = None) -> Tuple[int, str]:
        """在 L1 内通过 ssh 到 L2 执行命令（脚本已打通 root 免密）。

        Args:
            cmd: 要在 L2 内执行的命令（单条，不含单引号；$ 变量在 L2 侧展开）
            timeout: 命令超时（秒）
            instance: 多 VM 场景指定要登录的 L2 实例号/IP（需先 start_l2_vm 该实例）；
                      不传则用最近一次 start_l2_vm 得到的 self.l2_ip（单 VM 兼容）
        """
        if instance is not None:
            ip = getattr(self, 'l2_vms', {}).get(instance)
            self.assertTrue(ip, f"L2 实例 {instance} 尚未启动（先调用 start_l2_vm）")
        else:
            ip = getattr(self, 'l2_ip', None)
            self.assertTrue(ip, "L2 尚未启动（先调用 start_l2_vm）")
        # 单引号包裹：避免 $ 变量/反引号在 L1 shell 提前展开
        ssh_cmd = (f'ssh -o StrictHostKeyChecking=no -o UserKnownHostsFile=/dev/null '
                   f'-o ConnectTimeout=5 root@{ip} \'{cmd}\'')
        return self.console_exec(ssh_cmd, timeout)

    def _instance_sock_name(self, arg: str) -> str:
        """复现 handle_l2.sh 的实例命名逻辑：IP -> ip<末八位组>，实例号原样。"""
        if re.fullmatch(r'\d+\.\d+\.\d+\.\d+', arg):
            return f"ip{arg.rsplit('.', 1)[1]}"
        return str(arg)

    def verify_l2_destroyed(self, instance: str = None) -> None:
        """校验本实例 VMM 进程已退出（--delete 后 socket 应不存在）。"""
        name = self._instance_sock_name(instance if instance is not None
                                        else getattr(self, 'l2_instance', '0'))
        rc, out = self.console_exec(
            f'ps -ef | grep "api-socket /tmp/ch-{name}.sock" | grep -v grep | wc -l')
        count = next((line.strip() for line in out.splitlines()
                      if line.strip().isdigit()), None)
        self.assertEqual(count, '0', f"实例 {name} 的 VMM 进程未退出，L2 可能仍在运行")

    def kill_l2_vm(self, instance: str, timeout: int = 30) -> None:
        """强杀指定实例的 L2 VMM 进程（模拟 VM 崩溃）。

        与 destroy_l2_vm（handle_l2.sh --delete：vm.shutdown + 清 tap/socket）不同：
        仅 pkill cube-hypervisor 进程，不做优雅关机、不删 tap/socket 文件，供
        "VM 崩溃不影响其他 VM/L1"类 DFX 用例使用。socket/tap 仍由后续 destroy_l2_vm 清理。
        """
        name = self._instance_sock_name(str(instance))
        sock_pat = f"api-socket /tmp/ch-{name}.sock"
        rc, out = self.console_exec(f'pkill -9 -f "{sock_pat}"', timeout=timeout)
        self.assertEqual(rc, 0,
                         f"未找到 L2 实例 {instance} 的 VMM 进程（pkill 无匹配），可能未启动")
        # SIGKILL 后内核回收进程需片刻，轮询确认真正退出
        gone = False
        for _ in range(10):
            rc, out = self.console_exec(
                f'ps -ef | grep "{sock_pat}" | grep -v grep | wc -l', timeout=10)
            cnt = next((ln.strip() for ln in (out or '').splitlines()
                        if ln.strip().isdigit()), None)
            if cnt == '0':
                gone = True
                break
            time.sleep(1)
        self.assertTrue(gone, f"L2 实例 {instance} 的 VMM 强杀后仍未退出")
        self.logInfo(f"L2 实例 {instance} 的 VMM 已被强杀（模拟崩溃）")

    # ===== L2 安卓沙箱镜像模板（由 Kbox/redroid 部署脚本管理）=====
    ANDROID_DEPLOY_DIR = "/home/Kbox-patches/deploy"  # redroid_operation.sh 所在目录
    ANDROID_TPL_PREFIX = "pvm-android-tpl-"           # 目标模板别名前缀（别名带时间戳后缀）
    ANDROID_CONFIG = "./redroid_config_latest.conf"   # sandbox-create 使用的配置文件
    ANDROID_ADB_PORT = 5555                           # redroid 沙箱 adb 监听端口

    def get_latest_android_template(self) -> str:
        """在 L1 内查询 template-list，返回最新的安卓沙箱镜像模板别名。

        返回形如 pvm-android-tpl-20261112141906，
        按别名中的时间戳取最新一版；取不到（查询失败或无 READY 模板）返回 ''，
        是否报错由调用方判断。
        """
        rc, out = self.console_exec(
            f'cd {self.ANDROID_DEPLOY_DIR} && bash redroid_operation.sh template-list')

        # 只认 READY 且别名带时间戳的 pvm-android-tpl-*，按时间戳取最新
        tpl_pat = re.compile(
            r'^\s*(tpl-[0-9a-f]+)\s+(?:' + re.escape(self.ANDROID_TPL_PREFIX) +
            r'(\d{14}))\s+READY\b', re.M)
        matches = tpl_pat.findall(out or '')
        if not matches:
            self.logWarn(f"template-list 未取到 {self.ANDROID_TPL_PREFIX}* 的 READY 模板"
                         f"（rc={rc}）:\n{out}")
            return ''

        _, ts = max(matches, key=lambda m: m[1])
        alias = f"{self.ANDROID_TPL_PREFIX}{ts}"
        self.logInfo(f"选用最新安卓镜像模板: {alias}")
        return alias

    def create_android_sandbox(self, alias: str, timeout: int = 600) -> Tuple[int, str]:
        """在 L1 内创建安卓沙箱，返回 (rc, 输出)，是否成功由调用方判断。

        等价于在 L1 手工执行：
            cd /home/Kbox-patches/deploy
            export CONFIG=./redroid_config_latest.conf
            bash redroid_operation.sh sandbox-create --alias <alias> --config "$CONFIG"
        """
        return self.console_exec(
            f'cd {self.ANDROID_DEPLOY_DIR} && '
            f'export CONFIG={self.ANDROID_CONFIG} && '
            f'bash redroid_operation.sh sandbox-create '
            f'--alias {alias} --config "$CONFIG"',
            timeout)

    def android_sandbox_list(self, timeout: int = 120) -> List[Tuple[str, str, str]]:
        """查询沙箱列表（sandbox-list --with-ip），返回 [(sandbox_id, status, ip), ...]。

        列表按创建时间从旧到新排列；无沙箱时返回空列表。
        查询失败（rc≠0）直接断言失败：android_sandbox_gone() 等下游判断依赖
        查询真实成功，此处静默返回空列表会造成"已删除"误判。
        """
        rc, out = self.console_exec(
            f'cd {self.ANDROID_DEPLOY_DIR} && '
            f'bash redroid_operation.sh sandbox-list --with-ip', timeout)
        self.assertEqual(rc, 0, f"sandbox-list 查询失败 rc={rc}: {out[-300:]}")
        # 行格式: No. sandbox_id status create_at(日期 时间) sandbox_ip
        # IP 列用 \S+ 宽松匹配：中间态沙箱的 IP 列可能是 '-' 占位，
        # 若严格要求 IPv4 会静默丢行，导致 android_sandbox_gone 误判"已删除"
        return re.findall(
            r'^\s*\d+\s+([0-9a-f]{16,})\s+(\S+)\s+'
            r'\d{4}-\d{2}-\d{2}\s+\d{2}:\d{2}:\d{2}\s+(\S+)\s*$',
            out or '', re.M)

    def get_android_sandbox(self, status: str = "running") -> Tuple[str, str]:
        """取指定状态的最新一个沙箱，返回 (sandbox_id, sandbox_ip)，取不到返回 ('', '')。"""
        return self.get_new_android_sandbox(known_ids=(), status=status)

    def android_sandbox_status(self, sandbox_id: str) -> str:
        """查询沙箱状态（sandbox-info 的 STATUS 字段），取不到返回 ''。"""
        rc, out = self.console_exec(
            f'cd {self.ANDROID_DEPLOY_DIR} && '
            f'bash redroid_operation.sh sandbox-info "{sandbox_id}" '
            f'| grep -E "^STATUS"', timeout=30)
        m = re.search(r'STATUS\s+(\S+)', out or '')
        return m.group(1) if m else ''

    def android_sandbox_pause(self, sandbox_id: str, poll_timeout: int = 60) -> None:
        """暂停沙箱，并轮询确认进入 paused（脚本受理后可能短暂处于 pausing）。"""
        rc, out = self.console_exec(
            f'cd {self.ANDROID_DEPLOY_DIR} && '
            f'bash redroid_operation.sh sandbox-pause "{sandbox_id}"', timeout=120)
        self.assertEqual(rc, 0, f"sandbox-pause 失败 rc={rc}: {out[-300:]}")
        deadline, status = time.time() + poll_timeout, ''
        while time.time() < deadline:
            status = self.android_sandbox_status(sandbox_id)
            if status == 'paused':
                self.logInfo(f"沙箱 {sandbox_id} 已暂停（paused）")
                return
            time.sleep(2)
        self.assertEqual(status, 'paused',
                         f"沙箱 {sandbox_id} {poll_timeout}s 内未进入 paused（当前: {status}）")

    def android_sandbox_resume(self, sandbox_id: str, poll_timeout: int = 60) -> None:
        """唤醒沙箱（sandbox-connect，paused 状态自动唤醒），轮询确认 running。"""
        rc, out = self.console_exec(
            f'cd {self.ANDROID_DEPLOY_DIR} && '
            f'bash redroid_operation.sh sandbox-connect "{sandbox_id}"', timeout=120)
        self.assertEqual(rc, 0, f"sandbox-connect 失败 rc={rc}: {out[-300:]}")
        deadline, status = time.time() + poll_timeout, ''
        while time.time() < deadline:
            status = self.android_sandbox_status(sandbox_id)
            if status == 'running':
                self.logInfo(f"沙箱 {sandbox_id} 已唤醒（running）")
                return
            time.sleep(2)
        self.assertEqual(status, 'running',
                         f"沙箱 {sandbox_id} {poll_timeout}s 内未恢复 running（当前: {status}）")

    def android_sandbox_destroy(self, sandbox_id: str, timeout: int = 120) -> Tuple[int, str]:
        """销毁沙箱，返回 (rc, 输出)，是否成功由调用方判断。"""
        return self.console_exec(
            f'cd {self.ANDROID_DEPLOY_DIR} && '
            f'bash redroid_operation.sh sandbox-destroy "{sandbox_id}"', timeout)

    def android_sandbox_gone(self, sandbox_id: str) -> bool:
        """查询沙箱是否已不在列表中（仍在则返回 False）。"""
        return not any(r[0] == sandbox_id for r in self.android_sandbox_list())

    def get_new_android_sandbox(self, known_ids: Iterable[str] = (),
                                status: str = "running",
                                timeout: int = 0) -> Tuple[str, str]:
        """取排除已知沙箱后最新一个指定状态的沙箱，返回 (sandbox_id, ip)，取不到返回 ('', '')。

        多沙箱场景：创建新沙箱后把已有沙箱 ID 传入 known_ids，返回的即新创建的沙箱。
        单沙箱场景可直接用 get_android_sandbox()。
        timeout > 0 时轮询等待沙箱出现（创建为异步受理，落列表/进入 running 有延迟）。
        """
        known = tuple(known_ids or ())  # 固化，避免 Iterable（生成器）被二次消费
        deadline = time.time() + timeout if timeout > 0 else None
        while True:
            rows = [r for r in self.android_sandbox_list()
                    if r[1] == status and r[0] not in known]
            if rows:
                sandbox_id, _, ip = rows[-1]  # 列表旧→新排列，取最新
                self.logInfo(f"取到沙箱 {sandbox_id}（status={status}, ip={ip}）")
                return sandbox_id, ip
            if deadline is None or time.time() >= deadline:
                self.logWarn(f"sandbox-list 中无 status={status} 的新沙箱（排除 {list(known)}）")
                return '', ''
            time.sleep(3)

    def android_wait_boot(self, sandbox_ip: str, timeout: int = 180) -> None:
        """adb 连接沙箱并轮询 sys.boot_completed=1，确认 Android 启动完成。"""
        self.console_exec(
            f'adb connect {sandbox_ip}:{self.ANDROID_ADB_PORT}', timeout=30)
        deadline, boot = time.time() + timeout, ''
        while time.time() < deadline:
            _, out = self.console_exec(
                f'adb -s {sandbox_ip}:{self.ANDROID_ADB_PORT} '
                f'shell getprop sys.boot_completed', timeout=20)
            lines = (out or '').splitlines()
            boot = next((ln.strip() for ln in lines if ln.strip() == '1'), '')
            if boot == '1':
                self.logInfo(f"沙箱 {sandbox_ip} Android 启动完成（sys.boot_completed=1）")
                return
            time.sleep(3)
        self.assertEqual(boot, '1',
                         f"沙箱 {sandbox_ip} {timeout}s 内 Android 未启动完成"
                         f"（sys.boot_completed={boot!r}）")

    def android_guest_time(self, sandbox_ip: str) -> int:
        """读取 guest 的 epoch 秒时间（date +%s），读取失败返回 -1。"""
        _, out = self.console_exec(
            f'adb -s {sandbox_ip}:{self.ANDROID_ADB_PORT} shell "date +%s"', timeout=20)
        val = next((ln.strip() for ln in (out or '').splitlines()
                    if ln.strip().isdigit()), '')
        return int(val) if val else -1

    # ===== 安卓沙箱快照（snapshot-* 命令）=====

    def android_snapshot_create(self, sandbox_id: str, name: str,
                                timeout: int = 180) -> str:
        """为运行中的沙箱创建快照，返回快照 ID（snap-xxx），失败返回 ''。"""
        rc, out = self.console_exec(
            f'cd {self.ANDROID_DEPLOY_DIR} && '
            f'bash redroid_operation.sh snapshot-create "{sandbox_id}" --name {name}',
            timeout)
        m = re.search(r'SNAPSHOT_ID=(snap-[0-9a-f]+)', out or '')
        if rc != 0 or not m:
            self.logWarn(f"snapshot-create 失败 rc={rc}: {out[-300:]}")
            return ''
        self.logInfo(f"快照 {name} 创建成功: {m.group(1)}")
        return m.group(1)

    def android_snapshot_list(self) -> List[str]:
        """查询快照列表（snapshot-list），返回快照 ID 列表。"""
        rc, out = self.console_exec(
            f'cd {self.ANDROID_DEPLOY_DIR} && bash redroid_operation.sh snapshot-list')
        self.assertEqual(rc, 0, f"snapshot-list 查询失败 rc={rc}: {out[-300:]}")
        return re.findall(r'snap-[0-9a-f]+', out or '')

    def android_snapshot_rollback(self, sandbox_id: str, snapshot_id: str,
                                  poll_timeout: int = 90) -> None:
        """原地回滚沙箱到指定快照（受理后异步恢复），等待回滚生效并回到 running。

        回滚是原地恢复：沙箱 ID 不变，内存和文件系统一起回到快照时刻。
        回滚前状态本就是 running 且恢复为异步执行，因此分两段轮询：
        先等状态离开 running（回滚已开始；若回滚在首次查询前就完成则此段超时跳过），
        再等状态回到 running（回滚已生效）。
        恢复后旧的 adb TCP 连接失效，此处统一 adb disconnect，由调用方
        随后 android_wait_boot 重新连接。
        """
        rc, out = self.console_exec(
            f'cd {self.ANDROID_DEPLOY_DIR} && '
            f'bash redroid_operation.sh sandbox-rollback "{sandbox_id}" {snapshot_id}',
            timeout=120)
        self.assertEqual(rc, 0, f"sandbox-rollback 失败 rc={rc}: {out[-300:]}")
        status = ''
        # 第一段：等回滚开始（状态离开 running）
        first_deadline = time.time() + min(poll_timeout, 20)
        left_running = False
        while time.time() < first_deadline:
            status = self.android_sandbox_status(sandbox_id)
            if status and status != 'running':
                left_running = True
                break
            time.sleep(2)
        if left_running:
            # 第二段：等恢复 running
            deadline = time.time() + poll_timeout
            while time.time() < deadline:
                status = self.android_sandbox_status(sandbox_id)
                if status == 'running':
                    break
                time.sleep(2)
        self.assertEqual(status, 'running',
                         f"回滚后沙箱 {sandbox_id} 未恢复 running"
                         f"（当前: {status}）")
        self.console_exec('adb disconnect', timeout=15)

    def android_snapshot_delete(self, snapshot_id: str, timeout: int = 60) -> None:
        """删除快照，断言成功。删除前应确认无沙箱仍基于该快照运行。"""
        rc, out = self.console_exec(
            f'cd {self.ANDROID_DEPLOY_DIR} && '
            f'bash redroid_operation.sh snapshot-delete {snapshot_id}', timeout)
        self.assertEqual(rc, 0, f"snapshot-delete {snapshot_id} 失败 rc={rc}: {out[-300:]}")
        self.logInfo(f"快照 {snapshot_id} 已删除")

    def android_sandbox_create_from_snapshot(self, snapshot_id: str,
                                             timeout: int = 600) -> Tuple[int, str]:
        """从快照派生新沙箱（源沙箱不受影响），返回 (rc, 输出)。

        等价于在 L1 手工执行：
            cd /home/Kbox-patches/deploy
            export CONFIG=./redroid_config_latest.conf
            bash redroid_operation.sh sandbox-create --snapshot <snap-id> --config "$CONFIG"
        """
        return self.console_exec(
            f'cd {self.ANDROID_DEPLOY_DIR} && '
            f'export CONFIG={self.ANDROID_CONFIG} && '
            f'bash redroid_operation.sh sandbox-create '
            f'--snapshot {snapshot_id} --config "$CONFIG"',
            timeout)


@pytest.fixture(autouse=True)
def inject_pvm_basecase_dependencies(
    request: Any,
    nodes: List[Any],
    resource: Dict[str, Any],
    custom_params: Dict[str, Any],
) -> None:
    """注入 PvmBaseCase 外部依赖。

    仅对 PvmBaseCase 及其子类进行注入。
    """
    if not hasattr(request, 'instance'):
        return

    instance = request.instance

    if not isinstance(instance, PvmBaseCase):
        return

    instance.nodes = nodes if nodes else []
    instance.node = instance.nodes[0] if instance.nodes else None
    instance.resource = resource
    instance.customParam = custom_params or {}


class FirecrackerPvmBaseCase(PvmBaseCase):
    """Firecracker 后端：复用 handle_l2.sh 中新增的 --firecracker-* 动作。"""

    L1_VM_NAME = os.environ.get("L1_VM_NAME", PvmBaseCase.L1_VM_NAME)
    L1_HOSTNAME = os.environ.get("L1_HOSTNAME", L1_VM_NAME)
    L1_SCRIPTS = ("handle_l2.sh",)

    _FC_ACTIONS = {
        "--start": "--firecracker-start",
        "--delete": "--firecracker-delete",
        "--status": "--firecracker-status",
    }

    def _ensure_l1_scripts(self) -> None:
        project_root = os.path.abspath(__file__).split('libs')[0]
        src = os.path.join(project_root, 'resource', 'pvm', 'handle_l2.sh')
        with open(src, 'rb') as f:
            data = f.read().replace(b'\r\n', b'\n')

        rc, out = self.console_exec('ip -4 -o addr show scope global')
        m = re.search(r'inet (\d+\.\d+\.\d+\.\d+)', out or '')
        self.assertTrue(m, f"无法从 L1 console 获取 L1 IP，输出: {(out or '')[-300:]}")
        l1_ip = m.group(1)

        transport = getattr(self.vm_ssh, 'transport', None)
        self.assertTrue(transport is not None and transport.is_active(),
                        "宿主机 SSH transport 不可用，无法建立到 L1 的跳板通道")
        chan = transport.open_channel('direct-tcpip', (l1_ip, 22), ('127.0.0.1', 0))
        client = paramiko.SSHClient()
        client.set_missing_host_key_policy(paramiko.AutoAddPolicy())
        try:
            client.connect(l1_ip, username=self.L1_USER, password=self.L1_PASSWORD,
                           sock=chan, look_for_keys=False, allow_agent=False,
                           timeout=15)
            sftp = client.open_sftp()
            tmp = tempfile.NamedTemporaryFile(delete=False, suffix='.sh')
            tmp.write(data)
            tmp.close()
            dst = f'{self.L1_SCRIPT_DIR}/handle_l2.sh'
            sftp.put(tmp.name, dst)
            sftp.chmod(dst, 0o755)
            os.unlink(tmp.name)
            sftp.close()
            self.logInfo(f"handle_l2.sh 已上传至 L1({l1_ip}):{dst}")
        finally:
            client.close()

    def _handle_l2(self, action: str, instance: str = None,
                   timeout: int = 300) -> Tuple[int, str]:
        return super()._handle_l2(
            self._FC_ACTIONS.get(action, action), instance, timeout)

    def destroy_l2_vm(self, instance: str = None, timeout: int = 120) -> None:
        rc, out = self._handle_l2('--delete', instance, timeout)
        if rc != 0:
            self.logWarn(f"Firecracker --delete {instance} 失败（rc={rc}），由脚本内部兜底")
            return
        self.assertNotIn('FAILED:', out, f"--delete 失败，输出: {out[-500:]}")
        self.assertIn('DELETED:', out, f"--delete 未报告 DELETED，输出: {out[-500:]}")
        self.logInfo(f"L2 已删除（--delete {instance if instance is not None else 'all'}）")

    def verify_l2_destroyed(self, instance: str = None) -> None:
        state = self.l2_status(instance)
        self.assertNotEqual(state, 'Running',
                            f"L2 实例 {instance} 仍在运行（state={state}）")
